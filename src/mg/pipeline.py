"""SPICE layout generation, extraction and physical verification."""

import math
import re
import os
from glayout import gf180, sky130
from glayout import rename_ports_by_orientation
from glayout.util.snap_to_grid import component_snap_to_grid
from glayout.util.comp_utils import align_comp_to_port
from gdsfactory.components import rectangle

from mg.spice_parser import parse_netlist_with_pdk
from mg.placement import placement, petakan_koneksi_net, buat_daftar_koneksi, _get_first_port
from mg.routing import auto_router, set_pdk
from mg.power import add_power_strips
from mg.checks import run_drc, run_lvs, run_pex
from mg.utils import write_gds_foundry


def spice_to_gds(netlist_input, mode="analog", add_labels=True, run_checks=False, gds_path=None):
    if not netlist_input or not isinstance(netlist_input, str):
        raise ValueError(
            f"netlist_input must be a non-empty string, got {type(netlist_input).__name__}: {netlist_input!r}"
        )
    if ".subckt" not in netlist_input.lower():
        raise ValueError("netlist_input has no .subckt definition — cannot generate layout")
    config = parse_netlist_with_pdk(netlist_input, mode=mode)
    if not config.get("components"):
        raise ValueError("Parsed netlist has 0 components — check SPICE syntax")

    PDK = config["metadata"]["pdk"]
    print(f"[PIPELINE] PDK: {PDK}")
    if PDK == "gf180":
        pdk = gf180
    elif PDK == "sky130":
        pdk = sky130
    else:
        raise ValueError(f"Unknown PDK: {PDK}")
    pdk.activate()

    set_pdk(pdk)

    top_level, port_map = placement(config, pdk)

    for dev_name in port_map:
        if "body" in port_map[dev_name]:
            for arah in ["N", "S", "E", "W"]:
                if port_map[dev_name]["body"][arah].get("layer", 0) == 0:
                    src = port_map[dev_name].get("source", {}).get(arah, {})
                    if src.get("layer", 0) != 0:
                        port_map[dev_name]["body"][arah] = dict(src)

    top_level, vdd_strip_ports, vss_strip_ports = add_power_strips(top_level, pdk, strip_width=1.0)
    if not vdd_strip_ports:
        print("[WARN] No VDD strip ports created — routing may be incomplete")
    else:
        vport = vdd_strip_ports[0]
        port_map["VDD_STRIP"] = {"power": {}}
        for arah in ["N", "S", "E", "W"]:
            port_map["VDD_STRIP"]["power"][arah] = {"param": vport, "layer": 5}
        print(f"[POWER] VDD strip registered in port_map (port: {vport.name})")
    if not vss_strip_ports:
        print("[WARN] No VSS strip ports created — routing may be incomplete")
    else:
        vport = vss_strip_ports[0]
        port_map["VSS_STRIP"] = {"power": {}}
        for arah in ["N", "S", "E", "W"]:
            port_map["VSS_STRIP"]["power"][arah] = {"param": vport, "layer": 5}
        print(f"[POWER] VSS strip registered in port_map (port: {vport.name})")

    peta_koneksi = petakan_koneksi_net(config)
    vdd_key = next((k for k in peta_koneksi if k.upper() == "VDD"), "VDD")
    vss_key = next((k for k in peta_koneksi if k.upper() in ("VSS", "GND")), "VSS")
    if "VDD_STRIP" in port_map:
        peta_koneksi.setdefault(vdd_key, []).append({"device": "VDD_STRIP", "terminal": "power"})
        print(f"[POWER] VDD net '{vdd_key}': {len(peta_koneksi[vdd_key])} connections")
    if "VSS_STRIP" in port_map:
        peta_koneksi.setdefault(vss_key, []).append({"device": "VSS_STRIP", "terminal": "power"})
        print(f"[POWER] VSS net '{vss_key}': {len(peta_koneksi[vss_key])} connections")
    daftar_koneksi_final = buat_daftar_koneksi(peta_koneksi, port_map)
    power_nets = [(n, len(pins)) for n, pins in daftar_koneksi_final if n.upper() in ("VDD", "VSS")]
    print(f"[POWER] Nets in routing: {power_nets}")

    top_level = auto_router(top_level, daftar_koneksi_final)

    if add_labels:
        for comp in config["components"]:
            if comp["type"] == "device":
                dev_name = comp["name"]
                model = comp.get("model", "").lower()
                prefix = "P_" if "p" in model[:2] else "N_"
                for ref in top_level.references:
                    if hasattr(ref, 'name') and ref.name == dev_name:
                        if hasattr(ref, 'get_ports_list'):
                            try:
                                top_level.add_ports(ref.get_ports_list(), prefix=prefix)
                            except Exception:
                                pass
                        break

        top_level = component_snap_to_grid(rename_ports_by_orientation(top_level))

        net_to_best_port = {}
        for net_key in peta_koneksi:
            for koneksi in peta_koneksi[net_key]:
                dev_name = koneksi['device']
                terminal = koneksi['terminal']
                if terminal == "body":
                    if net_key.upper() not in ("VDD", "VPWR", "VSS", "VGND", "GND"):
                        continue
                result = _get_first_port(port_map, dev_name, terminal)
                if result is not None:
                    net_to_best_port[net_key.upper()] = result[0]
                    break

        psize = (0.5, 0.5)
        move_info = []
        subcircuit_ports = config["components"][0].get("port", [])

        for port_name in subcircuit_ports:
            net_key = port_name.upper()
            target_port = (
                net_to_best_port.get(net_key)
                or net_to_best_port.get(port_name.lower())
                or net_to_best_port.get(port_name)
            )

            if target_port is not None:
                try:
                    name = port_name
                    draw_layer = pdk.get_glayer("met2")
                    draw_rect = rectangle(layer=draw_layer, size=psize, centered=True).copy()
                    pin_rect = rectangle(layer=pdk.get_glayer("met2_pin"), size=psize, centered=True).copy()
                    pin_rect.add_label(text=name, layer=pdk.get_glayer("met2_label"))
                    move_info.append((draw_rect, target_port, None))
                    move_info.append((pin_rect, target_port, None))
                except Exception:
                    pass

        for comp, prt, alignment in move_info:
            try:
                alignment = ('c', 'b') if alignment is None else alignment
                compref = align_comp_to_port(comp, prt, alignment=alignment)
                top_level.add(compref)
            except Exception:
                pass

        print(f"[PIPELINE] {len(move_info)} pin labels added")

    top_level = top_level.flatten()
    top_level = component_snap_to_grid(top_level)

    top_level._cell.name = config["components"][0]["subcir"]
    print(f"[PIPELINE] Done: {top_level.name}")

    if run_checks:
        _run_post_processing(top_level, gds_path, netlist_input, PDK)

    return top_level


