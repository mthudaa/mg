"""SPICE layout generation, extraction and physical verification.

Reading order, outermost first:

    spice_to_gds_with_checks       public entry: hierarchy, components, legacy or checked flow
    spice_to_gds_with_checks_ctx   netlist preflight and PDK environment
    _with_checks_ctx               layout, sign-off tools, verdict, evidence
    spice_to_gds_ctx               DesignContext placement and routing only

The first-generation shape-router flow lives in :mod:`mg.legacy_flow`.
"""

import copy
import hashlib
import math
import os
import re
from dataclasses import dataclass, field
from functools import cache, partial
from pathlib import Path
from types import SimpleNamespace

from mg.checks import run_drc, run_lvs, run_pex
from mg.extraction_guard import confirm_pex
from mg.legacy_flow import spice_to_gds as spice_to_gds, spice_to_gds_with_checks_legacy
from mg.routing import set_pdk
from mg.spice_parser import parse_netlist_with_pdk
from mg.utils import write_gds_foundry


def _select_macro(profile, macro_config, placement_config, isolation):
    """Resolve macro and isolation settings. Ring modes a PDK does not qualify are refused."""
    from mg.isolation_policy import resolve_isolation
    from mg.macro import MacroConfig

    selection = resolve_isolation(isolation, macro_config, placement_config)
    macro = selection.macro
    if profile.name == "gf180mcuD":
        return macro, selection
    if getattr(placement_config, "isolation_mode", None) in ("dnwell", "unified_dnwell"):
        raise ValueError(
            f"{profile.name} does not use the GF180 placement_config.isolation_mode. "
            "Supply isolation to spice_to_gds_with_checks to check the selected PDK."
        )
    requested = macro_config is not None and macro.enabled
    if requested:
        # A mode that is not qualified (such as an unsupported dnwell ring) is never downgraded.
        if not profile.macro_guardring_modes:
            raise ValueError(f"macro guard rings are not qualified for {profile.name}")
        if macro.guardring not in profile.macro_guardring_modes:
            raise ValueError(
                f"macro guard-ring mode {macro.guardring!r} is not qualified for {profile.name} "
                f"(qualified: {', '.join(profile.macro_guardring_modes)}); dnwell rings are "
                "qualified only for gf180mcuD; request guardring='ordinary' explicitly"
            )
    if (
        isolation is not None
        or (selection.source != 'default' and selection.mode == 'dnwell')
        or getattr(placement_config, 'dnwell_devices', None)
    ):
        raise ValueError("explicit isolation modes are qualified only for gf180mcuD")
    if not requested:
        macro = MacroConfig.from_dict({"enabled": False})
        selection = resolve_isolation(macro_config=macro)
    return macro, selection


def _technology(netlist, profile, mode):
    """Return the gLayout technology and the parsed netlist for a profile."""
    if profile.is_ihp:
        from mg.ihp_context import SG13Technology, config_for

        return SG13Technology(profile), config_for(netlist, profile)
    if not profile.glayout_pdk:
        raise ValueError(f"No routed technology for {profile.name}")
    from mg.glayout_devices import mapped_pdk

    config = parse_netlist_with_pdk(netlist, mode=mode)
    if not config.get("components"):
        raise ValueError("Parsed netlist has 0 components — check SPICE syntax")
    return mapped_pdk(profile), config


def _apply_routing_intent(ctx, pcfg, rcfg, profile):
    """Pass the ``nets`` and ``power`` placement hints to the router.

    Every caller that supplies hints (layout.generate, flow.run,
    layout.optimize, the Python API) gets them. An explicit RouterConfig value
    wins over the hints file. Returns the locked slots and the compact flag.
    """
    from mg import routing_intent as intent
    from mg.adaptive_hv import manual_hints

    hints = pcfg.hints = manual_hints(getattr(pcfg, "hints", None) or {})
    locked = hints.get("fixed")
    compact = hints.get("placement_style") == "compact"
    if locked or compact:
        if rcfg.adaptive_access and profile.name == "sky130A":
            ctx.rules = ctx.rules.with_deck_pads()
        rcfg.direction_mode = "strict"
        # Re-running the same fixed floorplan cannot widen a blocked channel.
        if compact or set(locked) == set(ctx.devices):
            pcfg.trial_route = False
            pcfg.refine_passes = 0
    nets = hints.get("nets")
    if nets:
        if not rcfg.net_rules:
            rcfg.net_rules = intent.validate_net_rules(nets, rcfg.routing_layers) or None
        _, pairs, shields = intent.split_nets(nets)
        if pairs and not getattr(rcfg, "diff_pairs", None):
            rcfg.diff_pairs = intent.validate_diff_pairs(pairs)
        if shields and not getattr(rcfg, "shields", None):
            rcfg.shields = intent.validate_shields(shields, rcfg.routing_layers)
    if hints.get("power") and not rcfg.power:
        rcfg.power = intent.validate_power(hints["power"])
    if rcfg.net_rules:
        intent.check_nets_exist(rcfg.net_rules, ctx.nets)  # HINT_NET_UNKNOWN, before any layout work
    if getattr(rcfg, "diff_pairs", None) or getattr(rcfg, "shields", None):
        intent.check_pairs_exist(rcfg.diff_pairs, rcfg.shields, ctx)  # HINT_DIFF_PAIR/SHIELD_INVALID
    return locked, compact


def _apply_power_policy(ctx, rcfg, rail_layer):
    """Validate the supply layer. Returns (power settings, 4-sided ring or None, layer)."""
    from mg.routing_policy import metal

    power = dict(rcfg.power or {})
    rail_layer = power.get("layer") or rail_layer
    rail_layer = metal(rail_layer) if rail_layer is not None else rcfg.supply_rail_layer
    if not ctx.rules.has_layer(rail_layer):
        raise ValueError(f'supply rail layer unavailable in PDK: {rail_layer}')
    rcfg.supply_rail_layer = rail_layer
    rcfg.validate_layers(ctx.rules)
    if power:
        _check_power_rules(ctx.rules, power, rail_layer)
    ring = power.get("ring") or {}
    return power, ring if ring.get("sides") == 4 else None, rail_layer


def _register_macro_supplies(ctx, macro):
    from mg.design_context import Net

    for role, name in macro.supplies.items():
        net = ctx.nets.setdefault(name, Net(name=name))
        if role == "power":
            net.is_power = True
            ctx.power_nets.add(name)
        else:
            net.is_ground = True
            ctx.ground_nets.add(name)


def _reserve_rail_margin(ctx, pcfg, rcfg, power, ring, rail_layer):
    """Widen the router grid for rails. A macro frame reserves its own (plan_macro_bounds)."""
    from mg.power import edge_rail_margin, ring_outer_offset
    from mg.router import routing_pitch

    if not ring:
        rcfg.margin = edge_rail_margin(ctx, power, routing_pitch(ctx, rcfg), rcfg.margin)
        return
    # The grid must hold the outermost ring and its via drops.
    need = (
        ring_outer_offset(ctx, ctx.rules, power, rail_layer)
        + ctx.rules.via_footprint(rcfg.access_layer, rail_layer) / 2.0
        + 2.0 * ctx.rules.min_spacing(rail_layer)
    )
    if need > rcfg.margin:
        rcfg.margin = need
        pcfg.routing_pitch_um = routing_pitch(ctx, rcfg)


