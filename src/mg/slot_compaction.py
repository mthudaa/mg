"""Remove empty horizontal strips from the final Hybrid MOS routing.

All measurements use nm. A cut translates the complete upper part rigidly.
Only straight M3 wires may cross the cut, so the selected routes keep every
bend, launch, via and terminal. Apply the accumulated shifts only once.
"""

from bisect import bisect_right
from itertools import accumulate, pairwise

import klayout.db as db


GRID = 20
CLEARANCE = 1040  # 1500 nm facing-track pitch minus two 230 nm half-widths
MAX_STEPS = 64


def _gaps(rings, gate_guard):
    """Do not split a reflected centroid, close a well seam or move a rail."""
    for lower, upper in pairwise(sorted(rings, key=lambda r: r["bounds_nm"][1])):
        lo = lower["bounds_nm"][3]
        hi = upper["bounds_nm"][1]
        active_gap = upper["device_bounds_nm"][1] - lower["device_bounds_nm"][3]
        spare = min(hi - lo - 2000, active_gap - 2 * gate_guard - 2000)
        if lower["polarity"] == upper["polarity"] == "pmos":
            # Keep separate wells separate (850 nm extension on each side).
            spare = min(spare, hi - lo - 3700)
        if spare >= GRID:
            yield upper["rows"][0], lo, hi, spare


def _obstacles(a, pairs):
    """Reserve every mask box and both caps of each stretchable M3 run."""
    protected = {pair[k] for pair in pairs for k in ("p", "n")}
    runs = set()
    for wire in a.routes:
        if wire["layer"] != 3 or wire["net"] in protected:
            continue
        x, first = wire["start_nm"]
        end_x, last = wire["end_nm"]
        if x == end_x and first != last:
            runs.add((x, min(first, last), max(first, last)))
    metal = a.layout.layer(*a.t.metals[3])
    for layer in a.layout.layer_indexes():
        for shape in a.cell.shapes(layer).each():
            box = shape.bbox()
            half = box.width() // 2
            if (
                layer == metal
                and shape.is_box()
                and (box.center().x, box.bottom + half, box.top - half) in runs
            ):
                yield box.bottom, box.bottom + 2 * half
                yield box.top - 2 * half, box.top
            else:
                yield box.bottom, box.top


def _windows(intervals):
    """Complement of the union, including contacts, labels and via landings."""
    high = None
    for bottom, top in sorted(intervals):
        if high is not None and bottom - high >= CLEARANCE + GRID:
            yield high, bottom
        high = max(high, top) if high is not None else top


def _plan(gaps, windows):
    """Spend each gap's remaining clearance on its largest free strip first."""
    candidates = []
    remaining = {}
    for row, lo, hi, spare in gaps:
        remaining[row] = spare
        for start, end in windows:
            start, end = max(lo, start), min(hi, end)
            space = end - start - CLEARANCE
            if space >= GRID:
                candidates.append((space, row, start + CLEARANCE // 2))
    cuts = []
    while candidates and len(cuts) < MAX_STEPS:
        # Re-score after each accepted cut. Disjoint windows stay in original
        # coordinates and compete for the same guard/well clearance budget.
        best = max(candidates, key=lambda c: (min(c[0], remaining[c[1]]), -c[2]))
        space, row, edge = best
        amount = min(space, remaining[row]) // GRID * GRID
        if not amount:
            break
        cuts.append((edge, amount, row))
        remaining[row] -= amount
        candidates.remove(best)
    return cuts


def _apply(a, matching, point_routes, cuts):
    edges, amounts, _ = zip(*sorted(cuts))
    shifts = list(accumulate(amounts, initial=0))

    def move_y(y):
        return y - shifts[bisect_right(edges, y)]

    for layer in a.layout.layer_indexes():
        # Do not modify the shape container while traversing its iterator.
        for shape in list(a.cell.shapes(layer).each()):
            box = shape.bbox()
            bottom, top = move_y(box.bottom), move_y(box.top)
            if top - bottom != box.height():
                # _obstacles permits only straight M3 rectangles here.
                shape.box = db.Box(box.left, bottom, box.right, top)
            elif bottom != box.bottom:
                shape.transform(db.Trans(0, bottom - box.bottom))
    for wire in a.routes:
        y1, y2 = wire["start_nm"][1], wire["end_nm"][1]
        saved = abs(y2 - y1) - abs(move_y(y2) - move_y(y1))
        if saved:
            net = wire["net"]
            a.length[net][wire["layer"]] -= saved
            if net in point_routes:
                point_routes[net]["after_nm"] -= saved

    from mg.hybrid_isolation import remap_coordinates

    remap_coordinates(a, matching, 0, move_y)
    return shifts[-1]


def compact(a, dims, matching, pairs, point_routes):
    """Compact the voted routes before isolation masks and macro pins are added."""
    plan = getattr(a, "floorplan", {})
    if (
        plan.get("strategy") != "weighted_channels"
        or a.domains
        or plan.get("power_banks")
        or any(plan.get("regions", {}).values())
        or not a.cell.is_leaf()
        or any("device_bounds_nm" not in ring for ring in a.rings)
    ):
        return dims
    gaps = list(_gaps(a.rings, a.t.gate_guard_nm))
    cuts = _plan(gaps, list(_windows(_obstacles(a, pairs)))) if gaps else []
    steps = [dict(before_row=row, saved_nm=amount) for _, amount, row in cuts]
    plan["post_route_steps"] = steps
    saved = _apply(a, matching, point_routes, cuts) if cuts else 0
    plan["post_route_compaction_nm"] = saved
    return dims[0], dims[1] - saved