def _run_post_processing(top_level, gds_path, netlist_input, pdk_name):
    cell_name = top_level.name.split("$")[0]

    workdir = os.path.dirname(os.path.abspath(gds_path)) if gds_path else os.getcwd()
    gds_path = os.path.join(workdir, f"{cell_name}.gds")
    write_gds_foundry(top_level, gds_path)
    print(f"[CHECKS] GDS written to {gds_path}")

    if pdk_name == "gf180":
        os.environ.setdefault("PDK", "gf180mcuD")
        os.environ.setdefault("STD_CELL_LIBRARY", "gf180mcu_fd_sc_mcu7t5v0")
    elif pdk_name == "sky130":
        os.environ.setdefault("PDK", "sky130A")
        os.environ.setdefault("STD_CELL_LIBRARY", "sky130_fd_sc_hd")

    os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
    os.environ.setdefault("PDKPATH", f"{os.environ['PDK_ROOT']}/{os.environ['PDK']}")

    print("=" * 60)
    print("[CHECKS] Running DRC...")
    print("=" * 60)
    try:
        drc_result = run_drc(gds_path, cell_name=cell_name, engine="magic", workdir=workdir)
        print(drc_result["log"][-2000:] if len(drc_result["log"]) > 2000 else drc_result["log"])
        if drc_result["clean"]:
            print("[CHECKS] DRC: CLEAN")
        else:
            print(f"[CHECKS] DRC: ERRORS FOUND (report: {drc_result['report_path']})")
    except Exception as e:
        print(f"[CHECKS] DRC skipped: {e}")

    if netlist_input:
        print("=" * 60)
        print("[CHECKS] Running LVS...")
        print("=" * 60)
        netlist_path = os.path.join(workdir, f"{cell_name}.spice")
        with open(netlist_path, "w") as f:
            f.write(netlist_input)
        try:
            lvs_result = run_lvs(gds_path, netlist_path, cell_name=cell_name, workdir=workdir)
            print(lvs_result["log"][-2000:] if len(lvs_result["log"]) > 2000 else lvs_result["log"])
            if lvs_result["match"]:
                print("[CHECKS] LVS: MATCH")
            else:
                print(f"[CHECKS] LVS: MISMATCH (report: {lvs_result['report_path']})")
        except Exception as e:
            print(f"[CHECKS] LVS skipped: {e}")

    print("=" * 60)
    print("[CHECKS] Running PEX...")
    print("=" * 60)
    try:
        pex_result = run_pex(gds_path, cell_name=cell_name, mode=2, workdir=workdir)
        print(pex_result["log"][-2000:] if len(pex_result["log"]) > 2000 else pex_result["log"])
        if pex_result["pex_path"]:
            print(f"[CHECKS] PEX done: {pex_result['pex_path']} ({pex_result['mode']})")
        else:
            print("[CHECKS] PEX: no output produced")
    except Exception as e:
        print(f"[CHECKS] PEX skipped: {e}")