@dataclass
class _PreRoute:
    """Everything drawn between placement and routing: frame, rails, well contacts, fixed shapes.

    The placer calls this once per trial. ``rails`` keeps the last result.
    """

    pdk: object
    profile: object
    macro: object
    interface_source: dict
    pcfg: object
    rcfg: object
    power: dict
    ring: dict | None
    rail_layer: str
    power_rails: bool
    fixed: dict | None
    verbosity: int
    rails: dict = field(default_factory=lambda: {"rails": [], "drops": 0})

    def __call__(self, ctx, component):
        core = ctx.design_bbox()
        if self.macro.enabled:
            from mg.macro import plan_macro_bounds

            plan_macro_bounds(ctx, component, self.pdk, self.macro, self.rcfg)
        if self.power_rails:
            from mg.power import add_power_rails

            self.rails = add_power_rails(
                ctx,
                component,
                self.pdk,
                rail_layer=self.rail_layer,
                access_layer=self.rcfg.access_layer,
                verbosity=self.verbosity,
                bbox=core,
                router_config=self.rcfg,
                ring=self.ring,
                **{k: self.power[k] for k in ("rail_width", "margin", "drop_pitch") if k in self.power},
            )
        if self.macro.enabled:
            from mg.macro import prepare_macro

            prepare_macro(ctx, component, self.pdk, self.macro, self.rcfg)
            ctx.macro_interface["dut"] = self.interface_source
        elif self.profile.name == "gf180mcuD" and self.pcfg.resolved_dnwell_devices:
            self.contact_islands(ctx, component)
        if self.fixed is not None:
            from mg import fixed_geometry

            origin = ctx.macro_bbox if self.macro.enabled and ctx.macro_bbox is not None else None
            offset = (origin.xmin, origin.ymin) if origin else (0.0, 0.0)
            fixed_geometry.register_obstacles(ctx, self.fixed, offset)
            # Shapes that carry a net join its rail.
            fixed_geometry.plan_connections(ctx, self.fixed, self.rails, offset)

    def contact_islands(self, ctx, component):
        """Without a macro frame, isolated NMOS islands still need well and substrate contacts."""
        from mg.macro_guardring import _device_dnwell_connections

        if len(ctx.power_nets) != 1 or len(ctx.ground_nets) != 1:
            raise ValueError("isolated NMOS without macro framing requires one explicit power and ground net")
        contacts = SimpleNamespace(
            guardring="ordinary",
            supplies={"power": next(iter(ctx.power_nets)), "ground": next(iter(ctx.ground_nets))},
        )
        ctx.metrics["isolation_contacts"] = _device_dnwell_connections(
            ctx, component, self.pdk, contacts, self.rcfg
        )


def _verify_connectivity(ctx):
    """Internal OPEN / SHORT check. Prints the first few findings of each type."""
    from mg import connectivity

    result = connectivity.verify(ctx)
    print(
        f"[VERIFY] internal connectivity: {'CLEAN' if result['clean'] else 'ISSUES'} — "
        f"opens={result['opens']} shorts={result['shorts']} "
        f"drc={result['drc']} "
        f"missing={result['missing_access']}"
    )
    for label, key in (
        ("NO ACCESS POINT", "missing_access_details"),
        ("SHORT", "short_details"),
        ("OPEN", "open_details"),
    ):
        for detail in result[key][:5]:
            print(f"[VERIFY] {label}: {detail}")
    return result


def _finish_macro(ctx, top, profile, locked):
    """Move the macro to its origin and draw the PDK boundary."""
    from mg.adaptive_hv import check_anchors
    from mg.macro_transform import normalize_macro

    top = normalize_macro(ctx, top)
    if locked:
        check_anchors(ctx, locked)
    boundary = profile.data.get("macro", {}).get("boundary_layer")
    if not boundary or len(boundary) != 2:
        raise ValueError("PDK has no qualified macro boundary layer")
    bb = ctx.macro_bbox
    top.add_polygon([(0, 0), (bb.width, 0), (bb.width, bb.height), (0, bb.height)], layer=tuple(boundary))
    ctx.macro_interface["boundary_layer"] = list(boundary)
    ctx.macro_interface["orientations"] = list(profile.macro_orientations)
    return top


