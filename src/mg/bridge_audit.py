"""Read back the M2 bridges between peripheral banks and check unused tracks."""

from itertools import pairwise

import klayout.db as db

from mg.hybrid import BRIDGE_PITCH_NM, FACING_CLEARANCE_NM


def _bridge_axes(plan, routes):
    """Find actual end-to-end runs, independently of the planned bridge Y."""
    spines = plan["spines_nm"]
    left, right = spines["left"], spines["right"]
    common = left.keys() & right.keys()
    axes = {}
    for wire in routes:
        net = wire["net"]
        if net not in common or wire["layer"] != 2:
            continue
        (x1, y1), (x2, y2) = wire["start_nm"], wire["end_nm"]
        if y1 == y2 and {x1, x2} == {left[net], right[net]}:
            if net in axes:
                raise ValueError(f"Duplicate M2 bridge for {net}")
            axes[net] = y1
    if axes.keys() != common or len(axes) != plan.get("bridge_tracks", len(common)):
        raise ValueError("M2 bridges do not match the shared side spines")
    return axes


def _facing_limit(ring, channels, extensions, *, lower):
    """Account for both halves of reflected groups and extended input pads."""
    sign = 1 if lower else -1
    limit = sign * ring["bounds_nm"][3 if lower else 1]
    for row in ring["rows"]:
        for net, y in channels[row]["tracks_nm"].items():
            limit = max(limit, sign * y + extensions.get(net, 0))
    return sign * limit


def audit_bridges(plan, guards, routes, tech, cell):
    """Reject missing bridge metal or an avoidable empty pitch in a MOS gap.

    Check the final routing, GDS metal and device guards, without consulting
    the trim counters. A block without a bridge between rows has no such gap.
    """
    if plan.get("strategy") != "weighted_channels":
        return None
    channels = {ch["row"]: ch for ch in plan["channels"]}
    rings = sorted(
        (r for r in guards if r.get("rows") and channels[r["rows"][0]]["region"] == "center"),
        key=lambda r: r["rows"][0],
    )
    spines = plan.get("spines_nm", {})
    common = spines.get("left", {}).keys() & spines.get("right", {}).keys()
    bridges = plan.get("bridges_nm", {})
    if not bridges:
        if common and any(r.get("polarity") == "pmos" for r in rings[1:]):
            raise ValueError("Missing inter-row bridge coordinates")
        return None
    axes = _bridge_axes(plan, routes)
    levels = sorted(axes.values())
    if not levels or len(bridges) != 1 or levels[0] != next(iter(bridges.values())):
        raise ValueError("Incorrect M2 bridge origin")
    if any(b - a != BRIDGE_PITCH_NM for a, b in pairwise(levels)):
        raise ValueError("Incorrect M2 bridge pitch")

    metal = db.Region(cell.begin_shapes_rec(cell.layout().layer(*tech.metals[2])))
    for net, y in axes.items():
        x1, x2 = sorted(side[net] for side in (spines["left"], spines["right"]))
        if not (db.Region(db.Box(x1, y - 230, x2, y + 230)) - metal).is_empty():
            raise ValueError(f"Missing GDS M2 bridge for {net} at {y} nm")

    index = int(next(iter(bridges)))
    if not rings or rings[0]["rows"][0] == index:
        return None  # A peripheral bridge outside the first MOS row.
    for lower, upper in pairwise(rings):
        if upper["rows"][0] == index:
            break
    else:
        raise ValueError(f"Missing guard for bridge before row {index}")
    extensions = plan.get("input_landing_nm", {})
    below = levels[0] - _facing_limit(lower, channels, extensions, lower=True)
    above = _facing_limit(upper, channels, extensions, lower=False) - levels[-1]
    # A shared wide power bridge keeps its dedicated access corridor.
    wide = bool(common.intersection(plan.get("power_banks", ())))
    guard_space = upper["device_bounds_nm"][1] - lower["device_bounds_nm"][3]
    available = max(0, guard_space - 2 * tech.gate_guard_nm - 2000)
    slack = sum(max(0, gap - FACING_CLEARANCE_NM) // 20 * 20 for gap in (below, above))
    if not wide and min(available, slack) >= BRIDGE_PITCH_NM:
        raise ValueError(f"Unused M2 bridge slot before row {index}: {min(available, slack)} nm")
    return dict(before_row=index, tracks=len(levels), below_nm=below, above_nm=above, wide=wide)
