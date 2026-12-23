"""Area candidates for automatic, adaptive H–V placement.

The reference and every challenger are routed in separate KLayout cells.
Only compare final routed outlines. Never split a matching group or
trade an input pair for area. Sign-off still runs on the winning masks.
"""

from collections import Counter

from mg.outline import constrained_size


def signal_order(devices, supplies):
    """Follow low-fanout neighbours, preferring equal cells on a shared net."""
    by_name = {d["name"]: d for d in devices}
    signals = {k: set(d["nodes"]) - supplies for k, d in by_name.items()}
    degree = Counter(net for nets in signals.values() for net in nets)
    recent = []
    remaining = set(by_name)
    order = []
    while remaining:

        def rank(name):
            shared = [signals[name] & signals[other] for other in recent]
            affinity = sum(
                sum(12000 // degree[net] for net in nets) // distance
                for distance, nets in enumerate(shared, 1)
            )
            if recent and shared[0]:
                a, b = by_name[name], by_name[recent[0]]
                if a["model"] == b["model"] and a["params"] == b["params"]:
                    affinity += 7000
            return -affinity, -len(signals[name]), name

        name = min(remaining, key=rank)
        remaining.remove(name)
        order.append(by_name[name])
        recent = [name, *recent[:2]]
    return order


def _requirements(array, groups, pairs):
    matched = {tuple(sorted(g["devices"])) for g in groups if g.get("common_centroid")}
    inputs = {(p["p"], p["n"]) for p in pairs}
    return matched, inputs, len(array.dummies)


def _score(array, dims):
    w, h = constrained_size(*dims)
    length = sum(sum(per_layer.values()) for per_layer in array.length.values())
    return w * h, length, sum(array.vias.values())


def choose(reference, spec, sizes, profile, folder, delta, order):
    """Try fewer row breaks, then a signal walk with area-oriented passive banks."""
    from mg.unified_layout import Array, route_rows

    a, dims, roles, matching, pairs, routes = reference
    required, inputs, dummy_count = _requirements(a, matching, pairs)
    best = reference
    base_cost = best_cost = _score(a, dims)
    selected = "weighted"
    results = []
    for method, neighbour in (("folded", False), ("neighbours", True)):
        trial = Array(a.t, a.cell.name)
        trial.hybrid = dict(a.hybrid, coalesce_levels=True, pack_neighbours=neighbour)
        trial.channels, trial.deep, trial.domains = a.channels, a.deep, a.domains
        trial.passive_masks = a.passive_masks
        try:
            box, rows, groups, new_pairs = route_rows(trial, spec, sizes, profile, folder, delta, order)
            keep, terminals, dummies = _requirements(trial, groups, new_pairs)
            if not required <= keep or not inputs <= terminals or dummy_count > dummies:
                results.append(dict(method=method, rejected="matching"))
                continue
            box, links = finish_routes(trial, box, groups, new_pairs)
        except ValueError as exc:
            # A legal reference need not have a second routable folding.
            results.append(dict(method=method, rejected=str(exc)))
            continue
        cost = _score(trial, box)
        results.append(dict(method=method, area_um2=cost[0] / 1e6, rows=len(rows)))
        if cost[0] < base_cost[0] and cost < best_cost:
            best_cost = cost
            best = trial, box, rows, groups, new_pairs, links
            selected = method
    stats = dict(
        selected=selected,
        reference_um2=base_cost[0] / 1e6,
        selected_um2=best_cost[0] / 1e6,
        reference_rows=len(roles),
        trials=results,
    )
    return best, stats


def finish_routes(array, box, groups, pairs):
    from mg.direct_routes import shorten
    from mg.slot_compaction import compact
    from mg.vertical_tracks import trim_outline

    routes = shorten(array, pairs, adaptive=True)
    if getattr(array, "floorplan", {}).get("fitted_spines"):
        box = trim_outline(array, box, groups)
    return compact(array, box, groups, pairs, routes), routes


def pack_cells(ctx, sizes, cfg):
    """Pack the same measured, padded cells used for fixed coordinates.

    Sizes already include mandatory well and isolation clearances. Work in
    integer grid ticks, rounding dimensions up, and centre every shelf.
    """
    from math import ceil, log, sqrt
    from mg.design_context import Placement

    if not sizes or sizes.keys() != ctx.devices.keys():
        raise ValueError("Compact cell packing requires one measured slot per device")
    grid = max(0.01, float(getattr(ctx.pdk, "grid_size", 0.005)))

    def ticks(x):
        return ceil(x / grid - 1e-8)

    pitch = cfg.routing_pitch_um or 0
    dx = ticks(max(cfg.channel_x, cfg.nwell_spacing, 3 * pitch))
    dy = ticks(max(cfg.channel_y, cfg.nwell_spacing, 5 * pitch))
    dimensions = {k: (ticks(w), ticks(h)) for k, (w, h) in sizes.items()}
    devices = [
        dict(
            name=k,
            model=d.model,
            nodes=d.terminals.values(),
            params=(d.width, d.length, d.fingers, d.multipliers),
        )
        for k, d in ctx.devices.items()
    ]
    supplies = set(ctx.power_nets) | set(ctx.ground_nets) | {"0"}
    sequence = [d["name"] for d in signal_order(devices, supplies)]

    def width(row):
        return sum(dimensions[n][0] + dx for n in row) - dx

    def height(row):
        return max(dimensions[n][1] for n in row)

    side = sqrt(sum((w + dx) * (h + dy) for w, h in dimensions.values()))
    best = None
    seen = set()
    for step in range(10, 49):
        limit = side * step / 20
        bands = [[]]
        span = 0
        for name in sequence:
            w = dimensions[name][0]
            if span and span + w > limit:
                bands.append([])
                span = 0
            bands[-1].append(name)
            span += w + dx
        breaks = tuple(map(len, bands))
        if breaks in seen:
            continue
        seen.add(breaks)
        w = max(map(width, bands))
        h = sum(map(height, bands)) + dy * (len(bands) - 1)
        margin = ticks(2 * max(pitch, 1))
        outside = constrained_size(w, h + margin, grid=1)
        score = outside[0] * outside[1] * (1 + 0.40 * abs(log(w / (h + margin))))
        if best is None or score < best[0]:
            best = score, w, bands
    _, span, bands = best
    placed = {}
    y = origin = ticks(max(cfg.channel_y, 6))
    for index, band in enumerate(bands):
        x = origin + (span - width(band)) // 2
        for name in band:
            placed[name] = Placement(name, round(x * grid, 8), round(y * grid, 8), row=len(bands) - 1 - index)
            x += dimensions[name][0] + dx
        y += height(band) + dy
    ctx.metrics["packing"] = dict(
        selected="compact_cells", bands=bands, candidates=len(seen), gap_um=[dx * grid, dy * grid]
    )
    return placed