def spice_to_gds_ctx(
    netlist_input,
    mode="analog",
    add_labels=True,
    power_rails=True,
    rail_layer=None,
    placement_config=None,
    router_config=None,
    verify=True,
    verbosity=1,
    pdk=None,
    macro_config=None,
    isolation=None,
    fixed_geometry=None,
    place_only=False,
):
    """Full context-driven layout flow.

    ``place_only=True`` stops after one placement pass (no trial route, power
    rails, routing or checks): the compile step behind ``mg layout plan``.
    The result then carries ``component``, ``context`` and ``metrics`` only.

    ``pdk`` names the variant (``gf180mcuD``, ``sky130A``) or family; by
    default it is inferred from the netlist's device models. A request that
    contradicts the models (sky130 rules for ``nfet_03v3``) is an error.

    ``fixed_geometry`` (an ``mg.fixed/1`` manifest, also accepted as
    ``macro_config["fixed_geometry"]``) lists template pins and project
    stripes that are routed around and drawn at exactly their rectangle; see
    :mod:`mg.fixed_geometry`.

    Returns:
        dict with keys ``component``, ``context``, ``verification``,
        ``metrics``.  Nothing is reported as passing that was not measured.
    """
    from glayout.util.snap_to_grid import component_snap_to_grid
    from mg import fixed_geometry as _fixed
    from mg import pair_routing, pdk_profile
    from mg.adaptive_hv import AdaptiveHVRouter, check_anchors, fixed_frame
    from mg.isolation_policy import isolation_report
    from mg.macro import MacroConfig, frame_margin, resolve_interface
    from mg.placement_engine import PlacementConfig, place, place_with_routability
    from mg.glayout_devices import bridge_clearances, bridge_routed
    from mg.router import GridRouter, RouterConfig, realize, reinforce_pair, routing_pitch
    from mg.spice_parser import build_design_context

    if not netlist_input or ".subckt" not in netlist_input.lower():
        raise ValueError("netlist_input has no .subckt definition")

    # 1. Process, macro frame and isolation
    profile = pdk_profile.for_netlist(netlist_input, pdk)
    macro_config, fixed_geometry = _fixed.pull(macro_config, fixed_geometry)
    macro_config, isolation = fixed_frame(profile, placement_config, macro_config, isolation)
    fixed = _fixed.normalize(fixed_geometry, profile) if fixed_geometry is not None else None
    macro, selection = _select_macro(profile, macro_config, placement_config, isolation)
    original_netlist = netlist_input
    interface_source = {}
    if macro.enabled:
        netlist_input, interface_source = resolve_interface(netlist_input, macro)
        macro = MacroConfig.from_dict(interface_source["config"])

    # 2. Netlist to design context
    pdk, config = _technology(netlist_input, profile, mode)
    pdk.activate()
    set_pdk(pdk)
    ctx = build_design_context(config, pdk, profile=profile)
    print(
        f"[PIPELINE] {ctx.name}: {len(ctx.devices)} devices, "
        f"{len(ctx.nets)} nets, {len(ctx.matching_groups)} matched groups"
    )
    for g in ctx.matching_groups.values():
        print(f"[CONSTRAINT] {g.kind}: {g.devices}")

    # 3. Placement and routing settings, on private copies
    pcfg = copy.copy(placement_config or PlacementConfig(verbosity=verbosity))
    if profile.name == "gf180mcuD":
        pcfg.isolation_mode = selection.mode
        pcfg.with_dnwell = selection.mode == "dnwell"
        pcfg.substrate_ground = macro.supplies['ground'] if macro.enabled else None
    rcfg = copy.copy(router_config or RouterConfig.for_profile(profile, verbosity=verbosity))
    locked, compact_cells = _apply_routing_intent(ctx, pcfg, rcfg, profile)
    rcfg.balance_pairs = not (locked or compact_cells)
    power, ring, rail_layer = _apply_power_policy(ctx, rcfg, rail_layer)
    pcfg.routing_pitch_um = routing_pitch(ctx, rcfg)
    ctx.metrics['routing_policy'] = {**rcfg.layer_policy(), 'supply_rail_layer': rail_layer}
    if macro.enabled:
        _register_macro_supplies(ctx, macro)
        pcfg.frame_margin = cache(partial(frame_margin, ctx, pdk, macro, rcfg))
    elif power_rails:
        _reserve_rail_margin(ctx, pcfg, rcfg, power, ring, rail_layer)
    placed_pins = any("offset" in spec for spec in macro.pins.values())
    if (fixed is not None or macro.enabled and (macro.outline or placed_pins)) and not pcfg.hints:
        # The caller counts on the outline, so wider rows gain nothing and may
        # not fit. Hints decide for themselves: a manual edit keeps its rows.
        pcfg.row_packing = False
    if power:
        ctx.metrics["power_intent"] = {"ring_sides": 4 if ring else 2, **power}

    if place_only:
        return {
            "component": place(ctx, pdk, pcfg),
            "context": ctx,
            "verification": None,
            "metrics": dict(ctx.metrics),
            "placement_only": True,
        }

    # 4. Place, route and check connectivity
    before_route = _PreRoute(
        pdk,
        profile,
        macro,
        interface_source,
        pcfg,
        rcfg,
        power,
        ring,
        rail_layer,
        power_rails,
        fixed,
        verbosity,
    )
    top, feedback = place_with_routability(ctx, pdk, pcfg, rcfg, before_route=before_route)
    if locked:
        check_anchors(ctx, locked)
    ctx.bridge_clearances = bridge_clearances(ctx, pdk)
    result = pair_routing.route(ctx, rcfg, AdaptiveHVRouter if locked or compact_cells else GridRouter)
    if locked:
        check_anchors(ctx, locked)
    reinforce_pair(ctx, rcfg)
    realize(ctx, top, rcfg)
    bridges = bridge_routed(ctx, top, pdk)
    if bridges is not None:
        ctx.metrics["finger_bridges"] = bridges
    verification = _verify_connectivity(ctx) if verify else None

    # 5. Final geometry
    if add_labels:
        _add_pin_labels(ctx, top, pdk)
    top = top.flatten()
    if macro.enabled:
        top = _finish_macro(ctx, top, profile, locked)
    top = component_snap_to_grid(top)
    if fixed is not None:
        # after the snap so the manifest rectangles are drawn exactly, in the final frame
        ctx.metrics["fixed_geometry"] = _fixed.draw(top, fixed, pdk)
    top._cell.name = ctx.name

    measured_isolation = isolation_report(ctx, top, pdk, selection, pcfg)
    ctx.metrics["isolation"] = measured_isolation
    if macro.enabled:
        ctx.macro_interface["isolation"] = measured_isolation
    metrics = ctx.routing_summary()
    print(f"[METRICS] {metrics}")
    return {
        "component": top,
        "context": ctx,
        "verification": verification,
        "metrics": metrics,
        "feedback": feedback,
        "router_result": result,
        "power_rails": before_route.rails,
        "isolation": measured_isolation,
        "macro_config": macro.as_dict(),
        "macro_interface": ctx.macro_interface,
        "macro_wrapper": interface_source,
        "original_netlist": original_netlist,
        "macro_netlist": netlist_input,
        "fixed_geometry": fixed,
        "router_preset": getattr(rcfg, "preset", None),
    }


def _check_power_rules(rules, power_cfg, rail_layer):
    """Power geometry the rules cannot draw legally -> ``HINT_POWER_INVALID``."""
    from mg.placement_engine import HintError

    ring = power_cfg.get("ring") or {}
    layer = ring.get("layer") or rail_layer
    for key, lay in (("rail_width", rail_layer), ("width", layer)):
        w = power_cfg.get(key) if key == "rail_width" else ring.get(key)
        if w is not None and not rules.has_layer(lay):
            raise HintError(
                "HINT_POWER_INVALID",
                f"layer {lay} does not exist in this PDK",
                "power.layer" if key == "rail_width" else "power.ring.layer",
            )
        if w is not None and w + 1e-9 < rules.min_width(lay):
            ref = "power.rail_width" if key == "rail_width" else "power.ring.width"
            raise HintError(
                "HINT_POWER_INVALID",
                f"{w} um is below the {lay} minimum width {rules.min_width(lay)} um",
                ref,
            )
    if not rules.has_layer(layer):
        raise HintError("HINT_POWER_INVALID", f"layer {layer} does not exist in this PDK", "power.ring.layer")


def _pin_marker_anchor(ap, side):
    """Centre of a ``side`` square pin marker placed inside an access point's metal.

    A gLayout port sits on the EDGE of its metal and points outward. A marker
    centred there sticks half its size into the gap, and Magic reads met2_pin
    as met2, so it breaks M2.2a against the neighbouring strap.
    """
    angle = math.radians(ap.orientation or 0.0)
    return (ap.x - side / 2.0 * round(math.cos(angle), 6), ap.y - side / 2.0 * round(math.sin(angle), 6))


