"""Compare per-net signal topologies after all device and power masks exist.

Keep the original device access, pin positions and reserved routes as obstacles.
Costs are estimates. Only the checked GDS and PEX establish the final result. Coordinates are integer nanometres.
"""

from collections import defaultdict
from dataclasses import dataclass

import klayout.db as db


@dataclass(frozen=True)
class Link:
    """Horizontal M2 and vertical M3 segments, with cuts at transitions."""

    wires: tuple
    cuts: frozenset

    @property
    def length(self):
        return sum(abs(x - u) + abs(y - v) for _, x, y, u, v in self.wires)


def _link(points, axis, bend):
    """Join two points and an optional fixed top pin with no unused ends."""
    branches = defaultdict(list)
    for level, x, y in points:
        along, offset = (x, y) if axis == 2 else (y, x)
        branches[along].append((offset, level))
    wires = []
    cuts = set()

    def xy(along, offset):
        return (along, offset) if axis == 2 else (offset, along)

    if len(branches) > 1:
        wires.append((axis, *xy(min(branches), bend), *xy(max(branches), bend)))
    for along, ends in branches.items():
        offsets = [t for t, _ in ends]
        connected = len(branches) > 1
        if connected:
            offsets.append(bend)
        start, stop = min(offsets), max(offsets)
        if start != stop:
            wires.append((5 - axis, *xy(along, start), *xy(along, stop)))
            if connected:
                cuts.add(xy(along, bend))
            cuts.update(xy(along, t) for t, level in ends if level == axis)
        elif (connected and any(level != axis for _, level in ends)) or len(set(ends)) > 1:
            cuts.add(xy(along, start))
    return Link(tuple(wires), frozenset(cuts))