def spice_to_gds_with_checks_legacy(netlist_input, gds_path=None, mode="analog", add_labels=True):
    """Full flow: SPICE → GDS + DRC + LVS + PEX.

    All output files are placed in a directory named after the cell
    (e.g. ``ota_5t/``).

    Args:
        netlist_input: SPICE subcircuit netlist string.
        gds_path: Output GDS path (default: ``<cell_name>/<cell_name>.gds``).
        mode: Layout mode (default "analog").
        add_labels: Add pin labels (default True).

    Returns:
        dict: {
            "outdir": str,       output directory path
            "gds_path": str,     GDS file path
            "svg_path": str,     SVG preview path
            "cell_name": str,
            "drc": dict from run_drc(),
            "lvs": dict from run_lvs(),
            "pex": dict from run_pex(),
            "all_pass": bool   (True if DRC+LVS+PEX all pass)
        }
    """
    import re

    cell = re.search(r'\.subckt\s+(\S+)', netlist_input)
    cell_name = cell.group(1) if cell else "top"

    from mg.output_paths import new_run_directory

    outdir = (
        os.path.dirname(os.path.abspath(gds_path))
        if gds_path
        else str(new_run_directory("layouts", cell_name))
    )
    os.makedirs(outdir, exist_ok=True)

    gds_path = gds_path or os.path.join(outdir, f"{cell_name}.gds")
    svg_path = os.path.join(outdir, f"{cell_name}.svg")

    # 1. Generate layout
    result = spice_to_gds(netlist_input, mode=mode, add_labels=add_labels)
    write_gds_foundry(result, gds_path)

    # SVG preview
    try:
        import gdstk

        lib = gdstk.read_gds(gds_path)
        lib.top_level()[0].write_svg(svg_path)
        bb = lib.top_level()[0].bounding_box()
        print(f"  Size: {bb[1][0] - bb[0][0]:.0f} x {bb[1][1] - bb[0][1]:.0f} um")
    except Exception:
        svg_path = None
    print(f"[PIPELINE] Output: {outdir}/")

    # 2. DRC
    print("=" * 60)
    print("[CHECKS] DRC...")
    print("=" * 60)
    try:
        drc = run_drc(gds_path, cell_name=cell_name, workdir=outdir)
    except Exception as e:
        drc = {"clean": False, "summary": f"DRC ERROR: {e}"}
    print(f"  {drc.get('summary', '?')}")

    # 3. LVS
    print("=" * 60)
    print("[CHECKS] LVS...")
    print("=" * 60)
    try:
        lvs = run_lvs(gds_path, netlist_content=netlist_input, cell_name=cell_name, workdir=outdir)
    except Exception as e:
        lvs = {"match": False, "summary": {"message": f"LVS ERROR: {e}"}}
    lvs_msg = "MATCH" if lvs.get("match") else "MISMATCH"
    print(f"  LVS: {lvs_msg}")

    # 4. PEX
    print("=" * 60)
    print("[CHECKS] PEX...")
    print("=" * 60)
    try:
        pex = run_pex(gds_path, cell_name=cell_name, mode=2, workdir=outdir)
    except Exception as e:
        pex = {"pex_path": None, "summary": f"PEX ERROR: {e}"}
    print(f"  PEX: {pex.get('summary', '?')}")

    all_pass = drc.get("clean", False) and lvs.get("match", False) and pex.get("pex_path") is not None
    print(f"\n{'=' * 60}")
    print(f"  RESULT: {'ALL PASS' if all_pass else 'SOME CHECKS FAILED'}")
    print(f"{'=' * 60}")

    return {
        "outdir": outdir,
        "gds_path": gds_path,
        "svg_path": svg_path,
        "cell_name": cell_name,
        "drc": drc,
        "lvs": lvs,
        "pex": pex,
        "all_pass": all_pass,
    }