def _add_pin_labels(ctx, top, pdk):
    """Put a pin + label on every subcircuit port so LVS can match them.

    Two details matter and both used to be wrong:

    * The label must sit on metal the net actually occupies.  Anchoring it to
      a port that the router did not use produced LVS reports like
      "(no pin, node is vss)" — a top-level pin-matching failure.
    * The pin marker must FIT INSIDE that metal.  A fixed 0.5um square
      dropped on a 0.28um wire protrudes on both sides, and Magic reads
      met2_pin as met2, so each marker became a fresh metal-spacing
      violation against nearby vias.  Sizing the marker to the conductor
      keeps it fully contained and adds no new edges.
    """
    from gdsfactory.components import rectangle

    placed = 0
    if ctx.macro_interface:
        # Boundary conductors exist before routing; label only connected pins.
        for pin in ctx.macro_interface.get("pins", []):
            net = pin["net"]
            rn = ctx.routed_nets.get(net)
            aps = ctx.net_to_access.get(net, [])
            terminals = {(a.instance, a.terminal) for a in aps}
            if not ((rn and rn.complete) or len(terminals) <= 1):
                continue
            x0, y0, x1, y1 = pin["rect"]
            layer = pin["layer"]
            top.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=pdk.get_glayer(f"{layer}_pin"))
            top.add_label(
                pin["name"], position=((x0 + x1) / 2, (y0 + y1) / 2), layer=pdk.get_glayer(f"{layer}_label")
            )
            placed += 1
        print(f"[PINS] {placed}/{len(ctx.top_ports)} macro boundary pins labelled")
        return
    for port_name in ctx.top_ports:
        net = next((n for n in ctx.nets if n.lower() == port_name.lower()), None)
        if net is None:
            print(f"[PINS] subcircuit port {port_name!r} has no matching net")
            continue

        # longest committed segment of this net: most room for the marker
        best = None
        for seg in ctx.segments:
            if seg.net != net:
                continue
            if best is None or seg.length() > best.length():
                best = seg

        anchor = layer_name = size = None
        if best is not None:
            anchor = ((best.x1 + best.x2) / 2.0, (best.y1 + best.y2) / 2.0)
            layer_name = best.layer
            side = min(best.width, best.length())
            size = (side, side)
        else:
            # No committed segment. That is legitimate only when the net had
            # nothing to route -- a single terminal is already one conductor,
            # so its access point IS the net. When the net has several
            # terminals and the router did not connect them, the terminals are
            # separate conductors and NONE of them is "the net": dropping the
            # port's name on whichever access point happens to be first in
            # insertion order asserts a connection that does not exist.
            #
            # That is not a cosmetic problem. Magic names the extracted node
            # after the label, so an unrouted supply whose terminals happen to
            # share device metal would extract under the port's own name and
            # LVS could report MATCH on a net that was never routed. Refusing
            # to label turns a possible false MATCH into a loud, diagnosable
            # one. Verified on the 12-MOS clocked comparator: the fallback put
            # the `vdd` label on XM3's source while the vdd net was entirely
            # unrouted.
            aps = ctx.net_to_access.get(net, [])
            # Count LOGICAL terminals, not access points: one gLayout MOS
            # terminal exposes N/E/S/W ports that are already tied together
            # inside the device, so a single-terminal net such as a bare gate
            # input has four access points and is still one conductor.
            terminals = {(a.instance, a.terminal) for a in aps}
            rn = ctx.routed_nets.get(net)
            connected = (rn is not None and rn.complete) or len(terminals) <= 1
            if aps and connected:
                layer_name = aps[0].layer
                side = ctx.rules.min_width(layer_name)
                anchor = _pin_marker_anchor(aps[0], side)
                size = (side, side)
            elif aps:
                print(
                    f"[PINS] REFUSING to label port {port_name!r}: net "
                    f"{net!r} has {len(terminals)} terminals and no routed "
                    f"geometry joining them — labelling one of them would "
                    f"claim a connection the layout does not have"
                )
                continue
        if anchor is None:
            print(f"[PINS] net {net!r} has no geometry to label")
            continue

        try:
            pin = rectangle(layer=pdk.get_glayer(f"{layer_name}_pin"), size=size, centered=True).copy()
            pin.add_label(text=port_name, layer=pdk.get_glayer(f"{layer_name}_label"))
            ref = top.add_ref(pin)
            ref.move(anchor)
            placed += 1
        except Exception as e:
            print(f"[PINS] could not label {port_name}: {e}")
    print(f"[PINS] {placed}/{len(ctx.top_ports)} subcircuit ports labelled")


def spice_to_gds_with_checks_ctx(
    netlist_input,
    gds_path=None,
    mode="analog",
    add_labels=True,
    verbosity=1,
    placement_config=None,
    router_config=None,
    power_rails=True,
    rail_layer=None,
    write_views=True,
    pdk=None,
    outdir=None,
    macro_config=None,
    isolation=None,
    pex_mode=2,
    resource_guard=None,
    pdk_path=None,
    after_route=None,
    fixed_geometry=None,
):
    """Context-driven flow followed by the real Magic/netgen signoff.

    DRC and LVS results are reported exactly as the tools returned them.
    ``pdk`` selects the variant (default: inferred from the models); the
    sign-off tools run with PDK/PDKPATH pointed at it. ``pdk_path`` is an
    explicit local overlay of that variant: validated once here, used for the
    whole run, never replaced by the installed PDK. ``outdir`` defaults
    to a unique directory under ``~/mg/runs/layouts`` (or ``MG_OUT``).
    The result carries ``pdk_resolved`` (resolved root and file hashes).
    """
    if isinstance(pex_mode, bool) or not isinstance(pex_mode, int) or pex_mode not in (1, 2, 3):
        raise ValueError("pex_mode must be 1 (decoupled C), 2 (coupled C), or 3 (full RC)")
    from mg import pdk_profile

    profile = pdk_profile.for_netlist(netlist_input, pdk)
    validated = profile.validate_path(pdk_path) if pdk_path is not None else None
    pdk_profile.check_deck_override(validated)
    from mg.netlist_check import check_netlist, expand_cap_multipliers

    netlist_input = expand_cap_multipliers(netlist_input, profile)
    preflight = check_netlist(netlist_input, profile)
    floating = [
        issue
        for issue in preflight["issues"]
        if issue["severity"] == "error" and issue["code"] in {"FLOATING_NET", "FLOATING_GATE"}
    ]
    if floating:
        raise ValueError(
            "invalid schematic connectivity: " + "; ".join(issue["message"] for issue in floating)
        )
    # Layout preflight: unresolved parameters, hierarchy, simulation-only
    # models and unsupported elements are rejected before any device is built.
    from mg.netlist_check import validate_layout_netlist

    from mg.centroid import needs_capacitor_placement
    from mg.body_domains import required as needs_body_domains

    spec = validate_layout_netlist(netlist_input, profile)
    if (
        mode == "analog"
        and add_labels
        and power_rails
        and all(
            value is None
            for value in (
                placement_config,
                router_config,
                macro_config,
                fixed_geometry,
                rail_layer,
                isolation,
                after_route,
            )
        )
        and (needs_capacitor_placement(spec) or needs_body_domains(spec, profile))
    ):
        placement_config = {"routing_style": "hybrid"}
    with profile.env(pdk_path=validated):
        r = _with_checks_ctx(
            netlist_input,
            profile,
            gds_path=gds_path,
            mode=mode,
            add_labels=add_labels,
            verbosity=verbosity,
            placement_config=placement_config,
            router_config=router_config,
            power_rails=power_rails,
            rail_layer=rail_layer,
            write_views=write_views,
            outdir=outdir,
            macro_config=macro_config,
            isolation=isolation,
            pex_mode=pex_mode,
            resource_guard=resource_guard,
            after_route=after_route,
            fixed_geometry=fixed_geometry,
        )
        # Recorded inside the scope so an unset pdk_path resolves to the same
        # tree the sign-off tools just used.
        r["pdk_resolved"] = {"requested_pdk_path": pdk_path is not None, **profile.provenance(pdk_path)}
    return r


def _apply_signoff_verdict(r):
    """Set ``all_pass`` and ``issues`` on a flow result; return (signoff, drc_ok, internal_ok)."""
    internal_ok = bool(r["verification"] and r["verification"]["clean"])
    # The dual-engine verdict, not Magic alone, decides DRC. KLayout runs the
    # GF180 foundry deck and drc.py calls it the sign-off authority; leaving it
    # out of all_pass meant a design KLayout had failed — or never checked at
    # all — could still report all_pass=True through the documented primary
    # API. NOT_CONFIGURED counts as a failure on purpose: an engine that did
    # not run has not agreed to anything (see drc.py, "silence from a checker
    # is not a pass"), and the printed reason says which engine and why.
    signoff = r.get("drc_signoff") or {}
    drc_ok = bool(r["drc"].get("clean")) and signoff.get("verdict") == "PASS"
    fixed_ok = (r.get("fixed_geometry_check") or {}).get("status", "PASS") == "PASS"
    rules = getattr(r.get("context"), "metrics", {}).get("net_rules_applied", {})
    locked_ok = all(all(report.get("locked_legs", [])) for report in rules.values())
    r["all_pass"] = bool(drc_ok and r["lvs"].get("match") and internal_ok and fixed_ok and locked_ok)
    # KLayout deep-only markers: informational for library cells (the verdict
    # is flat), an error entry when they sit in designer cells (all_pass is
    # already False then). all_pass is decided above and not changed here.
    from mg.drc import deep_discrepancy_issues

    r["issues"] = deep_discrepancy_issues(signoff)
    return signoff, drc_ok, internal_ok


