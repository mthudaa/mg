"""Fixed-slot routing with directional track candidates and negotiated maze escape.

All moves use GridRouter's PDK occupancy, access, via and commitment checks.
The planner can change the routing tree, never the device placement.
"""

from collections import Counter
from copy import copy
from itertools import product
from math import ceil

from mg.route_cost import Estimate
from mg.router import GridRouter


def _walk(start, target, legs):
    """Expand a template into adjacent grid nodes. Skip zero-length legs."""
    point = list(start)
    path = [start]

    def step(axis, end):
        stride = 1 if end > point[axis] else -1
        while point[axis] != end:
            point[axis] += stride
            path.append(tuple(point))

    for axis, end, layer in legs:
        if point[axis] != end:
            step(2, layer)
            step(axis, end)
    step(2, target[2])
    return path


def candidates(start, target, axes):
    """Straight, H-V, V-H and split-track alternatives on all usable layer pairs."""
    x, y, _ = start
    u, v, _ = target
    if (x, y) == (u, v):
        yield 'stack', _walk(start, target, ())
        return
    horizontal = [z for z, h in enumerate(axes) if h]
    vertical = [z for z, h in enumerate(axes) if not h]
    if y == v:
        for h in horizontal:
            yield 'H', _walk(start, target, [(0, u, h)])
    if x == u:
        for z in vertical:
            yield 'V', _walk(start, target, [(1, v, z)])
    for h, z in product(horizontal, vertical):
        if x != u and y != v:
            yield 'HV', _walk(start, target, [(0, u, h), (1, v, z)])
            yield 'VH', _walk(start, target, [(1, v, z), (0, u, h)])
        if y != v:
            for mid in sorted({(x + u) // 2, min(x, u) - 1, max(x, u) + 1} - {x, u}):
                yield 'HVH', _walk(start, target, [(0, mid, h), (1, v, z), (0, u, h)])
        if x != u:
            for mid in sorted({(y + v) // 2, min(y, v) - 1, max(y, v) + 1} - {y, v}):
                yield 'VHV', _walk(start, target, [(1, mid, z), (0, u, h), (1, v, z)])


class AdaptiveHVRouter(GridRouter):
    """Vote for each new branch against the actual occupied tracks."""

    def __init__(self, ctx, config, *, trial=0, avoid=None):
        from mg.unified_layout import ADAPTERS

        if config.direction_mode != 'strict':
            raise ValueError('Adaptive H-V requires strict PDK directions')
        self.trial = trial
        self.avoid = avoid or {}
        super().__init__(ctx, config)
        self.model = ADAPTERS[ctx.profile.name].route_model
        self.coefficients = []
        for layer, horizontal in zip(self.layers, self._horizontal):
            # M2/M3 deck values are direction proxies where upper-layer data
            # are unavailable. Never report these estimates as extracted RC.
            sheet, area, fringe = self.model.m2 if horizontal else self.model.m3
            sheet = ctx.profile.layer_map.get(layer, {}).get('sheet_ohm_sq', sheet / 1000)
            self.coefficients.append((sheet, area, fringe))
        self._cuts_by_cell = {}
        for ch in self._chosen_access.values():
            ap = ch.ap
            escape = self._escape_layer(ap)
            if ch.legal and escape != ap.layer:
                source = (self.rules.snap(ap.x), self.rules.snap(ap.y), ap.layer, escape)
                ix, iy = self.to_cell(*source[:2])
                reach = max(
                    (
                        cut.cut_width + cut.cut_spacing
                        for cut in self.rules.via_stack_between(ap.layer, escape)
                    ),
                    default=0,
                )
                reach += self.cfg.drc_margin_grids * self.rules.manufacturing_grid()
                radius = ceil(reach / self.pitch + 0.5)
                for dx, dy in product(range(-radius, radius + 1), repeat=2):
                    self._cuts_by_cell.setdefault((ix + dx, iy + dy), []).append(source)

    def _obstacle_cells(self, obstacle, inflated, spacing):
        lo, hi = super()._obstacle_cells(obstacle, inflated, spacing)
        if self.cfg.passive_escape_um is None or obstacle.kind != "device_geometry":
            return lo, hi
        device = self.ctx.devices.get(obstacle.owner)
        if not device or device.kind != "cap":
            return lo, hi
        # A vertical wire never sweeps sideways between grid points. Keep
        # the conservative rounding along the track, but check perpendicular
        # clearance against the full pad / conductor footprint. Rounding both
        # axes can wall in a legal via between two facing capacitor ports.
        layer = obstacle.layer
        axis = 1 if self._horizontal[self.li[layer]] else 0
        bounds = obstacle.bbox.inflate(spacing + self._cell_half_extent(layer))
        lower = (bounds.xmin, bounds.ymin)[axis]
        upper = (bounds.xmax, bounds.ymax)[axis]
        first, last = list(lo), list(hi)
        while first[axis] <= last[axis] and self.to_xy(*first)[axis] < lower:
            first[axis] += 1
        while first[axis] <= last[axis] and self.to_xy(*last)[axis] > upper:
            last[axis] -= 1
        return tuple(first), tuple(last)

    def _reserve_access_cells(self):
        super()._reserve_access_cells()
        # A signal routed first must not cross a later terminal's lower
        # via pad. Re-claim every intermediate landing on each rip-up.
        for ch in self._chosen_access.values():
            if ch.legal:
                cell = self.escape_cell(ch)
                for layer in self.rules.layers_traversed(self._escape_layer(ch.ap), self.cfg.access_layer):
                    if layer in self.li and layer != self.cfg.access_layer:
                        self.occ.claim(layer, cell, ch.net)

    def _rank_landings(self, ap, candidates):
        """Leave a passive on its local metal before entering a trunk.

        A legal via pad just inside a MIM/MOM can be surrounded by the
        plate on every usable grid track. Prefer an external turn with
        room for a via on the next layer. Keep all ordinary candidates
        and run the same mask and cut checks on every proposed escape.
        """
        dev = self.ctx.devices.get(ap.instance)
        box = self.ctx.device_bboxes.get(ap.instance)
        if (
            not self.cfg.adaptive_access
            or not box
            or not dev
            or dev.kind != "cap"
            or self.ctx.profile.name == "gf180mcuD"
            or self.trial == 1
        ):
            super()._rank_landings(ap, candidates)
            self._avoid_failed(ap, candidates)
            return

        # A pitch-wide setback at each edge can consume both usable
        # tracks between facing plates. This is only a ranking preference.
        # Via, metal and cut spacing continue to use the full PDK rules.
        threshold = self.cfg.passive_escape_um
        if threshold is None:
            threshold = 0.60 if self.ctx.profile.name == "sky130A" else self.pitch

        def rank(item):
            gx, gy = self.to_xy(*item[-1])
            gap = max(box.xmin - gx, gx - box.xmax, box.ymin - gy, gy - box.ymax)
            travel = abs(gx - ap.x) + abs(gy - ap.y)
            # Prefer a private column for opposite-facing capacitor pins.
            return (gap < threshold, gap < 0, round(travel, 5), item)

        candidates.sort(key=rank)
        self._avoid_failed(ap, candidates)

    def _rank_ports(self, key, ports, cx, cy):
        ordered = super()._rank_ports(key, ports, cx, cy)
        previous = self.avoid.get(key)
        if self.trial == 2 and previous:
            # A different side of the same terminal may lead to an open
            # channel even when every nearby track is blocked.
            def near_previous(ap):
                x, y = self.to_cell(ap.x, ap.y)
                return min(max(abs(x - u), abs(y - v)) for u, v in previous) < 3

            ordered.sort(key=near_previous)
        return ordered

    def _avoid_failed(self, ap, candidates):
        # A legal pad may still be surrounded by other conductors. Shift
        # the landing, never the terminal, and keep the first site as fallback.
        if ap.instance not in self.ctx.devices:
            return
        group = getattr(ap, "access_group", "")
        terminal = f"{ap.terminal}@{group}" if group else ap.terminal
        previous = self.avoid.get((ap.instance, terminal))
        if previous:

            def penalty(candidate):
                x, y = candidate[-1]
                if self.trial == 2:
                    return min(max(abs(x - u), abs(y - v)) for u, v in previous) < 2
                return (x, y) in previous

            candidates.sort(key=penalty)

    def _via_is_legal(self, net, ix, iy, lower, upper):
        # Restrict the existing cut check to the geometrically relevant sites.
        self._source_cut_vias = self._cuts_by_cell.get((ix, iy), ())
        return super()._via_is_legal(net, ix, iy, lower, upper)

    def _legal(self, net, path):
        allowed = self._allowed.get(net)
        prev = path[0]
        for x, y, z in path:
            if not self.in_bounds(x, y) or (allowed is not None and z not in allowed):
                return False
            layer = self.layers[z]
            if self._blocked(net, layer, (x, y)):
                return False
            if prev[2] != z and not self._via_is_legal(net, x, y, self.layers[prev[2]], layer):
                return False
            prev = x, y, z
        return True

    def _estimate(self, path, width):
        r = c = nearby = 0.0
        xs, ys, _ = zip(*path)
        for a, (x, y, z) in zip(path, path[1:]):
            if a[2] != z:
                r += self.model.via / 1000
                continue
            layer = self.layers[z]
            sheet, area, fringe = self.coefficients[z]
            w = max(width, self.rules.min_width(layer))
            r += sheet * self.pitch / w
            c += (w * area + 2 * fringe) * self.pitch / 1000
            dx, dy = (0, 1) if self._horizontal[z] else (1, 0)
            nearby += sum(
                self.occ.owner(layer, (x + sign * dx, y + sign * dy)) is not None for sign in (-1, 1)
            )
            nearby += self.occ.cost_of(layer, (x, y), self.cfg)
        bbox = ((max(xs) - min(xs)) * self.pitch + width) * ((max(ys) - min(ys)) * self.pitch + width)
        return Estimate(r, c, bbox, nearby * self.pitch * width)

    def _search(self, net, sources, targets, target_list):
        # Maintain every explicit waypoint, per-net allowed layer and detour
        # limit. Only shorten the heuristic guide, never the accepted targets.
        self._decision = ('maze', 0)
        if not sources or not targets or self.cfg.max_detour_ratio is not None:
            return super()._search(net, sources, targets, target_list)
        start = sources[0]

        def rank(t):
            return abs(start[0] - t[0]) + abs(start[1] - t[1]), abs(start[2] - t[2]), t

        closest = sorted(targets, key=rank)
        if len(sources) == 1:
            # Also consider a projection onto an already-connected long bus.
            anchors = list(
                dict.fromkeys(
                    [closest[0]]
                    + [
                        t
                        for i in (0, 1)
                        for t in [next((p for p in closest if p[i] == start[i]), None)]
                        if t is not None and rank(t)[0] <= rank(closest[0])[0] + 4
                    ]
                )
            )
            width = self.width_for(net)
            choices = []
            for t in anchors:
                for kind, path in candidates(start, t, self._horizontal):
                    if self._legal(net, path):
                        choices.append((kind, path, self._estimate(path, width)))
            if choices:
                reference = choices[0][2]
                kind, path, _ = min(choices, key=lambda item: item[2].cost(reference))
                self._decision = (kind, len(choices))
                return path, 'OK'
        return super()._search(net, sources, targets, closest[:4])

    def _heuristic(self, node, targets_xy):
        # Weighted A* is a fallback for blocked templates, not an optimality proof.
        return 1.6 * super()._heuristic(node, targets_xy)

    def _commit_path(self, plan, net, path, width):
        super()._commit_path(plan, net, path, width)
        kind, count = getattr(self, '_decision', ('constrained', 0))
        plan.route_choices.append((kind, count))
        self._decision = ('constrained', 0)

    def run(self):
        """Retry trapped terminals on the same grid before drawing any route."""
        initial = dict(self.ctx.metrics)
        outcome = self._run_once()
        attempts = [dict(failed=outcome["failed"], routed=len(outcome["routed"]))]
        selected = 0
        if outcome["failed"] and self.cfg.adaptive_trials > 1:
            best = _score(self.ctx, outcome)
            avoid = {}
            router = self
            for trial in range(1, self.cfg.adaptive_trials):
                failed = set(router.ctx.unresolved_nets)
                for key, access in router._chosen_access.items():
                    if access.net in failed and access.legal:
                        avoid.setdefault(key, set()).add(router.escape_cell(access))
                ctx = copy(self.ctx)
                ctx.metrics = dict(initial)
                for name in _ROUTING_STATE:
                    setattr(ctx, name, copy(getattr(ctx, name)))
                ctx.clear_routing()
                router = AdaptiveHVRouter(ctx, self.cfg, trial=trial, avoid=avoid)
                trial_result = router._run_once()
                score = _score(ctx, trial_result)
                attempts.append(dict(failed=trial_result["failed"], routed=len(trial_result["routed"])))
                if score < best:
                    best, selected, outcome = score, trial, trial_result
                    for name in (*_ROUTING_STATE, "metrics", "routing_congestion"):
                        setattr(self.ctx, name, getattr(ctx, name))
                if not any(best):
                    break
        self.ctx.metrics["access_trials"] = dict(selected=selected, attempts=attempts)
        return outcome

    def _run_once(self):
        outcome = super().run()
        # Collect from the winning sweep only, excluding rejected trials.
        choices = {}
        for net, route in self.ctx.routed_nets.items():
            votes = [v for plan in route.plans for v in plan.route_choices]
            choices[net] = dict(
                methods=dict(Counter(k for k, _ in votes)),
                legal_candidates=sum(n for _, n in votes),
                complete=route.complete,
            )
        self.ctx.metrics['route_choices'] = choices
        self.ctx.metrics['routing_style'] = 'adaptive_hv'
        return outcome


_ROUTING_STATE = ("routed_nets", "segments", "vias", "unresolved_nets", "failures", "conflicts")


def _score(ctx, result):
    """Reject a shortcut that trades an open for a short or a spacing fault."""
    from mg.connectivity import verify

    probe = copy(ctx)
    probe.drc_violations = []
    probe.lvs_violations = []
    checks = verify(probe)
    return (
        checks["shorts"] + checks["anonymous"],
        checks["drc"],
        checks["opens"] + checks["missing_access"],
        len(result["failed"]),
    )


def cell_placement(hints):
    """Fixed and automatic compact placements share whole-device masks."""
    return isinstance(hints, dict) and bool(hints.get("fixed") or hints.get("placement_style") == "compact")


def manual_hints(hints):
    """A fixed slot selects manual routing, not Unified's automatic floorplan."""
    if isinstance(hints, dict) and hints.get("placement_style") == "compact":
        if hints.get("routing_style", "adaptive_hv") != "adaptive_hv":
            raise ValueError("Compact cell placement requires adaptive_hv routing")
        # A supplied coordinate always wins. Never fill in user-defined
        # partial placements by replacing them with a new automatic plan.
        skip = {"routing_style", "placement_style"} if hints.get("fixed") else {"routing_style"}
        return {k: v for k, v in hints.items() if k not in skip}
    if not isinstance(hints, dict) or not hints.get('fixed'):
        return hints
    if hints.get('routing_style') not in (None, 'adaptive_hv', 'hybrid', 'unified'):
        return hints
    if hints.get('placement_style') not in (None, 'hybrid'):
        return hints
    return {k: v for k, v in hints.items() if k not in ('routing_style', 'placement_style')}


def check_anchors(ctx, fixed):
    """Compare slot origins, not the lower-left of the padded transistor."""
    for name, point in fixed.items():
        p = ctx.placements.get(name)
        if p is None or any(abs(getattr(p, k) - point[k]) > 1e-8 for k in ('x', 'y')):
            raise ValueError(f'Fixed slot {name} moved during placement or routing')
    if ctx.metrics.get('hint_overlaps'):
        raise ValueError(f"Fixed slots overlap: {ctx.metrics['hint_overlaps'][:5]}")
    ctx.metrics['fixed_slots_um'] = {n: [ctx.placements[n].x, ctx.placements[n].y] for n in fixed}


def fixed_frame(profile, placement, macro, isolation):
    """Keep absolute slots in the input coordinate system on every API."""
    hints = getattr(placement, "hints", placement)
    if macro is not None or not cell_placement(hints):
        return macro, isolation
    # Do not force a blanket deep well or translate the user's frame.
    return {"enabled": False}, isolation