# ══════════════════════════════════════════════════════════════════════
#  DesignContext flow (§84)
#
#      SPICE -> parser -> DesignContext -> analog placement
#            <-> trial routing / feedback
#            -> DRC-aware router -> internal connectivity check
#            -> gdsfactory geometry -> GDS -> DRC/LVS
#
#  ``spice_to_gds`` above is untouched so existing scripts keep running;
#  this is the repaired path and it returns the context alongside the
#  component so callers can inspect what actually happened.
# ══════════════════════════════════════════════════════════════════════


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
    import glayout as _glayout
    from glayout.util.snap_to_grid import component_snap_to_grid
    from mg import pdk_profile
    from mg.spice_parser import build_design_context
    from mg.placement_engine import PlacementConfig, place_with_routability
    from mg.router import GridRouter, RouterConfig, realize
    from mg import connectivity as _conn

    if not netlist_input or ".subckt" not in netlist_input.lower():
        raise ValueError("netlist_input has no .subckt definition")

    from mg.macro import MacroConfig, resolve_interface

    profile = pdk_profile.for_netlist(netlist_input, pdk)
    from mg import fixed_geometry as _fixed

    macro_config, fixed_geometry = _fixed.pull(macro_config, fixed_geometry)
    fixed = _fixed.normalize(fixed_geometry, profile) if fixed_geometry is not None else None
    from mg.isolation_policy import resolve_isolation

    selection = resolve_isolation(isolation, macro_config, placement_config)
    macro = selection.macro
    if profile.name != "gf180mcuD":
        if macro_config is not None and macro.enabled:
            # An explicit macro request on a non-GF180 PDK: only the ring
            # modes the profile qualifies are accepted. A mode that is not
            # qualified (dnwell, including the default) is refused, never
            # downgraded.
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
        if not (macro_config is not None and macro.enabled):
            macro = MacroConfig.from_dict({"enabled": False})
            selection = resolve_isolation(macro_config=macro)
    original_netlist = netlist_input
    interface_source = {}
    if macro.enabled:
        netlist_input, interface_source = resolve_interface(netlist_input, macro)
        macro = MacroConfig.from_dict(interface_source["config"])
    if profile.is_ihp:
        from mg.ihp_context import SG13Technology, config_for

        pdk = SG13Technology(profile)
        config = config_for(netlist_input, profile)
    elif profile.glayout_pdk:
        config = parse_netlist_with_pdk(netlist_input, mode=mode)
        if not config.get("components"):
            raise ValueError("Parsed netlist has 0 components — check SPICE syntax")
        pdk = getattr(_glayout, profile.glayout_pdk)
    else:
        raise ValueError(f"No routed technology for {profile.name}")
    pdk.activate()
    set_pdk(pdk)

    ctx = build_design_context(config, pdk, profile=profile)
    print(
        f"[PIPELINE] {ctx.name}: {len(ctx.devices)} devices, "
        f"{len(ctx.nets)} nets, {len(ctx.matching_groups)} matched groups"
    )
    for g in ctx.matching_groups.values():
        print(f"[CONSTRAINT] {g.kind}: {g.devices}")

    import copy

    pcfg = copy.copy(placement_config or PlacementConfig(verbosity=verbosity))
    if profile.name == "gf180mcuD":
        pcfg.isolation_mode = selection.mode
        pcfg.with_dnwell = selection.mode == "dnwell"
        pcfg.substrate_ground = macro.supplies['ground'] if macro.enabled else None
    rcfg = copy.copy(router_config or RouterConfig.for_profile(profile, verbosity=verbosity))
    # ``nets`` / ``power`` sections of the placement hints (a hints file or
    # dict) are routing intent: they reach the router and the power builder
    # here, so every caller that passes hints (layout.generate, flow.run,
    # layout.optimize, the Python API) gets them. An explicit RouterConfig
    # value wins over the hints file.
    _h = getattr(pcfg, "hints", None) or {}
    if _h.get("nets") and not rcfg.net_rules:
        from mg.routing_intent import validate_net_rules

        rcfg.net_rules = validate_net_rules(_h["nets"], rcfg.routing_layers) or None
    if _h.get("nets"):
        from mg.routing_intent import split_nets, validate_diff_pairs, validate_shields

        _, _dp, _sh = split_nets(_h["nets"])
        if _dp and not getattr(rcfg, "diff_pairs", None):
            rcfg.diff_pairs = validate_diff_pairs(_dp)
        if _sh and not getattr(rcfg, "shields", None):
            rcfg.shields = validate_shields(_sh, rcfg.routing_layers)
    if _h.get("power") and not rcfg.power:
        from mg.routing_intent import validate_power

        rcfg.power = validate_power(_h["power"])
    if rcfg.net_rules:
        from mg.routing_intent import check_nets_exist

        check_nets_exist(rcfg.net_rules, ctx.nets)  # HINT_NET_UNKNOWN, before any layout work
    if getattr(rcfg, "diff_pairs", None) or getattr(rcfg, "shields", None):
        from mg.routing_intent import check_pairs_exist

        check_pairs_exist(rcfg.diff_pairs, rcfg.shields, ctx)  # HINT_DIFF_PAIR/SHIELD_INVALID
    power_cfg = dict(rcfg.power or {})
    from mg.routing_policy import metal

    if power_cfg.get("layer"):
        rail_layer = power_cfg["layer"]
    rail_layer = metal(rail_layer) if rail_layer is not None else rcfg.supply_rail_layer
    if not ctx.rules.has_layer(rail_layer):
        raise ValueError(f'supply rail layer unavailable in PDK: {rail_layer}')
    rcfg.supply_rail_layer = rail_layer
    rcfg.validate_layers(ctx.rules)
    if power_cfg:
        _check_power_rules(ctx.rules, power_cfg, rail_layer)
    ring_cfg = power_cfg.get("ring") if (power_cfg.get("ring") or {}).get("sides") == 4 else None
    from mg.router import routing_pitch

    pcfg.routing_pitch_um = routing_pitch(ctx, rcfg)
    ctx.metrics['routing_policy'] = {**rcfg.layer_policy(), 'supply_rail_layer': rail_layer}

    rails = {"rails": [], "drops": 0}
    if macro.enabled:
        from mg.design_context import Net

        for role, net in macro.supplies.items():
            ctx.nets.setdefault(net, Net(name=net))
            if role == "power":
                ctx.nets[net].is_power = True
                ctx.power_nets.add(net)
            else:
                ctx.nets[net].is_ground = True
                ctx.ground_nets.add(net)

    if ring_cfg and power_rails and not macro.enabled:
        # (a macro frame is sized for the ring in macro.plan_macro_bounds)
        # the router grid must hold the outermost ring and its via drops
        from mg.power import ring_outer_offset

        need = (
            ring_outer_offset(ctx, ctx.rules, power_cfg, rail_layer)
            + ctx.rules.via_footprint(rcfg.access_layer, rail_layer) / 2.0
            + 2.0 * ctx.rules.min_spacing(rail_layer)
        )
        if need > rcfg.margin:
            rcfg.margin = need
            pcfg.routing_pitch_um = routing_pitch(ctx, rcfg)
    if power_cfg:
        ctx.metrics["power_intent"] = {"ring_sides": 4 if ring_cfg else 2, **power_cfg}

    def before_route(c, component):
        nonlocal rails
        core = c.design_bbox()
        if macro.enabled:
            from mg.macro import plan_macro_bounds

            plan_macro_bounds(c, component, pdk, macro, rcfg)
        if power_rails:
            from mg.power import add_power_rails

            rails = add_power_rails(
                c,
                component,
                pdk,
                rail_layer=rail_layer,
                access_layer=rcfg.access_layer,
                verbosity=verbosity,
                bbox=core,
                router_config=rcfg,
                ring=ring_cfg,
                **{k: power_cfg[k] for k in ("rail_width", "margin", "drop_pitch") if k in power_cfg},
            )
        if macro.enabled:
            from mg.macro import prepare_macro

            prepare_macro(c, component, pdk, macro, rcfg)
            c.macro_interface["dut"] = interface_source
        elif profile.name == "gf180mcuD" and pcfg.resolved_dnwell_devices:
            # Compatibility layouts still need the well/substrate contacts
            # of any requested or independently biased NMOS islands.
            from types import SimpleNamespace
            from mg.macro_guardring import _device_dnwell_connections

            if len(c.power_nets) != 1 or len(c.ground_nets) != 1:
                raise ValueError(
                    "isolated NMOS without macro framing requires one explicit power and ground net"
                )
            contact_config = SimpleNamespace(
                guardring="ordinary",
                supplies={"power": next(iter(c.power_nets)), "ground": next(iter(c.ground_nets))},
            )
            c.metrics["isolation_contacts"] = _device_dnwell_connections(
                c, component, pdk, contact_config, rcfg
            )
        if fixed is not None:
            origin = c.macro_bbox if macro.enabled and c.macro_bbox is not None else None
            off = (origin.xmin, origin.ymin) if origin else (0.0, 0.0)
            _fixed.register_obstacles(c, fixed, off)
            _fixed.plan_connections(c, fixed, rails, off)  # net-carrying shapes join their rail

    if place_only:
        from mg.placement_engine import place

        top = place(ctx, pdk, pcfg)
        return {
            "component": top,
            "context": ctx,
            "verification": None,
            "metrics": dict(ctx.metrics),
            "placement_only": True,
        }

    top, feedback = place_with_routability(ctx, pdk, pcfg, rcfg, before_route=before_route)

    router = GridRouter(ctx, rcfg)
    result = router.run()
    realize(ctx, top, rcfg)

    verification = None
    if verify:
        verification = _conn.verify(ctx)
        status = "CLEAN" if verification["clean"] else "ISSUES"
        print(
            f"[VERIFY] internal connectivity: {status} — "
            f"opens={verification['opens']} shorts={verification['shorts']} "
            f"drc={verification['drc']} "
            f"missing={verification['missing_access']}"
        )
        for d in verification["missing_access_details"][:5]:
            print(f"[VERIFY] NO ACCESS POINT: {d}")
        for d in verification["short_details"][:5]:
            print(f"[VERIFY] SHORT: {d}")
        for d in verification["open_details"][:5]:
            print(f"[VERIFY] OPEN: {d}")

    if add_labels:
        _add_pin_labels(ctx, top, pdk)

    top = top.flatten()
    if macro.enabled:
        from mg.macro_transform import normalize_macro

        top = normalize_macro(ctx, top)
        boundary = profile.data.get("macro", {}).get("boundary_layer")
        if not boundary or len(boundary) != 2:
            raise ValueError("PDK has no qualified macro boundary layer")
        bb = ctx.macro_bbox
        top.add_polygon([(0, 0), (bb.width, 0), (bb.width, bb.height), (0, bb.height)], layer=tuple(boundary))
        ctx.macro_interface["boundary_layer"] = list(boundary)
        ctx.macro_interface["orientations"] = list(profile.macro_orientations)
    top = component_snap_to_grid(top)
    if fixed is not None:
        # after the snap so the manifest rectangles are drawn exactly, in the final frame
        ctx.metrics["fixed_geometry"] = _fixed.draw(top, fixed, pdk)
    top._cell.name = ctx.name

    from mg.isolation_policy import isolation_report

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
        "power_rails": rails,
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
        mode == "analog" and add_labels and power_rails
        and all(value is None for value in (
            placement_config, router_config, macro_config, fixed_geometry, rail_layer, isolation, after_route
        ))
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
    r["all_pass"] = bool(drc_ok and r["lvs"].get("match") and internal_ok and fixed_ok)
    # KLayout deep-only markers: informational for library cells (the verdict
    # is flat), an error entry when they sit in designer cells (all_pass is
    # already False then). all_pass is decided above and not changed here.
    from mg.drc import deep_discrepancy_issues

    r["issues"] = deep_discrepancy_issues(signoff)
    return signoff, drc_ok, internal_ok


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
    import re
    from mg.macro import MacroConfig, validate_identifier
    from mg import fixed_geometry as _fixed

    macro_config, fixed_geometry = _fixed.pull(macro_config, fixed_geometry)
    if (profile.name == "gf180mcuD" or macro_config is not None) and MacroConfig.from_dict(
        macro_config
    ).enabled:
        if not write_views or not add_labels:
            raise ValueError("macro generation requires write_views=True and add_labels=True")
    if resource_guard is not None:
        resource_guard()
    cell = re.search(r'^\s*\.subckt\s+(\S+)', netlist_input, re.I | re.M)
    cell_name = cell.group(1) if cell else "top"
    validate_identifier(cell_name, 'cell name')
    if outdir is None:
        from mg.output_paths import new_run_directory

        outdir = (
            os.path.dirname(os.path.abspath(gds_path))
            if gds_path
            else str(new_run_directory("layouts", cell_name))
        )
    outdir = os.path.abspath(os.path.expanduser(str(outdir)))
    os.makedirs(outdir, exist_ok=True)
    gds_path = gds_path or os.path.join(outdir, f"{cell_name}.gds")

    from mg.unified_layout import isolation_hints, requested

    placement_config = isolation_hints(profile, placement_config, isolation)
    unified = requested(placement_config)
    from mg.ihp_context import explicit_native

    native = explicit_native(profile, placement_config) or unified
    if native:
        hints = getattr(placement_config, "hints", placement_config)
        if unified:
            from mg.unified_layout import compile_layout, with_isolation

            hints = with_isolation(hints, isolation)
            isolation = None
        else:
            from mg.ihp_layout import compile_layout
        if (
            mode != "analog"
            or not add_labels
            or not power_rails
            or any(
                v is not None for v in (router_config, rail_layer, macro_config, isolation, fixed_geometry)
            )
        ):
            raise ValueError("Native layout requires automatic labels, guards and routing")
        r = compile_layout(netlist_input, profile, cell_name, outdir, gds_path, write_views, hints=hints)
    else:
        r = spice_to_gds_ctx(
            netlist_input,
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
    r["gds_path"] = gds_path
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
    import hashlib

    with open(gds_path, "rb") as f:
        r["verified_gds_sha256"] = hashlib.sha256(f.read()).hexdigest()

    # Optional caller hook between routing and sign-off. A true return stops
    # here: nothing was verified, so the result can never read as a pass.
    if after_route is not None and after_route(r):
        r["stopped_after_route"] = True
        r["all_pass"] = False
        return r

    # SVG preview, same as the legacy flow produced
    svg_path = os.path.join(outdir, f"{cell_name}.svg")
    try:
        import gdstk

        lib = gdstk.read_gds(gds_path)
        top = lib.top_level()[0]
        top.write_svg(svg_path)
        bb = top.bounding_box()
        print(f"  Size: {bb[1][0] - bb[0][0]:.0f} x {bb[1][1] - bb[0][1]:.0f} um")
    except Exception:
        svg_path = None
    r["svg_path"] = svg_path

    netlist_path = os.path.join(outdir, f"{cell_name}.spice")
    with open(netlist_path, "w") as f:
        from mg.spice_parser import add_layout_dummies

        placement_metrics = getattr(r.get("context"), "metrics", {})
        _dm = list((r if native else placement_metrics).get("dummy_instances") or [])
        r["dummy_instances"] = _dm
        r["schematic_dummies"] = len(_dm)
        f.write(
            add_layout_dummies(_canonical_passive_params(r.get("macro_netlist", netlist_input), profile), _dm)
        )
    if r.get("macro_config", {}).get("enabled"):
        with open(os.path.join(outdir, f"{cell_name}.dut.spice"), "w") as f:
            f.write(netlist_input)

    if resource_guard is not None:
        resource_guard()
    try:
        r["drc"] = run_drc(gds_path, cell_name=cell_name, workdir=outdir)
    except Exception as e:
        r["drc"] = {"clean": False, "summary": f"DRC ERROR: {e}", "error_count": -1}

    # Dual-engine DRC sign-off: KLayout runs the GF180 foundry deck and is the
    # sign-off authority; Magic above is the independent complementary check.
    # Failure to configure KLayout is reported, never silently skipped.
    if resource_guard is not None:
        resource_guard()
    try:
        from mg.drc import run_dual_drc

        _s = run_dual_drc(
            gds_path,
            cell_name=cell_name,
            workdir=outdir,
            engines=profile.drc_engines,
            primary=profile.drc_primary,
            verbosity=verbosity,
        )
        r["drc_signoff"] = _s.as_dict()
        r["drc_report"] = _s.report()
    except Exception as e:
        r["drc_signoff"] = {"verdict": "ERROR", "reason": f"{type(e).__name__}: {e}", "results": []}
    if resource_guard is not None:
        resource_guard()
    try:
        # Explicit layout dummies must also be present in the extracted deck.
        _dummies = (
            sum(d.get("kind") not in ("res", "cap") for d in _dm)
            if native
            else placement_metrics.get("dummy_fingers_expected", 0)
        )
        if native:
            _dummies += len(r["metrics"].get("source_dummy_mos", []))
        r["lvs"] = run_lvs(
            gds_path, netlist_path, cell_name=cell_name, workdir=outdir, expected_unused_mos=_dummies
        )
    except Exception as e:
        r["lvs"] = {"match": False, "summary": {"message": f"LVS ERROR: {e}"}}

    if resource_guard is not None:
        resource_guard()
    try:
        r["pex"] = run_pex(gds_path, cell_name=cell_name, mode=pex_mode, workdir=outdir)
    except Exception as e:
        r["pex"] = {"pex_path": None, "summary": f"PEX ERROR: {e}"}

    if write_views and not native:
        from mg.outputs import write_all

        try:
            r["views"] = write_all(r, outdir=outdir, verbosity=verbosity)
        except Exception as e:
            r["views"] = None
            print(f"[OUTPUTS] view generation failed: {type(e).__name__}: {e}")

    signoff, drc_ok, internal_ok = _apply_signoff_verdict(r)
    if native:
        from mg.pex_evidence import inspect_layout_pex

        pex = r["pex"]
        # The CMOS5L Magic deck lumps pure MOM arrays into port capacitances
        # and omits the signal resistance. Recover it from the actual metal.
        if (
            profile.name == "ihp-sg13cmos5l"
            and unified
            and pex_mode == 3
            and r["all_pass"]
            and pex.get("pex_path")
            and (r["lvs"].get("inputs", {}).get("native_lvs") or {}).get("status") == "PASS"
        ):
            from mg.mom_array_pex import eligible, extract
            from mg.unified_layout import ADAPTERS
            from mg.pex import extraction_inventory

            snapshot = r["views"]["layout"]
            if eligible(snapshot):
                try:
                    path, mesh = extract(
                        profile, ADAPTERS[profile.name], gds_path, snapshot, pex["pex_path"], cell_name
                    )
                    with open(path) as deck:
                        inventory = extraction_inventory(deck.read())
                    pex.update(pex_path=path, mom_mesh=mesh, inventory=inventory)
                except (ValueError, RuntimeError, OSError, ImportError) as exc:
                    pex["mesh_error"] = str(exc)
        r["pex_evidence"] = inspect_layout_pex(pex.get("pex_path"), cell_name, pex_mode, r, netlist_input)
        if pex_mode == 3 and r["pex_evidence"]["valid"]:
            from mg.ihp_rc import extracted_rc

            try:
                r["metrics"]["extracted_rc"] = extracted_rc(
                    r["pex"]["pex_path"],
                    r["metrics"].get("diff_pairs", []),
                    plate_nodes=pex.get("mom_mesh", {}).get("plate_nodes", ()),
                )
            except (ValueError, RuntimeError, ImportError, OSError) as exc:
                r["metrics"]["extracted_rc"] = {"status": "NOT AVAILABLE", "reason": str(exc)}
        if (r["lvs"].get("summary") or {}).get("property_errors"):
            r["all_pass"] = False
        return r
    if r.get("macro_config", {}).get("enabled"):
        from mg.outputs import validate_macro_bundle

        r["macro"] = validate_macro_bundle(r, r.get("views"))
    # How the matched devices were drawn, beside the layout. Written after
    # the bundle is validated so it never changes what was signed off.
    try:
        _plan = r["context"].metrics.get("symmetry_plan") or {}
        _pex = (r.get("pex") or {}).get("pex_path")
        if _plan.get("net_pairs") and _pex and os.path.isfile(_pex):
            # Were the two halves wired alike? Read from what was extracted.
            from mg.matching.balance import capacitance_balance

            _image = {n: n for n in _plan.get("axis_nets", [])}
            for _a, _b in _plan["net_pairs"]:
                _image[_a], _image[_b] = _b, _a
            with open(_pex) as _f:
                r["context"].metrics["capacitance_balance"] = capacitance_balance(
                    _f.read(), _image, supplies=set(r["context"].power_nets) | set(r["context"].ground_nets)
                )
    except Exception as e:
        print(f"[OUTPUTS] capacitance balance failed: {type(e).__name__}: {e}")
    try:
        from mg.matching.report import write_report as _write_matching_report

        r["matching_report"] = _write_matching_report(outdir, cell_name, r["context"].metrics)
    except Exception as e:
        r["matching_report"] = None
        print(f"[OUTPUTS] matching report failed: {type(e).__name__}: {e}")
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

    Returns the same keys as before — ``outdir``, ``gds_path``, ``svg_path``,
    ``cell_name``, ``drc``, ``lvs``, ``pex``, ``all_pass`` — plus ``context``,
    ``verification`` and ``metrics`` from the new flow.
    """
    if legacy:
        if pdk_path is not None:
            raise ValueError("pdk_path requires the context pipeline (legacy=False)")
        if resource_guard is not None:
            raise ValueError("resource guards require the context pipeline (legacy=False)")
        if after_route is not None:
            raise ValueError("after_route requires the context pipeline (legacy=False)")
        if pex_mode != 2:
            raise ValueError("selectable PEX modes require the context pipeline (legacy=False)")
        if isolation is not None:
            raise ValueError("isolation modes require the context pipeline (legacy=False)")
        if fixed_geometry is not None or (
            isinstance(macro_config, dict) and "fixed_geometry" in macro_config
        ):
            raise ValueError("fixed_geometry requires the context pipeline (legacy=False)")
        return spice_to_gds_with_checks_legacy(
            netlist_input, gds_path=gds_path, mode=mode, add_labels=add_labels
        )
    return spice_to_gds_with_checks_ctx(
        netlist_input,
        gds_path=gds_path,
        mode=mode,
        add_labels=add_labels,
        verbosity=verbosity,
        placement_config=placement_config,
        router_config=router_config,
        power_rails=power_rails,
        rail_layer=rail_layer,
        write_views=write_views,
        pdk=pdk,
        outdir=outdir,
        macro_config=macro_config,
        isolation=isolation,
        pex_mode=pex_mode,
        resource_guard=resource_guard,
        pdk_path=pdk_path,
        after_route=after_route,
        fixed_geometry=fixed_geometry,
    )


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
    out = []
    for line in netlist.splitlines():
        stripped = line.lstrip()
        prefix = stripped[:2].upper()
        names = _PASSIVE_PARAM_NAMES.get(prefix)
        if names and not stripped.startswith("."):
            for old_name, new_name in names.items():
                line = re.sub(rf"\b{old_name}\s*=", f"{new_name}=", line, flags=re.IGNORECASE)
        out.append(line)
    return "\n".join(out) + ("\n" if netlist.endswith("\n") else "")