def _output_paths(netlist, gds_path, outdir):
    """Resolve and create the output directory. Returns (cell name, directory, GDS path)."""
    from mg.macro import validate_identifier

    cell = re.search(r'^\s*\.subckt\s+(\S+)', netlist, re.I | re.M)
    cell_name = cell.group(1) if cell else "top"
    validate_identifier(cell_name, 'cell name')
    if outdir is None and gds_path:
        outdir = os.path.dirname(os.path.abspath(gds_path))
    elif outdir is None:
        from mg.output_paths import new_run_directory

        outdir = new_run_directory("layouts", cell_name)
    outdir = os.path.abspath(os.path.expanduser(str(outdir)))
    os.makedirs(outdir, exist_ok=True)
    return cell_name, outdir, gds_path or os.path.join(outdir, f"{cell_name}.gds")


def _normalize_placement(profile, placement_config, isolation):
    """Expand isolation and manual hints without modifying the caller's object."""
    from mg.adaptive_hv import cell_placement, manual_hints
    from mg.unified_layout import isolation_hints

    placement_config = isolation_hints(profile, placement_config, isolation)
    if cell_placement(placement_config):
        from mg.placement_engine import PlacementConfig

        return PlacementConfig(hints=manual_hints(placement_config))
    if getattr(placement_config, "hints", None):
        placement_config = copy.copy(placement_config)
        placement_config.hints = manual_hints(placement_config.hints)
    return placement_config


def _write_preview(gds_path, svg_path):
    """Write an SVG of the top cell. A failed preview does not fail the layout."""
    try:
        import gdstk

        top = gdstk.read_gds(gds_path).top_level()[0]
        top.write_svg(svg_path)
        bb = top.bounding_box()
        print(f"  Size: {bb[1][0] - bb[0][0]:.0f} x {bb[1][1] - bb[0][1]:.0f} um")
    except Exception:
        return None
    return svg_path


def _run_signoff_tools(r, netlist_path, profile, *, native, pex_mode, verbosity, guard):
    """Run Magic DRC, dual-engine DRC, LVS and PEX, recording tool errors as failures."""
    gds, common = r["gds_path"], dict(cell_name=r["cell_name"], workdir=r["outdir"])
    guard()
    try:
        r["drc"] = run_drc(gds, **common)
    except Exception as e:
        r["drc"] = {"clean": False, "summary": f"DRC ERROR: {e}", "error_count": -1}

    # KLayout runs the foundry deck and is the sign-off authority. Magic above
    # is the independent check. A missing KLayout is reported, never skipped.
    guard()
    try:
        from mg.drc import run_dual_drc

        summary = run_dual_drc(
            gds, **common, engines=profile.drc_engines, primary=profile.drc_primary, verbosity=verbosity
        )
        r["drc_signoff"] = summary.as_dict()
        r["drc_report"] = summary.report()
    except Exception as e:
        r["drc_signoff"] = {"verdict": "ERROR", "reason": f"{type(e).__name__}: {e}", "results": []}

    guard()
    try:
        r["lvs"] = run_lvs(gds, netlist_path, **common, expected_unused_mos=_expected_dummy_mos(r, native))
    except Exception as e:
        r["lvs"] = {"match": False, "summary": {"message": f"LVS ERROR: {e}"}}

    guard()
    try:
        extract = partial(run_pex, gds, mode=pex_mode, **common)
        extracted = os.path.join(r["outdir"], f"{r['cell_name']}_extracted.spice")
        r["pex"] = confirm_pex(extract, extract(), extracted if r["lvs"].get("match") else None)
    except Exception as e:
        r["pex"] = {"pex_path": None, "summary": f"PEX ERROR: {e}"}


def _expected_dummy_mos(r, native):
    """Dummy gates the layout was drawn with. The extracted deck must contain all of them."""
    if not native:
        return getattr(r.get("context"), "metrics", {}).get("dummy_fingers_expected", 0)
    drawn = sum(d.get("kind") not in ("res", "cap") for d in r["dummy_instances"])
    return drawn + len(r["metrics"].get("source_dummy_mos", []))


def _recover_mom_resistance(r, profile):
    """Mesh the signal resistance of a pure MOM array from the drawn metal.

    The CMOS5L Magic deck lumps these arrays into port capacitances and omits
    the signal resistance.
    """
    from mg.mom_array_pex import eligible, extract
    from mg.pex import extraction_inventory
    from mg.unified_layout import ADAPTERS

    pex, snapshot = r["pex"], r["views"]["layout"]
    if not eligible(snapshot):
        return
    try:
        path, mesh = extract(
            profile, ADAPTERS[profile.name], r["gds_path"], snapshot, pex["pex_path"], r["cell_name"]
        )
        with open(path) as deck:
            inventory = extraction_inventory(deck.read())
        pex.update(pex_path=path, mom_mesh=mesh, inventory=inventory)
    except (ValueError, RuntimeError, OSError, ImportError) as exc:
        pex["mesh_error"] = str(exc)


def _add_native_evidence(r, profile, netlist, pex_mode, unified):
    """Inspect the extracted deck of a native layout and measure its RC."""
    from mg.pex_evidence import inspect_layout_pex

    pex = r["pex"]
    if (
        profile.name == "ihp-sg13cmos5l"
        and unified
        and pex_mode == 3
        and r["all_pass"]
        and pex.get("pex_path")
        and (r["lvs"].get("inputs", {}).get("native_lvs") or {}).get("status") == "PASS"
    ):
        _recover_mom_resistance(r, profile)
    r["pex_evidence"] = inspect_layout_pex(pex.get("pex_path"), r["cell_name"], pex_mode, r, netlist)
    if pex_mode == 3 and r["pex_evidence"]["valid"]:
        from mg.ihp_rc import extracted_rc

        try:
            r["metrics"]["extracted_rc"] = extracted_rc(
                pex["pex_path"],
                r["metrics"].get("diff_pairs", []),
                plate_nodes=pex.get("mom_mesh", {}).get("plate_nodes", ()),
            )
        except (ValueError, RuntimeError, ImportError, OSError) as exc:
            r["metrics"]["extracted_rc"] = {"status": "NOT AVAILABLE", "reason": str(exc)}
    if (r["lvs"].get("summary") or {}).get("property_errors"):
        r["all_pass"] = False


def _write_matching_outputs(r):
    """Report how matched devices were drawn, and whether both halves extracted alike.

    Written after the bundle is validated so it never changes what was signed off.
    """
    ctx = r["context"]
    try:
        plan = ctx.metrics.get("symmetry_plan") or {}
        pex_path = (r.get("pex") or {}).get("pex_path")
        if plan.get("net_pairs") and pex_path and os.path.isfile(pex_path):
            from mg.matching.balance import capacitance_balance

            image = {n: n for n in plan.get("axis_nets", [])}
            for a, b in plan["net_pairs"]:
                image[a], image[b] = b, a
            with open(pex_path) as f:
                ctx.metrics["capacitance_balance"] = capacitance_balance(
                    f.read(), image, supplies=set(ctx.power_nets) | set(ctx.ground_nets)
                )
    except Exception as e:
        print(f"[OUTPUTS] capacitance balance failed: {type(e).__name__}: {e}")
    try:
        from mg.matching.report import write_report

        r["matching_report"] = write_report(r["outdir"], r["cell_name"], ctx.metrics)
    except Exception as e:
        r["matching_report"] = None
        print(f"[OUTPUTS] matching report failed: {type(e).__name__}: {e}")


