"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: DRC-aware multi-layer maze router (A* + negotiated rip-up).

Why this is a new module rather than more code inside routing.py
----------------------------------------------------------------
``core/routing.py`` implements a *shape* router: it tries a fixed catalogue of
I/L/Z/U wire shapes between two ports and gives up when none of them fits.
That algorithm cannot express detours, cannot share a corridor, and cannot
negotiate congestion, so the fixes required by the brief (grid search, real
occupancy, via legality, rip-up-and-reroute) are not edits to it — they are a
different algorithm.  Rather than tangle the two, the new engine lives here
and ``routing.auto_router`` delegates to it.  Every legacy entry point in
routing.py keeps working unchanged.

Design
------
    node        = (ix, iy, layer_index)
    edges       = step in preferred/non-preferred direction, via up, via down
    cost        = length + bend + via + congestion(present + history) + policy
    legality    = obstacle inflation (spacing + half width) checked during
                  expansion, never after the path is complete
    ownership   = every emitted Segment and Via carries its net (§40)
"""

import heapq
import math
from typing import Dict, List, Optional, Sequence, Set, Tuple

from mg.design_context import (
    BoundingBox,
    CongestionMap,
    RoutePlan,
    RoutingFailure,
    Segment,
    Via,
)

#: Below this, two edges are the same edge. The manufacturing grid is 5nm, so
#: anything an order of magnitude under it is float noise, not geometry.
_EPS = 1e-6


# ── tuning (all overridable via RouterConfig, nothing hidden) ───────────


class RouterConfig:
    """Every weight the router uses.  No tuning constant is hidden
    elsewhere in the codebase (§20)."""

    def __init__(self, **kw):
        # layer policy (§33/§34): general routing stays off the device-local
        # metals unless a layer is explicitly allowed here.
        self.routing_layers: List[str] = kw.get("routing_layers", ["met2", "met3", "met4", "met5"])
        from mg.routing_policy import layers, metal

        self.routing_layers = layers(self.routing_layers, 'routing_layers')
        self.device_connection_layers = layers(
            kw.get('device_connection_layers', ['met1', 'met2']), 'device_connection_layers'
        )
        self.supply_rail_layer = metal(kw.get('supply_rail_layer', 'met5'))
        self.access_layer = metal(
            kw.get('access_layer', 'met3' if 'met3' in self.routing_layers else self.routing_layers[0])
        )
        if self.access_layer not in self.routing_layers:
            raise ValueError('access_layer must belong to routing_layers')
        # Layers reserved for short device-local wiring (sky130 li1, 12.8
        # ohm/sq). Empty by default: GF180 has no such layer. A PDK profile
        # fills it (``for_profile``); ``validate_layers`` enforces it.
        self.local_only_layers: List[str] = (
            layers(kw['local_only_layers'], 'local_only_layers') if kw.get('local_only_layers') else []
        )

        # geometry
        self.width_multiplier: float = kw.get("width_multiplier", 1.0)
        self.power_width_multiplier: float = kw.get("power_width_multiplier", 2.0)
        # Use the physical PDK cut stack and prefer outward passive access.
        self.adaptive_trials = kw.get("adaptive_trials", 2)
        if type(self.adaptive_trials) is not int or not 1 <= self.adaptive_trials <= 3:
            raise ValueError("adaptive_trials must be 1, 2 or 3")
        self.adaptive_access = kw.get("adaptive_access", True)
        if not isinstance(self.adaptive_access, bool):
            raise ValueError("adaptive_access must be boolean")
        self.passive_escape_um = kw.get("passive_escape_um")
        if self.passive_escape_um is not None and (
            type(self.passive_escape_um) not in (int, float)
            or not math.isfinite(self.passive_escape_um)
            or self.passive_escape_um < 0
            or not self.adaptive_access
        ):
            raise ValueError("passive_escape_um requires adaptive access and a nonnegative finite distance")
        self.grid_pitch: Optional[float] = kw.get("grid_pitch", None)  # None => derive from PDK
        self.margin: float = kw.get("margin", 6.0)

        # A* costs
        self.bend_cost: float = kw.get("bend_cost", 1.0)
        self.via_cost: float = kw.get("via_cost", 4.0)
        self.direction_mode = kw.get("direction_mode", "strict")
        if self.direction_mode not in ("strict", "preferred"):
            raise ValueError("direction_mode must be strict or preferred")
        self.wrong_direction_cost: float = kw.get("wrong_direction_cost", 1.6)
        self.congestion_weight: float = kw.get("congestion_weight", 2.0)
        self.history_weight: float = kw.get("history_weight", 1.0)
        # Keep-out multiplier for ``ctx.sensitive_nets``: foreign wires stay
        # (mult - 1) x the layer's spacing rule further away. None (default)
        # = off, so designs without the key route exactly as before. A net
        # rule ``spacing`` in ``net_rules`` wins over it.
        self.sensitive_spacing_mult: Optional[float] = kw.get("sensitive_spacing_mult", None)
        if self.sensitive_spacing_mult is not None and not (
            isinstance(self.sensitive_spacing_mult, (int, float)) and self.sensitive_spacing_mult >= 1
        ):
            raise ValueError("sensitive_spacing_mult must be a number >= 1 or null")
        # Per-net routing rules and supply geometry from a hints file's
        # ``nets`` / ``power`` sections (mg.routing_intent). None = none.
        from mg.routing_intent import (
            validate_net_rules,
            validate_power,
            split_nets,
            validate_diff_pairs,
            validate_shields,
        )

        self.net_rules: Optional[dict] = validate_net_rules(kw.get("net_rules"), self.routing_layers) or None
        # reserved sub-keys of ``nets``: differential pairs and shields
        _, _dp, _sh = split_nets(kw.get("net_rules"))
        self.diff_pairs: List[dict] = validate_diff_pairs(_dp)
        self.shields: List[dict] = validate_shields(_sh, self.routing_layers)
        # Mirror the nets of symmetric pairs: True, False, or None to route
        # both ways and keep the better balanced result (mg.pair_routing).
        self.auto_mirror: Optional[bool] = kw.get("auto_mirror")
        self.pair_reinforce = kw.get("pair_reinforce", {})
        if not isinstance(self.pair_reinforce, dict) or any(
            not isinstance(net, str) or not net or not isinstance(layers, dict) or not layers
            or any(
                layer not in self.routing_layers or type(size) not in (int, float)
                or not math.isfinite(size) or size <= 0
                for layer, size in layers.items()
            )
            for net, layers in self.pair_reinforce.items()
        ):
            raise ValueError("pair_reinforce expects positive width increments by net and routing layer")
        self.pair_pin_tracks = kw.get("pair_pin_tracks", 0)
        if type(self.pair_pin_tracks) is not int or self.pair_pin_tracks < 0:
            raise ValueError("pair_pin_tracks must be a nonnegative integer")
        self.swap_pair_seed = False
        # Set by the pipeline for its own floorplans; compact cells and locked
        # placements keep their pins and their single routing pass.
        self.balance_pairs = False
        self.power: Optional[dict] = validate_power(kw.get("power"))
        # A rule applied to every net in ``ctx.critical_nets`` that has no
        # rule of its own (the full-auto PEX tuner's ``critical_net_width``).
        crit = kw.get("critical_net_rules")
        self.critical_net_rules: Optional[dict] = (
            validate_net_rules({"<critical>": crit}, self.routing_layers)["<critical>"] if crit else None
        )

        # search / iteration limits
        self.max_escape_steps: int = kw.get("max_escape_steps", 6)
        # Extra clearance on top of the PDK spacing rule, in manufacturing
        # grid units.  Absorbs the difference between our bounding-box model
        # and the real polygon edges after grid snapping, which otherwise
        # leaves sub-0.05um notches that Magic reports as spacing errors.
        self.drc_margin_grids: float = kw.get("drc_margin_grids", 4.0)
        self.max_expansions: int = kw.get("max_expansions", 400_000)
        # Negotiated-congestion sweeps. Raising this from 8 to 32 costs
        # nothing for a design that converges: run() breaks the moment a
        # sweep has no failures, so an easy net still exits on sweep 1.
        #
        # 8 was measured too low on a real block. The gpt-5.6-luna StrongArm
        # comparator has two 5-terminal cross-coupled latch nets (OUTP/OUTN)
        # spanning both device rows; OUTN wins the tracks and OUTP is BLOCKED.
        # Sweeps 1-19 all report 7/8 routed with no measurable improvement --
        # history costs are accumulating without yet opening a path -- and
        # sweep 20 succeeds, escaping to met5, which no earlier sweep used at
        # all. Measured: 8/10/12/14/16 fail, 20 succeeds, 24 succeeds and
        # stops at 20.
        #
        # A "stop when the score stops improving" rule would be wrong here
        # for exactly that reason: the score is flat across 19 sweeps and
        # then jumps. Patience would have abandoned a routable design.
        self.ripup_iterations: int = kw.get("ripup_iterations", 32)
        # detour_limit: placement feedback only (placement_engine flags a net
        # whose finished route is longer than this x its Manhattan bound).
        self.detour_limit: float = kw.get("detour_limit", 4.0)
        # max_detour_ratio: a HARD limit inside the A* search. A node is
        # pruned when (path length so far + Manhattan distance to the nearest
        # target) exceeds ratio x max(Manhattan source-target bound,
        # 4 pitches). None (default) = unlimited, i.e. unchanged routing.
        self.max_detour_ratio: Optional[float] = kw.get("max_detour_ratio", None)
        if self.max_detour_ratio is not None and not (
            isinstance(self.max_detour_ratio, (int, float)) and self.max_detour_ratio >= 1
        ):
            raise ValueError("max_detour_ratio must be a number >= 1 or null")

        # Square the Z-shaped step where a via pad or wire end grazes metal of
        # its own net (``_same_net_step_fills``). Off by default so a profile
        # without the key (GF180) is geometrically unchanged; sky130A's
        # routing_policy turns it on (m1.1 is measured corner to corner there).
        self.same_net_step_fill: bool = bool(kw.get("same_net_step_fill", False))

        # A grid cell that lies inside the inflated metal of two different
        # owners (two nets, or a net and a net-less device-local zone) is closed
        # to every net, instead of being left to whichever owner was loaded
        # last. Off by default so GF180 routes exactly as before; sky130A turns
        # it on (vref_bgr_sky130 macro: a VSS wire was routed over the TAIL
        # escape pad through such a cell).
        self.exclusive_hard_owner: bool = bool(kw.get("exclusive_hard_owner", False))

        # Named per-PDK preset the layers came from (``tinytapeout``); recorded
        # so later stages know the Metal5 ban applies. None = no preset.
        self.preset: Optional[str] = kw.get("preset")

        self.verbosity: int = kw.get("verbosity", 1)
        unknown = set(kw) - set(vars(self))
        if unknown:
            raise ValueError(f"unknown RouterConfig options: {sorted(unknown)}")

    @classmethod
    def for_profile(cls, profile, **overrides):
        """A config using the PDK profile's routing policy (glayer names).

        A profile without a ``routing_policy`` (GF180) gives exactly
        ``RouterConfig(**overrides)``. Caller options always win; a policy
        ``access_layer`` that the caller's own ``routing_layers`` no longer
        contains is dropped so the config derives one.
        """
        from mg.routing_policy import PresetViolation, layers, preset_policy, preset_violations

        policy = dict(profile.routing_policy) if profile is not None else {}
        kw = dict(policy)
        if getattr(profile, "name", None) == "sky130A":
            kw.setdefault("direction_mode", "preferred")
        preset = overrides.get('preset')
        if preset:
            # preset layers replace the profile policy; explicit options still win
            kw.update(preset_policy(profile, preset))
        kw.update(overrides)
        if 'routing_layers' in overrides and 'access_layer' not in overrides and 'access_layer' in kw:
            try:
                if kw['access_layer'] not in layers(kw['routing_layers'], 'routing_layers'):
                    del kw['access_layer']
            except ValueError:
                pass  # the constructor reports it
        cfg = cls(**kw)
        if preset:
            bad = preset_violations(profile, cfg.layer_policy())
            if bad:
                raise PresetViolation(f"routing preset {preset!r}: " + '; '.join(bad))
        return cfg

    def layer_policy(self):
        policy = {
            key: list(getattr(self, key)) if isinstance(getattr(self, key), list) else getattr(self, key)
            for key in (
                'device_connection_layers',
                'routing_layers',
                'access_layer',
                'supply_rail_layer',
                'direction_mode',
            )
        }
        if self.local_only_layers:  # absent for GF180: its metrics stay as they were
            policy['local_only_layers'] = list(self.local_only_layers)
        if self.same_net_step_fill:  # likewise: only recorded where it is on
            policy['same_net_step_fill'] = True
        if self.exclusive_hard_owner:  # likewise
            policy['exclusive_hard_owner'] = True
        if self.preset:  # likewise
            policy['preset'] = self.preset
        return policy

    def validate_layers(self, rules):
        local_only = set(self.local_only_layers) | set(getattr(rules, 'local_only_layers', ()))
        general = set(self.routing_layers) | {self.supply_rail_layer, self.access_layer}
        misuse = sorted(local_only & general)
        if misuse:
            raise ValueError(
                f'local-only layers {misuse} cannot carry general routing, '
                f'the access layer or supply rails (device stubs only)'
            )
        unavailable = [
            layer
            for layer in set(self.device_connection_layers + self.routing_layers + [self.supply_rail_layer])
            if not rules.has_layer(layer)
        ]
        if unavailable:
            raise ValueError(f'routing policy requests unavailable PDK layers: {sorted(unavailable)}')

    def log(self, level: int, msg: str):
        if self.verbosity >= level:
            print(msg)


class AccessChoice:
    """The terminal port the router selected, plus where its via lands.

    ``(vx, vy)`` may sit outside the port itself: the escape runs on the
    port's own metal until there is room for a via pad (§26).
    """

    __slots__ = ("ap", "vx", "vy", "legal", "_boxes")

    def __init__(self, ap, vx, vy, legal=True):
        self.ap, self.vx, self.vy = ap, vx, vy
        self.legal = legal

    @property
    def net(self):
        return self.ap.net


def cut_array(via, n: int):
    """Near-square array of ``n`` cuts for a via layer: ``(cols, rows, pad)``.

    Cut size, cut spacing and metal enclosure come from the PDK rules
    (``ViaInfo``); ``pad`` is the side (um) of the square metal pad that
    encloses the array. ``n == 1`` gives ``via.min_pad()``, the standard stack.
    """
    n = max(1, int(n))
    cols = int(math.ceil(math.sqrt(n)))
    rows = int(math.ceil(n / cols))
    enc = max(via.enclosure_lower, via.enclosure_upper)

    def ext(k):
        return k * via.cut_width + (k - 1) * via.cut_spacing + 2.0 * enc

    return cols, rows, max(ext(cols), ext(rows))


# ── occupancy ──────────────────────────────────────────────────────────


class OccupancyDB:
    """Net-aware occupancy over the routing grid (§41).

    A cell is stored per (layer, ix, iy).  ``blocked_for`` answers the only
    question the search asks: may net N use this cell?  Same-net reuse is
    allowed (that is how a routing tree merges); foreign-net occupancy and
    hard obstacles are not.
    """

    #: hard_owner value of a cell that two different parties both claim: no
    #: net may route there (only an explicit ``allow`` exemption can).
    CONTESTED = "\0contested"

    def __init__(self, layers: Sequence[str], exclusive_hard_owner: bool = False):
        self.layers = list(layers)
        # See ``RouterConfig.exclusive_hard_owner``. False keeps the historical
        # "last net-owner wins" bookkeeping byte for byte.
        self.exclusive_hard_owner = bool(exclusive_hard_owner)
        self.occ: Dict[str, Dict[Tuple[int, int], str]] = {metal_name: {} for metal_name in self.layers}
        self.hard: Dict[str, Set[Tuple[int, int]]] = {metal_name: set() for metal_name in self.layers}
        self.hard_owner: Dict[str, Dict[Tuple[int, int], str]] = {
            metal_name: {} for metal_name in self.layers
        }
        self.history: Dict[str, Dict[Tuple[int, int], float]] = {metal_name: {} for metal_name in self.layers}
        self.present: Dict[str, Dict[Tuple[int, int], int]] = {metal_name: {} for metal_name in self.layers}
        # Cells a specific net may use despite a hard obstacle. Obstacle cells
        # are marked with a conservative inflation meant for wires; an access
        # landing is checked exactly (overlap-or-clear against real geometry),
        # so the coarse rule must not veto what the exact rule approved.
        self.exempt: Dict[str, Dict[Tuple[int, int], Set[str]]] = {
            metal_name: {} for metal_name in self.layers
        }

    # -- obstacles (never removed) --
    def block(self, layer: str, cell: Tuple[int, int], owner: str = ""):
        if layer in self.hard:
            if self.exclusive_hard_owner:
                # A cell inside the inflated metal of two different nets, or of a
                # net and a net-less reserved zone, is spacing-illegal for each
                # of them. Keeping only the last owner let that owner route
                # through a zone that was meant to be closed to everyone.
                if cell in self.hard[layer]:
                    if self.hard_owner[layer].get(cell, "") != owner:
                        self.hard_owner[layer][cell] = self.CONTESTED
                else:
                    self.hard_owner[layer][cell] = owner
            elif owner:
                self.hard_owner[layer][cell] = owner
            self.hard[layer].add(cell)

    def is_hard(self, layer: str, cell: Tuple[int, int]) -> bool:
        return cell in self.hard.get(layer, ())

    def hard_owner_of(self, layer: str, cell: Tuple[int, int]) -> str:
        return self.hard_owner.get(layer, {}).get(cell, "")

    # -- routes (removable for rip-up) --
    def claim(self, layer: str, cell: Tuple[int, int], net: str):
        if layer not in self.occ:
            return
        self.occ[layer][cell] = net
        self.present[layer][cell] = self.present[layer].get(cell, 0) + 1

    def release_net(self, net: str):
        for layer in self.layers:
            drop = [c for c, n in self.occ[layer].items() if n == net]
            for c in drop:
                del self.occ[layer][c]
                if c in self.present[layer]:
                    self.present[layer][c] -= 1
                    if self.present[layer][c] <= 0:
                        del self.present[layer][c]

    def release_all(self):
        for layer in self.layers:
            self.occ[layer].clear()
            self.present[layer].clear()

    def owner(self, layer: str, cell: Tuple[int, int]) -> Optional[str]:
        return self.occ.get(layer, {}).get(cell)

    def allow(self, layer: str, cell: Tuple[int, int], net: str):
        """Record that `net` may use `cell` despite a hard obstacle there."""
        if layer in self.exempt:
            self.exempt[layer].setdefault(cell, set()).add(net)

    def is_exempt(self, layer: str, cell: Tuple[int, int], net: str) -> bool:
        return net in self.exempt.get(layer, {}).get(cell, ())

    def blocked_for(self, layer: str, cell: Tuple[int, int], net: str) -> bool:
        if (
            self.is_hard(layer, cell)
            and self.hard_owner_of(layer, cell) != net
            and not self.is_exempt(layer, cell, net)
        ):
            return True
        o = self.owner(layer, cell)
        return o is not None and o != net

    # -- negotiated congestion (§46/§47) --
    def bump_history(self, factor: float = 1.0):
        for layer in self.layers:
            for cell, n in self.present[layer].items():
                if n > 1:
                    self.history[layer][cell] = self.history[layer].get(cell, 0.0) + factor

    def penalise(self, layer: str, cell: Tuple[int, int], factor: float = 1.0):
        self.history[layer][cell] = self.history[layer].get(cell, 0.0) + factor

    def cost_of(self, layer: str, cell: Tuple[int, int], cfg: RouterConfig) -> float:
        h = self.history.get(layer, {}).get(cell, 0.0)
        p = self.present.get(layer, {}).get(cell, 0)
        return cfg.history_weight * h + cfg.congestion_weight * p


# ── the router ─────────────────────────────────────────────────────────


def routing_pitch(ctx, cfg=None):
    """The router's track pitch (um) for a context.

    Depends only on the PDK rules and the router configuration, never on the
    placement, so it is known before devices are placed.
    """
    from mg.pdk_rules import get_rules

    cfg = cfg or RouterConfig()
    rules = ctx.rules or get_rules(ctx.pdk)
    layers = [metal_name for metal_name in cfg.routing_layers if rules.has_layer(metal_name)]

    # What has to fit between two adjacent tracks is a per-LAYER question:
    # a conductor on layer L plus L's own spacing rule. Taking the widest
    # width found on ANY layer and the largest spacing found on ANY layer and
    # combining them describes a wire that does not exist -- and it is not a
    # harmless over-estimate, because the pitch sets the area of every design.
    # GF180 made that concrete: correcting met5's minimum width to the
    # foundry deck's 0.44um pushed a cross-product pitch from 0.87um to
    # 1.34um on every design, met3-only ones included, purely because met5 is
    # in the layer list. Per layer it is 1.02um, and for a stack whose layers
    # all share one rule the two formulas agree exactly.
    mult = max(cfg.width_multiplier, cfg.power_width_multiplier)
    base = rules.routing_width(cfg.access_layer, mult)  # what width_for emits
    need = 0.0
    for metal_name in layers:
        # _emit_segment raises a segment to its own layer's minimum
        need = max(need, max(base, rules.min_width(metal_name)) + rules.min_spacing(metal_name))
    for lo in rules.metals:
        for hi in layers:
            try:
                need = max(need, rules.via_footprint(lo, hi) + rules.min_spacing(hi))
            except Exception:
                continue
    pitch = cfg.grid_pitch or rules.snap(need + rules.manufacturing_grid())
    return pitch


def grid_params(ctx, cfg=None):
    """The routing grid (origin, pitch) for a context.

    Exposed so power rails can place their via drops on the same tracks the
    router uses. Off-grid drops are the one thing the pitch cannot keep legal:
    everything else the router emits is grid-aligned by construction.

    The origin depends only on device bounding boxes, never on rail geometry,
    so calling this before or after rails are added gives the same answer.
    """
    from mg.pdk_rules import get_rules

    cfg = cfg or RouterConfig()
    rules = ctx.rules or get_rules(ctx.pdk)
    pitch = routing_pitch(ctx, cfg)
    bb = ctx.design_bbox().inflate(cfg.margin)
    return (rules.snap(bb.xmin), rules.snap(bb.ymin)), pitch


def snap_to_grid(ctx, x, y, cfg=None):
    """Nearest routing-grid intersection to (x, y)."""
    (ox, oy), pitch = grid_params(ctx, cfg)
    from mg.pdk_rules import get_rules

    rules = ctx.rules or get_rules(ctx.pdk)
    return (
        rules.snap(ox + round((x - ox) / pitch) * pitch),
        rules.snap(oy + round((y - oy) / pitch) * pitch),
    )


def _rects_cover(target: BoundingBox, boxes: Sequence[BoundingBox]) -> bool:
    """Is ``target`` completely covered by the union of ``boxes``?

    Exact, by coordinate compression: the union of axis-aligned rectangles can
    only change along their own edges, so slicing the target at every edge
    coordinate gives cells that are each either wholly inside some box or
    wholly outside all of them.

    A single-shape containment test is not enough. A device tap ring reaches
    the router as several rectangles, and a corner of it is naturally two
    abutting pieces that jointly cover a gap neither covers alone -- rejecting
    that would strand exactly the terminals this whole exemption exists to
    reach, one level further in.
    """
    if target.xmax - target.xmin <= 1e-9 or target.ymax - target.ymin <= 1e-9:
        return True  # degenerate: nothing to cover
    xs = {target.xmin, target.xmax}
    ys = {target.ymin, target.ymax}
    for b in boxes:
        if b.xmin > target.xmin:
            xs.add(min(b.xmin, target.xmax))
        if b.xmax < target.xmax:
            xs.add(max(b.xmax, target.xmin))
        if b.ymin > target.ymin:
            ys.add(min(b.ymin, target.ymax))
        if b.ymax < target.ymax:
            ys.add(max(b.ymax, target.ymin))
    xs, ys = sorted(xs), sorted(ys)
    for i in range(len(xs) - 1):
        cx = (xs[i] + xs[i + 1]) / 2.0
        for j in range(len(ys) - 1):
            cy = (ys[j] + ys[j + 1]) / 2.0
            if not any(b.xmin <= cx <= b.xmax and b.ymin <= cy <= b.ymax for b in boxes):
                return False
    return True


def _facing_gap(a: BoundingBox, b: BoundingBox) -> Optional[BoundingBox]:
    """The empty slot directly between two non-overlapping boxes.

    Returns the rectangle of space they face each other across, or ``None``
    when they are diagonal neighbours — corner-to-corner there is no slot to
    fill, so nothing may be exempted on that basis. Same gap geometry as
    ``_same_net_notch_fills`` uses to close a gap; here it is used to decide
    whether a gap is already closed.
    """
    ox = min(a.xmax, b.xmax) - max(a.xmin, b.xmin)
    oy = min(a.ymax, b.ymax) - max(a.ymin, b.ymin)
    if ox > 0 and oy <= 0:  # separated along y
        y0, y1 = (a.ymax, b.ymin) if b.ymin >= a.ymax else (b.ymax, a.ymin)
        return BoundingBox(max(a.xmin, b.xmin), y0, min(a.xmax, b.xmax), y1)
    if oy > 0 and ox <= 0:  # separated along x
        x0, x1 = (a.xmax, b.xmin) if b.xmin >= a.xmax else (b.xmax, a.xmin)
        return BoundingBox(x0, max(a.ymin, b.ymin), x1, min(a.ymax, b.ymax))
    return None


class GridRouter:
    """Multi-layer A* router driven entirely by the DesignContext (§32)."""

    def __init__(self, ctx, config: Optional[RouterConfig] = None):
        self.ctx = ctx
        self.cfg = config or RouterConfig()
        self.rules = ctx.rules
        if self.rules is None:
            raise ValueError("DesignContext.rules is not set — call build_design_context(config, pdk) first")

        self.cfg.validate_layers(self.rules)
        self.layers = list(self.cfg.routing_layers)
        if not self.layers:
            raise ValueError(f"none of {self.cfg.routing_layers} exist in this PDK")
        self.li = {metal_name: i for i, metal_name in enumerate(self.layers)}

        # ONE grid, from one function. grid_params() is also what
        # snap_to_grid() exposes to power.py for its rail via drops, and two
        # formulas that are meant to agree will not stay agreeing: while this
        # class computed its own pitch, a correction to grid_params() left the
        # rails snapping to a 1.02um grid while the router laid wire on a
        # 1.34um one. Off-grid drops are precisely what the pitch exists to
        # prevent, and the resulting sub-spacing gaps were reported by both
        # DRC engines. Deriving both from the same call makes that class of
        # divergence unrepresentable rather than merely fixed.
        self.origin, self.pitch = grid_params(ctx, self.cfg)
        self._horizontal = [self.rules.preferred_direction(layer) == "H" for layer in self.layers]
        self._strict = self.cfg.direction_mode == "strict"
        self._steps = []
        for horizontal in self._horizontal:
            moves = ((1, 0), (-1, 0), (0, 1), (0, -1))
            self._steps.append(
                tuple(
                    (
                        dx,
                        dy,
                        self.pitch if horizontal == bool(dx) else self.pitch * self.cfg.wrong_direction_cost,
                    )
                    for dx, dy in moves
                    if not self._strict or horizontal == bool(dx)
                )
            )
        bb = ctx.design_bbox().inflate(self.cfg.margin)
        self.nx = max(1, int(math.ceil(bb.width / self.pitch)) + 1)
        self.ny = max(1, int(math.ceil(bb.height / self.pitch)) + 1)

        self.occ = OccupancyDB(self.layers, self.cfg.exclusive_hard_owner)
        self._chosen_access: Optional[Dict[Tuple[str, str], object]] = None
        self._access_failures: List[RoutingFailure] = []
        self._load_obstacles()
        self._bridge_cells, self._bridge_edges, self._bridge_upper = self._finger_reservations()
        self.select_access_points()
        # The pin escape already supplies this transition. A horizontal
        # M2 track can leave an M2-M3 landing even in a dense column of
        # M3 pins. Reusing a checked cut adds no new metal or via.
        self._access_edges = set()
        landing_pads = []
        if self._strict:
            for ch in self._chosen_access.values():
                if not ch.legal:
                    continue
                stack = self.rules.layers_traversed(self._escape_layer(ch.ap), self.cfg.access_layer)
                cell = self.escape_cell(ch)
                for lo, hi in zip(stack, stack[1:]):
                    self._access_edges.add((ch.net, *cell, lo, hi))
                for layer in stack:
                    if (
                        layer in self.li
                        and layer != self.cfg.access_layer
                        and not self.occ.is_hard(layer, cell)
                    ):
                        landing_pads.append((ch.net, layer, cell, self._via_pad(ch.ap)))
        self._reserve_access_cells()
        self._block_escape_corridors()
        self._setup_net_rules()
        # Escape corridors reserve the widest supply wire. A narrower
        # signal can leave its own verified pad without that extra halo.
        # Never exempt a pre-existing obstacle or an oversized wire.
        for net, layer, cell, pad in landing_pads:
            if max(self.width_for(net), self.rules.min_width(layer)) <= pad:
                self.occ.allow(layer, cell, net)
        self._via_keepouts = self._via_clearances() if self._strict else {}

    def _via_clearances(self):
        """On a via-spaced grid, adjacent tracks can turn independently.

        Rasterize actual fixed metal and escapes for the via landing. A
        whole extra track of clearance on either side of every turn would
        strand pins once changing direction requires a layer change.
        Nonstandard wire widths and cut arrays retain the full halo check.
        """
        if any("width" in r or "via_cuts" in r for r in self._nr.values()):
            return {}
        keepouts = {}
        halves = {}
        for layer in self.layers:
            half = self._cell_half_extent(layer)
            if 2 * half + self.rules.min_spacing(layer) <= self.pitch + _EPS:
                keepouts[layer] = {}
                halves[layer] = half

        def reserve(box, layer, owner, extra=0.0):
            if layer not in keepouts:
                return
            cells = keepouts[layer]
            delta = halves[layer] + max(self.rules.min_spacing(layer), extra or 0.0)
            lo = self.to_cell(box.xmin - delta, box.ymin - delta)
            hi = self.to_cell(box.xmax + delta, box.ymax + delta)
            for i in range(max(0, lo[0]), min(self.nx, hi[0] + 1)):
                for j in range(max(0, lo[1]), min(self.ny, hi[1] + 1)):
                    x, y = self.to_xy(i, j)
                    gap = max(box.xmin - x, x - box.xmax, box.ymin - y, y - box.ymax)
                    if gap >= delta - _EPS:
                        continue
                    # Only the owner may merge with existing metal. Block
                    # narrow notches, and cells contested by two owners.
                    if gap >= halves[layer] - _EPS or cells.get((i, j), owner) != owner:
                        cells[i, j] = None
                    else:
                        cells[i, j] = owner

        for ob in self.ctx.obstacles:
            reserve(ob.bbox, ob.layer, ob.net, getattr(ob, "clearance", 0.0))
        for zone in self.ctx.reserved_zones:
            for layer in zone.layers:
                reserve(zone.bbox, layer, zone.net, getattr(zone, "clearance", 0.0))
        for ch in self._chosen_access.values():
            if ch.legal:
                for box, layers in self._choice_boxes(ch):
                    for layer in layers:
                        reserve(box, layer, ch.net)
        return keepouts

    # -- grid helpers --
    def to_cell(self, x: float, y: float) -> Tuple[int, int]:
        return (int(round((x - self.origin[0]) / self.pitch)), int(round((y - self.origin[1]) / self.pitch)))

    def to_xy(self, ix: int, iy: int) -> Tuple[float, float]:
        return (
            self.rules.snap(self.origin[0] + ix * self.pitch),
            self.rules.snap(self.origin[1] + iy * self.pitch),
        )

    def in_bounds(self, ix: int, iy: int) -> bool:
        return 0 <= ix < self.nx and 0 <= iy < self.ny

    # -- obstacles (§44 inflation, §58 from real geometry) --
    def _obstacle_cells(self, obstacle, inflated, spacing):
        return self.to_cell(inflated.xmin, inflated.ymin), self.to_cell(inflated.xmax, inflated.ymax)

    def _finger_reservations(self):
        """Prefer free M2 over crossing a planned SKY130 drain strap.

        Leave the corridor available as a last resort. The post-route polygon
        and cut checks still decide whether each matched group can be drawn.
        """
        cells, edges, upper = set(), set(), set()
        if not getattr(self.ctx, "bridge_clearances", ()) or "met3" not in self.li:
            return cells, edges, upper
        gap = self.rules.min_spacing("met3") + self.rules.via_footprint("met2", "met3") / 2
        pad_gap = (self.rules.min_spacing("met3") + self.rules.via_footprint("met3", "met4") / 2
                   if "met4" in self.li else gap)
        for box in self.ctx.bridge_clearances:
            b = box.inflate(gap)
            pad = box.inflate(pad_gap)
            x0, y0 = self.to_cell(min(b.xmin, pad.xmin), min(b.ymin, pad.ymin))
            x1, y1 = self.to_cell(max(b.xmax, pad.xmax), max(b.ymax, pad.ymax))
            for i in range(x0 - 1, x1 + 1):
                for j in range(y0 - 1, y1 + 1):
                    x, y = self.to_xy(i, j)
                    if b.xmin < x < b.xmax and b.ymin < y < b.ymax:
                        cells.add((i, j))
                    if pad.xmin < x < pad.xmax and pad.ymin < y < pad.ymax:
                        upper.add((i, j))
                    # Narrow metal can lie entirely between grid points.
                    # Check the swept segment from both travel directions.
                    if b.ymin < y < b.ymax and x < b.xmax and x + self.pitch > b.xmin:
                        edges.update(((i, j, 1, 0), (i + 1, j, -1, 0)))
                    if b.xmin < x < b.xmax and y < b.ymax and y + self.pitch > b.ymin:
                        edges.update(((i, j, 0, 1), (i, j + 1, 0, -1)))
        return cells, edges, upper

    def _load_obstacles(self):
        n = 0
        for ob in self.ctx.obstacles:
            if ob.layer not in self.li:
                continue
            w = self.rules.min_width(ob.layer)
            sp = max(self.rules.min_spacing(ob.layer), getattr(ob, "clearance", 0.0) or 0.0)
            inflated = ob.bbox.inflate(sp + w / 2.0)
            c0, c1 = self._obstacle_cells(ob, inflated, sp)
            for ix in range(c0[0], c1[0] + 1):
                for iy in range(c0[1], c1[1] + 1):
                    if self.in_bounds(ix, iy):
                        self.occ.block(ob.layer, (ix, iy), ob.net or ob.owner)
                        n += 1
        # reserved device-local zones are protected from general routing (§27)
        for z in self.ctx.reserved_zones:
            for lname in z.layers:
                if lname not in self.li:
                    continue
                w = self.rules.min_width(lname)
                sp = max(self.rules.min_spacing(lname), getattr(z, "clearance", 0.0) or 0.0)
                bb = z.bbox.inflate(sp + w / 2.0)
                c0 = self.to_cell(bb.xmin, bb.ymin)
                c1 = self.to_cell(bb.xmax, bb.ymax)
                for ix in range(c0[0], c1[0] + 1):
                    for iy in range(c0[1], c1[1] + 1):
                        if self.in_bounds(ix, iy):
                            self.occ.block(lname, (ix, iy), z.net or "")
                            n += 1
        n += self._block_outside_outline()
        self.cfg.log(
            1,
            f"  [ROUTER] obstacle cells marked: {n} "
            f"(grid {self.nx}x{self.ny} @ {self.pitch}um, layers {self.layers})",
        )

    def _cell_half_extent(self, layer: str) -> float:
        """Half the widest conductor a routed cell can put on ``layer``:
        the wire itself or a via pad landing there."""
        mult = max(self.cfg.width_multiplier, self.cfg.power_width_multiplier)
        wire = max(self.rules.routing_width(self.cfg.access_layer, mult), self.rules.min_width(layer))
        pad = 0.0
        for other in self.layers:
            if other == layer:
                continue
            try:
                pad = max(pad, self.rules.via_footprint(layer, other))
            except Exception:
                continue
        return max(wire, pad) / 2.0

    def _block_outside_outline(self) -> int:
        """Confine all routing to the macro outline (hard block).

        The grid extends ``margin`` beyond ``ctx.macro_bbox``; a cell is
        usable only when its wire/via-pad footprint lies fully inside the
        outline.  No effect when the context has no macro outline.
        """
        outline = getattr(self.ctx, "macro_bbox", None)
        if outline is None:
            return 0
        n = 0
        for lname in self.layers:
            half = self._cell_half_extent(lname)
            for ix in range(self.nx):
                for iy in range(self.ny):
                    x, y = self.to_xy(ix, iy)
                    if (
                        x - half >= outline.xmin - _EPS
                        and x + half <= outline.xmax + _EPS
                        and y - half >= outline.ymin - _EPS
                        and y + half <= outline.ymax + _EPS
                    ):
                        continue
                    self.occ.block(lname, (ix, iy))
                    n += 1
        return n

    def _reserve_access_cells(self):
        """Reserve the via landing itself for its own net.

        Only what is physically required: any grid cell close enough that a
        foreign wire there would violate spacing against the via pad.  An
        earlier version reserved the whole port->via->track corridor, which
        walled terminals into their own escape channel and turned routable
        nets into BLOCKED ones.
        """
        lname = self.cfg.access_layer
        sp = self.rules.min_spacing(lname)
        wire_half = self.rules.routing_width(lname, self.cfg.power_width_multiplier) / 2.0
        contested = 0
        for (inst, term), ch in (self._chosen_access or {}).items():
            if not ch.legal:
                continue
            ap = ch.ap
            need = self._via_pad(ap) / 2.0 + sp + wire_half
            reach = int(math.floor(need / self.pitch))
            cx, cy = self.to_cell(ch.vx, ch.vy)
            # The landing passed the exact geometric check in
            # _find_via_landing, so let this net stand on it even if the
            # conservative obstacle inflation covered the cell.
            self.occ.allow(lname, (cx, cy), ap.net)
            for dx in range(-reach, reach + 1):
                for dy in range(-reach, reach + 1):
                    c = (cx + dx, cy + dy)
                    if not self.in_bounds(*c):
                        continue
                    owner = self.occ.owner(lname, c)
                    if owner is None:
                        self.occ.claim(lname, c, ap.net)
                    elif owner != ap.net:
                        contested += 1
        if contested:
            self.cfg.log(
                2,
                f"  [ROUTER] {contested} via-landing cells contested "
                f"between nets (resolved by routing priority)",
            )

    def _block_escape_corridors(self):
        """Reserve local legs and source-transition pads on general layers.

        Own-net overlap merges; a nearby non-overlapping wire is a notch,
        including beside a source via introduced for an intrinsic high port.
        """
        n = 0
        for ch in self._chosen_access.values():
            if not ch.legal:
                continue
            ap = ch.ap
            pieces = []
            for (x1, y1, x2, y2), w in zip(
                self._escape_path(ap, ch.vx, ch.vy),
                self._leg_widths(ap, len(self._escape_path(ap, ch.vx, ch.vy))),
            ):
                pieces.append(
                    (
                        BoundingBox(
                            min(x1, x2) - w / 2, min(y1, y2) - w / 2, max(x1, x2) + w / 2, max(y1, y2) + w / 2
                        ),
                        [self._escape_layer(ap)],
                    )
                )
            source = self._source_via_box(ap)
            if source is not None:
                pieces.append(source)
            landing = self.to_cell(ch.vx, ch.vy)
            for box, layers in pieces:
                for lname in layers:
                    if lname not in self.li:
                        continue
                    sp = self.rules.min_spacing(lname)
                    half = self.rules.routing_width(lname, self.cfg.power_width_multiplier) / 2
                    grown = box.inflate(sp + 2 * half)
                    c0, c1 = self.to_cell(grown.xmin, grown.ymin), self.to_cell(grown.xmax, grown.ymax)
                    for ix in range(c0[0], c1[0] + 1):
                        for iy in range(c0[1], c1[1] + 1):
                            if not self.in_bounds(ix, iy) or (ix, iy) == landing:
                                continue
                            x, y = self.to_xy(ix, iy)
                            foot = BoundingBox(x - half, y - half, x + half, y + half)
                            if foot.overlaps(box):
                                self.occ.block(lname, (ix, iy), ap.net)
                            elif foot.inflate(sp).overlaps(box):
                                self.occ.block(lname, (ix, iy), '')
                            else:
                                continue
                            n += 1
        return n

    # -- routing width policy --
    def width_for(self, net: str) -> float:
        rule = self._nr.get(net)
        if rule and "width" in rule:
            return self.rules.snap(rule["width"])  # clamped per layer in _emit_segment
        mult = (
            self.cfg.power_width_multiplier if self.ctx.is_power_or_ground(net) else self.cfg.width_multiplier
        )
        return self.rules.routing_width(self.cfg.access_layer, mult)

    # -- per-net routing rules (hints ``nets`` section) --
    # read-only defaults: a router built without __init__ (tests) has no rules
    _nr: Dict[str, dict] = {}
    _halos: Dict[str, Dict[str, Tuple[int, int]]] = {}
    _allowed: Dict[str, Set[int]] = {}
    _wp: Dict[str, List[Tuple[int, int, int]]] = {}
    _wp_req: Dict[str, List[Tuple[float, float, str]]] = {}

    # differential pairs / shields (hints ``nets.diff_pairs`` / ``nets.shield``)
    _pairs: List[dict] = []
    _pair_by_net: Dict[str, dict] = {}
    _path_log = None
    pair_warnings: List[dict] = []
    shield_warnings: List[dict] = []

    #: Upper bound on a net's keep-out ring (grid cells): the ring is scanned
    #: per A* expansion, so its cost grows with the square of this.
    MAX_HALO_CELLS = 8

    def _setup_net_rules(self):
        """Resolve ``cfg.net_rules`` against the design: unknown nets,
        waypoint legality, per-layer halo radii. With no rule and no
        ``sensitive_spacing_mult`` this does nothing, so routing is unchanged."""
        from mg.routing_intent import check_nets_exist

        self._nr: Dict[str, dict] = {}
        self._halos: Dict[str, Dict[str, Tuple[int, int]]] = {}
        self._allowed: Dict[str, Set[int]] = {}
        self._wp: Dict[str, List[Tuple[int, int, int]]] = {}
        self._wp_req: Dict[str, List[Tuple[float, float, str]]] = {}
        self.rule_warnings: List[str] = []
        rules = self.cfg.net_rules or {}
        if rules:
            check_nets_exist(rules, self.ctx.nets)
            self._nr = {n: dict(r) for n, r in rules.items()}
        crit = self.cfg.critical_net_rules
        if crit:
            for net in sorted(self.ctx.critical_nets):
                if net in self.ctx.nets and net not in self._nr:
                    self._nr[net] = dict(crit)
        mult = self.cfg.sensitive_spacing_mult
        eps = 1e-9
        pitch = self.pitch
        for net in set(self._nr) | (set(self.ctx.sensitive_nets) if mult else set()):
            r = self._nr.get(net, {})
            if "layers" in r:
                self._allowed[net] = {self.li[metal_name] for metal_name in r["layers"]}
            # width below a layer's minimum is raised (per layer) with a warning
            if "width" in r:
                low = sorted(
                    metal_name
                    for metal_name in (r.get("layers") or self.layers)
                    if r["width"] + eps < self.rules.min_width(metal_name)
                )
                if low:
                    self.rule_warnings.append(
                        f"nets.{net}.width {r['width']} um is below the minimum of {low}; "
                        f"raised to the layer minimum there"
                    )
            per_layer = {}
            for lname in self.layers:
                base = max(
                    self.rules.routing_width(
                        self.cfg.access_layer, max(self.cfg.width_multiplier, self.cfg.power_width_multiplier)
                    ),
                    self.rules.min_width(lname),
                )
                sp = self.rules.min_spacing(lname)
                rw = 0
                if "width" in r:
                    w = max(r["width"], self.rules.min_width(lname))
                    rw = max(0, int(math.ceil((base / 2.0 + w / 2.0 + sp) / pitch - eps)) - 1)
                if "spacing" in r:
                    extra = r["spacing"]
                elif mult and net in self.ctx.sensitive_nets:
                    extra = (mult - 1.0) * sp
                else:
                    extra = 0.0
                rs = int(math.ceil(extra / pitch - eps)) if extra > 0 else 0
                if rs > self.MAX_HALO_CELLS:
                    self.rule_warnings.append(
                        f"nets.{net}.spacing {extra:g} um exceeds the supported keep-out of "
                        f"{self.MAX_HALO_CELLS} grid cells ({self.MAX_HALO_CELLS * pitch:.1f} um); capped"
                    )
                    rs = self.MAX_HALO_CELLS
                if rw or rs:
                    per_layer[lname] = (rw, rs)
            if per_layer:
                self._halos[net] = per_layer
        # waypoints: snap to the grid, then must be legal
        for net, r in self._nr.items():
            for i, (x, y, lay) in enumerate(r.get("waypoints") or []):
                ref = f"nets.{net}.waypoints[{i}]"
                lay = lay or self.cfg.access_layer
                if lay not in self.li:
                    raise self._wp_error(ref, f"layer {lay} is not a routing layer")
                if net in self._allowed and self.li[lay] not in self._allowed[net]:
                    raise self._wp_error(ref, f"layer {lay} is excluded by nets.{net}.layers")
                cell = self.to_cell(x, y)
                if not self.in_bounds(*cell):
                    raise self._wp_error(ref, f"({x}, {y}) is outside the design area")
                if self.occ.blocked_for(lay, cell, net):
                    raise self._wp_error(
                        ref, f"({x}, {y}) on {lay} is inside an obstacle or keep-out of another net"
                    )
                self._wp.setdefault(net, []).append((cell[0], cell[1], self.li[lay]))
                self._wp_req.setdefault(net, []).append((x, y, lay))
        self._setup_pairs()

    @staticmethod
    def _wp_error(ref, msg):
        from mg.placement_engine import HintError

        return HintError("HINT_NET_RULE_INVALID", msg, ref)

    def _blocked(self, net: str, lname: str, cell: Tuple[int, int]) -> bool:
        """``occ.blocked_for`` plus the net's own keep-out ring (wide wire or
        extra spacing). Identical to ``blocked_for`` for a net without one."""
        if self.occ.blocked_for(lname, cell, net):
            return True
        halo = self._halos.get(net)
        if not halo:
            return False
        rw, rs = halo.get(lname, (0, 0))
        if not (rw or rs):
            return False
        R = rw + rs
        ix, iy = cell
        for dx in range(-R, R + 1):
            for dy in range(-R, R + 1):
                if dx == 0 and dy == 0:
                    continue
                c = (ix + dx, iy + dy)
                if max(abs(dx), abs(dy)) <= rw:
                    if self.occ.blocked_for(lname, c, net):
                        return True
                else:
                    o = self.occ.owner(lname, c)
                    if o is not None and o != net:
                        return True
        return False

    def _claim_halo(self, net: str, lname: str, cell: Tuple[int, int], radius: int):
        """Reserve the keep-out ring of a committed cell so later nets stay
        away. Never touches a hard (obstacle / reserved-access) cell."""
        if radius <= 0:
            return
        ix, iy = cell
        for dx in range(-radius, radius + 1):
            for dy in range(-radius, radius + 1):
                c = (ix + dx, iy + dy)
                if (
                    (dx or dy)
                    and self.in_bounds(*c)
                    and not self.occ.is_hard(lname, c)
                    and self.occ.owner(lname, c) is None
                ):
                    self.occ.claim(lname, c, net)

    def _net_cuts(self, net: str) -> int:
        return int((self._nr.get(net) or {}).get("via_cuts", 1))

    def _pad_legal(self, net: str, lo: str, hi: str, x: float, y: float, size: float) -> bool:
        """May a square pad of ``size`` sit at (x, y) on every layer of the
        stack lo..hi: clear of device metal and of other nets' wires/landings."""
        h = size / 2.0
        box = BoundingBox(x - h, y - h, x + h, y + h)
        layers = [metal_name for metal_name in self.rules.layers_traversed(lo, hi)]
        if not self._metal_legal(box, net, layers):
            return False
        cx, cy = self.to_cell(x, y)
        for lname in layers:
            if lname not in self.li:
                continue
            reach = int(math.ceil((h + self.rules.min_spacing(lname)) / self.pitch))
            for dx in range(-reach, reach + 1):
                for dy in range(-reach, reach + 1):
                    c = (cx + dx, cy + dy)
                    # wires/landings other nets have committed (the coarse
                    # hard-cell inflation is wire-grade; real metal was
                    # checked exactly by _metal_legal above)
                    o = self.occ.owner(lname, c)
                    if self.in_bounds(*c) and o is not None and o != net:
                        return False
        return True

    def _stack_pad(self, lo: str, hi: str, n: int) -> float:
        """Pad side of an ``n``-cut stack from ``lo`` to ``hi`` (every cut
        layer it passes through must fit its array)."""
        return max(
            [self.rules.via_footprint(lo, hi)]
            + [cut_array(v, n)[2] for v in self.rules.via_stack_between(lo, hi)]
        )

    def _via_pad_for(self, net: str, vi) -> float:
        n = self._net_cuts(net)
        return cut_array(vi, n)[2] if n > 1 else vi.min_pad()

    @staticmethod
    def _covers_leg(a, b, segments, vias):
        """Check continuous centreline coverage even if wires were split or merged."""
        x, y, layer = a
        u, v, other = b
        eps = 1e-6
        if layer != other:
            return (x, y) == (u, v) and any(
                abs(t.x - x) <= eps and abs(t.y - y) <= eps
                and {t.lower, t.upper} == {layer, other} for t in vias
            )
        if (x == u) == (y == v):
            return False
        horizontal = y == v
        fixed = y if horizontal else x
        start, end = sorted((x, u) if horizontal else (y, v))
        spans = []
        for seg in segments:
            if seg.layer != layer:
                continue
            if horizontal:
                lo, hi, c, d = seg.x1, seg.x2, seg.y1, seg.y2
            else:
                lo, hi, c, d = seg.y1, seg.y2, seg.x1, seg.x2
            if max(abs(fixed - c), abs(fixed - d)) <= eps:
                spans.append((min(lo, hi), max(lo, hi)))
        for left, right in sorted(spans):
            if left > start + eps:
                break
            start = max(start, right)
        return start >= end - eps

    def net_rules_report(self) -> Dict[str, dict]:
        """What the committed geometry shows for each ruled net."""
        out: Dict[str, dict] = {}
        for net, r in self._nr.items():
            segs = [s for s in self.ctx.segments if s.net == net]
            vias = [v for v in self.ctx.vias if v.net == net]
            rep: Dict[str, object] = {
                "requested": {
                    k: (list(v) if isinstance(v, list) else v) for k, v in r.items() if k != "waypoints"
                }
            }
            if "waypoints" in r:
                rep["requested"]["waypoints"] = [list(w) for w in self._wp_req.get(net, [])]
            if segs:
                rep["wire_width_um"] = [
                    round(min(s.width for s in segs), 4),
                    round(max(s.width for s in segs), 4),
                ]
                rep["layers_used"] = sorted(
                    {s.layer for s in segs} | {v.lower for v in vias} | {v.upper for v in vias},
                    key=lambda metal_name: int(metal_name[3:]),
                )
            if vias:
                rep["vias"] = len(vias)
                rep["via_cuts_max"] = max(v.cuts for v in vias)
            if "waypoints" in r:
                hit = []
                for (rx, ry, lay), (cx, cy, _lz) in zip(self._wp_req.get(net, []), self._wp.get(net, [])):
                    x, y = self.to_xy(cx, cy)  # the waypoint as snapped to the grid
                    ok = any(
                        s.layer == lay
                        and min(s.x1, s.x2) - 1e-6 <= x <= max(s.x1, s.x2) + 1e-6
                        and min(s.y1, s.y2) - 1e-6 <= y <= max(s.y1, s.y2) + 1e-6
                        for s in segs
                    )
                    ok = ok or any(
                        abs(v.x - x) <= self.pitch / 2
                        and abs(v.y - y) <= self.pitch / 2
                        and lay in (v.lower, v.upper)
                        for v in vias
                    )
                    hit.append(bool(ok))
                rep["waypoints_reached"] = hit
                if r.get("lock_path"):
                    points = [[*self.to_xy(x, y), self.layers[z]] for x, y, z in self._wp[net]]
                    rep["snapped_path"] = points
                    rep["locked_legs"] = [
                        self._covers_leg(a, b, segs, vias) for a, b in zip(points, points[1:])
                    ]
            out[net] = rep
        return out

    # -- access point selection (§16) --
    def _escape_layer(self, ap):
        if ap.instance not in getattr(self.ctx, 'devices', {}):
            return ap.layer  # physical macro/rail interfaces are separate
        allowed = self.cfg.device_connection_layers
        if ap.layer in allowed:
            return ap.layer
        nearest = min(allowed, key=lambda metal_name: abs(int(metal_name[3:]) - int(ap.layer[3:])))
        # A port inside a keep-out that forbids every net on the nearest
        # connection layer (the Metal2 keep-out of the M2/M3 MIM, MIM.1) cannot
        # step down to it: escape on its own metal, which the cell provides.
        return ap.layer if self._escapes_on_port_layer(ap, nearest) else nearest

    def _escapes_on_port_layer(self, ap, nearest) -> bool:
        for z in getattr(self.ctx, "reserved_zones", ()):
            if (
                z.kind == "mim_keepout"
                and nearest in z.layers
                and ap.layer not in z.layers
                and z.bbox.contains_point(ap.x, ap.y)
            ):
                return True
        return False

    def _source_via_box(self, ap):
        layer = self._escape_layer(ap)
        if layer == ap.layer:
            return None
        half = self.rules.via_footprint(ap.layer, layer) / 2
        return (
            BoundingBox(ap.x - half, ap.y - half, ap.x + half, ap.y + half),
            self.rules.layers_traversed(ap.layer, layer),
        )

    def _via_pad(self, ap) -> float:
        layer = self._escape_layer(ap)
        if layer == self.cfg.access_layer:
            pad = self.rules.min_width(self.cfg.access_layer)
            if ap.instance in getattr(self.ctx, 'devices', {}) and self._escapes_on_port_layer(
                ap,
                min(
                    self.cfg.device_connection_layers,
                    key=lambda metal_name: abs(int(metal_name[3:]) - int(ap.layer[3:])),
                ),
            ):
                # the route may leave this layer right at the landing: the
                # via it then needs is bigger than a bare wire end
                for up in self.layers:
                    if up != layer and abs(int(up[3:]) - int(layer[3:])) == 1:
                        pad = max(pad, self.rules.via_footprint(layer, up))
            return pad
        return self.rules.via_footprint(layer, self.cfg.access_layer)

    def _device_shapes(self, layers) -> List[Tuple[BoundingBox, Optional[str]]]:
        """Real device metal on ``layers`` with its net owner, cached."""
        key = tuple(layers)
        cache = getattr(self, "_shape_cache", None)
        if cache is None:
            cache = self._shape_cache = {}
        if key not in cache:
            wanted = set(layers)
            cache[key] = [(ob.bbox, ob.net) for ob in self.ctx.obstacles if ob.layer in wanted]
        return cache[key]

    def _metal_legal(self, box: BoundingBox, net: str, layers) -> bool:
        """May this piece of metal exist here?

        Against every real device shape on the same layers, exactly one of
        two things must hold:

            it OVERLAPS the shape  -> legal only if the shape is the same net
                                      (the two merge into one conductor)
            it CLEARS the shape    -> by at least min_spacing

        Anything in between is a notch: same-net proximity is NOT
        automatically DRC-clean (§45), and it is what Magic reported as
        "Metal2 spacing < 0.28um" after the escapes were added.

        The one exception is a slot that same-net metal already fills.  A
        gLayout device is ringed by its tap/tie metal, and the ring is stored
        as several polygons: one wide band plus the contact pads it contains.
        A pin escape drawn ON that ring overlaps the band -- same net, legal
        -- but then passes within min_spacing of two pads the band itself
        encloses.  Per polygon that reads as a notch; after the boolean merge
        every mask operation actually sees, the band fills the slot and there
        is no gap at all.  So a same-net near-miss is accepted only when the
        facing slot between the two is wholly contained in one same-net shape
        this box merges with -- which is provable from the geometry, not
        assumed from the net name.  Without that exception no terminal whose
        port sits on a tap ring can ever find an escape, which is what
        stranded every ``body`` terminal of the 12-MOS clocked comparator and,
        through route_net, dropped both supply nets entirely.
        """
        outline = getattr(self.ctx, "macro_bbox", None)
        if outline is not None and not outline.contains_box(box, tol=_EPS):
            return False  # metal must stay inside the macro
        for z in getattr(self.ctx, "reserved_zones", ()):
            # Only keepouts that block EVERY net, the owner's included:
            # device_local zones cover a device's own escape metal.
            if z.kind != "mim_keepout":
                continue
            for metal_name in layers:
                if metal_name in z.layers:
                    halo = max(self.rules.min_spacing(metal_name), getattr(z, "clearance", 0.0) or 0.0)
                    if box.inflate(halo).overlaps(z.bbox):
                        return False
        sp = (
            max(self.rules.min_spacing(metal_name) for metal_name in layers)
            + self.cfg.drc_margin_grids * self.rules.manufacturing_grid()
        )
        grown = box.inflate(sp)
        shapes = self._device_shapes(layers)
        merged = None  # same-net shapes this box merges with, lazily
        for bb, obnet in shapes:
            if box.overlaps(bb):
                if obnet != net:
                    return False  # short, or merging with unknown metal
            elif grown.overlaps(bb):
                if obnet != net or net is None:
                    return False  # notch against foreign metal
                gap = _facing_gap(box, bb)
                if gap is None:
                    return False  # diagonal: no slot, no exemption
                if gap.xmax - gap.xmin <= _EPS or gap.ymax - gap.ymin <= _EPS:
                    continue  # they abut exactly: one polygon
                if merged is None:
                    merged = [s for s, on in shapes if on == net and box.overlaps(s)]
                if not _rects_cover(gap, merged):
                    return False  # a real same-net notch
        return True

    def _choice_boxes(self, ch):
        """Every piece of metal a committed access choice puts down:
        its via pad and its escape legs, each with the layers it occupies."""
        cached = getattr(ch, "_boxes", None)
        if cached is not None:
            return cached
        ap = ch.ap
        half = self._via_pad(ap) / 2.0
        out = [
            (
                BoundingBox(ch.vx - half, ch.vy - half, ch.vx + half, ch.vy + half),
                self.rules.layers_traversed(self._escape_layer(ap), self.cfg.access_layer),
            )
        ]
        source = self._source_via_box(ap)
        if source is not None:
            out.append(source)
        legs = self._escape_path(ap, ch.vx, ch.vy)
        for (x1, y1, x2, y2), w in zip(legs, self._leg_widths(ap, len(legs))):
            h = w / 2.0
            out.append(
                (
                    BoundingBox(min(x1, x2) - h, min(y1, y2) - h, max(x1, x2) + h, max(y1, y2) + h),
                    [self._escape_layer(ap)],
                )
            )
        try:
            object.__setattr__(ch, "_boxes", out)
        except Exception:
            pass
        return out

    def _leg_widths(self, ap, nlegs: int) -> List[float]:
        """Width of each pin-escape leg on the port's own metal.

        The leg that runs INTO the via is widened to the pad size; the rest
        stay at minimum width.  A narrow wire meeting a wider pad leaves a
        sub-DRC slit alongside it — our own geometry violating metal spacing
        against itself — while widening every leg makes the escapes so bulky
        that neighbouring terminals stop finding legal landings at all.
        Widening only the last leg fixes the slit and costs nothing.
        """
        base = self.rules.routing_width(self._escape_layer(ap))
        pad = self._via_pad(ap)
        if nlegs <= 0:
            return []
        return [base] * (nlegs - 1) + [max(base, pad)]

    def _escape_width(self, ap) -> float:
        """Worst-case escape width, used for clearance checks."""
        return max(self.rules.routing_width(self._escape_layer(ap)), self._via_pad(ap))

    def _pad_box(self, ap) -> BoundingBox:
        h = self._via_pad(ap) / 2.0
        return BoundingBox(ap.x - h, ap.y - h, ap.x + h, ap.y + h)

    def _access_conflict(self, cand, other) -> bool:
        """Would a via pad on ``cand`` clash with the real metal of ``other``?

        ``other`` is any access point of a different net — including the ones
        the router did not choose, because that metal exists on the device
        whether or not the router uses it.  Checking only the chosen points
        let a via pad on a drain overlap the neighbouring source of the very
        same transistor.
        """
        cuts = self.rules.via_stack_between(cand.layer, self.cfg.access_layer)
        sep = max((c.cut_spacing for c in cuts), default=0.36)
        try:
            mw = self.rules.min_width(other.layer)
        except Exception:
            mw = 0.28
        return self._pad_box(cand).inflate(sep).overlaps(other.footprint(mw))

    def select_access_points(self) -> Dict[Tuple[str, str], object]:
        """Pick ONE physical access point per logical terminal.

        A gLayout MOS terminal exposes N/E/S/W ports that are already tied
        together inside the device, so exactly one of them should carry the
        route out.  Choosing all of them (the previous behaviour) sprayed via
        stacks across the cell and shorted neighbouring terminals together.

        Selection order: terminals with the fewest legal options first, then
        the candidate nearest its net centroid, rejecting any candidate whose
        via would clash with an already-committed one on a different net.
        """
        by_terminal: Dict[Tuple[str, str], List[object]] = {}
        centroid: Dict[str, Tuple[float, float]] = {}
        for net, aps in self.ctx.net_to_access.items():
            if aps:
                centroid[net] = (sum(a.x for a in aps) / len(aps), sum(a.y for a in aps) / len(aps))
            for ap in aps:
                ix, iy = self.to_cell(ap.x, ap.y)
                if self.in_bounds(ix, iy):
                    # Each row has independent straps and well ties. Selecting one
                    # access for the entire logical terminal leaves the other row open.
                    terminal = ap.terminal
                    if getattr(ap, "access_group", ""):
                        terminal += "@" + ap.access_group
                    by_terminal.setdefault((ap.instance, terminal), []).append(ap)

        # every access point in the design is real device metal, so a via pad
        # must clear all of them, not only the ones the router selects
        all_points = [a for aps in self.ctx.net_to_access.values() for a in aps]

        chosen: Dict[Tuple[str, str], AccessChoice] = {}
        committed: List[AccessChoice] = []
        self._access_failures: List[RoutingFailure] = []
        rejected = 0
        # A same-column escape on both input gates can cost the mirror
        # a horizontal spur and two vias. Aim the second landing at the
        # mirrored track of the first, subject to all normal escape checks.
        mates = {}
        if self._strict and getattr(self.cfg, "auto_mirror", False) and not self.cfg.diff_pairs:
            plan = self.ctx.metrics.get("symmetry_plan") or {}
            for a, b in plan.get("net_pairs", []):
                if a != b and a not in mates and b not in mates:
                    mates[a], mates[b] = b, a
        axis = self._symmetry_axis_um() if mates else None

        for key in sorted(by_terminal, key=lambda k: (len(by_terminal[k]), k)):
            cands = by_terminal[key]
            cx, cy = centroid.get(cands[0].net, (cands[0].x, cands[0].y))
            cands = self._rank_ports(key, cands, cx, cy)
            pick = None
            for ap in cands:
                target_x = None
                if axis is not None and ap.net in mates and ap.terminal == "gate":
                    peers = [
                        ch
                        for ch in committed
                        if ch.net == mates[ap.net]
                        and ch.ap.terminal == ap.terminal
                        and abs(ch.ap.y - ap.y) <= 2 * self.pitch
                    ]
                    if len(peers) == 1:
                        target_x = 2 * axis - peers[0].vx
                landing = self._find_via_landing(ap, all_points, committed, target_x)
                if landing is None:
                    rejected += 1
                    continue
                pick = AccessChoice(ap=ap, vx=landing[0], vy=landing[1])
                break
            if pick is None:
                # No legal landing anywhere on this terminal.  Mark it illegal
                # and leave it unrouted: emitting the via anyway would place a
                # pad on top of a neighbouring net, i.e. manufacture a short
                # and then report the net as successfully routed (§82).
                ap = cands[0]
                pick = AccessChoice(ap=ap, vx=ap.x, vy=ap.y, legal=False)
                self._access_failures.append(
                    RoutingFailure(
                        net=ap.net,
                        cause="NO_LEGAL_VIA",
                        region=BoundingBox(ap.x - 1, ap.y - 1, ap.x + 1, ap.y + 1),
                        blocking_instances=[ap.instance],
                        suggested_action="increase device spacing so this terminal gains a via landing site",
                        detail=f"{key[0]}.{key[1]} has no clash-free via landing on "
                        f"any of its {len(cands)} ports",
                    )
                )
            chosen[key] = pick
            if pick.legal:
                committed.append(pick)

        bad = sum(1 for c in chosen.values() if not c.legal)
        self.cfg.log(
            1 if bad else 2,
            f"  [ROUTER] access points: {len(chosen)} terminals, "
            f"{rejected} candidates rejected for via clash"
            + (f", {bad} terminals with NO legal landing" if bad else ""),
        )
        self._chosen_access = chosen
        return chosen

    def _normal(self, ap) -> Tuple[float, float]:
        o = ap.orientation % 360
        if abs(o) < 45 or abs(o - 360) < 45:
            return (1.0, 0.0)
        if abs(o - 90) < 45:
            return (0.0, 1.0)
        if abs(o - 180) < 45:
            return (-1.0, 0.0)
        return (0.0, -1.0)

    def _escape_path(self, ap, gx, gy):
        """The two legs of the pin escape, on the port's own metal.

        Leaves the port along its normal first, then turns to reach the grid
        intersection where the via goes up.  Returns [] when the port already
        sits on the intersection.
        """
        # Commit emits manufacturing-grid endpoints. Evaluate that exact
        # geometry during selection too: snapping a raw half-grid port later
        # can consume the clearance that made its original escape legal.
        ax, ay = self.rules.snap_xy(ap.x, ap.y)
        gx, gy = self.rules.snap_xy(gx, gy)
        ox, oy = self._normal(ap)
        legs = []
        if abs(ox) > 0:
            if abs(gx - ax) > 1e-9:
                legs.append((ax, ay, gx, ay))
            if abs(gy - ay) > 1e-9:
                legs.append((gx, ay, gx, gy))
        else:
            if abs(gy - ay) > 1e-9:
                legs.append((ax, ay, ax, gy))
            if abs(gx - ax) > 1e-9:
                legs.append((ax, gy, gx, gy))
        return legs

    def _access_vias(self, ap, gx, gy):
        escape = self._escape_layer(ap)
        return [
            (self.rules.snap(x), self.rules.snap(y), lo, hi)
            for x, y, lo, hi in ((ap.x, ap.y, ap.layer, escape), (gx, gy, escape, self.cfg.access_layer))
            if lo != hi
        ]

    def _transition_cuts_legal(self, ap, gx, gy, committed):
        """Cuts may coincide exactly or clear their own cut-layer rules.

        Metal of one net may merge, but partially overlapping via cuts form
        illegal narrow/slotted cuts even when their metal pads merge legally.
        """
        new = self._access_vias(ap, gx, gy)
        previous = [v for ch in committed for v in self._access_vias(ch.ap, ch.vx, ch.vy)]
        return all(self._cuts_clear(a, b) for i, a in enumerate(new) for b in previous + new[:i])

    def _cuts_clear(self, a, b):
        if abs(a[0] - b[0]) < 1e-8 and abs(a[1] - b[1]) < 1e-8:
            return True
        ac = {cut.name: cut for cut in self.rules.via_stack_between(a[2], a[3])}
        bc = {cut.name: cut for cut in self.rules.via_stack_between(b[2], b[3])}
        for name in ac.keys() & bc.keys():
            cut = ac[name]
            distance = (
                cut.cut_width + cut.cut_spacing + self.cfg.drc_margin_grids * self.rules.manufacturing_grid()
            )
            if abs(a[0] - b[0]) < distance and abs(a[1] - b[1]) < distance:
                return False
        return True

    def _rank_ports(self, key, ports, cx, cy):
        return sorted(ports, key=lambda a: abs(a.x - cx) + abs(a.y - cy))

    def _rank_landings(self, ap, candidates):
        candidates.sort()

    def _find_via_landing(self, ap, all_points, committed, target_x=None):
        """Where may this terminal's via stack land?

        Two requirements drive this:

        1. A gLayout device is ringed by its own tie/tap metal, so the via
           pad frequently does not fit directly on the port.  We step outward
           along the port normal until it does.
        2. The landing must be a GRID INTERSECTION.  Landing off-grid forces
           a met3 stub to reach the nearest track, and those stubs are the one
           piece of met3 the pitch cannot keep legal — they were the source of
           every remaining spacing violation.  Escaping on the port's own
           metal (met2, the designated pin-escape layer) all the way to the
           intersection removes them entirely, so *all* met3 geometry is
           grid-aligned and legal by construction.
        """
        ox, oy = self._normal(ap)
        half = self._via_pad(ap) / 2.0

        touched = self.rules.layers_traversed(self._escape_layer(ap), self.cfg.access_layer)
        # Candidate landings: a neighbourhood around the port, ordered so the
        # port's own outward direction is tried first.  Searching only along
        # the normal is too rigid for small single-finger devices, whose
        # terminals are packed closer than a via pad plus its spacing — those
        # nets simply became unroutable.
        R = self.cfg.max_escape_steps
        base = self.to_cell(ap.x, ap.y)
        cand = []
        for dx in range(-R, R + 1):
            for dy in range(-R, R + 1):
                cell = (base[0] + dx, base[1] + dy)
                if not self.in_bounds(*cell):
                    continue
                gx, gy = self.to_xy(*cell)
                along = (gx - ap.x) * ox + (gy - ap.y) * oy  # >0 = outward
                lateral = abs((gx - ap.x) * oy) + abs((gy - ap.y) * ox)
                cand.append(
                    (
                        0 if along >= -1e-9 else 1,  # outward first
                        round(lateral, 4),  # then straight
                        round(abs(along), 4),  # then close
                        cell,
                    )
                )
        self._rank_landings(ap, cand)
        if getattr(self, "_bridge_cells", ()) and "met3" in touched:
            cand.sort(key=lambda c: c[-1] in self._bridge_cells)
        if target_x is not None and abs(target_x - ap.x) <= self.pitch:
            desired = self.to_cell(target_x, ap.y)
            cand.sort(key=lambda c: c[-1] != desired)

        seen = set()
        for _o, _lat, _al, cell in cand:
            if cell in seen:
                continue
            seen.add(cell)
            gx, gy = self.to_xy(*cell)
            if not self._transition_cuts_legal(ap, gx, gy, committed):
                continue

            pad = BoundingBox(gx - half, gy - half, gx + half, gy + half)
            if not self._metal_legal(pad, ap.net, touched):
                continue

            legs = self._escape_path(ap, gx, gy)
            lw = self._leg_widths(ap, len(legs))
            boxes = [(pad, touched)]
            source = self._source_via_box(ap)
            if source is not None:
                boxes.append(source)
            for (x1, y1, x2, y2), w in zip(legs, lw):
                h = w / 2.0
                boxes.append(
                    (
                        BoundingBox(min(x1, x2) - h, min(y1, y2) - h, max(x1, x2) + h, max(y1, y2) + h),
                        [self._escape_layer(ap)],
                    )
                )

            bad = False
            for box, layers in boxes:
                if not self._metal_legal(box, ap.net, layers):
                    bad = True
                    break
                # against everything already committed, on every shared layer:
                # overlap is legal only for the same net, and anything closer
                # than min_spacing without overlapping is a notch (§45).
                for c in committed:
                    for obox, olayers in self._choice_boxes(c):
                        shared = set(layers) & set(olayers)
                        if not shared:
                            continue
                        sp2 = max(self.rules.min_spacing(metal_name) for metal_name in shared)
                        if box.overlaps(obox):
                            if c.ap.net != ap.net:
                                bad = True
                                break
                        elif box.inflate(sp2).overlaps(obox):
                            bad = True
                            break
                    if bad:
                        break
                if bad:
                    break
            if bad:
                continue
            return (gx, gy)
        return None

    # -- terminal cells --
    def escape_cell(self, ch) -> Tuple[int, int]:
        """Grid cell the via lands on — chosen to be an exact intersection so
        no off-grid stub is needed on the routing layer."""
        return self.to_cell(ch.vx, ch.vy)

    def terminal_groups(self, net: str) -> List[List[Tuple[int, int, int]]]:
        """One group per logical terminal, holding the single chosen access
        node for that terminal."""
        if getattr(self, "_chosen_access", None) is None:
            self.select_access_points()
        li_access = self.li[self.cfg.access_layer]
        groups = []
        # A closed supply ring is one conductor: all of its via drops form a
        # single terminal (reaching any drop connects the net to the ring).
        # Only when a 4-sided ring was asked for; the edge bus keeps one
        # terminal per drop, as before.
        ring_group = ((self.cfg.power or {}).get("ring") or {}).get("sides") == 4
        ring_nodes: List[Tuple[int, int, int]] = []
        for (inst, term), ch in self._chosen_access.items():
            if ch.net != net or not ch.legal:
                continue
            cell = self.escape_cell(ch)
            if self.in_bounds(*cell):
                node = (cell[0], cell[1], li_access)
                if ring_group and str(inst).startswith("RAIL_"):
                    ring_nodes.append(node)
                else:
                    groups.append([node])
        if ring_nodes:
            groups.insert(0, ring_nodes)
        return groups

    def _rail_nodes(self, net: str) -> Set[Tuple[int, int, int]]:
        """Access nodes of the via drops on the net's own supply rail."""
        li_access = self.li[self.cfg.access_layer]
        return {
            (*self.escape_cell(ch), li_access)
            for (inst, _), ch in (self._chosen_access or {}).items()
            if inst == f"RAIL_{net}" and ch.net == net and ch.legal
        }

    def _other_ring_contact(self, net: str, grp, tree):
        """``(path, group)`` from another contact of the guard ring in ``grp``, or None.

        A ring is one conductor. ``select_access_points`` chose a contact by
        its position, before any wire existed, so pins or routes can wall that
        one in while the others are free. Every contact is drawn and registered
        already: a new choice needs no other bookkeeping.
        """
        layer = self.cfg.access_layer
        for key, chosen in self._chosen_access.items():
            if not key[0].startswith("GUARD_") or chosen.net != net:
                continue
            if (*self.escape_cell(chosen), self.li[layer]) not in grp:
                continue
            all_points = [a for aps in self.ctx.net_to_access.values() for a in aps]
            committed = [c for k, c in self._chosen_access.items() if k != key and c.legal]
            spare = {}
            for ap in self.ctx.net_to_access[net]:
                if (ap.instance, ap.terminal) != key or ap is chosen.ap:
                    continue
                landing = self._find_via_landing(ap, all_points, committed)
                if landing is not None:
                    cell = self.to_cell(*landing)
                    self.occ.allow(layer, cell, net)
                    spare[(*cell, self.li[layer])] = AccessChoice(ap=ap, vx=landing[0], vy=landing[1])
            path, _ = self._search(net, list(spare), set(tree), list(tree))
            if path is not None:
                self._chosen_access[key] = spare[path[0]]
                return path, [path[0]]
        return None

    # -- A* --
    def _heuristic(self, node, targets_xy) -> float:
        ix, iy, lz = node
        best = float("inf")
        for tx, ty, tz in targets_xy:
            d = (abs(ix - tx) + abs(iy - ty)) * self.pitch
            # A same-layer target across tracks needs a round trip to
            # another layer, even in unobstructed space.
            if self._strict and lz == tz and (iy != ty if self._horizontal[lz] else ix != tx):
                d += 2 * self.cfg.via_cost
            else:
                d += abs(lz - tz) * self.cfg.via_cost
            best = min(best, d)
        return best

    def _search(
        self,
        net: str,
        sources: List[Tuple[int, int, int]],
        targets: Set[Tuple[int, int, int]],
        target_list: List[Tuple[int, int, int]],
    ) -> Tuple[Optional[List[Tuple[int, int, int]]], str]:
        """A* from any source node to any target node.  Returns (path, reason)."""
        if not sources or not targets:
            return None, "NO_PIN_ESCAPE"

        openq = []
        gscore: Dict[Tuple[int, int, int], float] = {}
        parent: Dict[Tuple[int, int, int], Optional[Tuple[int, int, int]]] = {}
        usable_source = False
        for s in sources:
            if self.occ.blocked_for(self.layers[s[2]], (s[0], s[1]), net):
                continue
            usable_source = True
            gscore[s] = 0.0
            parent[s] = None
            heapq.heappush(openq, (self._heuristic(s, target_list), 0.0, s))
        if not usable_source:
            return None, "NO_PIN_ESCAPE"

        allowed = self._allowed.get(net)
        ratio = self.cfg.max_detour_ratio
        glen: Dict[Tuple[int, int, int], float] = {}
        limit = None
        pruned = False
        if ratio is not None:
            l0 = min((abs(s[0] - t[0]) + abs(s[1] - t[1])) * self.pitch for s in sources for t in target_list)
            limit = ratio * max(l0, 4 * self.pitch)
            glen = {s: 0.0 for s in gscore}

        expansions = 0
        while openq:
            _f, g, node = heapq.heappop(openq)
            if g > gscore.get(node, float("inf")):
                continue
            if node in targets:
                path = []
                cur = node
                while cur is not None:
                    path.append(cur)
                    cur = parent[cur]
                return list(reversed(path)), "OK"

            expansions += 1
            if expansions > self.cfg.max_expansions:
                return None, "SEARCH_EXHAUSTED"

            ix, iy, lz = node
            lname = self.layers[lz]
            prev = parent.get(node)
            pdir = None
            if prev is not None and prev[2] == lz:
                pdir = (ix - prev[0], iy - prev[1])

            # planar moves
            for dx, dy, planar_cost in self._steps[lz]:
                if allowed is not None and lz not in allowed:
                    break
                nx_, ny_ = ix + dx, iy + dy
                if not self.in_bounds(nx_, ny_):
                    continue
                if self._blocked(net, lname, (nx_, ny_)):
                    continue
                if limit is not None:
                    nl = glen.get(node, 0.0) + self.pitch
                    rest = min((abs(nx_ - t[0]) + abs(ny_ - t[1])) * self.pitch for t in target_list)
                    if nl + rest > limit + 1e-9:
                        pruned = True
                        continue
                step = planar_cost
                if pdir is not None and (dx, dy) != pdir:
                    step += self.cfg.bend_cost
                step += self.occ.cost_of(lname, (nx_, ny_), self.cfg)
                if lname == "met3" and (ix, iy, dx, dy) in self._bridge_edges:
                    step += 2 * self.cfg.via_cost
                nxt = (nx_, ny_, lz)
                ng = g + step
                if ng < gscore.get(nxt, float("inf")):
                    gscore[nxt] = ng
                    parent[nxt] = node
                    if limit is not None:
                        glen[nxt] = glen.get(node, 0.0) + self.pitch
                    heapq.heappush(openq, (ng + self._heuristic(nxt, target_list), ng, nxt))

            # via moves
            for dz in (1, -1):
                nz = lz + dz
                if not (0 <= nz < len(self.layers)):
                    continue
                if allowed is not None and nz not in allowed:
                    continue
                nlname = self.layers[nz]
                if self._blocked(net, nlname, (ix, iy)):
                    continue
                if not self._via_is_legal(net, ix, iy, lname, nlname):
                    continue
                step = self.cfg.via_cost + self.occ.cost_of(nlname, (ix, iy), self.cfg)
                if self._bridge_cells or self._bridge_upper:
                    metals = (lname, nlname)
                    reserved = self._bridge_upper if "met4" in metals else self._bridge_cells
                    if "met3" in metals and (ix, iy) in reserved:
                        step += 2 * self.cfg.via_cost
                nxt = (ix, iy, nz)
                ng = g + step
                if ng < gscore.get(nxt, float("inf")):
                    gscore[nxt] = ng
                    parent[nxt] = node
                    if limit is not None:
                        glen[nxt] = glen.get(node, 0.0)
                    heapq.heappush(openq, (ng + self._heuristic(nxt, target_list), ng, nxt))

        return None, ("DETOUR_LIMIT" if pruned else "BLOCKED")

    def _locked_leg(self, net, start, end):
        """Trace one user segment on the actual grid, with no A* detour."""
        x, y, z = start
        u, v, w = end
        layer = self.layers[z]
        if start == end:
            return None, "vertices coincide after grid snapping"
        if z != w:
            if (x, y) != (u, v) or abs(w - z) != 1:
                return None, "specify each consecutive via in the stack"
            if not self._via_is_legal(net, x, y, layer, self.layers[w]):
                return None, "illegal via in locked path"
            return [start, end], "OK"
        dx = (u > x) - (u < x)
        dy = (v > y) - (v < y)
        if not any((a, b) == (dx, dy) for a, b, _ in self._steps[z]):
            return None, "locked segment violates layer direction"
        path = [start]
        for _ in range(abs(x - u) + abs(y - v)):
            x += dx
            y += dy
            if self._blocked(net, layer, (x, y)):
                return None, "blocked locked segment"
            path.append((x, y, z))
        return path, "OK"

    def _via_is_legal(self, net: str, ix: int, iy: int, lower: str, upper: str) -> bool:
        """Reject an illegal via *before* committing it (§42/§43).

        The via pad is larger than the wire, so it must clear foreign
        occupancy on both metals over its whole footprint, not just at the
        centre cell.
        """
        vi = self.rules.via_between(lower, upper) or self.rules.via_between(upper, lower)
        if vi is None:
            return False
        if (net, ix, iy, lower, upper) in self._access_edges or (
            net,
            ix,
            iy,
            upper,
            lower,
        ) in self._access_edges:
            return not any(self._blocked(net, metal_name, (ix, iy)) for metal_name in (lower, upper))
        pad = self._via_pad_for(net, vi)
        x, y = self.to_xy(ix, iy)
        sources = getattr(self, '_source_cut_vias', None)
        if sources is None:
            sources = []
            for ch in (getattr(self, '_chosen_access', None) or {}).values():
                escape = self._escape_layer(ch.ap)
                if ch.legal and escape != ch.ap.layer:
                    sources.append((self.rules.snap(ch.ap.x), self.rules.snap(ch.ap.y), ch.ap.layer, escape))
            self._source_cut_vias = sources
        if not all(self._cuts_clear((x, y, lower, upper), source) for source in sources):
            return False
        for lname in (lower, upper):
            if lname in self._via_keepouts:
                if (
                    self.occ.blocked_for(lname, (ix, iy), net)
                    or self._via_keepouts[lname].get((ix, iy), net) != net
                ):
                    return False
                continue
            sp = self.rules.min_spacing(lname)
            reach = int(math.ceil((pad / 2.0 + sp) / self.pitch))
            for dx in range(-reach, reach + 1):
                for dy in range(-reach, reach + 1):
                    c = (ix + dx, iy + dy)
                    if not self.in_bounds(*c):
                        return False
                    if self.occ.blocked_for(lname, c, net):
                        return False
        return True

    def _split_track(self, net, source, target, offset=0):
        """Join two shortest legs on a chosen track, without loops or overlap."""
        x, y, z = source
        u, v, _ = target
        horizontal = self._horizontal[z]
        a, b = (y, v) if horizontal else (x, u)
        if not offset and abs(a - b) < 2:
            return None
        if (abs(x - u) if horizontal else abs(y - v)) < 2:
            return None
        track = (a + b) // 2
        if offset:
            track = min(a, b) + offset if offset < 0 else max(a, b) + offset
        mid = ((x + u) // 2, track, z) if horizontal else (track, (y + v) // 2, z)
        if not self.in_bounds(*mid[:2]):
            return None
        if z not in self._allowed.get(net, {z}) or self._blocked(net, self.layers[z], mid[:2]):
            return None
        first, _ = self._search(net, [source], {mid}, [mid])
        if not first:
            return None
        second, _ = self._search(net, [mid], {target}, [target])
        if not second:
            return None
        path = first + second[1:]
        length = sum(a[2] == b[2] for a, b in zip(path, path[1:]))
        if length != abs(x - u) + abs(y - v) + 2 * abs(offset) or len(set(path)) != len(path):
            return None
        return path

    # -- one net --
    def route_net(
        self, net: str, *, reverse_terminals=False, split=False
    ) -> Tuple[Optional[RoutePlan], Optional[RoutingFailure]]:
        """Connect one net.  Returns ``(plan, failure)``; BOTH may be set.

        A stranded terminal used to abandon the whole net, and that is the
        single assumption this router made that does not survive circuit
        complexity.  It is invisible on a two-pin net -- losing one terminal
        of two leaves nothing to route anyway -- but a supply net grows a
        terminal per device, so on the 12-MOS clocked comparator one
        unreachable ``body`` port threw away all 17 vdd terminals and all 13
        vss ones.  The blast radius scaled with net degree, which is exactly
        what scales with circuit size.

        Now the reachable terminals are routed and the stranded ones are
        reported.  The net is NOT marked complete -- ``run()`` keeps it out of
        ``routed_nets`` -- so this cannot turn an open into a false pass; it
        makes the failure local to the terminals that actually failed, gives
        the placement feedback loop a gradient to work with, and leaves real
        geometry behind for the debug artifacts (§62) instead of an empty net.
        """
        stranded = [
            f"{k[0]}.{k[1]}"
            for k, ch in (self._chosen_access or {}).items()
            if ch.net == net and not ch.legal
        ]
        strand_fail = None
        if stranded:
            ap = next(ch.ap for k, ch in self._chosen_access.items() if ch.net == net and not ch.legal)
            strand_fail = RoutingFailure(
                net=net,
                cause="NO_LEGAL_VIA",
                region=BoundingBox(ap.x - 1, ap.y - 1, ap.x + 1, ap.y + 1),
                blocking_instances=sorted({s.split(".")[0] for s in stranded}),
                suggested_action="increase device spacing so these terminals gain via landing sites",
                detail=f"terminals with no legal via landing: {stranded}",
            )

        groups = self.terminal_groups(net)
        if isinstance(reverse_terminals, dict):
            order = reverse_terminals[net]
            groups = [groups[i] for i in order]
        elif reverse_terminals:
            groups.reverse()
        if len(groups) < 2:
            return None, strand_fail  # nothing left to connect

        width = self.width_for(net)
        plan = RoutePlan(net=net)

        # seed the tree with the first terminal's access nodes
        tree: Set[Tuple[int, int, int]] = set(groups[0])
        self._commit_access(plan, net, groups[0], width)

        # Steiner-ish growth: attach each remaining terminal to the nearest
        # point already on the tree (§39) — never back to a single root.
        remaining = groups[1:]
        if not isinstance(reverse_terminals, dict):
            remaining.sort(key=lambda grp: self._group_distance(grp, tree))

        manhattan_total = 0.0
        search_fail = pocketed = None
        rail = self._rail_nodes(net)
        wps = self._wp.get(net)
        if wps:
            # Waypoints in order: first terminal -> wp1 -> wp2 ..., then on to
            # the nearest remaining terminal; every other terminal then
            # attaches to this tree as usual.
            src = list(groups[0])
            for i, wp in enumerate(wps):
                if i and self._nr[net].get("lock_path"):
                    path, reason = self._locked_leg(net, wps[i - 1], wp)
                else:
                    path, reason = self._search(net, src, {wp}, [wp])
                if path is None:
                    search_fail = RoutingFailure(
                        net=net,
                        cause="ROUTE_WAYPOINT",
                        region=BoundingBox(*(self.to_xy(wp[0], wp[1]) * 2)).inflate(self.pitch),
                        suggested_action="move the waypoint into open routing space, or "
                        "relax the net's layers/width/spacing rules",
                        detail=f"waypoint {i} {list(self._wp_req[net][i])} unreachable ({reason})",
                        ref=f"nets.{net}.waypoints[{i}]",
                    )
                    break
                self._commit_path(plan, net, path, width)
                tree.update(path)
                src = [wp]
            if search_fail is None and remaining:
                nearest = min(
                    remaining, key=lambda g: min(abs(c[0] - src[0][0]) + abs(c[1] - src[0][1]) for c in g)
                )
                path, reason = self._search(net, src, set(nearest), list(nearest))
                if path is None:
                    search_fail = RoutingFailure(
                        net=net,
                        cause="ROUTE_WAYPOINT",
                        region=self._group_bbox(nearest),
                        suggested_action="relax the waypoints or the net's routing rules",
                        detail=f"no path from the last waypoint to the net's terminals ({reason})",
                        ref=f"nets.{net}.waypoints[{len(wps) - 1}]",
                    )
                else:
                    self._commit_access(plan, net, nearest, width)
                    self._commit_path(plan, net, path, width)
                    tree.update(path)
                    tree.update(nearest)
                    remaining = [g for g in remaining if g is not nearest]
            if search_fail is not None:
                remaining = []
        for grp in remaining:
            targets = set(tree)
            path = None
            if split is not False and len(grp) == len(tree) == 1:
                offset = 0 if split is True else split
                path = self._split_track(net, grp[0], next(iter(tree)), offset)
            if path is None:
                path, reason = self._search(net, grp, targets, list(targets))
            if path is None:
                # try the other direction before declaring failure
                path, reason = self._search(net, list(tree), set(grp), list(grp))
            if path is None:
                path, grp = self._other_ring_contact(net, grp, tree) or (None, grp)
            if path is None:
                # Keep what is already connected. Returning None here threw
                # away every terminal group attached earlier in this same
                # call, which is the same all-or-nothing mistake the stranded-
                # terminal path used to make -- and this is the half that
                # scales with CONGESTION rather than device geometry, so it is
                # the one that grows as designs do. The net stays incomplete
                # and the failure is still reported; only the already-good
                # geometry survives, which is what lets the rip-up sweeps and
                # the placement feedback loop see progress instead of a cliff.
                failed = RoutingFailure(
                    net=net,
                    cause=reason,
                    region=self._group_bbox(grp),
                    blocking_instances=self._blockers(grp),
                    suggested_action=self._suggestion(reason),
                    detail=f"could not attach terminal group at {[self.to_xy(c[0], c[1]) for c in grp[:2]]}",
                )
                if rail.issuperset(grp):
                    # The rail joins its own drops: one that no wire reaches
                    # matters only if every other drop is out of reach too.
                    self.cfg.log(2, f"  [ROUTER] {net}: rail drop left to its rail, {failed.detail}")
                    pocketed = pocketed or failed
                    continue
                search_fail = failed
                break
            self._commit_access(plan, net, grp, width)
            manhattan_total += self._group_distance(grp, tree)
            self._commit_path(plan, net, path, width)
            tree.update(path)
            tree.update(grp)

        if pocketed is not None and not rail & tree:
            search_fail = search_fail or pocketed
        failure = strand_fail or search_fail
        if search_fail is not None and not plan.segments:
            return None, failure  # nothing was connected at all
        plan.manhattan_min = manhattan_total
        actual = plan.wire_length()
        plan.detour_factor = (actual / manhattan_total) if manhattan_total > 1e-9 else 1.0
        plan.partial = failure is not None
        return plan, failure

    def _group_distance(self, grp, tree) -> float:
        best = float("inf")
        for ax, ay, az in grp:
            for bx, by, bz in tree:
                d = (abs(ax - bx) + abs(ay - by)) * self.pitch
                best = min(best, d)
        return 0.0 if best == float("inf") else best

    def _group_bbox(self, grp) -> BoundingBox:
        pts = [self.to_xy(c[0], c[1]) for c in grp]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return BoundingBox(
            min(xs) - self.pitch, min(ys) - self.pitch, max(xs) + self.pitch, max(ys) + self.pitch
        )

    def _blockers(self, grp) -> List[str]:
        out: Set[str] = set()
        for ix, iy, lz in grp:
            lname = self.layers[lz]
            for dx in range(-2, 3):
                for dy in range(-2, 3):
                    o = self.occ.hard_owner_of(lname, (ix + dx, iy + dy))
                    if o and o != OccupancyDB.CONTESTED:
                        out.add(o)
        return sorted(out)

    @staticmethod
    def _suggestion(reason: str) -> str:
        return {
            "NO_PIN_ESCAPE": "increase spacing around the instance so the terminal gains a legal escape",
            "BLOCKED": "open a routing channel between the blocking instances",
            "SEARCH_EXHAUSTED": "reduce congestion or enlarge the routing area",
            "NO_LEGAL_VIA": "make room for a via landing pad",
        }.get(reason, "review placement near this net")

    # -- committing --
    def _commit_access(self, plan: RoutePlan, net: str, grp: List[Tuple[int, int, int]], width: float):
        """Drop the access via stack for the CHOSEN port of this terminal
        only, and record occupancy on every metal the stack passes through so
        that no other net can land a via on top of it."""
        li_access = self.li[self.cfg.access_layer]
        for (inst, term), ch in (self._chosen_access or {}).items():
            if ch.net != net or not ch.legal:
                continue
            ap = ch.ap
            cell = self.escape_cell(ch)
            if (cell[0], cell[1], li_access) not in grp:
                continue
            px, py = self.rules.snap_xy(ch.vx, ch.vy)

            # Each terminal needs its OWN escape wire even when two terminals
            # of the same net share a via landing.  Skipping the whole block
            # on a duplicate via left the second terminal with no metal at
            # all — an open that the router still reported as routed.
            legs = self._escape_path(ap, px, py)
            for (x1, y1, x2, y2), ew in zip(legs, self._leg_widths(ap, len(legs))):
                plan.segments.append(
                    Segment(
                        net=net,
                        layer=self._escape_layer(ap),
                        x1=self.rules.snap(x1),
                        y1=self.rules.snap(y1),
                        x2=self.rules.snap(x2),
                        y2=self.rules.snap(y2),
                        width=ew,
                        pin_escape=True,
                    )
                )

            escape = self._escape_layer(ap)
            for stage, (lo, hi, x, y) in enumerate(
                ((ap.layer, escape, ap.x, ap.y), (escape, self.cfg.access_layer, px, py))
            ):
                if lo == hi:
                    continue
                lo, hi = sorted((lo, hi), key=lambda metal_name: int(metal_name[3:]))
                x, y = self.rules.snap_xy(x, y)
                if not any(
                    abs(v.x - x) < 1e-6 and abs(v.y - y) < 1e-6 and (v.lower, v.upper) == (lo, hi)
                    for v in plan.vias
                ):
                    # n-cut rule: the escape -> access via only (the device pin
                    # via is bounded by the device's own metal)
                    cuts = self._net_cuts(net) if stage == 1 else 1
                    size = self._stack_pad(lo, hi, cuts) if cuts > 1 else self.rules.via_footprint(lo, hi)
                    want = cuts
                    while cuts > 1 and not self._pad_legal(net, lo, hi, x, y, size):
                        # the landing was chosen for a single-cut pad; a bigger
                        # pad may crowd device metal or a foreign net: use the
                        # most cuts that fit
                        cuts -= 1
                        size = self._stack_pad(lo, hi, cuts) if cuts > 1 else self.rules.via_footprint(lo, hi)
                    if cuts != want:
                        self.rule_warnings.append(
                            f"nets.{net}.via_cuts: the access via at ({x:.2f}, {y:.2f}) takes "
                            f"{cuts} cut(s), not {want}: the larger pad does not fit its landing"
                        )
                    plan.vias.append(Via(net=net, x=x, y=y, lower=lo, upper=hi, size=size, cuts=cuts))
                for lname in self.rules.layers_traversed(lo, hi):
                    if lname in self.li:
                        self.occ.claim(lname, self.to_cell(x, y), net)

    def _commit_path(self, plan: RoutePlan, net: str, path: List[Tuple[int, int, int]], width: float):
        """Turn A* nodes into Segments + Vias (§37 stage 2) and claim cells."""
        if self._path_log is not None:
            self._path_log.append(list(path))
        halo = self._halos.get(net)
        for ix, iy, lz in path:
            self.occ.claim(self.layers[lz], (ix, iy), net)
            if halo:
                rw, rs = halo.get(self.layers[lz], (0, 0))
                self._claim_halo(net, self.layers[lz], (ix, iy), rw + rs)

        run_start = path[0]
        for k in range(1, len(path)):
            prev, cur = path[k - 1], path[k]
            if cur[2] != prev[2]:  # layer change => via
                self._emit_segment(plan, net, run_start, prev, width)
                x, y = self.to_xy(prev[0], prev[1])
                lo, hi = self.layers[min(prev[2], cur[2])], self.layers[max(prev[2], cur[2])]
                if (net, prev[0], prev[1], lo, hi) in self._access_edges:
                    # _commit_access emits the full stack with its actual cut count.
                    run_start = cur
                    continue
                cuts = self._net_cuts(net)
                size = self.rules.via_footprint(lo, hi)
                if cuts > 1:
                    size = self._stack_pad(lo, hi, cuts)
                    for lname in (lo, hi):
                        sp = self.rules.min_spacing(lname)
                        base = max(
                            self.rules.routing_width(
                                self.cfg.access_layer,
                                max(self.cfg.width_multiplier, self.cfg.power_width_multiplier),
                            ),
                            self.rules.min_width(lname),
                        )
                        k = int(math.ceil((size / 2.0 + sp + base / 2.0) / self.pitch - 1e-9))
                        self._claim_halo(net, lname, (prev[0], prev[1]), k - 1)
                plan.vias.append(Via(net=net, x=x, y=y, lower=lo, upper=hi, size=size, cuts=cuts))
                run_start = cur
                continue
            # direction change => close the straight run
            if k + 1 < len(path):
                nxt = path[k + 1]
                if nxt[2] == cur[2]:
                    d1 = (cur[0] - prev[0], cur[1] - prev[1])
                    d2 = (nxt[0] - cur[0], nxt[1] - cur[1])
                    if d1 != d2:
                        self._emit_segment(plan, net, run_start, cur, width)
                        run_start = cur
        self._emit_segment(plan, net, run_start, path[-1], width)

    def _emit_segment(self, plan: RoutePlan, net: str, a, b, width: float):
        if a[:2] == b[:2]:
            return
        layer = self.layers[a[2]]
        # ``width_for(net)`` is decided before any path exists, so it cannot
        # know which layer a segment will land on -- it returns the access
        # layer's width for the whole net.  Minimum width is a PER-LAYER rule,
        # and GF180's top metal is the one that differs: 0.44um against 0.28um
        # for met2-met4 (MT.1).  A net routed at the access layer's width and
        # then sent over met5 is a guaranteed width violation.  The layer is
        # known exactly here and nowhere earlier, so the floor is applied here.
        # The grid pitch already reserves room for the widest wire on any
        # routing layer (see grid_params), so widening cannot create a spacing
        # violation against a neighbouring track.
        w = max(width, self.rules.min_width(layer))
        x1, y1 = self.to_xy(a[0], a[1])
        x2, y2 = self.to_xy(b[0], b[1])
        plan.segments.append(Segment(net=net, layer=layer, x1=x1, y1=y1, x2=x2, y2=y2, width=w))

    # -- differential pairs (hints ``nets.diff_pairs``) --
    #: longest spur (grid nodes) joining a terminal that is one pitch off its
    #: mirror position to the mirrored tree
    MIRROR_SPUR_NODES = 5

    @staticmethod
    def _warn(code, message, hint, ref=""):
        return {"code": code, "message": message, "hint": hint, "ref": ref}

    def _setup_pairs(self):
        """Resolve ``cfg.diff_pairs`` / ``cfg.shields`` against the design:
        nets exist, axis chosen and snapped to the half-grid. With neither
        key this does nothing, so routing is unchanged."""
        self._pairs = []
        self._pair_by_net = {}
        self.pair_warnings = []
        self.shield_warnings = []
        dps = getattr(self.cfg, "diff_pairs", None) or []
        shs = getattr(self.cfg, "shields", None) or []
        if getattr(self.cfg, "auto_mirror", False) and not dps:
            from mg.pair_routing import signal_pairs

            for a, b in signal_pairs(self.ctx):
                if len(self.terminal_groups(a)) == len(self.terminal_groups(b)):
                    p, n = (b, a) if self.cfg.swap_pair_seed else (a, b)
                    dps.append({"p": p, "n": n, "axis": "auto"})
        if not (dps or shs):
            return
        from mg.routing_intent import check_pairs_exist

        check_pairs_exist(dps, shs, self.ctx)
        for i, e in enumerate(dps):
            self._setup_pair(i, e)

    def _symmetry_axis_um(self) -> Optional[float]:
        """x of the placement's vertical symmetry axis: the mean pair midpoint
        of the symmetry plan (declared + extracted), None when there is none."""
        try:
            from mg.matching.symmetry import from_context

            plan = from_context(self.ctx)
            mids = []
            for pr in plan.pairs:
                a = self.ctx.device_bboxes.get(pr.left)
                b = self.ctx.device_bboxes.get(pr.right)
                if a and b:
                    mids.append(((a.xmin + a.xmax) / 2.0 + (b.xmin + b.xmax) / 2.0) / 2.0)
            return sum(mids) / len(mids) if mids else None
        except Exception:
            return None

    def _mirror_stats(self, a2: int, gp, gn) -> Tuple[int, int, int]:
        """(exact matches, matches within one cell, p terminals) of the
        mirror image of p's terminals about the half-grid axis ``a2``."""
        nn = [c for g in gn for c in g]
        exact = near = 0
        for g in gp:
            c = g[0]
            m = (a2 - c[0], c[1])
            if any((b[0], b[1]) == m for b in nn):
                exact += 1
            if any(max(abs(b[0] - m[0]), abs(b[1] - m[1])) <= 1 for b in nn):
                near += 1
        return exact, near, len(gp)

    def _setup_pair(self, i: int, e: dict):
        p, n = e["p"], e["n"]
        ref = f"nets.diff_pairs[{i}]"
        gp, gn = self.terminal_groups(p), self.terminal_groups(n)
        ox = self.origin[0]
        cands: List[Tuple[str, float]] = []
        if e["axis"] != "auto":
            cands.append(("hint", float(e["axis"])))
        else:
            sx = self._symmetry_axis_um()
            if sx is not None:
                cands.append(("symmetry plan", sx))
            xs = [self.to_xy(c[0], c[1])[0] for g in gp + gn for c in g]
            xp = [self.to_xy(c[0], c[1])[0] for g in gp for c in g]
            xn = [self.to_xy(c[0], c[1])[0] for g in gn for c in g]
            if xp and xn:
                cands.append(("terminal midpoint", (sum(xp) / len(xp) + sum(xn) / len(xn)) / 2.0))
            elif xs:
                cands.append(("terminal midpoint", sum(xs) / len(xs)))
        if not cands:
            cands.append(
                (
                    "design centre",
                    self.ctx.design_bbox().center[0] if hasattr(self.ctx.design_bbox(), "center") else ox,
                )
            )
        best = None
        for src, x in cands:
            a2 = int(round(2.0 * (x - ox) / self.pitch))
            st = self._mirror_stats(a2, gp, gn)
            key = (st[0], st[1])
            if best is None or key > best[0]:
                best = (key, src, x, a2, st)
        _k, src, x_req, a2, st = best
        axis_um = self.rules.snap(ox + a2 * self.pitch / 2.0)
        mirrored = bool(gp) and len(gp) == len(gn) and st[1] == st[2]
        pr = {
            "idx": i,
            "p": p,
            "n": n,
            "A2": a2,
            "axis_um": axis_um,
            "axis_source": src,
            "axis_requested_um": round(x_req, 4),
            "not_mirrored": not mirrored,
            "ref": ref,
        }
        self._pairs.append(pr)
        self._pair_by_net[p] = pr
        self._pair_by_net[n] = pr
        if not mirrored:
            self.pair_warnings.append(
                self._warn(
                    "DIFF_PAIR_NOT_MIRRORED",
                    f"pair {p}/{n}: the terminals of the two nets are not mirror images about the axis "
                    f"x={axis_um:.3f} um ({src}); {st[1]}/{st[2]} of {p}'s terminals have a counterpart "
                    f"within one grid pitch ({len(gp)} vs {len(gn)} terminals)",
                    "mirror the devices of the pair with a symmetry hint (nets.diff_pairs.axis can set the "
                    "axis); the pair is still routed, falling back to independent routing",
                    ref,
                )
            )

    def _pairs_first(self, order: List[str]) -> List[str]:
        head: List[str] = []
        for pr in self._pairs:
            for nm in (pr["p"], pr["n"]):
                if nm in order and nm not in head:
                    head.append(nm)
        return head + [n for n in order if n not in head]

    def _route_pair(self, pr: dict):
        """Try both seed nets before accepting a skewed strict-mode pair.

        A mirrored path can need a two-via spur where a terminal is one
        track off axis. Try the opposite seed and independent trees from
        the same starting occupancy. Never pad a wire to improve the score.
        """
        if (
            not self._strict
            or not getattr(self.cfg, "auto_mirror", False)
            or self._wp.get(pr["p"])
            or self._wp.get(pr["n"])
        ):
            return self._route_pair_once(pr)

        def snapshot():
            return (
                {k: v.copy() for k, v in self.occ.occ.items()},
                {k: v.copy() for k, v in self.occ.present.items()},
                self.rule_warnings.copy(),
            )

        def restore(state):
            self.occ.occ, self.occ.present, self.rule_warnings = state

        def balanced(routes):
            if any(fail or plan is None or plan.partial for _, plan, fail in routes):
                return False
            a, b = (plan for _, plan, _ in routes)
            x, y = a.wire_length(), b.wire_length()
            return len(a.vias) == len(b.vias) and abs(x - y) <= 0.05 * max(x, y)

        before = snapshot()
        routes, info = self._route_pair_once(pr)
        if balanced(routes) or any(fail or plan is None for _, plan, fail in routes):
            return routes, info
        original = snapshot()
        swapped = dict(pr, p=pr["n"], n=pr["p"])
        trials = [
            (swapped, True, False, None),
            (pr, False, False, None),
            (pr, False, True, None),
            (swapped, False, True, None),
        ]
        # Two extra transitions can be shared across a shortest path by
        # splitting a horizontal or vertical run over two parallel tracks.
        counts = [len(plan.vias) for _, plan, _ in routes]
        if abs(counts[0] - counts[1]) == 2:
            split = routes[counts.index(min(counts))][0]
            trials.extend(((pr, False, False, split), (pr, False, True, split)))
        # If the endpoints land one column apart, an independent route
        # cannot split inside their span. Try its nearest exterior track.
        # For a longer skew, match the pair on two intermediate tracks.
        can_shift = all(len(self.terminal_groups(n)) == 2 for n in (pr["p"], pr["n"]))
        if can_shift:
            short, long = sorted((t[1] for t in routes), key=lambda p: p.wire_length())
            gap = long.wire_length() - short.wire_length()
            for name in (short.net, long.net):
                for offset in (-1, 1):
                    trials.append((pr, False, False, {name: offset}))
            if gap > 0.05 * long.wire_length():
                steps = max(1, round((gap - 0.025 * long.wire_length()) / (2 * self.pitch)))
                if steps <= 4:
                    for offset in (-steps, steps):
                        trials.append((pr, False, False, {short.net: offset, long.net: 0}))
        elif max(plan.wire_length() for _, plan, _ in routes) <= 1.25 * min(
            plan.wire_length() for _, plan, _ in routes
        ):
            # A diode load and a high-impedance output can have different
            # branch points. Vary the two tree roots independently.
            p, n = pr["p"], pr["n"]
            size = len(self.terminal_groups(p))
            if 3 <= size <= 5 and len(self.terminal_groups(n)) == size:
                forward = tuple(range(size))
                seeds = [a[i:] + a[:i] for a in (forward, forward[::-1]) for i in range(size)]
                for order in (pr, swapped):
                    seen = set()
                    for a in seeds:
                        for b in (forward, forward[::-1]):
                            for roots in ((a, b), (b, a)):
                                if roots not in seen:
                                    trials.append((order, False, {p: roots[0], n: roots[1]}, None))
                                    seen.add(roots)
        base_length = sum(plan.wire_length() for _, plan, _ in routes)
        for pair, mirror, reverse, split in trials:
            restore(before)
            before = snapshot()
            trial, meta = self._route_pair_once(pair, mirror, reverse, split)
            if balanced(trial):
                extra = sum(plan.wire_length() for _, plan, _ in trial) - base_length
                budget = 0.05 * base_length
                if isinstance(reverse, dict) and len(trial[0][1].vias) < max(counts):
                    # Moving a branch point by one track can cost a pitch on
                    # both legs. Allow that only when the worst via count
                    # decreases. The pair skew limit stays at five percent.
                    branch_budget = 4 * (len(reverse[pr["p"]]) - 1) * self.pitch
                    budget = max(budget, min(0.15 * base_length, branch_budget))
                if extra > budget + _EPS:
                    continue
                if len(trial[0][1].vias) > max(counts) + (2 if can_shift and max(counts) <= 3 else 0):
                    continue
                meta["pair"] = pr
                meta["added_um"] = max(extra, 0.0)
                return (trial if pair is pr else trial[::-1]), meta
        restore(original)
        return routes, info

    def _route_pair_once(self, pr, try_mirror=True, reverse_terminals=False, split=None):
        """Route p, then try its mirror image for n; independent n otherwise.
        Returns ``([(net, plan, failure), ...], info)``."""
        p, n = pr["p"], pr["n"]

        def track(net):
            return split.get(net, False) if isinstance(split, dict) else split == net

        self._path_log = []
        plan_p, fail_p = self.route_net(p, reverse_terminals=reverse_terminals, split=track(p))
        paths, self._path_log = self._path_log, None
        plan_n = fail_n = None
        mirrored = False
        reason = ""
        if plan_p is None or fail_p is not None or plan_p.partial:
            reason = f"{p} did not route completely"
        elif self._wp.get(p) or self._wp.get(n):
            reason = "waypoints are set on a pair net"
        elif not try_mirror:
            reason = "independent tracks selected to balance strict-direction routing"
        else:
            plan_n, reason = self._mirror_route(pr, plan_p, paths)
            mirrored = plan_n is not None
        if not mirrored:
            plan_n, fail_n = self.route_net(n, reverse_terminals=reverse_terminals, split=track(n))
        correction = 0.0
        if (
            not self._strict
            and getattr(self.cfg, "auto_mirror", False)
            and not fail_p
            and not fail_n
            and not self._wp.get(p)
            and not self._wp.get(n)
        ):
            # A mirrored trunk can still have unequal access stubs.
            correction = self._balance_short_run(plan_p, plan_n)
            if mirrored and correction:
                mirrored = False
                reason = "adjusted mirrored trunk for terminal access skew"
        return [(p, plan_p, fail_p), (n, plan_n, fail_n)], {
            "mirrored": mirrored,
            "reason": reason,
            "pair": pr,
            "added_um": correction,
        }

    def _balance_short_run(self, first, second):
        """Balance a residual skew with a single clear, branch-free track change.

        Search outward from the midpoint. A two-via deficit can use the next
        layer for the replacement track. Strict H/V routes use the separate
        track search in _route_pair instead.
        """
        if not first or not second or first.partial or second.partial:
            return 0.0
        short, long = sorted((first, second), key=lambda p: p.wire_length())
        target = long.wire_length()
        delta = target - short.wire_length()
        deficit = len(long.vias) - len(short.vias)
        if deficit not in (0, 2) or not 0.05 * target < delta <= min(0.45 * target, 28.0):
            return 0.0
        depth = round(delta / (2 * self.pitch))
        added = 2 * depth * self.pitch
        if depth < 1 or abs(added - delta) > 0.05 * target:
            return 0.0
        net = short.net
        for seg in sorted(short.segments, key=lambda s: -s.length()):
            if seg.length() + 1e-9 < 5 * self.pitch or seg.layer not in self.layers or seg.pin_escape:
                continue
            if not (self._on_grid(seg.x1, seg.y1) and self._on_grid(seg.x2, seg.y2)):
                continue
            z = self.layers.index(seg.layer)
            choices = [z + 1, z - 1] if deficit else [z]
            for dest in choices:
                if dest < 0 or dest >= len(self.layers) or dest not in self._allowed.get(net, {dest}):
                    continue
                path = self._balance_bay(short, seg, z, dest, depth)
                if path:
                    short.segments.remove(seg)
                    self._commit_path(short, net, path, seg.width)
                    if short.manhattan_min > 1e-9:
                        short.detour_factor = short.wire_length() / short.manhattan_min
                    return added
        return 0.0

    def _balance_bay(self, plan, seg, z, dest, depth):
        """Replace part of a straight run without losing a branch or crossing a pin."""
        net = plan.net
        layer = self.layers[dest]
        x, y = self.to_cell(seg.x1, seg.y1)
        u, v = self.to_cell(seg.x2, seg.y2)
        dx, dy = (u > x) - (u < x), (v > y) - (v < y)
        length = abs(u - x) + abs(v - y)
        gap = self.rules.min_spacing(layer)
        width = max(seg.width, self.rules.min_width(layer))
        if (dx and dy) or depth * self.pitch < gap + width - 1e-9:
            return None
        # A T junction in the original run must stay intact even on a free track.
        others = [s for s in plan.segments if s is not seg and s.layer == seg.layer]
        for other in others:
            for px, py in ((other.x1, other.y1), (other.x2, other.y2)):
                if (dx and py == seg.y1 and min(seg.x1,seg.x2) < px < max(seg.x1,seg.x2)) or (
                    dy and px == seg.x1 and min(seg.y1,seg.y2) < py < max(seg.y1,seg.y2)
                ):
                    return None
        metals = {seg.layer, layer}
        obstacles = [s.bbox() for s in plan.segments if s is not seg and s.layer in metals]
        obstacles += [via.bbox() for via in plan.vias if metals.intersection((via.lower, via.upper))]
        obstacles += [
            ap.footprint(self.rules.min_width(ap.layer))
            for ap in self.ctx.net_to_access.get(net, []) if ap.layer in metals
        ]
        span = 4 if length >= 8 else 2
        starts = sorted(range(1, length - span), key=lambda i: abs(2 * i + span - length))
        for start in starts:
            end = start + span
            for sign in (1, -1):
                def node(i, j, level=dest):
                    return x + i * dx - j * dy * sign, y + i * dy + j * dx * sign, level

                a, b = self.to_xy(*node(start, 0)[:2]), self.to_xy(*node(end, depth)[:2])
                box = BoundingBox(min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
                if any(box.inflate(gap + width / 2).overlaps(ob) for ob in obstacles):
                    continue
                if z != dest:
                    lo, hi = self.layers[min(z, dest)], self.layers[max(z, dest)]
                    if not all(self._via_is_legal(net, *node(i, 0)[:2], lo, hi) for i in (start, end)):
                        continue
                jog = (
                    [node(start, j) for j in range(int(z == dest), depth + 1)]
                    + [node(i, depth) for i in range(start + 1, end + 1)]
                    + [node(end, j) for j in range(depth - 1, -int(z != dest), -1)]
                )
                if all(self.in_bounds(i, j) and not self._blocked(net, layer, (i, j))
                       and (i, j) not in self.occ.hard[layer] for i, j, _ in jog):
                    return ([node(i, 0, z) for i in range(start + 1)] + jog
                            + [node(i, 0, z) for i in range(end, length + 1)])
        return None

    def _mirror_route(self, pr: dict, plan_p: RoutePlan, paths):
        """n as the mirror image of p's A* paths; ``(plan, "")`` when every
        node is free for n, every via legal and the mirrored tree reaches all
        of n's terminals, else ``(None, reason)``. Nothing is committed on
        failure."""
        n, a2 = pr["n"], pr["A2"]
        gn = self.terminal_groups(n)
        if len(gn) < 2 or not paths:
            return None, f"{n} has fewer than two terminals"
        allowed = self._allowed.get(n)
        mpaths = [[(a2 - ix, iy, lz) for (ix, iy, lz) in path] for path in paths]
        nodes: Set[Tuple[int, int, int]] = set()
        for mp in mpaths:
            for ix, iy, lz in mp:
                if not self.in_bounds(ix, iy):
                    return None, "the mirror image leaves the routing grid"
                if allowed is not None and lz not in allowed:
                    return None, f"the mirror image uses a layer excluded by nets.{n}.layers"
                if self._blocked(n, self.layers[lz], (ix, iy)):
                    return None, (f"the mirror image is blocked at {self.to_xy(ix, iy)} on {self.layers[lz]}")
                nodes.add((ix, iy, lz))
        parent = {x: x for x in nodes}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for mp in mpaths:
            for k in range(1, len(mp)):
                a, b = mp[k - 1], mp[k]
                parent[find(a)] = find(b)
                if a[2] != b[2] and not self._via_is_legal(
                    n, a[0], a[1], self.layers[min(a[2], b[2])], self.layers[max(a[2], b[2])]
                ):
                    return None, f"a mirrored via is illegal at {self.to_xy(a[0], a[1])}"
        # A terminal of n that is not exactly the mirror of one of p's (a pin
        # placed up to a grid pitch off) is joined to the mirrored tree by a
        # spur of at most MIRROR_SPUR_NODES grid nodes.
        spurs: List[List[Tuple[int, int, int]]] = []
        for g in gn:
            if any(c in nodes for c in g):
                continue
            path, _why = self._search(n, g, set(nodes), list(nodes))
            if path is None or len(path) > self.MIRROR_SPUR_NODES:
                return None, f"the mirror image misses a terminal of {n}"
            for k in range(1, len(path)):
                parent[find(path[k - 1])] = find(path[k])
                if path[k - 1][2] != path[k][2] and not self._via_is_legal(
                    n,
                    path[k - 1][0],
                    path[k - 1][1],
                    self.layers[min(path[k - 1][2], path[k][2])],
                    self.layers[max(path[k - 1][2], path[k][2])],
                ):
                    return None, f"a spur via is illegal at {self.to_xy(path[k - 1][0], path[k - 1][1])}"
            spurs.append(path)
            nodes.update(path)
        roots = set()
        for g in gn:
            roots.add(find(next(c for c in g if c in nodes)))
        if len(roots) != 1:
            return None, f"the mirror image does not connect the terminals of {n}"
        plan = RoutePlan(net=n)
        width = self.width_for(n)
        for g in gn:
            self._commit_access(plan, n, g, width)
        for mp in mpaths + spurs:
            self._commit_path(plan, n, mp, width)
        plan.manhattan_min = plan_p.manhattan_min
        plan.detour_factor = (plan.wire_length() / plan.manhattan_min) if plan.manhattan_min > 1e-9 else 1.0
        return plan, ""

    def _report_pairs(self, best_plans, best_pairs):
        out, warns = [], list(self.pair_warnings)
        tol = self.pitch  # "mirror image within one grid pitch"
        for pr in self._pairs:
            p, n = pr["p"], pr["n"]
            info = best_pairs.get(p)
            pp, pn = best_plans.get(p), best_plans.get(n)
            lp = round(pp.wire_length(), 3) if pp else 0.0
            ln = round(pn.wire_length(), 3) if pn else 0.0
            mis = round(abs(lp - ln), 3)
            if pp is None and pn is None and p not in best_plans and not (info or {}).get("pair"):
                # neither net has two terminals: no wire exists to mirror
                out.append(
                    {
                        "p": p,
                        "n": n,
                        "symmetric": True,
                        "mirrored_route": False,
                        "length_p_um": 0.0,
                        "length_n_um": 0.0,
                        "mismatch_um": 0.0,
                        "vias_p": 0,
                        "vias_n": 0,
                        "axis_um": pr["axis_um"],
                        "axis_source": pr["axis_source"],
                        "note": "nothing to route: each net has fewer than two terminals",
                    }
                )
                continue
            complete = bool(pp and pn and not pp.partial and not pn.partial)
            mirrored = bool(info and info["mirrored"])
            sym = bool(complete and mirrored and mis <= tol)
            out.append(
                {
                    "p": p,
                    "n": n,
                    "symmetric": sym,
                    "mirrored_route": mirrored,
                    "length_p_um": lp,
                    "length_n_um": ln,
                    "mismatch_um": mis,
                    "length_correction_um": (info or {}).get("added_um", 0.0),
                    "vias_p": len(pp.vias) if pp else 0,
                    "vias_n": len(pn.vias) if pn else 0,
                    "axis_um": pr["axis_um"],
                    "axis_source": pr["axis_source"],
                }
            )
            if not sym:
                why = (info or {}).get("reason") or (
                    "the pair did not route completely" if not complete else "the lengths differ"
                )
                warns.append(
                    self._warn(
                        "DIFF_PAIR_ASYMMETRIC",
                        f"pair {p}/{n} is not symmetric: {why}; lengths {lp:.3f} / {ln:.3f} um "
                        f"(mismatch {mis:.3f} um)",
                        "free the mirror-image channel (placement symmetry, nets.diff_pairs.axis, fewer "
                        "competing nets) or accept the independent routes",
                        pr["ref"],
                    )
                )
        self.ctx.metrics["diff_pairs"] = out
        self.ctx.metrics["diff_pair_length_mismatch_um"] = max([o["mismatch_um"] for o in out] or [0.0])
        self.ctx.metrics["diff_pair_warnings"] = warns

    # -- shields (hints ``nets.shield``) --
    #: a shield piece must be at least this many grid pitches long
    SHIELD_MIN_PITCHES = 4
    #: a stitch to the ``with`` net may be at most this many grid nodes long
    SHIELD_STITCH_MAX = 30
    #: ... and looks for the ``with`` net within this many cells of the piece
    SHIELD_WINDOW = 24

    def _cells_along(self, s) -> List[Tuple[int, int]]:
        a, b = self.to_cell(s.x1, s.y1), self.to_cell(s.x2, s.y2)
        if a[0] == b[0]:
            return [(a[0], y) for y in range(min(a[1], b[1]), max(a[1], b[1]) + 1)]
        if a[1] == b[1]:
            return [(x, a[1]) for x in range(min(a[0], b[0]), max(a[0], b[0]) + 1)]
        return [a, b]

    def _on_grid(self, x: float, y: float) -> bool:
        cx, cy = self.to_cell(x, y)
        gx, gy = self.to_xy(cx, cy)
        return abs(gx - x) < 1e-3 and abs(gy - y) < 1e-3

    def _rebuild_occupancy(self):
        """Occupancy of the committed routing (the last rip-up sweep may not
        be the one that was published)."""
        self.occ.release_all()
        self._reserve_access_cells()
        self._block_escape_corridors()
        for s in self.ctx.segments:
            if s.layer in self.li:
                for c in self._cells_along(s):
                    self.occ.claim(s.layer, c, s.net)
        for v in self.ctx.vias:
            c = self.to_cell(v.x, v.y)
            for lname in self.rules.layers_traversed(v.lower, v.upper):
                if lname in self.li:
                    self.occ.claim(lname, c, v.net)

    def _net_nodes(self, net: str) -> Set[Tuple[int, int, int]]:
        """Grid nodes lying on ``net``'s committed wires and vias."""
        out: Set[Tuple[int, int, int]] = set()
        for s in self.ctx.segments:
            if (
                s.net == net
                and s.layer in self.li
                and self._on_grid(s.x1, s.y1)
                and self._on_grid(s.x2, s.y2)
                and (abs(s.x1 - s.x2) < 1e-9 or abs(s.y1 - s.y2) < 1e-9)
            ):
                for c in self._cells_along(s):
                    out.add((c[0], c[1], self.li[s.layer]))
        for v in self.ctx.vias:
            if v.net == net and self._on_grid(v.x, v.y):
                c = self.to_cell(v.x, v.y)
                for lname in (v.lower, v.upper):
                    if lname in self.li:
                        out.add((c[0], c[1], self.li[lname]))
        return out

    def _shield_geom_ok(self, box: BoundingBox, layer: str, wnet: str, geo) -> bool:
        """May metal of ``wnet`` occupy ``box`` on ``layer``: clear of every
        other net's wires, via pads and device shapes by the spacing rule, and
        not in a same-net notch (touching or clear, nothing between)."""
        if not self._metal_legal(box, wnet, [layer]):
            return False
        sp = self.rules.min_spacing(layer) + self.cfg.drc_margin_grids * self.rules.manufacturing_grid()
        grown = box.inflate(sp)
        for bb, net in geo.get(layer, ()):
            if not grown.overlaps(bb):
                continue
            if net == wnet and box.overlaps(bb):
                continue
            return False
        return True

    def _geo_index(self):
        geo: Dict[str, List[Tuple[BoundingBox, str]]] = {}
        for s in self.ctx.segments:
            geo.setdefault(s.layer, []).append((s.bbox(), s.net))
        for v in self.ctx.vias:
            for lname in self.rules.layers_traversed(v.lower, v.upper):
                geo.setdefault(lname, []).append((v.bbox(), v.net))
        return geo

    def _apply_shields(self):
        """Grounded parallel wires beside straight runs of the shielded nets.

        A piece sits on the routing track ``k`` pitches from the run (the
        smallest ``k`` giving at least width/2 + gap + wire/2), so it is
        grid-legal by construction; it is kept only when free of every other
        net's metal and stitched to the ``with`` net, else discarded."""
        ctx, pitch, eps = self.ctx, self.pitch, 1e-9
        self._rebuild_occupancy()
        geo = self._geo_index()
        report: Dict[str, dict] = {}
        warns: List[dict] = []
        for si, sh in enumerate(self.cfg.shields):
            net, wnet = sh["net"], sh["with"]
            ref = f"nets.shield[{si}]"
            straight = []
            for s in ctx.segments:
                if s.net != net or s.layer not in self.li or (self._strict and s.pin_escape):
                    continue
                if sh.get("layers") and s.layer not in sh["layers"]:
                    continue
                horiz, vert = abs(s.y1 - s.y2) < 1e-9, abs(s.x1 - s.x2) < 1e-9
                if horiz == vert or s.length() + eps < self.SHIELD_MIN_PITCHES * pitch:
                    continue
                if not (self._on_grid(s.x1, s.y1) and self._on_grid(s.x2, s.y2)):
                    continue
                straight.append(s)
            total = sum(s.length() for s in straight)
            tree = self._net_nodes(wnet)
            plan = RoutePlan(net=wnet)
            cov = [0.0, 0.0]
            pieces = 0
            offsets: List[float] = []
            widths: List[float] = []
            for s in straight:
                L = s.layer
                lz = self.li[L]
                w = max(sh.get("width") or 0.0, self.rules.min_width(L))
                gap = max(sh.get("gap") or 0.0, self.rules.min_spacing(L))
                k = max(1, int(math.ceil((w / 2.0 + gap + s.width / 2.0) / pitch - eps)))
                horiz = abs(s.y1 - s.y2) < 1e-9
                cells = self._cells_along(s)
                for side_i, side in enumerate((1, -1)):
                    run: List[Tuple[int, int]] = []
                    runs: List[List[Tuple[int, int]]] = []
                    for cx, cy in cells:
                        c = (cx, cy + side * k) if horiz else (cx + side * k, cy)
                        ok = self.in_bounds(*c) and not self.occ.blocked_for(L, c, wnet)
                        if ok:
                            x, y = self.to_xy(*c)
                            h = w / 2.0
                            box = (
                                BoundingBox(x - pitch / 2.0, y - h, x + pitch / 2.0, y + h)
                                if horiz
                                else BoundingBox(x - h, y - pitch / 2.0, x + h, y + pitch / 2.0)
                            )
                            ok = self._shield_geom_ok(box, L, wnet, geo)
                        if ok:
                            run.append(c)
                        else:
                            if run:
                                runs.append(run)
                            run = []
                    if run:
                        runs.append(run)
                    for r in runs:
                        if (len(r) - 1) < self.SHIELD_MIN_PITCHES:
                            continue
                        got = self._stitch_piece(wnet, L, lz, r, w, tree, geo)
                        if got is None:
                            continue
                        segs, vias = got
                        plan.segments.extend(segs)
                        plan.vias.extend(vias)
                        pieces += 1
                        cov[side_i] += (len(r) - 1) * pitch
                        offsets.append(round(k * pitch, 4))
                        widths.append(round(w, 4))
            if plan.segments:
                ctx.add_route(plan)
            pct = [round(100.0 * c / total, 1) if total > eps else 0.0 for c in cov]
            report[net] = {
                "with": wnet,
                "coverage_pct": round(sum(pct) / 2.0, 1),
                "coverage_by_side_pct": pct,
                "pieces": pieces,
                "straight_um": round(total, 3),
                "offset_um": min(offsets) if offsets else None,
                "width_um": min(widths) if widths else None,
            }
            if total <= eps:
                warns.append(
                    self._warn(
                        "SHIELD_PARTIAL",
                        f"shield of {net}: no straight run of at least {self.SHIELD_MIN_PITCHES} grid pitches "
                        f"on {sh.get('layers') or 'any routing layer'}; coverage 0%",
                        "shield a longer net, or let it route on one layer",
                        ref,
                    )
                )
            elif min(pct) < 100.0:
                warns.append(
                    self._warn(
                        "SHIELD_PARTIAL",
                        f"shield of {net} with {wnet}: coverage {report[net]['coverage_pct']}% "
                        f"(sides {pct[0]}% / {pct[1]}%) of {total:.1f} um of straight wire; "
                        f"{pieces} piece(s) added",
                        "the rest has foreign metal or no short stitch to the shield net; give the net "
                        "room (spacing rule on neighbours, layers) or accept partial coverage",
                        ref,
                    )
                )
        ctx.metrics["shields"] = report
        ctx.metrics["shield_warnings"] = warns

    def _stitch_piece(self, wnet, L, lz, cells, w, tree, geo):
        """Segments and vias of one shield piece plus its stitch to ``wnet``,
        or None (nothing is kept) when it cannot be stitched legally."""
        nodes = [(c[0], c[1], lz) for c in cells]
        x1, y1 = self.to_xy(*cells[0])
        x2, y2 = self.to_xy(*cells[-1])
        piece = Segment(net=wnet, layer=L, x1=x1, y1=y1, x2=x2, y2=y2, width=w)
        segs, vias = [piece], []
        if not any(nd in tree for nd in nodes):
            R = self.SHIELD_WINDOW
            xs = [nd[0] for nd in nodes]
            ys = [nd[1] for nd in nodes]
            targets = {
                t for t in tree if min(xs) - R <= t[0] <= max(xs) + R and min(ys) - R <= t[1] <= max(ys) + R
            }
            if not targets:
                return None
            path, _why = self._search(wnet, nodes, targets, list(targets))
            if path is None or len(path) > self.SHIELD_STITCH_MAX:
                return None
            tmp = RoutePlan(net=wnet)
            self._commit_path(tmp, wnet, path, w)
            for s in tmp.segments:
                if not self._shield_geom_ok(s.bbox(), s.layer, wnet, geo):
                    return None
            for v in tmp.vias:
                for lname in self.rules.layers_traversed(v.lower, v.upper):
                    if not self._shield_geom_ok(v.bbox(), lname, wnet, geo):
                        return None
            segs += tmp.segments
            vias += tmp.vias
            tree.update(path)
        tree.update(nodes)
        for c in cells:
            self.occ.claim(L, c, wnet)
        for s in segs:
            geo.setdefault(s.layer, []).append((s.bbox(), wnet))
        for v in vias:
            for lname in self.rules.layers_traversed(v.lower, v.upper):
                geo.setdefault(lname, []).append((v.bbox(), wnet))
        return segs, vias

    # -- priority (§48) --
    def net_priority(self, net: str) -> Tuple[float, str]:
        n = self.ctx.nets.get(net)
        score = 0.0
        if net in self.ctx.sensitive_nets:
            score += 40
        if net in self.ctx.critical_nets:
            score += 25
        score += (self._nr.get(net) or {}).get("priority", 0.0)
        if n is not None:
            score += 4 * n.degree
        aps = self.ctx.net_to_access.get(net, [])
        if aps:  # tight pin access = route it early
            xs = [a.x for a in aps]
            ys = [a.y for a in aps]
            span = (max(xs) - min(xs)) + (max(ys) - min(ys))
            score += min(30.0, span / max(self.pitch, 1e-6) * 0.05)
        if self.ctx.is_power_or_ground(net):
            score -= 15  # rails are wide and forgiving: route last
        return (-score, net)  # sort ascending => highest score first

    # -- top level with negotiated rip-up (§47) --
    def run(self) -> Dict[str, object]:
        nets = [n for n in self.ctx.routable_nets() if len(self.terminal_groups(n)) >= 2]
        order = sorted(nets, key=self.net_priority)
        if self._pairs:
            order = self._pairs_first(order)
        self.cfg.log(1, f"  [ROUTER] {len(order)} nets to route; order: {order}")

        best_plans: Dict[str, RoutePlan] = {}
        best_failures: List[RoutingFailure] = []
        best_score: Optional[Tuple[int, int]] = None
        best_pairs: Dict[str, dict] = {}

        for it in range(self.cfg.ripup_iterations):
            self.occ.release_all()
            self._reserve_access_cells()
            self._block_escape_corridors()
            plans: Dict[str, RoutePlan] = {}
            failures: List[RoutingFailure] = []
            iter_pairs: Dict[str, dict] = {}
            handled: Set[str] = set()

            for net in order:
                if net in handled:
                    continue
                pr = self._pair_by_net.get(net) if self._pairs else None
                if pr is not None and pr["p"] in order and pr["n"] in order:
                    # a differential pair is routed (and re-routed after a
                    # rip-up) as one unit
                    handled.update((pr["p"], pr["n"]))
                    results, iter_pairs[pr["p"]] = self._route_pair(pr)
                    for _nm, plan, fail in results:
                        if plan is not None:
                            plans[_nm] = plan
                        if fail is not None:
                            failures.append(fail)
                    continue
                plan, fail = self.route_net(net)
                if plan is not None:
                    plans[net] = plan
                if fail is not None:
                    failures.append(fail)  # a plan may be PARTIAL and still fail

            done = sum(1 for p in plans.values() if not p.partial)
            self.cfg.log(
                1,
                f"  [ROUTER] iter {it + 1}/{self.cfg.ripup_iterations}: "
                f"{done}/{len(order)} routed, {len(failures)} failed"
                + (f", {len(plans) - done} partial" if len(plans) > done else ""),
            )

            # Score on nets fully connected, then on how few terminals are
            # stranded.  Counting plans alone would let a sweep that routed
            # fewer nets but produced more partials look like an improvement.
            score = (done, -len(failures))
            if best_score is None or score > best_score:
                best_score = score
                best_plans, best_failures = plans, failures
                best_pairs = iter_pairs

            if not failures:
                best_plans, best_failures = plans, failures
                best_pairs = iter_pairs
                break

            # negotiate: make the regions that blocked us expensive, then
            # reorder so the losers get first pick next sweep.
            for f in failures:
                if f.region is None:
                    continue
                c0 = self.to_cell(f.region.xmin, f.region.ymin)
                c1 = self.to_cell(f.region.xmax, f.region.ymax)
                for lname in self.layers:
                    for ix in range(c0[0], c1[0] + 1):
                        for iy in range(c0[1], c1[1] + 1):
                            self.occ.penalise(lname, (ix, iy), 1.0)
            self.occ.bump_history(1.0)
            failed_names = [f.net for f in failures]
            order = failed_names + [n for n in order if n not in failed_names]
            if self._pairs:
                order = self._pairs_first(order)

        if getattr(self.ctx, "bridge_clearances", ()) and not self._strict and not self._wp and not self.cfg.net_rules:
            from mg.glayout_devices import clear_bridge_bends

            self.ctx.metrics["bridge_bends"] = clear_bridge_bends(self.ctx, best_plans)

        # publish onto the context.  clear_routing() wipes failures, so the
        # access-selection failures are re-attached afterwards — otherwise a
        # terminal that could never be reached vanished from the report.
        self.ctx.clear_routing()
        for f in self._access_failures:
            self.ctx.add_failure(f)
        for net, plan in best_plans.items():
            self.ctx.add_route(plan)
            # A partial plan carries real geometry but does not connect every
            # terminal, so it must never be reported as a routed net.
            self.ctx.routed_nets[net].complete = not plan.partial
        for f in best_failures:
            self.ctx.add_failure(f)

        # A net is only "routed" if its committed geometry is actually one
        # connected conductor.  Trusting the search alone let a stranded
        # terminal be reported as success (§82); this closes that gap by
        # construction rather than by hoping the bug does not recur.
        self._confirm_connectivity()
        if self._pairs:
            self._report_pairs(best_plans, best_pairs)
        if self.cfg.shields:
            self._apply_shields()
            self._confirm_connectivity()

        directions = direction_report(self.ctx.segments, self.rules, self.layers, self.cfg.direction_mode)
        self.ctx.metrics["routing_directions"] = directions
        if self._strict and directions["off_axis_segments"]:
            raise RuntimeError("strict routing committed off-axis grid segments")

        cong = CongestionMap(
            self.ctx.design_bbox().inflate(self.cfg.margin),
            cell=max(self.pitch * 4, 2.0),
            capacity=max(4.0, 4 * len(self.layers)),
        )
        for s in self.ctx.segments:
            cong.add_demand(s.x1, s.y1, s.x2, s.y2, 1.0)
        self.ctx.routing_congestion = cong

        if self._nr:
            reports = self.ctx.metrics["net_rules_applied"] = self.net_rules_report()
            for net, rep in reports.items():
                if not all(rep.get("locked_legs", [])) and not any(f.net == net for f in self.ctx.failures):
                    self.ctx.failures.append(RoutingFailure(
                        net=net, cause="ROUTE_WAYPOINT", region=self.ctx.design_bbox(),
                        suggested_action="Check the locked route against the committed wires and vias",
                        detail="Locked segment missing", ref=f"nets.{net}.lock_path",
                    ))
        if self.rule_warnings:
            self.ctx.metrics["net_rule_warnings"] = list(self.rule_warnings)
        routed_now = sorted(n for n, rn in self.ctx.routed_nets.items() if rn.complete)
        return {
            "routed": routed_now,
            "failed": sorted({f.net for f in self.ctx.failures}),
            "iterations_used": it + 1,
        }

    def _confirm_connectivity(self):
        """Downgrade any net whose geometry is not one connected piece."""
        from mg import connectivity as _conn

        uf, shapes = _conn.build_physical_graph(self.ctx)
        clusters: Dict[str, set] = {}
        for sh in shapes:
            if sh.kind == "access" and sh.net:
                clusters.setdefault(sh.net, set()).add(uf.find(sh.uid))
        for net, roots in clusters.items():
            rn = self.ctx.routed_nets.get(net)
            if rn is None or not rn.complete or len(roots) <= 1:
                continue
            rn.complete = False
            self.ctx.add_failure(
                RoutingFailure(
                    net=net,
                    cause="INCOMPLETE_TREE",
                    suggested_action="inspect the access geometry for this net",
                    detail=f"committed geometry forms {len(roots)} disconnected "
                    f"pieces; the net is not fully connected",
                )
            )
            self.cfg.log(
                1,
                f"  [ROUTER] net {net}: geometry is not connected "
                f"({len(roots)} pieces) — reported as unrouted",
            )


def min_area_violations(rules, boxes, eps: float = 1e-6):
    """Metal islands smaller than their layer's minimum-area rule.

    ``boxes`` is ``[(net, layer, xmin, ymin, xmax, ymax), ...]`` in um. Boxes
    of one net on one layer that overlap or share an edge are one polygon; its
    area is the union (overlap counted once). Only layers where
    ``rules.min_area`` is positive are checked, so a PDK whose deck states no
    area rule for a layer reports nothing for it.

    Returns ``[{"net", "layer", "area", "required", "bbox"}]``.
    """
    groups: Dict[Tuple[str, str], list] = {}
    for net, layer, x0, y0, x1, y1 in boxes:
        if not rules.has_layer(layer) or rules.min_area(layer) <= 0.0:
            continue
        groups.setdefault((net, layer), []).append((x0, y0, x1, y1))
    out = []
    for (net, layer), bs in groups.items():
        need = rules.min_area(layer)
        parent = list(range(len(bs)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i, a in enumerate(bs):
            for j in range(i + 1, len(bs)):
                b = bs[j]
                if min(a[2], b[2]) - max(a[0], b[0]) >= -eps and min(a[3], b[3]) - max(a[1], b[1]) >= -eps:
                    parent[find(i)] = find(j)
        comps: Dict[int, list] = {}
        for i, b in enumerate(bs):
            comps.setdefault(find(i), []).append(b)
        for comp in comps.values():
            xs = sorted({v for b in comp for v in (b[0], b[2])})
            ys = sorted({v for b in comp for v in (b[1], b[3])})
            area = 0.0
            for xa, xb in zip(xs, xs[1:]):
                for ya, yb in zip(ys, ys[1:]):
                    if any(
                        b[0] <= xa + eps and b[2] >= xb - eps and b[1] <= ya + eps and b[3] >= yb - eps
                        for b in comp
                    ):
                        area += (xb - xa) * (yb - ya)
            if area < need - eps:
                out.append(
                    {
                        "net": net,
                        "layer": layer,
                        "area": round(area, 6),
                        "required": need,
                        "bbox": (
                            min(b[0] for b in comp),
                            min(b[1] for b in comp),
                            max(b[2] for b in comp),
                            max(b[3] for b in comp),
                        ),
                    }
                )
    return out


def direction_report(segments, rules, layers, mode):
    """Audit committed centerlines. Pin escapes are outside the maze grid."""
    by_layer = {
        layer: dict(
            axis=rules.preferred_direction(layer), horizontal_um=0.0, vertical_um=0.0, off_axis_segments=0
        )
        for layer in layers
    }
    escapes = off_axis = tracks = 0
    escape_um = 0.0
    for s in segments:
        dx, dy = abs(s.x2 - s.x1), abs(s.y2 - s.y1)
        if s.pin_escape:
            escapes += 1
            escape_um += dx + dy
            continue
        if dx + dy < _EPS:
            continue
        tracks += 1
        row = by_layer[s.layer]
        row["horizontal_um"] += dx
        row["vertical_um"] += dy
        if (dy if row["axis"] == "H" else dx) > _EPS:
            row["off_axis_segments"] += 1
            off_axis += 1
    for row in by_layer.values():
        for key in ("horizontal_um", "vertical_um"):
            row[key] = round(row[key], 6)
    return dict(
        mode=mode,
        layers=by_layer,
        grid_segments=tracks,
        off_axis_segments=off_axis,
        pin_escape_segments=escapes,
        pin_escape_um=round(escape_um, 6),
    )


def route_min_area_audit(ctx):
    """Min-area audit of what the router itself drew (segments, via pads,
    same-net notch fills are merged into segments' neighbours). A route island
    that touches same-net device metal on its layer is part of that larger
    polygon, so same-net obstacles on the layer are included. Result is stored
    in ``ctx.metrics['min_area_violations']`` and returned."""
    boxes = []
    for s in ctx.segments:
        b = s.bbox()
        boxes.append((s.net, s.layer, b.xmin, b.ymin, b.xmax, b.ymax))
    for v in ctx.vias:
        b = v.bbox()
        for layer in ctx.rules.layers_traversed(v.lower, v.upper):
            boxes.append((v.net, layer, b.xmin, b.ymin, b.xmax, b.ymax))
    owned = {(bx[0], bx[1]) for bx in boxes}
    for ob in ctx.obstacles:
        if ob.net and (ob.net, ob.layer) in owned:
            b = ob.bbox
            boxes.append((ob.net, ob.layer, b.xmin, b.ymin, b.xmax, b.ymax))
    found = min_area_violations(ctx.rules, boxes)
    ctx.metrics['min_area_violations'] = len(found)
    if found:
        ctx.metrics['min_area_violation_detail'] = found[:20]
    return found


def reinforce_pair(ctx, cfg):
    """Add cross-section on a selected signal track before physical checks."""
    if not cfg.pair_reinforce:
        return
    grid = 2 * ctx.rules.manufacturing_grid()
    changes = []
    for net, layers in cfg.pair_reinforce.items():
        for layer, amount in layers.items():
            width = round(amount / grid) * grid
            segments = [
                s for s in ctx.segments
                if s.net == net and not s.pin_escape and s.layer == layer and s.length() > 2
            ]
            if not segments or not math.isclose(width, amount, rel_tol=0, abs_tol=1e-8):
                raise ValueError(f"Missing routed segment or off-grid increment for {net} on {layer}")
            changes.extend((s, width) for s in segments)
    for segment, extra in changes:
        segment.width += extra


def realize(ctx, component, cfg: Optional[RouterConfig] = None):
    """Stage 2 (§37): turn the committed RoutePlans into real gdsfactory /
    gLayout geometry.  Nothing is drawn that is not in the context, so the
    GDS and the verified model can never drift apart."""
    from glayout import via_stack

    cfg = cfg or RouterConfig()
    rules = ctx.rules
    pdk = ctx.pdk

    for s in ctx.segments:
        hw = s.width / 2.0
        layer = rules.layer_tuple(s.layer)
        if abs(s.y1 - s.y2) < 1e-9:
            x0, x1 = sorted((s.x1, s.x2))
            pts = [[x0 - hw, s.y1 - hw], [x1 + hw, s.y1 - hw], [x1 + hw, s.y1 + hw], [x0 - hw, s.y1 + hw]]
        else:
            y0, y1 = sorted((s.y1, s.y2))
            pts = [[s.x1 - hw, y0 - hw], [s.x1 + hw, y0 - hw], [s.x1 + hw, y1 + hw], [s.x1 - hw, y1 + hw]]
        component.add_polygon(pts, layer=layer)

    for pts, layer in _same_net_notch_fills(ctx, cfg):
        component.add_polygon(pts, layer=layer)

    cache: Dict[Tuple[str, str], object] = {}
    for v in ctx.vias:
        if v.cuts > 1 or getattr(pdk, "explicit_cuts", False) or rules.explicit_stack(v.lower, v.upper):
            _draw_cut_array(component, pdk, rules, v)
            continue
        key = (v.lower, v.upper)
        if key not in cache:
            cache[key] = via_stack(pdk, v.lower, v.upper, centered=True)
        ref = component.add_ref(cache[key])
        ref.move((v.x, v.y))
    cfg.log(
        1, f"  [ROUTER] realized {len(ctx.segments)} segments, {len(ctx.vias)} vias into {component.name}"
    )
    for v in route_min_area_audit(ctx):
        cfg.log(
            1,
            f"  [ROUTER] MIN_AREA {v['layer']} net {v['net']}: "
            f"{v['area']:.4f} < {v['required']} um2 at {v['bbox']}",
        )
    return component


def _draw_cut_array(component, pdk, rules, v):
    """An n-cut via drawn explicitly: a square metal pad on every layer the
    stack passes through and, for each cut layer, a near-square array of cuts
    (PDK cut size and spacing), centred on the via position."""
    h = v.size / 2.0
    metals = rules.layers_traversed(v.lower, v.upper)
    for lname in metals:
        component.add_polygon(
            [[v.x - h, v.y - h], [v.x + h, v.y - h], [v.x + h, v.y + h], [v.x - h, v.y + h]],
            layer=rules.layer_tuple(lname),
        )
    for lo, hi in zip(metals, metals[1:]):
        vi = rules.via_between(lo, hi) or rules.via_between(hi, lo)
        cols, rows, _ = cut_array(vi, v.cuts)
        pitch = vi.cut_width + vi.cut_spacing
        cut_layer = pdk.get_glayer(vi.name)
        placed = 0
        for r in range(rows):
            for c in range(cols):
                if placed >= v.cuts:
                    break
                cx = v.x + (c - (cols - 1) / 2.0) * pitch
                cy = v.y + (r - (rows - 1) / 2.0) * pitch
                w = vi.cut_width / 2.0
                component.add_polygon(
                    [[cx - w, cy - w], [cx + w, cy - w], [cx + w, cy + w], [cx - w, cy + w]], layer=cut_layer
                )
                placed += 1


def _same_net_notch_fills(ctx, cfg):
    """Close sub-spacing gaps between two conductors of the SAME net.

    A pin escape leg and the track that returns to it can end up running
    parallel a fraction of a micron apart. Electrically that is one net and
    perfectly correct, but Magic reports "Metal3 spacing < 0.28um": proximity
    without overlap is a notch no matter who owns the metal (§45).

    Filling the gap is safe precisely because the two shapes are the same
    net — the fill shorts nothing that is not already connected — and it is
    strictly better than nudging the router, which would just move the notch
    somewhere else. Different nets are never bridged; those are real shorts
    and must be reported, not papered over.
    """
    rules = ctx.rules
    out = []
    segs = {}
    for seg in ctx.segments:
        segs.setdefault((seg.layer, seg.net), []).append(seg.bbox())

    # A route is not the only metal a net owns. Power-rail via drops and the
    # device tap metal are registered as net-owned obstacles, never as
    # segments, so a route that stops one track short of a rail drop left a
    # sub-spacing gap that this pass could not even see. That is what both DRC
    # engines reported as "Metal3 spacing < 0.28um" on the inverter, the ring
    # oscillator and the RC filter -- and it was latent rather than new: the
    # gap only opens at some grid alignments, so the historical routing pitch
    # happened to avoid it. Pairing every segment against its own net's other
    # metal closes the whole class instead of the alignments we have seen.
    owned = {}
    for ob in ctx.obstacles:
        if ob.net:
            owned.setdefault((ob.layer, ob.net), []).append(ob.bbox)

    # General routing can now enter lower metals and add pads beside local
    # escape elbows. These pads are conductors too: otherwise a clean route
    # can leave a sub-spacing notch against its own larger via landing.
    via_owned = []
    for via in getattr(ctx, 'vias', ()):
        for layer in rules.layers_traversed(via.lower, via.upper):
            box = via.bbox()
            owned.setdefault((layer, via.net), []).append(box)
            via_owned.append((layer, via.net, box))

    # foreign metal, per layer: a fill must never bridge into another net
    foreign = {}
    for ob in ctx.obstacles:
        foreign.setdefault(ob.layer, []).append((ob.bbox, ob.net))
    for seg in ctx.segments:
        foreign.setdefault(seg.layer, []).append((seg.bbox(), seg.net))

    for layer, net, box in via_owned:
        foreign.setdefault(layer, []).append((box, net))

    def _fill_box(a, b, sp):
        """The slot between a and b if it is a real notch, else None.

        Returns ``(x0, y0, x1, y1, axis)``; ``axis`` is the direction the
        slot is open along ("y" for a gap across x), i.e. the extent that must
        reach the layer's minimum width."""
        if a.overlaps(b):
            return None
        gx = max(a.xmin, b.xmin) - min(a.xmax, b.xmax)
        gy = max(a.ymin, b.ymin) - min(a.ymax, b.ymax)
        oy = min(a.ymax, b.ymax) - max(a.ymin, b.ymin)
        ox = min(a.xmax, b.xmax) - max(a.xmin, b.xmin)
        if 0 < gx < sp and oy > 0:
            return (min(a.xmax, b.xmax), max(a.ymin, b.ymin), max(a.xmin, b.xmin), min(a.ymax, b.ymax), "y")
        if 0 < gy < sp and ox > 0:
            return (max(a.xmin, b.xmin), min(a.ymax, b.ymax), min(a.xmax, b.xmax), max(a.ymin, b.ymin), "x")
        return None

    def _widen(got, a, b, w, same_net):
        """Candidate fills as ``(x0, y0, x1, y1, strict)``.

        The slot itself, unless it is a *corner* slit: two shapes of one net
        that face each other over less than the layer's minimum width ``w``
        (they are nearly diagonal neighbours) across a gap wider than that
        overlap. A bridge of exactly the slot is then a sliver, and any bridge
        that is only as wide as the gap leaves a Z-shaped neck -- both are
        width violations (found in vco_stage_c: 0.16 x 0.02 um of Metal2).
        Measured against the foundry deck, the fix that is clean is a block of
        the minimum width centred on the overlap that reaches ``w`` into each
        of the two shapes, so the junction is as thick as the metal itself.
        Such a block adds more metal than the slot, so it is ``strict``: it
        must also keep the layer spacing from every other net."""
        x0, y0, x1, y1, axis = got
        lo, hi = (y0, y1) if axis == "y" else (x0, x1)
        gap = (x1 - x0) if axis == "y" else (y1 - y0)
        if hi - lo >= w - 1e-9 or gap <= hi - lo:
            return [(x0, y0, x1, y1, False)]
        if _rects_cover(
            BoundingBox(x0, y0, x1, y1),
            [BoundingBox(*(b_.xmin, b_.ymin, b_.xmax, b_.ymax)) for b_ in same_net],
        ):
            # the slit already lies inside this net's own metal: nothing to bridge
            return [(x0, y0, x1, y1, False)]
        c = (lo + hi) / 2.0
        g = rules.manufacturing_grid()

        def out(v0, v1, v2, v3):
            # outward onto the manufacturing grid: an off-grid vertex is an
            # OFFGRID violation of its own
            def fl(v):
                return math.floor(v / g + 1e-9) * g

            def ce(v):
                return math.ceil(v / g - 1e-9) * g

            return (round(fl(v0), 6), round(fl(v1), 6), round(ce(v2), 6), round(ce(v3), 6), True)

        if axis == "y":
            first, second = (a, b) if a.xmax <= b.xmin + 1e-12 else (b, a)
            ea = min(w, first.xmax - first.xmin)
            eb = min(w, second.xmax - second.xmin)
            return [out(x0 - ea, c - w / 2.0, x1 + eb, c + w / 2.0)]
        first, second = (a, b) if a.ymax <= b.ymin + 1e-12 else (b, a)
        ea = min(w, first.ymax - first.ymin)
        eb = min(w, second.ymax - second.ymin)
        return [out(c - w / 2.0, y0 - ea, c + w / 2.0, y1 + eb)]

    def _clear_of_other_nets(layer, net, x0, y0, x1, y1):
        box = BoundingBox(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        for bb, obnet in foreign.get(layer, ()):
            if obnet != net and box.overlaps(bb):
                return False
        return True

    def _spaced_from_other_nets(layer, net, x0, y0, x1, y1, sp):
        box = BoundingBox(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)).inflate(sp - 1e-9)
        return not any(obnet != net and box.overlaps(bb) for bb, obnet in foreign.get(layer, ()))

    # A via landing pad is a conductor like a segment, and it can sit a
    # fraction of a micron from device metal of its own net (the landing grid
    # does not know where the pad's edge is). Pair every via pad with the
    # net's other metal too, otherwise that slit is the one notch nobody
    # looks at: pad against pad, with no segment involved.
    via_pairs = {}
    for layer, net, box in via_owned:
        via_pairs.setdefault((layer, net), []).append(box)

    seen = set()
    for layer, net in set(segs) | set(via_pairs):
        boxes = segs.get((layer, net), [])
        sp = rules.min_spacing(layer)
        lt = rules.layer_tuple(layer)
        same_net = list(boxes) + list(owned.get((layer, net), ()))
        pairs = [(boxes[i], boxes[j], False) for i in range(len(boxes)) for j in range(i + 1, len(boxes))]
        pairs += [(a, b, False) for a in boxes for b in owned.get((layer, net), ())]
        # via pad against the net's other metal: pairs the pass never made
        pairs += [
            (a, b, True)
            for a in via_pairs.get((layer, net), ())
            for b in owned.get((layer, net), ())
            if a is not b
        ]
        for a, b, via_pair in pairs:
            got = _fill_box(a, b, sp)
            if got is None:
                continue
            if via_pair and _rects_cover(BoundingBox(*got[:4]), same_net):
                continue  # already metal: nothing to bridge
            for x0, y0, x1, y1, strict in _widen(got, a, b, rules.min_width(layer), same_net):
                if not _clear_of_other_nets(layer, net, x0, y0, x1, y1):
                    continue  # bridging here would short another net
                if strict and not _spaced_from_other_nets(layer, net, x0, y0, x1, y1, sp):
                    continue  # the larger block would crowd another net
                key = (layer, round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6))
                if (via_pair or strict) and key in seen:
                    break
                seen.add(key)
                out.append(([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], lt))
                break  # one fill closes the slit
    if cfg.same_net_step_fill:
        routed = {}
        for (layer, net), boxes in segs.items():
            routed.setdefault((layer, net), []).extend(boxes)
        for layer, net, box in via_owned:
            routed.setdefault((layer, net), []).append(box)
        out += _same_net_step_fills(ctx, cfg, routed, owned, foreign)
    else:
        # Even without device step fills, a pin escape and a returning
        # route can meet on a sub-width corner. Only consider routed pairs.
        runs = {key: list(boxes) for key, boxes in segs.items() if len(boxes) > 1}
        if runs:
            out += _same_net_step_fills(ctx, cfg, runs, owned, foreign, runs_only=True)
    out += _close_pinholes(rules, out, foreign)
    if out:
        cfg.log(2, f"  [ROUTER] {len(out)} same-net notch(es) filled")
    return out


def _step_candidates(a, b, w):
    """Fill rectangles that square the Z-shaped step of two overlapping boxes.

    ``a`` and ``b`` overlap, each reaching past the other on BOTH axes (a
    diagonal overlap). Their union then has two concave corners, ``hypot(ox,
    oy)`` apart where ``ox, oy`` is the overlap: the only link between the two
    conductors is that small overlap, and a deck that measures width corner to
    corner (foundry m1.1) reports it whenever it is under the minimum width.

    Returns ``(x0, y0, x1, y1)`` candidates, preferred first: the exterior
    corner beside one concave corner (extending each shape to the other's far
    edge), then a minimum-width block against the other. Empty if the boxes
    do not overlap diagonally or the step is already wide enough."""
    e = 1e-9
    L, R = (a, b) if a.xmin < b.xmin else (b, a)
    ox = L.xmax - R.xmin
    if not (L.xmin < R.xmin - e and R.xmin < L.xmax - e and L.xmax < R.xmax - e):
        return []
    if L.ymin > R.ymin + e and L.ymin < R.ymax - e and R.ymax < L.ymax - e:  # L above R
        oy = R.ymax - L.ymin
        fb = (L.xmax, R.ymax, R.xmax, L.ymax)
        fa = (
            (R.xmin - w, L.ymin - w, R.xmin, L.ymin)
            if L.xmin <= R.xmin - w + e and R.ymin <= L.ymin - w + e
            else None
        )
    elif R.ymin > L.ymin + e and R.ymin < L.ymax - e and L.ymax < R.ymax - e:  # L below R
        oy = L.ymax - R.ymin
        fb = (L.xmax, L.ymin, R.xmax, R.ymin)
        fa = (
            (R.xmin - w, L.ymax, R.xmin, L.ymax + w)
            if L.xmin <= R.xmin - w + e and R.ymax >= L.ymax + w - e
            else None
        )
    else:
        return []
    if math.hypot(ox, oy) >= w - e:
        return []
    return [c for c in (fb, fa) if c is not None]


def _same_net_step_fills(ctx, cfg, routed, owned, foreign, *, runs_only=False):
    """Square every Z-shaped step a routed shape makes against its own net.

    The gap pass above only sees conductors that do NOT overlap. A via pad or
    a wire end that overlaps same-net metal by less than the layer's minimum
    width on a corner leaves a neck instead of a gap (``match_cascode_12mos``:
    a 0.43 um pad under the net's own bus, overlapping it 0.06 x 0.08 um).

    A fill is added only if it (1) overlaps no other net's metal, (2) keeps
    the layer's spacing from every other net, (3) opens no sub-spacing gap to
    the net's own other metal and (4) leaves no step of its own. The first
    candidate satisfying all four is drawn; if none does the step is reported
    and left as it is -- never papered over."""
    rules = ctx.rules
    g = rules.manufacturing_grid()
    out = []
    names = {}
    for layer in {metal_name for metal_name, _ in routed}:
        names[layer] = rules.layer_tuple(layer)

    def grid(c):
        def fl(v):
            return round(math.floor(v / g + 1e-9) * g, 6)

        def ce(v):
            return round(math.ceil(v / g - 1e-9) * g, 6)

        return BoundingBox(fl(c[0]), fl(c[1]), ce(c[2]), ce(c[3]))

    def dist(p, q):
        dx = max(p.xmin - q.xmax, q.xmin - p.xmax, 0.0)
        dy = max(p.ymin - q.ymax, q.ymin - p.ymax, 0.0)
        return math.hypot(dx, dy)

    for (layer, net), rboxes in routed.items():
        sp, w = rules.min_spacing(layer), rules.min_width(layer)
        lt = names[layer]
        mine = list(owned.get((layer, net), ())) + list(rboxes)
        other = [bb for bb, n in foreign.get(layer, ()) if n != net]
        done = set()
        for _round in range(3):
            changed = False
            for a in list(rboxes):
                for b in list(rboxes if runs_only else mine):
                    if a is b or not a.overlaps(b) or (id(b), id(a)) in done:
                        continue
                    if runs_only and (id(a), id(b)) in done:
                        continue
                    done.add((id(a), id(b)))
                    cands = _step_candidates(a, b, w)
                    if not cands:
                        continue
                    if any(_rects_cover(BoundingBox(*c), mine) for c in cands):
                        continue  # a corner is already this net's metal: no step
                    if runs_only:
                        # Cover just the overlap and one minimum width in
                        # each direction. Do not fill a long bus to its far end.
                        x, y = max(a.xmin, b.xmin), max(a.ymin, b.ymin)
                        u, v = min(a.xmax, b.xmax), min(a.ymax, b.ymax)
                        cands = [(x - w, y - w, u + w, v + w)]
                    for c in cands:
                        f = grid(c)
                        if any(f.overlaps(o) for o in other):
                            continue
                        if any(f.inflate(sp - 1e-9).overlaps(o) for o in other):
                            continue
                        if any(0 < dist(f, m) < sp - 1e-9 and not f.overlaps(m) for m in mine):
                            continue
                        if any(_step_candidates(f, m, w) for m in mine if f.overlaps(m)):
                            continue
                        out.append(
                            ([[f.xmin, f.ymin], [f.xmax, f.ymin], [f.xmax, f.ymax], [f.xmin, f.ymax]], lt)
                        )
                        mine.append(f)
                        rboxes.append(f)
                        changed = True
                        break
                    else:
                        cfg.log(
                            1,
                            f"  [ROUTER] STEP_UNFILLED {layer} net {net}: "
                            f"{a} / {b} overlap by less than the minimum width "
                            f"and no legal same-net fill exists",
                        )
            if not changed:
                break
    return out


def _close_pinholes(rules, fills, foreign):
    """Fill the sub-spacing square left where two perpendicular fills meet.

    A via pad beside a strap and a bar gets one fill per slit; the two slits
    meet at a corner, and the square between them (a few hundredths of a
    micron on a side) stays open, a closed hole in the metal that the deck
    reports as a spacing violation. Such a hole is bounded on all four sides
    by metal of one net, so closing it is as safe as the fills themselves; it
    is only done when the square is empty on that layer and smaller than the
    layer's minimum spacing in both directions."""
    boxes = {}
    for pts, lt in fills:
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        boxes.setdefault(tuple(lt), []).append((min(xs), min(ys), max(xs), max(ys)))
    names = {rules.layer_tuple(n): n for n in foreign}
    added = []
    for lt, bs in boxes.items():
        layer = names.get(lt)
        if layer is None:
            continue
        sp = rules.min_spacing(layer)
        occupied = [bb for bb, _ in foreign.get(layer, ())]
        occupied += [BoundingBox(*b) for b in bs]
        eps = 1e-6
        for i, f in enumerate(bs):
            for g in bs[i + 1 :]:
                # corner contact only: they touch at one point and overlap nowhere
                for fx, fy in ((f, g), (g, f)):
                    # square = x-range of fx by y-range of fy
                    cand = (fx[0], fy[1], fx[2], fy[3])
                    cw, ch = cand[2] - cand[0], cand[3] - cand[1]
                    if not (eps < cw < sp and eps < ch < sp):
                        continue
                    box = BoundingBox(*cand)
                    # it must share an edge with each of the two fills
                    if not (_edge_shared(cand, fx) and _edge_shared(cand, fy)):
                        continue
                    if any(box.overlaps(o) for o in occupied):
                        continue
                    key = (lt, tuple(round(v, 6) for v in cand))
                    if key in {a[2] for a in added}:
                        continue
                    added.append(
                        (
                            [[cand[0], cand[1]], [cand[2], cand[1]], [cand[2], cand[3]], [cand[0], cand[3]]],
                            lt,
                            key,
                        )
                    )
    return [(pts, lt) for pts, lt, _ in added]


def _edge_shared(a, b, eps=1e-6):
    """Do two boxes touch along a segment of positive length?"""
    ox = min(a[2], b[2]) - max(a[0], b[0])
    oy = min(a[3], b[3]) - max(a[1], b[1])
    return ((abs(a[2] - b[0]) < eps or abs(b[2] - a[0]) < eps) and oy > eps) or (
        (abs(a[3] - b[1]) < eps or abs(b[3] - a[1]) < eps) and ox > eps
    )