def candidates(points, old_wires, pitch=1150, *, adaptive=False):
    """Straight line, either elbow, centre bends, then known legal row gaps."""
    options = set()
    for axis, index in ((2, 1), (3, 0)):
        coords = [p[1 + index] for p in points]
        bends = set(coords)
        bends.add(round((min(coords) + max(coords)) / 10) * 5)
        bends.update(r["start_nm"][index] for r in old_wires if r["layer"] == axis)
        # Include flanking tracks, useful when an elbow hits a via pad.
        for edge in (min(coords), max(coords)):
            bends.update((edge - pitch, edge + pitch))
        if adaptive:
            # A via landing can block the centre of a free channel. Sample
            # both edges and the midpoint of each gap on the 5 nm grid.
            tracks = sorted(bends)
            for low, high in zip(tracks, tracks[1:]):
                if high - low >= 2 * pitch:
                    bends.update((low + pitch, high - pitch, (low + high) // 10 * 5))
        for value in sorted(bends):
            options.add(_link(points, axis, value))
    return sorted(options, key=lambda p: (p.length, len(p.cuts), p.wires, sorted(p.cuts)))


def _cuts_clear(cuts, pitch=820):
    """Check minimum cut pitch using neighboring bins, including across zero."""
    seen = {}
    for x, y in cuts:
        i, j = x // pitch, y // pitch
        for u in range(i - 1, i + 2):
            for v in range(j - 1, j + 2):
                other = seen.get((u, v))
                if other and max(abs(x - other[0]), abs(y - other[1])) < pitch:
                    return False
        # Two distinct cuts in the same bin would already have failed.
        seen[i, j] = (x, y)
    return True


def _open(path, blocked):
    if not _cuts_clear(path.cuts):
        return False
    for level, x, y, u, v in path.wires:
        if not (db.Region(db.Box(x, y, u, v).enlarged(230)) & blocked[level]).is_empty():
            return False
    for x, y in path.cuts:
        for level in (2, 3):
            if not (db.Region(db.Box(x - 230, y - 230, x + 230, y + 230)) & blocked[level]).is_empty():
                return False
    return True


def method(path):
    """Distinguish a shared horizontal bus from a vertical spine."""
    if not path.wires:
        return "via"
    if len(path.wires) == 1:
        return "straight"
    if len(path.wires) == 2:
        return "elbow"
    return "horizontal_bus" if path.wires[0][0] == 2 else "vertical_spine"


def _channels(a):
    return getattr(a, "column_slots", None) or getattr(a, "floorplan", {}).get("channels", ())


def _slot_bounds(channels, net):
    """Intersection of the permitted sides for a replacement horizontal bus."""
    lo, hi = -float("inf"), float("inf")
    for channel in channels:
        if net not in channel.get("tracks_nm", {}):
            continue
        side = channel.get("track_sides", {}).get(net, channel.get("slot_side"))
        if side == "above":
            lo = max(lo, channel["unit_y_nm"][1] + 230)
        if side == "below":
            hi = min(hi, channel["unit_y_nm"][0] - 230)
    return lo, hi


def _direct_gap(channels, net):
    """A private two-contact link may cross the gap without a shared slot."""
    rows = [ch for ch in channels if ch.get("slot_side") and net in ch["tracks_nm"]]
    if len(rows) != 2 or rows[0]["polarity"] != rows[1]["polarity"]:
        return None
    lower, upper = sorted(rows, key=lambda ch: ch["unit_y_nm"][0])
    return lower["unit_y_nm"][1] + 230, upper["unit_y_nm"][0] - 230


def _replace(a, net, points, old, *, adaptive=False):
    # Device launches on M1 retain their existing pads and via arrays.
    anchors = {(x, y) for _, x, y in points}
    if set(a.launches[net]) - anchors:
        return None
    if any(level == 1 and (x, y) not in a.launches[net] for level, x, y in points):
        return None
    if any(level > 3 for level, _, _ in points) or any(r["layer"] not in (2, 3) for r in old):
        return None
    ends = [(max(2, level), x, y) for level, x, y in points]
    if net in a.pins:
        center = a.pins[net][2].center()
        ends.append((3, center.x, center.y))
    before = sum(a.length[net].values())
    # Count only removable cuts. Never discard redundant device contacts.
    cuts = a.signal_cuts[net]
    if any(pair for _, _, pair in cuts):
        return None
    original = Link(
        tuple((w["layer"], *w["start_nm"], *w["end_nm"]) for w in old),
        frozenset((x, y) for x, y, _ in cuts),
    )
    if not before or original.length != before or len(cuts) != len(original.cuts):
        return None
    # A pre-routed passive bank owns its own internal wiring. Never rip
    # up part of a tile or a wide/redundant conductor.
    if len(a.signal_shapes[net]) != len(old) + 3 * len(cuts):
        return None
    if any(
        min(shape.bbox().width(), shape.bbox().height()) != 460
        for level, shape in a.signal_shapes[net]
        if level and shape.is_valid()
    ):
        return None
    lo, hi = _slot_bounds(_channels(a), net)
    gap = _direct_gap(_channels(a), net) if len(ends) == 2 and net not in a.pins else None
    options = [
        p
        for p in candidates(ends, old, adaptive=adaptive)
        if p.length <= before
        and p != original
        and all(
            lo <= y <= hi or (gap and gap[0] <= y <= gap[1]) for layer, _, y, _, _ in p.wires if layer == 2
        )
    ]
    if not options:
        return None
    obsolete = a.signal_shapes[net]
    if not obsolete or any(not s.is_valid() for _, s in obsolete):
        return None
    blocked = {}
    for level in (2, 3):
        layer = a.layout.layer(*a.t.metals[level])
        existing = db.Region(a.cell.shapes(layer))
        owned = db.Region()
        for k, shape in obsolete:
            if k == level:
                owned.insert(shape.bbox())
        if level == 2:
            for pad in a.launches[net].values():
                owned.insert(pad)
        if level == 3 and net in a.pins:
            owned.insert(a.pins[net][2])
        for k, x, y in points:
            if level == k:
                for polygon in existing.merged().each():
                    if polygon.inside(db.Point(x, y)):
                        owned.insert(polygon)
        blocked[level] = (existing - owned).sized(350)
    # GF MIM.1 needs a larger keepout than ordinary metal. Allow the
    # existing terminal launch but never thread a new wire under the plate.
    if a.t.mim_m2m3_plate:
        plate = db.Region(a.cell.shapes(a.layout.layer(*a.t.mim_m2m3_plate)))
        if not plate.is_empty():
            bottom = db.Region(a.cell.shapes(a.layout.layer(*a.t.metals[2]))).merged()
            blocked[2] += bottom.interacting(plate).sized(1200)
    neighbors = {level: mask.sized(500) for level, mask in blocked.items()}
    model = a.t.route_model
    base = model.estimate(original, neighbors)
    best = base.cost(base)
    selected = None
    winner = base
    choices = []
    for path in options:
        if not _open(path, blocked):
            continue
        estimate = model.estimate(path, neighbors)
        cost = estimate.cost(base)
        # Never expand a route's bounding box area or increase both R and C.
        eligible = estimate.bbox_um2 <= base.bbox_um2 and (
            estimate.r_ohm <= base.r_ohm or estimate.c_ff <= base.c_ff
        )
        choices.append(
            dict(
                method=method(path),
                cost=round(cost, 6),
                cuts=len(path.cuts),
                eligible=eligible,
                length_nm=path.length,
                **estimate.report(),
            )
        )
        if eligible and cost < best - 1e-9:
            best, selected, winner = cost, path, estimate
    a.route_choices[net] = dict(
        method=method(selected) if selected else "retained",
        baseline=base.report(),
        selected=winner.report(),
        baseline_cost=round(base.cost(base), 6),
        selected_cost=round(best, 6),
        evaluated=len(options),
        legal=len(choices),
        alternatives=sorted(choices, key=lambda c: c["cost"])[:5],
    )
    if selected is None:
        return None
    for _, shape in obsolete:
        shape.delete()
    obsolete.clear()
    a.vias[net] -= len(cuts)
    cuts.clear()
    a.routes[:] = [r for r in a.routes if r["net"] != net]
    a.length[net].clear()
    for k, x, y, u, v in selected.wires:
        a.wire(net, k, x, y, u if k == 2 else v)
    for x, y in sorted(selected.cuts):
        a.join(net, 2, x, y, single=True)
    return selected


def shorten(a, pairs, *, adaptive=False):
    a.route_choices = {}
    terminals = defaultdict(list)
    protected = {pair[key] for pair in pairs for key in ("p", "n")}
    protected.update(net for net, (_, use, _) in a.pins.items() if use != "SIGNAL")
    protected.update(r["net"] for r in a.rings)
    for uid, n, level, x, y in a.terminals:
        if uid != n:
            terminals[n].append((level, x, y))
        if uid.endswith((".B", ".BN", ".rail_feed")):
            protected.add(n)
    wires = defaultdict(list)
    for r in a.routes:
        wires[r["net"]].append(r)
    stats = {}
    for net, pins in terminals.items():
        before = sum(a.length.get(net, {}).values())
        mode = "shared" if len(pins) > 2 else "pin"
        if net in protected:
            mode = "protected"
        elif len(pins) == 2 or (
            len(pins) > 2
            and getattr(a, "floorplan", {}).get("fitted_spines")
            and all(k == 1 for k, _, _ in pins)
        ):
            if len(pins) == 2 and pins[0] == pins[1] and not before:
                mode = "shared_diffusion"
            else:
                link = _replace(a, net, pins, wires[net], adaptive=adaptive)
                if link is not None:
                    mode = "direct" if len(pins) == 2 else "shared"
                    plan = getattr(a, "floorplan", {})
                    buses = {y for layer, _, y, _, _ in link.wires if layer == 2}
                    for channel in _channels(a):
                        tracks = channel.get("tracks_nm", {})
                        if net in tracks and tracks[net] not in buses:
                            if buses and channel.get("slot_side") and (len(pins) > 2 or net in a.pins):
                                tracks[net] = min(buses, key=lambda y: (abs(tracks[net] - y), y))
                            else:
                                tracks.pop(net)
                                channel.get("track_sides", {}).pop(net, None)
                    verticals = {x for level, x, _, _, _ in link.wires if level == 3}
                    for mapping in plan.get("spines_nm", {}).values():
                        if mapping.get(net) not in verticals:
                            mapping.pop(net, None)
                    plan.get("bridges_nm", {}).pop(net, None)
                else:
                    mode = "existing" if len(pins) == 2 else "shared"
        stats[net] = dict(
            terminals=len(pins), kind=mode, before_nm=before, after_nm=sum(a.length.get(net, {}).values())
        )
    return stats