def _choose_bridge_phase(reference, trial):
    """Improve access without sacrificing another device or extending the wiring."""
    before = reference["context"].metrics["finger_bridges"]
    after = trial["context"].metrics.get("finger_bridges") or {}
    if not after or not (trial.get("verification") or {}).get("clean"):
        return False
    if sorted(sum(before.values(), [])) != sorted(sum(after.values(), [])):
        return False
    old, new = reference["metrics"], trial["metrics"]
    return (
        set(after["blocked"]) <= set(before["blocked"])
        and set(after["bridged"]) >= set(before["bridged"])
        and (len(after["blocked"]) < len(before["blocked"])
             or len(after["bridged"]) > len(before["bridged"]))
        and new["wire_length"] <= old["wire_length"]
        and new["via_count"] <= 1.05 * old["via_count"]
    )


def _route_with_bridge_phase(netlist, guard, **options):
    """Compare up to four automatic SKY130 routing grids before writing GDS.

    All choices use the original netlist. Only the selected geometry is
    written and sent to the normal physical checks. Leave explicit placement,
    professional pair constraints and user-specified grid settings intact.
    """
    from mg.router import RouterConfig, routing_pitch

    reference = spice_to_gds_ctx(netlist, **options)
    if options["pdk"] != "sky130A" or not (reference.get("verification") or {}).get("clean"):
        return reference
    ctx = reference["context"]
    sites = ctx.metrics.get("finger_bridges") or {}
    if not (sites.get("blocked") or sites.get("partial")) or options["fixed_geometry"] or options["macro_config"]:
        return reference
    if getattr(options["placement_config"], "hints", None):
        return reference
    cfg = options["router_config"]
    if cfg is None:
        from mg.pdk_profile import resolve

        cfg = RouterConfig.for_profile(resolve("sky130A"))
    if (cfg.auto_mirror is not None or cfg.diff_pairs or cfg.net_rules or cfg.shields
            or cfg.grid_pitch is not None or cfg.margin != RouterConfig().margin or cfg.preset):
        return reference
    # First recover blocked devices at half pitch. Small shifts then free
    # individual M2 corridors. Penalize layer changes on the last probe only
    # if the request still uses the default via cost.
    shifts = []
    if sites["blocked"]:
        shifts.append((routing_pitch(ctx, cfg) / 2, cfg.via_cost))
    shifts.append((0.30, cfg.via_cost))
    if cfg.via_cost == RouterConfig().via_cost:
        shifts.append((0.20, 2 * cfg.via_cost))

    selected = reference
    chosen = cfg
    trials = []
    for shift, via_cost in shifts:
        guard()
        alternate = copy.copy(cfg)
        alternate.margin = cfg.margin + shift
        alternate.via_cost = via_cost
        trial = spice_to_gds_ctx(netlist, **dict(options, router_config=alternate))
        # Never compound the via allowance across multiple selections.
        accept = _choose_bridge_phase(reference, trial) and (
            selected is reference or _choose_bridge_phase(selected, trial)
        )
        trials.append(dict(margin_um=alternate.margin, via_cost=via_cost, accepted=accept))
        if accept:
            chosen, selected = alternate, trial
            remaining = trial["context"].metrics["finger_bridges"]
            if not remaining["blocked"] and not remaining["partial"]:
                break

    selected["context"].metrics["bridge_phase"] = {
        "initial_blocked": len(sites["blocked"]),
        "initial_partial": len(sites["partial"]),
        "trial_margin_um": trials[0]["margin_um"],
        "selected_margin_um": chosen.margin,
        "trials": trials,
    }
    return selected


def _with_checks_ctx(
    netlist_input,
    profile,
    *,
    gds_path,
    mode,
    add_labels,
    verbosity,
    placement_config,
    router_config,
    power_rails,
    rail_layer,
    write_views,
    outdir,
    macro_config=None,
    isolation=None,
    pex_mode=2,
    resource_guard=None,
    after_route=None,
    fixed_geometry=None,
):
    """Draw the layout, run every sign-off tool on the written GDS and collect the evidence."""
    from mg import fixed_geometry as _fixed
    from mg.adaptive_hv import fixed_frame
    from mg.ihp_context import explicit_native
    from mg.macro import MacroConfig
    from mg.spice_parser import add_layout_dummies
    from mg.unified_layout import requested

    guard = resource_guard or (lambda: None)
    macro_config, fixed_geometry = _fixed.pull(macro_config, fixed_geometry)
    macro_config, isolation = fixed_frame(profile, placement_config, macro_config, isolation)
    if (
        (profile.name == "gf180mcuD" or macro_config is not None)
        and MacroConfig.from_dict(macro_config).enabled
        and not (write_views and add_labels)
    ):
        raise ValueError("macro generation requires write_views=True and add_labels=True")
    guard()
    cell_name, outdir, gds_path = _output_paths(netlist_input, gds_path, outdir)

    # 1. Layout: the native Unified/IHP engines, or the DesignContext router
    placement_config = _normalize_placement(profile, placement_config, isolation)
    unified = requested(placement_config)
    native = explicit_native(profile, placement_config) or unified
    if native:
        hints = getattr(placement_config, "hints", placement_config)
        if unified:
            from mg.unified_layout import compile_layout, with_isolation

            hints = with_isolation(hints, isolation)
            isolation = None
        else:
            from mg.ihp_layout import compile_layout
        # A disabled macro is the default for these PDKs, not a request.
        requested_macro = None if macro_config == {"enabled": False} else macro_config
        manual = (router_config, rail_layer, requested_macro, isolation, fixed_geometry)
        if mode != "analog" or not add_labels or not power_rails or any(v is not None for v in manual):
            raise ValueError("Native layout requires automatic labels, guards and routing")
        r = compile_layout(netlist_input, profile, cell_name, outdir, gds_path, write_views, hints=hints)
    else:
        r = _route_with_bridge_phase(
            netlist_input, guard,
            mode=mode,
            add_labels=add_labels,
            placement_config=placement_config,
            router_config=router_config,
            verbosity=verbosity,
            power_rails=power_rails,
            rail_layer=rail_layer,
            pdk=profile.name,
            macro_config=macro_config,
            isolation=isolation,
            fixed_geometry=fixed_geometry,
        )
        r["pdk"] = profile.name
        write_gds_foundry(r["component"], gds_path)
    from mg.outline import measure_outline

    r["gds_path"] = gds_path
    r["final_outline"] = measure_outline(gds_path, cell_name)
    # The assembled RF macro owns the PR boundary. The embedded active
    # core must leave its ports accessible to the parent routing channels.
    r["final_outline"]["scope"] = "internal" if unified and hints.get("core_access") else "macro"
    if r.get("fixed_geometry"):
        r["fixed_geometry_check"] = _fixed.evaluate(
            r["fixed_geometry"],
            gds_path,
            tt=bool(r["fixed_geometry"].get("tt_power_pins") or r.get("router_preset") == "tinytapeout"),
        )
    r["outdir"] = outdir
    r["cell_name"] = cell_name
    # Keep a full pre-verification digest as well as the DRC engine's
    # historical short digest; exported views must describe these exact bytes.
    with open(gds_path, "rb") as f:
        r["verified_gds_sha256"] = hashlib.sha256(f.read()).hexdigest()

    # Optional caller hook between routing and sign-off. A true return stops
    # here: nothing was verified, so the result can never read as a pass.
    if after_route is not None and after_route(r):
        r["stopped_after_route"] = True
        r["all_pass"] = False
        return r

    # 2. Preview and the schematic LVS compares against
    r["svg_path"] = _write_preview(gds_path, os.path.join(outdir, f"{cell_name}.svg"))
    metrics = r if native else getattr(r.get("context"), "metrics", {})
    r["dummy_instances"] = list(metrics.get("dummy_instances") or [])
    r["schematic_dummies"] = len(r["dummy_instances"])
    netlist_path = os.path.join(outdir, f"{cell_name}.spice")
    schematic = _canonical_passive_params(r.get("macro_netlist", netlist_input), profile)
    with open(netlist_path, "w") as f:
        f.write(add_layout_dummies(schematic, r["dummy_instances"]))
    is_macro = r.get("macro_config", {}).get("enabled")
    if is_macro:
        with open(os.path.join(outdir, f"{cell_name}.dut.spice"), "w") as f:
            f.write(netlist_input)

    # 3. Sign-off tools and verdict
    _run_signoff_tools(
        r, netlist_path, profile, native=native, pex_mode=pex_mode, verbosity=verbosity, guard=guard
    )
    if write_views and not native:
        from mg.outputs import write_all

        try:
            r["views"] = write_all(r, outdir=outdir, verbosity=verbosity)
        except Exception as e:
            r["views"] = None
            print(f"[OUTPUTS] view generation failed: {type(e).__name__}: {e}")
    signoff, drc_ok, internal_ok = _apply_signoff_verdict(r)

    # 4. Evidence beside the layout
    if native:
        _add_native_evidence(r, profile, netlist_input, pex_mode, unified)
        return r
    if is_macro:
        from mg.outputs import validate_macro_bundle

        r["macro"] = validate_macro_bundle(r, r.get("views"))
    _write_matching_outputs(r)
    print(
        f"[SIGNOFF] DRC={r['drc'].get('summary')} "
        f"signoff={signoff.get('verdict', 'NOT RUN')} "
        f"LVS={(r['lvs'].get('summary') or {}).get('message', r['lvs'].get('summary'))} "
        f"internal={'CLEAN' if internal_ok else 'ISSUES'} "
        f"all_pass={r['all_pass']}"
    )
    if not drc_ok and signoff.get("reason"):
        print(f"[SIGNOFF] DRC not signed off: {signoff['reason']}")
    return r


