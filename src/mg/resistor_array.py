"""Common-centroid LAB4 strings and matched banks made from native resistors."""

from collections import defaultdict

import klayout.db as db


def pattern(n, units):
    """Each row is mirrored. Each class visits every column pair equally."""
    if n < 2 or units <= 0 or units % (2 * n):
        raise ValueError(
            "Series matching needs at least two segments, each with a multiple of twice the segment count"
        )
    rows = []
    for r in range(units // 2):
        left = [(c - r) % n for c in range(n)]
        rows.append(left + left[::-1])
    return rows


def moments(groups, order=2):
    """Compare first and quadratic moments exactly in integer database units."""
    if order not in (0, 1, 2) or (order == 0 and len(groups) != 1):
        raise ValueError("Invalid resistor matching order")
    if not groups or not groups[0] or len({len(g) for g in groups}) != 1:
        raise ValueError("Unequal series segment populations")

    def sums(group):
        return tuple(map(sum, zip(*((x, y, x * x, x * y, y * y) for x, y in group))))

    common = sums(groups[0])[: (0, 2, 5)[order]]
    if any(sums(g)[: len(common)] != common for g in groups[1:]):
        raise ValueError("Series array has unequal first or second moments")
    return dict(zip(("x", "y", "xx", "xy", "yy"), common))


def recognize(devices, ports, vss, vdd=None, *, exclude=()):
    """Find simple paths only. External users and subcircuit ports define taps."""
    ports = set(ports)
    boundaries = set(ports)
    edges = defaultdict(list)
    for dev in devices:
        nodes = dev["nodes"]
        if (
            dev["kind"] != "res"
            or dev["name"] in exclude
            or len(nodes) != 3
            or nodes[2] != vss
            or nodes[0] == nodes[1]
        ):
            boundaries.update(nodes)
            continue
        for net in nodes[:2]:
            edges[net].append(dev)
    ends = {p for p, links in edges.items() if len(links) != 2} | {vss, vdd}
    seen = set()
    result = []
    for start in sorted(ends & edges.keys(), key=lambda p: (p == vss, p != vdd, p)):
        for first in edges[start]:
            if first["name"] in seen:
                continue
            units, taps, cuts = [], [start], [0]
            here, dev = start, first
            while dev["name"] not in seen:
                seen.add(dev["name"])
                a, b = dev["nodes"][:2]
                here = b if here == a else a
                units.append((dev, a if here == b else b, here))
                if here in boundaries or here in ends:
                    taps.append(here)
                    cuts.append(len(units))
                if here in ends:
                    break
                left, right = edges[here]
                dev = right if dev is left else left
            n = len(taps) - 1
            if (
                n < 2
                or here == start
                or len(set(taps)) != len(taps)
                or len(units) % (2 * n * n)
                or any(b - a != len(units) // n for a, b in zip(cuts, cuts[1:]))
                or any(
                    d["model"].lower() != first["model"].lower() or d["params"] != first["params"]
                    for d, _, _ in units
                )
            ):
                continue
            result.append(dict(taps=taps, segments=[units[i:j] for i, j in zip(cuts, cuts[1:])]))
    return result


def select(devices, ports, vss, vdd, policy):
    """Respect explicit group boundaries and keep ordinary passive groups intact."""
    groups = policy["groups"]
    if policy["resistor_matching"] == "off":
        return [], groups
    reserved = {name for members, _, _ in groups for name in members}
    arrays = recognize(devices, ports, vss, vdd, exclude=reserved)
    pending = []
    names = {d["name"] for d in devices}
    for group in groups:
        members, side, _ = group
        candidates = recognize(devices, ports, vss, vdd, exclude=names.difference(members))
        if len(candidates) == 1 and sum(map(len, candidates[0]["segments"])) == len(members):
            arrays.append(dict(candidates[0], region=side))
        else:
            pending.append(group)
    if policy["resistor_matching"] == "series" and not arrays:
        raise ValueError("No compatible tapped series resistor string")
    from mg.resistor_matching import banks

    return banks(devices, vss, policy, arrays, pending)


def _template(profile, tech, dev, folder):
    from mg.unified_layout import native_device

    if not profile.is_ihp:
        shapes, ports = native_device(dev, profile, tech)
    else:
        from mg.ihp_cells import build, dimensions

        w, length, _ = dimensions(dev)
        p = build(
            profile, dict(dev, size=(w, length), model=dev["model"].lower()), 1, folder, resistor_array=True
        )
        shapes = {}
        for idx in p.layout.layer_indexes():
            info = p.layout.get_info(idx)
            if info.layer != 189:
                shapes[info.layer, info.datatype] = db.Region(p.cell.shapes(idx)).merged()
        ports = {name: (1, x, y) for name, (_, x, y, _) in p.access.items()}
    box = db.Box()
    for region in shapes.values():
        box += region.bbox()
    ends = sorted((ports[k] for k in ("R1", "R2")), key=lambda pt: pt[2])
    if any(level != 1 for level, _, _ in ends) or ends[0][1] != ends[1][1]:
        raise ValueError("Series resistor needs aligned Metal1 terminals")
    return shapes, box, ends, ports.get("BN")


def _horizontal(a, net, layer, x1, x2, y, half=230):
    if x1 == x2:
        return
    if layer % 2 == 0:
        a.wire(net, layer, x1, y, x2, half)
    else:
        # Local M1 terminal links, independent of the global V/H tracks.
        a.put(a.t.metals[layer], db.Box(x1, y, x2, y).enlarged(half))
        a.routes.append(dict(net=net, layer=layer, start_nm=[x1, y], end_nm=[x2, y]))
        a.length[net][layer] += abs(x1 - x2)


def draw(a, plan, profile, folder, vss, *, index=0, standalone=False):
    """Place one guarded bank and route internal nodes before external fanout."""
    from mg.hybrid import _guard_bounds

    segments, taps = plan["segments"], plan["taps"]
    n = len(segments)
    replacement = "parents" in plan
    if replacement:
        # Each adjacent pair follows ABBA / BAAB in the two mirrored halves.
        first = list(range(n))
        second = [i ^ 1 if (i ^ 1) < n else i for i in first]
        labels = [row + row[::-1] for row in (first, second)]
    else:
        labels = pattern(n, len(segments[0]))
    rows = len(labels)
    parent = segments[0][0][0]
    shapes, box, (low, high), body = _template(profile, a.t, parent, folder / "resistor_arrays" / str(index))
    # The native template includes the implant, heads and marker enclosures.
    spacing = 900 if a.t.local else 800
    head = 2 if body else 1
    pitch = (max(box.width() + spacing, 2400) + 19) // 20 * 20
    if replacement:
        pitch = max(pitch, 3200)
    step = (max(box.height() + spacing, high[2] - low[2] + (2900 if body else 1900)) + 19) // 20 * 20
    if replacement:
        step = max(step, high[2] - low[2] + (4200 if body else 3400))
    margin = a.t.resistor_guard_nm + 850
    origin = margin + n * 1000
    if replacement:
        origin = margin + 1200 * len(taps) + 700
    grid, edges, ends, centers = [], [], {}, [[] for _ in segments]
    for r, row in enumerate(labels):
        names = []
        edges.append([])
        for col, label in enumerate([None, *row, None]):
            dummy = label is None
            if dummy:
                name = f"XDUMMY_PS{index}_{r}_{col}"
                edges[-1].append(name)
                top = bottom = vss
                a.dummies.append(
                    dict(name=name, kind="res", model=parent["model"], net=vss, **{"for": parent["name"]})
                )
            else:
                # Run down one half and up the other. Reverse alternate
                # segments so adjacent taps share the same two local heads.
                down = replacement or (col <= n) == (label % 2 == 0)
                position = r if down else 2 * rows - 1 - r
                if replacement and col > n:
                    # Reverse the second branch so each external net has
                    # the same number of top and bottom terminal stacks.
                    position = 3 - r
                    down = False
                dev, src, dst = segments[label][position]
                top, bottom = (src, dst) if down else (dst, src)
                name = dev["name"]
                names.append(name)
            tx = margin + col * pitch - box.left
            ty = origin + (rows - 1 - r) * step - box.bottom
            tr = db.Trans(tx, ty)
            for layer, region in shapes.items():
                a.put(layer, region.transformed(tr))
            bounds = box.transformed(tr)
            center = [bounds.center().x, bounds.center().y]
            if not dummy:
                centers[label].append(center)
            uid = name + "[0]"
            a.devices[uid] = dict(
                kind="res",
                model=parent["model"],
                row=r,
                center_nm=center,
                x=bounds.left / 1000,
                y=bounds.bottom / 1000,
                w=box.width() / 1000,
                h=box.height() / 1000,
                dummy=dummy,
                terminals=dict(R1=top, R2=bottom, BN=vss),
            )
            x, y1, y2 = tx + high[1], ty + high[2], ty + low[2]
            a.terminals.extend([(uid + ".R1", top, 1, x, y1), (uid + ".R2", bottom, 1, x, y2)])
            ends[r, col] = (x, y1, y2, top, bottom)
            if body:
                a.terminals.append((uid + ".BN", vss, 1, tx + body[1], ty + body[2]))
                if not dummy:
                    a.join(top, 1, x, y1, horizontal=True)
                    a.join(bottom, 1, x, y2, horizontal=True)
        grid.append(names)

    bounds, ring = _guard_bounds(a.devices.values(), a.t, [])
    a.ring(vss, ring)
    a.rings[-1].update(
        scope="devices",
        rows=list(range(rows)),
        device_bounds_nm=[bounds.left, bounds.bottom, bounds.right, bounds.top],
    )
    if not body:
        for uid in a.devices:
            a.terminals.append((uid + ".BN", vss, 1, ring.left, ring.bottom))
    for r in range(rows):
        for c, side in ((0, ring.left), (2 * n + 1, ring.right)):
            x, y1, y2, _, _ = ends[r, c]
            for y in (y1, y2):
                for px in (x, side):
                    a.join(vss, 1, px, y, single=True)
                a.wire(vss, 2, x, y, side)
        if body:
            y = next(
                pt[4] for pt in a.terminals if pt[0].endswith(".BN") and a.devices[pt[0][:-3]]["row"] == r
            )
            body_x = {pt[3] for pt in a.terminals if pt[0].endswith(".BN") and pt[4] == y}
            for px in sorted({ring.left, *body_x, ring.right}):
                a.join(vss, 1, px, y, single=True)
            a.wire(vss, 2, ring.left, y, ring.right)
        if replacement or r == rows - 1:
            continue
        for c in range(1, 2 * n + 1):
            target = c + 1 if c < n else 1 if c == n else 2 * n if c == n + 1 else c - 1
            x, _, y, _, net = ends[r, c]
            xx, yy, _, other, _ = ends[r + 1, target]
            if other != net:
                raise ValueError("Inconsistent resistor chain")
            if c in (n, n + 1):
                # The cyclic return crosses the short inter-row links on M2.
                if not body:
                    for px, py in ((x, y), (xx, yy)):
                        a.join(net, 1, px, py, horizontal=True)
                mid = (y + yy) // 2 if not body else y - 1650
                for px, py in ((x, y), (xx, yy)):
                    a.join(net, 2, px, py, horizontal=True)
                    a.wire(net, 3, px, py, mid)
                    a.join(net, 2, px, mid, horizontal=True)
                a.wire(net, 2, x, mid, xx)
            else:
                mid = (x + xx) // 2
                _horizontal(a, net, head, x, mid, y)
                if body:
                    for py in (y, yy):
                        a.join(net, 2, mid, py, horizontal=True)
                a.wire(net, 3 if body else 1, mid, y, yy)
                _horizontal(a, net, head, mid, xx, yy)

    if replacement:
        from mg.resistor_matching import crossovers, fanout

        crossovers(a, ends, n, head)
        access, height = fanout(a, ends, ring, head, n, vss, standalone, plan.get("external"))
    else:
        access = _string_access(a, ends, ring, head, n, vss, standalone, rows, body, taps)
        height = ring.top + 1950

    groups = [[d["name"] for d, _, _ in segment] for segment in segments]
    center = [sum(axis) / len(centers[0]) for axis in zip(*centers[0])]
    order = (0 if n == 1 else 1 if n > 2 else 2) if replacement else 2
    match = dict(
        devices=sum(grid, []),
        pattern=sum(grid, []),
        grid=grid,
        unit_groups=groups,
        common_centroid=n > 1,
        centroids_nm=[center for _ in groups],
        role="series_resistor",
        order=order,
        taps=taps,
        class_grid=labels,
        edge_dummies=edges,
        substrate=vss,
        moment_sums=moments(centers, order),
    )
    if replacement:
        match.update(
            role="matched_resistor",
            parents=[d["name"] for d in plan["parents"]],
            midpoints=[[seg[0][2], seg[2][2]] for seg in segments],
        )
    dims = [ring.right + 850, height]
    a.floorplan = dict(strategy=match["role"], guard_scope="devices", channels=[], spines_nm={})
    return dims, match, access


def _string_access(a, ends, ring, head, n, vss, standalone, rows, body, taps):
    for col in range(1, n + 1):
        x, _, y, _, net = ends[rows - 1, col]
        xx, _, _, _, other = ends[rows - 1, 2 * n + 1 - col]
        if net != other:
            raise ValueError("Invalid mirrored resistor return")
        track = ring.bottom - 900 - (n - col) * 1000
        for px in (x, xx):
            for level in range(head, 3):
                a.join(net, level, px, y, horizontal=True)
            a.wire(net, 3, px, y, track)
            a.join(net, 2, px, track, horizontal=True)
        a.wire(net, 2, x, track, xx)

    access = []
    for net in dict.fromkeys([*taps, vss]):
        heads = [(x, y) for c in range(1, 2 * n + 1) for x, y, _, top, _ in [ends[0, c]] if top == net]
        if heads:
            x, y = heads[0]
            if len(heads) == 2:
                xx = heads[1][0]
                _horizontal(a, net, head, x, xx, y)
                x = (x + xx) // 2
        else:
            x, y = ring.left, ring.top
        if net == vss and heads:
            if body:
                a.join(net, 2, x, y, horizontal=True)
                a.wire(net, 3, x, y, ring.top)
            else:
                a.wire(net, 1, x, y, ring.top)
            y = ring.top
        for level in range(1 if net == vss else head, 3):
            a.join(net, level, x, y, horizontal=True)
        edge = ring.top + 1100
        a.wire(net, 3, x, y, edge)
        if standalone and net in standalone:
            a.pin(
                net,
                x,
                edge,
                "INOUT" if net == vss else "INPUT" if net == taps[0] else "OUTPUT",
                "GROUND" if net == vss else "SIGNAL",
            )
        access.append((net, x, edge, 3))

    return access


def transfer(a, tile, index, dx, dy):
    """Move a routed array into a hybrid channel without changing its tile."""

    def move(point):
        return [value + (dy if i % 2 else dx) for i, value in enumerate(point)]

    a.dummies.extend(tile.dummies)
    for ring in tile.rings:
        a.rings.append(
            dict(
                ring,
                rows=[index],
                bounds_nm=move(ring["bounds_nm"]),
                device_bounds_nm=move(ring["device_bounds_nm"]),
            )
        )
    match = tile.series_match
    centers = [[move(tile.devices[n + "[0]"]["center_nm"]) for n in names] for names in match["unit_groups"]]
    if not hasattr(a, "series_matches"):
        a.series_matches = []
    a.series_matches.append(
        dict(
            match,
            moment_sums=moments(centers, match["order"]),
            centroids_nm=[move(p) for p in match["centroids_nm"]],
        )
    )


def divider_metrics(taps, op, current):
    """Equivalent resistance of unloaded series sections from one DC solution."""
    from math import isfinite

    values = [1.0, *[op[name] for name in taps], 0.0]
    if not isfinite(current) or current <= 0 or not all(a > b for a, b in zip(values, values[1:])):
        raise ValueError("Expected a conducting divider with strictly descending taps")
    resistance = [(a - b) / current for a, b in zip(values, values[1:])]
    n = len(resistance)
    return dict(
        current_a=current,
        tap_volts=dict(zip(taps, values[1:-1])),
        max_tap_error_uv=round(max(abs(v - (n - i) / n) for i, v in enumerate(values)) * 1e6, 4),
        segment_ohm=resistance,
        spread_ppm=1e6 * (max(resistance) - min(resistance)) * n / sum(resistance),
    )


def array_svg(path, snapshot, tech, *, annotate=True):
    """Render real GDS wiring with optional section labels for design review."""
    from html import escape

    layout = db.Layout()
    layout.read(str(path))
    top = layout.top_cell()
    width, height = (round(1000 * v) for v in snapshot["size_um"])
    frame = 1600
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{-frame} {-frame} '
        f'{width + 2 * frame} {height + 2 * frame}" font-family="sans-serif" text-anchor="middle">',
        f'<rect x="{-frame}" y="{-frame}" width="100%" height="100%" fill="#0b1729"/>',
        f'<g transform="translate(0 {height}) scale(1 -1)" fill-rule="evenodd">',
    ]
    layers = [
        (tech.active, "#386d64"),
        (tech.poly, "#974c49"),
        (tech.res_marker, "#cb7456"),
        (tech.contact, "#fff3bf"),
    ]
    if tech.local:
        layers.extend(zip(tech.local[:2], ("#b2bdcc", "#fff3bf")))
    for i, color in enumerate(("#46b7d2", "#f2b861", "#b29afb"), 1):
        layers.append((tech.metals[i], color))
        if i < 3:
            layers.append((tech.vias[i - 1], "#fffbe7"))
    for mask, color in layers:
        polygons = db.Region(top.begin_shapes_rec(layout.layer(*mask))).merged()
        svg.append(f'<g fill="{color}" opacity="0.82">')
        for poly in polygons.each():
            rings = [poly.each_point_hull(), *(poly.each_point_hole(i) for i in range(poly.holes()))]
            data = "".join("M" + " ".join(f"{p.x},{p.y}" for p in ring) + "Z" for ring in rings)
            svg.append(f'<path d="{data}"/>')
        svg.append("</g>")
    svg.append("</g>")
    if annotate:
        palette = ("#67efd3", "#ffcf79", "#c2adff", "#ff94aa", "#8dcaff", "#eff596", "#f4abff", "#b4f58d")
        for group in snapshot["matching"]:
            if group.get("role") not in ("series_resistor", "matched_resistor"):
                continue
            labels = {
                name: (f"R{i}", palette[i % len(palette)])
                for i, names in enumerate(group["unit_groups"])
                for name in names
            }
            parents = {
                name: parent
                for parent, names in zip(group.get("parents", []), group["unit_groups"])
                for name in names
            }
            labels.update({name: ("D", "#a0afc3") for pair in group["edge_dummies"] for name in pair})
            for name, (label, color) in labels.items():
                x, y = snapshot["devices"][name + "[0]"]["center_nm"]
                title = f"{parents[name]} / {name}" if name in parents else name
                svg.append(
                    f'<g transform="translate({x} {height - y})"><title>{escape(title)}</title>'
                    f'<rect x="-880" y="-645" width="1760" height="1290" rx="200" fill="{color}"/>'
                    f'<text y="320" font-weight="bold" font-size="920" fill="#0b1729">{label}</text></g>'
                )
        for shape in top.shapes(layout.layer(*tech.label)).each():
            if shape.is_text():
                t = shape.text
                svg.append(
                    f'<text x="{t.x}" y="{height - t.y - 730}" font-size="730" '
                    f'fill="#eef6ff">{escape(t.string)}</text>'
                )
    return "\n".join([*svg, "</svg>"])
