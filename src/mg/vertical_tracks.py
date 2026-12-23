"""Share a vertical column only across disjoint routing windows."""

from heapq import heappop, heappush


def pack_columns(nets, windows, clearance):
    """Map each net to the first owner of its column, in original order.

    Use the same units for window endpoints and clearance (nm or row
    indices). A missing window reserves its own column and partitions the
    search so that signals never cross a protected supply or shield.
    """
    owners = {}
    run = []

    def flush():
        busy, free = [], []
        slots = {}
        for net in sorted(run, key=windows.__getitem__):
            low, high = windows[net]
            while busy and busy[0][0] + clearance <= low:
                heappush(free, heappop(busy)[1])
            slot = heappop(free) if free else len(busy)
            slots[net] = slot
            heappush(busy, (high, slot))
        # Retain the original order of the first users. Each column can
        # only move toward the core, even if Y sorting reordered the nets.
        first = {}
        for net in run:
            owners[net] = first.setdefault(slots[net], net)
        run.clear()

    for net in nets:
        if net in windows:
            run.append(net)
        else:
            flush()
            owners[net] = net
    flush()
    return owners


def inward_offsets(trial, taps, supplies):
    """Fit MOS spines into the stepped outline of the actual M3 drops.

    All distances are measured from the placement axis, outward on each
    side. Local drops stay fixed. A spine can pass another one on M2,
    provided the M3 windows and via landings have separate clearance.
    """
    columns = trial.floorplan["spines_nm"]
    axis = trial.ordering["axis_nm"]
    original = {x for side in columns.values() for x in side.values()}
    metal = trial.layout.layer(*trial.t.metals[3])
    fixed = []
    for shape in trial.cell.shapes(metal).each():
        box = shape.bbox()
        # Omit the old spines and their pads. Keep horizontal supply bars.
        if box.center().x not in original or box.width() > 800:
            fixed.append(box)

    result = {}
    for side, sign in (("left", -1), ("right", 1)):
        placed = []
        offsets = {}
        # Supply connections have priority. Long windows get the next
        # choice. A shorter wire may fit closer to the centre later.
        spans = []
        for net, x in columns[side].items():
            ys = taps.get((net, side))
            if not ys:
                return None
            low, high = min(ys), max(ys)
            spans.append((net not in supplies, low - high, net, low, high, sign * (x - axis)))
        for signal, _, net, low, high, limit in sorted(spans):
            distance = 600
            for box in fixed:
                if (
                    not signal
                    and box.width() > 800
                    and box.center().y == trial.floorplan["power_rails"][net]["y_nm"]
                ):
                    continue
                if low - 750 < box.top and high + 750 > box.bottom:
                    edge = box.right if sign > 0 else box.left
                    distance = max(distance, sign * (edge - axis) + 750)
            if not signal:
                for ring in trial.rings:
                    if ring["net"] == net:
                        edge = ring["bounds_nm"][2 if sign > 0 else 0]
                        distance = max(distance, sign * (edge - axis) + 600)
            distance = (distance + 9) // 10 * 10
            for prior, bottom, top in sorted(placed):
                if low < top + 1150 and high + 1150 > bottom and abs(distance - prior) < 1150:
                    distance = prior + 1150
            if distance > limit:
                return None
            offsets[net] = sign * distance
            placed.append((distance, low, high))
        result[side] = offsets
    return result


def trim_outline(array, dims, matching):
    """Remove unused side padding after direct routing, including LEF pins."""
    from mg.hybrid_isolation import translate_array

    width, height = dims
    box = array.cell.bbox()
    left = max(0, (box.left - 650) // 10 * 10)
    right = max(0, (width - box.right - 650) // 10 * 10)
    if left:
        translate_array(array, matching, -left, 0)
    array.floorplan["outline_trim_nm"] = [left, right]
    return width - left - right, height