def _expand_hierarchy(netlist, top, profile, model_map, spice_units, components):
    """Flatten the selected top cell. The record keeps the source files and instance origins."""
    from mg.elaboration import for_profile, read_hierarchy

    sources = {}
    if isinstance(netlist, Path):
        netlist, sources = read_hierarchy(netlist)
    if not isinstance(netlist, str):
        raise ValueError("Expected SPICE text or a pathlib.Path for hierarchical layout")
    tree = []
    flat, origins = for_profile(
        netlist,
        top,
        profile,
        model_map,
        "native" if spice_units is None else spice_units,
        components=components,
        hierarchy=tree,
    )
    return dict(
        top=flat.split()[1], instances=origins, hierarchy=tree, source_files=sources, flat_netlist=flat
    )


def _layout_with_components(netlist, components, profile, outdir, *, wide_rf_bus=False, component_slots=None):
    """Assemble generated blocks around a checked core, or draw all-native parts in one layout."""
    from mg.component_layout import assemble
    from mg.component_library import Schematic, bind

    bound = isinstance(components, Schematic)
    circuit = components if bound else bind(netlist, components, profile)
    if bound and (circuit.source != netlist or circuit.pdk != profile.name):
        raise ValueError("Schematic or PDK changed after component binding")
    if wide_rf_bus and (profile.name != "sky130A" or all(part.native for part in circuit.parts.values())):
        raise ValueError("wide_rf_bus needs a SKY130A assembly with generated components")
    if all(part.native for part in circuit.parts.values()):
        return spice_to_gds_with_checks(
            circuit.core,
            pdk=profile.name,
            outdir=outdir,
            placement_config={"routing_style": "hybrid"},
            pex_mode=3,
        )
    return assemble(circuit, profile, outdir, wide_rf_bus=wide_rf_bus, slots=component_slots)


def _reject_context_options(options, macro_config):
    """The legacy flow ignores these options, so refuse them instead."""
    for name, message in (
        ("pdk_path", "pdk_path requires"),
        ("resource_guard", "resource guards require"),
        ("after_route", "after_route requires"),
        ("pex_mode", "selectable PEX modes require"),
        ("isolation", "isolation modes require"),
        ("fixed_geometry", "fixed_geometry requires"),
    ):
        given = options[name] != 2 if name == "pex_mode" else options[name] is not None
        if name == "fixed_geometry" and isinstance(macro_config, dict) and "fixed_geometry" in macro_config:
            given = True
        if given:
            raise ValueError(f"{message} the context pipeline (legacy=False)")


def _rejection(result, reject):
    """Why a layout does not pass, or None: sign-off, the macro checks, then the caller's own limits."""
    if result.get("stopped_after_route"):
        return None  # nothing was checked
    if not result["all_pass"]:
        return "did not pass sign-off"
    if (result.get("macro") or {}).get("status", "PASS") != "PASS":
        return "did not pass the macro checks"
    return reject(result) if reject else None


def _retry_one_axis_rows(run, options, failed, why, verbosity):
    """Repeat a failed layout with the one-axis rows if the search had merged them.

    Merged rows (:mod:`mg.row_packing`) are a proposal: they may not turn a
    layout that passes into one that fails. The rejected layout and its reports
    stay in ``rejected_rows/``. A manual edit made on merged rows has no other
    rows to go back to, so its failure is reported as it is.
    """
    import json
    import shutil
    from mg import row_packing
    from mg.placement_engine import PlacementConfig

    ctx = failed.get("context")
    if ctx is None or not row_packing.proposed(ctx):
        return failed
    tried = ctx.metrics["row_packing"]
    outdir = Path(failed["outdir"])
    rejected = outdir / "rejected_rows"
    rejected.mkdir(exist_ok=True)
    shutil.copy2(failed["gds_path"], rejected)
    for engine in (failed.get("drc_signoff") or {}).get("results", []):
        for report in engine.get("reports") or []:  # moved: the IHP deck refuses to overwrite one
            if Path(report).is_file():
                shutil.move(report, rejected / Path(report).name)
    evidence = {k: failed.get(k) for k in ("drc", "drc_signoff", "lvs", "verification", "macro")}
    evidence["diff_pairs"] = ctx.metrics.get("diff_pairs")
    (rejected / "verification.json").write_text(
        json.dumps({**evidence, "row_packing": tried}, default=str, indent=2) + "\n"
    )
    print(f"[SIGNOFF] {tried['selected']} rows {why}, repeating with the one-axis rows")
    placement = copy.copy(options["placement_config"] or PlacementConfig(verbosity=verbosity))
    placement.row_packing = False
    result = run(outdir=str(outdir), **{**options, "placement_config": placement})
    result["context"].metrics["row_packing"] = row_packing.withdrawn(tried, why)
    return result


def spice_to_gds_with_checks(
    netlist_input,
    gds_path=None,
    mode="analog",
    add_labels=True,
    legacy=False,
    verbosity=0,
    placement_config=None,
    router_config=None,
    power_rails=True,
    rail_layer=None,
    write_views=True,
    pdk=None,
    outdir=None,
    macro_config=None,
    isolation=None,
    pex_mode=2,
    resource_guard=None,
    pdk_path=None,
    after_route=None,
    fixed_geometry=None,
    components=None,
    top=None,
    model_map=None,
    spice_units=None,
    physical_hierarchy=False,
    em_ports=None,
    wide_rf_bus=False,
    component_slots=None,
    reject=None,
):
    """SPICE -> GDS with DRC, LVS and PEX. The primary entry point.

    Since v0.2 this drives the DesignContext flow (analog-aware placement plus
    the DRC-aware grid router with internal connectivity verification), because
    the original shape-router path could not label top-level pins correctly and
    failed LVS pin matching on every reference design.

    Measured on the four reference blocks (inverter, ring oscillator, 5T OTA,
    StrongArm comparator):

        legacy path   0/4 pass   (LVS: top-level cell failed pin matching)
        this path     4/4 pass   (DRC clean, LVS match, 0 opens, 0 shorts)

    Pass ``legacy=True`` to run the original implementation unchanged.
    ``pdk`` picks the process variant (``gf180mcuD`` default, ``sky130A``);
    by default it is inferred from the device models in the netlist.

    Set top to a subcircuit name or "auto" to expand a hierarchy. Supply
    SPICE text or a pathlib.Path for file-relative schematic includes.
    The result's elaboration field records the instance and pin maps.
    With an explicit components catalogue, route the generated metal
    blocks and a checked core. Qualified winding masters support hierarchical
    device comparison and a composite RC deck. See guides/components.md.

    Set physical_hierarchy=True with top and outdir to specialize and reuse
    GDS masters. This mode always uses full RC for active circuits. Optional
    em_ports pairs excite a joint passive model. See guides/physical-hierarchy.md.

    ``reject(result)`` may return why a layout that passed sign-off is still not
    good enough for the caller, else None. Merged rows (:mod:`mg.row_packing`)
    are then replaced by the one-axis rows, as after a failed sign-off.

    Returns the same keys as before — ``outdir``, ``gds_path``, ``svg_path``,
    ``cell_name``, ``drc``, ``lvs``, ``pex``, ``all_pass`` — plus ``context``,
    ``verification`` and ``metrics`` from the new flow.
    """
    options = dict(
        gds_path=gds_path,
        placement_config=placement_config,
        router_config=router_config,
        rail_layer=rail_layer,
        macro_config=macro_config,
        isolation=isolation,
        resource_guard=resource_guard,
        pdk_path=pdk_path,
        after_route=after_route,
        fixed_geometry=fixed_geometry,
    )
    # Composite flows place and route on their own and need the full set of outputs.
    automatic = (
        outdir
        and mode == "analog"
        and add_labels
        and write_views
        and power_rails
        and all(v is None for v in options.values())
    )
    if top is None and (model_map is not None or spice_units is not None):
        raise ValueError("Selecting model_map or spice_units requires top")
    if top is not None and (legacy or not isinstance(top, str) or not top.strip()):
        raise ValueError("Select a top subcircuit and use the checked layout flow")

    profile = hierarchy = None
    if component_slots is not None and (components is None or top is not None or physical_hierarchy):
        raise ValueError("component_slots requires a flat component assembly")
    if wide_rf_bus and (components is None or top is not None or physical_hierarchy):
        raise ValueError("wide_rf_bus requires a flat netlist and generated components")
    if top is not None or components is not None:
        from mg.pdk_profile import resolve

        profile = resolve(pdk or "gf180mcuD")
        pdk = profile.name
    if top is not None:
        hierarchy = _expand_hierarchy(netlist_input, top, profile, model_map, spice_units, components)
        netlist_input = hierarchy["flat_netlist"]

    if physical_hierarchy:
        from mg.physical_hierarchy import build

        if not (hierarchy and automatic):
            raise ValueError(
                "Physical hierarchy requires top, a dedicated output directory and automatic routing"
            )
        result = build(hierarchy, profile, outdir, components, em_ports)
        result.update(elaboration=hierarchy, outdir=str(Path(outdir).resolve()))
        return result
    if em_ports is not None:
        raise ValueError("em_ports requires physical_hierarchy")

    if components is not None:
        if legacy or not automatic:
            raise ValueError("Components need a dedicated output directory and automatic routing")
        result = _layout_with_components(netlist_input, components, profile, outdir, wide_rf_bus=wide_rf_bus, component_slots=component_slots)
    elif legacy:
        _reject_context_options(dict(options, pex_mode=pex_mode), macro_config)
        return spice_to_gds_with_checks_legacy(
            netlist_input, gds_path=gds_path, mode=mode, add_labels=add_labels
        )
    else:
        layout_options = (
            "placement_config",
            "router_config",
            "rail_layer",
            "macro_config",
            "isolation",
            "fixed_geometry",
            "after_route",
        )
        if hierarchy and all(options[name] is None for name in layout_options):
            options["placement_config"] = dict(
                routing_style="unified", placement_style="hybrid", placement_order="connectivity"
            )
        run = partial(
            spice_to_gds_with_checks_ctx,
            netlist_input,
            mode=mode,
            add_labels=add_labels,
            verbosity=verbosity,
            power_rails=power_rails,
            write_views=write_views,
            pdk=pdk,
            pex_mode=pex_mode,
        )
        result = run(outdir=outdir, **options)
        why = _rejection(result, reject)
        if why:
            result = _retry_one_axis_rows(run, options, result, why, verbosity)
    if hierarchy is not None:
        result["elaboration"] = hierarchy
    return result


_PASSIVE_PARAM_NAMES = {
    "XR": {"w": "r_width", "l": "r_length"},
    "XC": {"w": "c_width", "l": "c_length"},
}


def _canonical_passive_params(netlist: str, profile=None) -> str:
    """Rewrite ``W=``/``L=`` on passive instances to the PDK's own names.

    GF180 only. sky130 passive subcircuits take ``w``/``l`` themselves, so with
    a sky130 profile the text is returned untouched (the LVS copy then drops
    only a resistor ``w`` equal to its model's fixed width, see
    ``checks.native_passive_lvs_text``). No profile means the GF180 rewrite.

    Magic extracts a poly resistor as ``r_width``/``r_length`` and a MIM as
    ``c_width``/``c_length``. Netgen compares properties *by name*, so a
    schematic written the natural way (``W=1u L=4u``) reports
    "Property r_width in circuit1 has no matching property in circuit2" even
    though the device and its dimensions are identical.

    This renames a parameter to its canonical spelling and nothing else. It
    does not touch connectivity, values, or device types — unlike net
    merging (see ``checks._merge_schematic_nets``), it cannot make a broken
    layout look correct, because a wrong dimension still mismatches.
    """
    if profile is not None and getattr(profile, "family", "gf180") != "gf180":
        return netlist
    from mg.pdk_profile import resolve
    from mg.spice_parser import _instance_fields

    catalogue = profile or resolve("gf180mcuD")
    out = []
    for line in netlist.splitlines():
        stripped = line.lstrip()
        if stripped[:1].lower() == "x":
            # Instance names are arbitrary. XREF and XCLK can both be MOS.
            fields, _ = _instance_fields(stripped.split())
            kind = catalogue.kind_of(fields[-1]) if fields else None
            names = _PASSIVE_PARAM_NAMES.get({"res": "XR", "cap": "XC"}.get(kind))
        else:
            names = None
        if names:
            for old_name, new_name in names.items():
                line = re.sub(rf"\b{old_name}\s*=", f"{new_name}=", line, flags=re.IGNORECASE)
        out.append(line)
    return "\n".join(out) + ("\n" if netlist.endswith("\n") else "")
