"""Build common-centroid groups from electrical connectivity and unit counts."""

from collections import defaultdict
from functools import reduce
from math import gcd


def grid(counts):
    """Return class indices, with equal first moments about both axes."""
    if len(counts) < 2 or any(type(x) is not int or x <= 0 for x in counts):
        raise ValueError("At least two positive integer unit counts are required")
    if sum(counts) > 128:
        raise ValueError("Centroid group exceeds 128 units")
    odd = [i for i, x in enumerate(counts) if x % 2]
    if len(odd) > 1:
        raise ValueError("Common centroid requires at most one odd unit count")

    def interleave(divisor):
        return [i for j in range(max(counts) // divisor) for i, n in enumerate(counts) if j < n // divisor]

    if odd:
        half = interleave(2)
        return [half + odd + half[::-1]]
    if all(n % 4 == 0 for n in counts):
        quarter = interleave(4)
        # ABBA / BAAB balances both rows and the two edge positions.
        return [quarter + quarter[::-1], quarter[::-1] + quarter]
    half = interleave(2)
    if len(half) == 2:
        return [half + half[::-1]]
    return [half, half[::-1]]


def recognize(devices, sizes, rails):
    """Conservative MOS patterns. Never infer matching from instance names."""
    common_gate, common_source = defaultdict(list), defaultdict(list)
    logic = defaultdict(set)
    driven = set()
    rails = {r.upper() for r in rails}
    for d in devices:
        if d["name"] not in sizes:
            continue
        drain, gate, source, bulk = map(str.upper, d["nodes"])
        logic[gate].add(d["kind"])
        driven.add(drain)
        if drain == source or gate in rails:
            continue
        key = d["kind"], d["model"].lower(), sizes[d["name"]][1], bulk, source
        common_gate[key, gate].append((d["name"], drain))
        common_source[key].append((d["name"], drain, gate))
    result = []
    picked = set()
    for (key, gate), group in common_gate.items():
        drains = {d for _, d in group}
        if len(group) < 2 or len(drains) != len(group):
            continue
        if gate in drains:
            role = "current_mirror"
        elif len(logic[gate]) == 1 and key[-1] in rails:
            role = "current_source"
        else:
            continue
        members = [n for n, _ in group]
        result.append(dict(role=role, members=members))
        picked.update(members)
    for key, group in common_source.items():
        if len(group) != 2 or key[-1] in rails or key[-1] not in driven:
            continue
        (a, d, g), (b, e, h) = group
        if {a, b} & picked or d == e or g == h or {d, e} & {g, h}:
            continue
        result.append(dict(role="differential_pair", members=[a, b]))
    return result


def plan(spec, sizes, profile, policy):
    """Keep aggregate width, model, length and terminals of each SPICE leaf."""
    devices = {d["name"]: d for d in spec["devices"]}
    rails = [*profile.conventions["supply_names"], *profile.conventions["ground_names"]]
    requested = [dict(members=names, role="explicit") for names in policy["mos_groups"]]
    fixed = {n for item in requested for n in item["members"]}
    for item in recognize(spec["devices"], sizes, rails):
        if not fixed.intersection(item["members"]):
            requested.append(item)
    for item in requested:
        names = item["members"]
        original = [sizes[n] for n in names]
        if len({(devices[n]["model"].lower(), sizes[n][1]) for n in names}) != 1:
            raise ValueError("Matched MOS devices require identical models and lengths")
        # Refinger only when the dimensions share a legal exact unit.
        widths = [round(w * 1000) for w, _, _ in original]
        unit = reduce(gcd, widths)
        totals = [w * s[2] for w, s in zip(widths, original)]
        counts = [w // unit for w in totals]
        if sum(n % 2 for n in counts) > 1:
            if unit % 20 == 0:
                unit //= 2
                counts = [n * 2 for n in counts]
        try:
            if (
                unit < 500
                or max(counts) > 64
                or (item["role"] != "explicit" and any(c > 4 * s[2] for c, s in zip(counts, original)))
            ):
                raise ValueError("No legal shared finger width on the routing grid")
            pattern = grid(counts)
        except ValueError as exc:
            if item["role"] == "explicit":
                raise
            item.update(status="NOT AVAILABLE", reason=str(exc))
            continue
        item.update(
            unit_width_nm=unit,
            total_widths_nm=totals,
            counts=counts,
            grid=[[names[i] for i in row] for row in pattern],
        )
        for name, (_, length, _), count in zip(names, original, counts):
            sizes[name] = (unit / 1000, length, count)
    return requested


def annotate(plans, matching):
    for item in plans:
        if "grid" not in item:
            continue
        group = next((g for g in matching if set(g["devices"]) == set(item["members"])), None)
        if group is None or not group["common_centroid"]:
            if item["role"] == "explicit":
                raise ValueError("Required MOS centroid was not drawn")
            item.update(
                status="NOT AVAILABLE",
                reason="No complete matching group in selected topology",
            )
            continue
        group["role"] = item["role"]
        item["status"] = "PASS"
        item["placed_grid"] = group.get("grid", [group["pattern"]])


def bundle(profile, kind, counts, *, model=None, width_um=None, length_um=None, connection="parallel"):
    """Create an explicit unit-cell reference. Passives default to parallel."""
    from mg.unified_layout import ADAPTERS, SKY, GF
    from math import isfinite

    if kind not in ("nmos", "pmos", "res", "cap"):
        raise ValueError("Choose nmos, pmos, res or cap")
    if (
        not isinstance(counts, list)
        or not 2 <= len(counts) <= 8
        or any(type(c) not in (int, float) or not 1 <= c <= 64 or int(c) != c for c in counts)
    ):
        raise ValueError("Specify 2..8 devices with 1..64 units per device")
    counts = list(map(int, counts))
    matched = connection == "matched"
    series = connection == "series"
    if series:
        from mg.resistor_array import pattern

        if kind != "res" or len(set(counts)) != 1:
            raise ValueError("Series arrays require equal counts of resistor units")
        pattern(len(counts), counts[0])
    elif matched:
        if kind != "res" or any(n != 4 for n in counts):
            raise ValueError("Matched resistors use four cells per original resistor")
    elif connection != "parallel":
        raise ValueError("Expected series, matched or parallel")
    else:
        grid(counts)
    tech = ADAPTERS[profile.name]
    mos = kind in ("nmos", "pmos")
    if mos:
        models = [tech.models[int(kind == "pmos")]]
    else:
        models = profile.models(kind, layout_only=True)
        if profile.is_ihp and kind == "res":
            models = sorted(models, key=lambda x: x != "rppd")
    if not models or model is not None and model not in models:
        raise ValueError(f"Unsupported {kind} model. Available models {models}")
    model = model or models[0]
    w, length = {"nmos": (1, 0.5), "pmos": (1, 0.5), "res": (1, 4), "cap": (5, 5)}[kind]
    if kind == "res" and tech is SKY:
        w = profile.data["passives"]["res_xhigh_po"]["widths_um"][model]
    if width_um is not None:
        w = width_um
    if length_um is not None:
        length = length_um
    if any(
        type(x) not in (float, int)
        or not isfinite(x)
        or x <= 0
        or x > 100
        or abs(x * 100 - round(x * 100)) > 1e-7
        for x in (w, length)
    ):
        raise ValueError("Use positive dimensions up to 100 um on a 10 nm grid")
    suffix = "" if tech is SKY else "u"
    pins = []
    lines = []
    for segment, (label, n) in enumerate(zip("ABCDEFGH", counts)):
        if mos:
            rail = "VDD" if kind == "pmos" else "VSS"
            pins.extend(["D" + label, "G" + label])
            lines.append(
                f"XM{label} D{label} G{label} {rail} {rail} {model} W={w * n:g}{suffix} L={length:g}{suffix} {tech.fingers}={n}"
            )
        else:
            if series:
                pins.append("VREF" if not segment else f"TAP{segment}")
            else:
                pins.append("P" + label)
            prefix = "r" if kind == "res" else "c"
            params = (
                f"{prefix}_width={w:g}u {prefix}_length={length:g}u"
                if tech is GF
                else f"w={w:g}{suffix} l={length:g}{suffix}"
            )
            nodes = f"P{label} COM VSS" if kind == "res" else f"P{label} VSS"
            if matched:
                pins.append("N" + label)
                lines.append(f"XR{label} P{label} N{label} VSS {model} {params}")
                continue
            for index in range(n):
                if series:
                    end = "VSS" if segment + 1 == len(counts) else f"TAP{segment + 1}"
                    left = pins[-1] if index == 0 else f"N{label}{index}"
                    right = end if index + 1 == n else f"N{label}{index + 1}"
                    nodes = f"{left} {right} VSS"
                lines.append(f"X{prefix.upper()}{label}{index} {nodes} {model} {params}")
    if kind == "res" and not (series or matched):
        pins.append("COM")
    if kind == "pmos":
        pins.append("VDD")
    pins.append("VSS")
    name = f"cc_{kind}" + ("_series" if series else "_matched" if matched else "")
    text = "\n".join([f".subckt {name} {' '.join(pins)}", *lines, f".ends {name}", ""])
    if series or matched:
        return text, dict(routing_style="hybrid", resistor_matching=connection)
    return text, dict(
        routing_style="hybrid",
        groups=[dict(members=[line.split()[0] for line in lines], matching="common_centroid")],
    )


def _check_device_guard(snapshot, tech, kind, metal):
    """Check the two end cells of each row and the local M1 loop in GDS."""
    import klayout.db as db
    from mg.hybrid import _guard_bounds

    units = snapshot["devices"]
    rows = defaultdict(list)
    bias = snapshot.get("substrate", "VDD" if kind == "pmos" else "VSS")
    for unit in units.values():
        rows[unit["row"]].append(unit)
    for row in rows.values():
        row.sort(key=lambda unit: unit["center_nm"][0])
        if len(row) < 3 or any(bool(d.get("dummy")) != (i in (0, len(row) - 1)) for i, d in enumerate(row)):
            raise ValueError("Expected a dummy at both ends of each row")
        for d in (row[0], row[-1]):
            if set(d["terminals"].values()) != {bias} or d["model"] != row[1]["model"]:
                raise ValueError("Invalid dummy model or bias")

    rings = [r for r in snapshot["guard_rings"] if r.get("scope") == "devices"]
    if len(rings) != 1 or rings[0]["net"] != bias or rings[0]["rows"] != sorted(rows):
        raise ValueError("Missing local device guard")
    gates = [y for uid, _, _, _, y in snapshot["terminals"] if uid.endswith(".G")]
    box, loop = _guard_bounds(units.values(), tech, gates)
    if db.Box(*rings[0]["device_bounds_nm"]) != box or db.Box(*rings[0]["bounds_nm"]) != loop:
        raise ValueError("Local guard does not follow the device envelope")
    outline = db.Region(loop.enlarged(270)) - db.Region(loop.enlarged(-270))
    if not (outline - metal).is_empty():
        raise ValueError("Incomplete Metal1 device guard")
    return rings[0]["bounds_nm"]


def readback(path, snapshot, tech):
    """Verify the physical marker or channel of every standalone bundle unit."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    if layout.dbu != 0.001 or len(layout.top_cells()) != 1:
        raise ValueError("Invalid array database units or hierarchy")
    units = snapshot["devices"]
    kinds = {d["kind"] for d in units.values()}
    if len(kinds) != 1:
        raise ValueError("Expected one bundle family")
    kind = next(iter(kinds))

    def region(mask):
        return db.Region(layout.top_cell().begin_shapes_rec(layout.layer(*mask))).merged()

    if kind in ("nmos", "pmos"):
        markers = region(tech.active) & region(tech.poly)
    else:
        marker = tech.res_marker if kind == "res" else tech.cap_marker
        if kind == "cap" and any(d["model"] == "cap_cmomf" for d in units.values()):
            marker = tech.mom_marker
        markers = region(marker)
    return _marker_evidence(snapshot, tech, kind, units, markers, layout)


def _marker_evidence(snapshot, tech, kind, units, markers, layout):
    import klayout.db as db

    def metal(level):
        index = layout.layer(*tech.metals[level])
        return db.Region(layout.top_cell().begin_shapes_rec(index)).merged()

    groups = snapshot["matching"]
    if len(groups) != 1:
        raise ValueError("Missing bundle group")
    group = groups[0]
    names = group.get("unit_groups") or [[name] for name in group["devices"]]
    classes = {n: i for i, items in enumerate(names) for n in items}
    points = defaultdict(list)
    centers = []
    shape = None
    for polygon in markers.each():
        box = polygon.bbox()
        center = box.center()
        normalized = db.Region(polygon).transformed(db.Trans(-center.x, -center.y))
        if shape is not None and not (shape ^ normalized).is_empty():
            raise ValueError("Nonidentical unit markers")
        shape = normalized
        centers.append((center.x, center.y))
    if len(centers) != len(units):
        raise ValueError("Mismatch between marker and device counts")
    ordered = sorted((d["center_nm"], uid) for uid, d in units.items())
    offsets = set()
    for ((x, y), uid), physical in zip(ordered, sorted(centers)):
        offsets.add((physical[0] - x, physical[1] - y))
        if not units[uid].get("dummy"):
            points[classes[uid.rsplit("[", 1)[0]]].append(physical)
    if len(offsets) != 1 or len(points) != len(names):
        raise ValueError("GDS markers disagree with planned array")
    centroids = [[sum(axis) / len(points[k]) for axis in zip(*points[k])] for k in range(len(names))]
    if any(c != centroids[0] for c in centroids):
        raise ValueError("Physical unit centroids differ")
    dummies = [d for d in units.values() if d.get("dummy")]
    result = dict(
        centroids_nm=centroids, units=len(units) - len(dummies), dummy_units=len(dummies), status="PASS"
    )
    floorplan = snapshot.get("metrics", {}).get("floorplan")
    if floorplan is not None:
        if floorplan.get("guard_scope") == "devices":
            result["guard_bounds_nm"] = _check_device_guard(snapshot, tech, kind, metal(1))
        if group.get("role") in ("series_resistor", "matched_resistor"):
            from mg.resistor_array import moments

            result["moment_sums"] = moments([points[k] for k in range(len(names))], group.get("order", 2))
            if result["moment_sums"] != group["moment_sums"]:
                raise ValueError("Resistor marker moments differ from placement")
            return result
        # Standalone bundles have no unrelated horizontal buses. Native
        # terminal fanout inside a unit remains part of the PCell.
        channels = floorplan["channels"]
        edges = [c.get("edge") for c in channels]
        if edges not in (["split"], ["bottom", "top"]):
            raise ValueError("Missing perimeter routing for centroid bundle")
        bottom = channels[0]["unit_y_nm"][0]
        top = channels[-1]["unit_y_nm"][1]
        for ch in channels:
            for y in ch["tracks_nm"].values():
                if bottom - 230 < y < top + 230:
                    raise ValueError("Interconnect track enters centroid core")
                if ch["edge"] == "bottom" and y > bottom:
                    raise ValueError("Lower row connected through centroid core")
                if ch["edge"] == "top" and y < top:
                    raise ValueError("Upper row connected through centroid core")
        result["edges"] = edges
        if len(channels) == 2:
            low = channels[0]["unit_y_nm"][1]
            high = channels[1]["unit_y_nm"][0]
            if low >= high or not all(y <= low or y >= high for _, y in centers):
                raise ValueError("Invalid centroid row separation")
            # Check actual horizontal metals through the entire separating
            # strip. Side spines use M3 and do not need an exemption here.
            bbox = layout.top_cell().bbox()
            strip = db.Region(db.Box(bbox.left, low, bbox.right, high))
            for level in (2, 4):
                if not (metal(level) & strip).is_empty():
                    raise ValueError(f"Metal{level} in centroid row gap")
            result["row_gap_nm"] = high - low
    return result


def series_readback(path, snapshot, tech):
    """Check each routed bank individually, including those embedded beside MOS."""
    import klayout.db as db
    from mg.hybrid import _guard_bounds

    layout = db.Layout()
    layout.read(str(path))
    if layout.dbu != 0.001 or len(layout.top_cells()) != 1:
        raise ValueError("Invalid series array database units or hierarchy")
    top = layout.top_cell()
    markers = db.Region(top.begin_shapes_rec(layout.layer(*tech.res_marker))).merged()
    results = []
    for group in snapshot["matching"]:
        if group.get("role") not in ("series_resistor", "matched_resistor"):
            continue
        # Embedded rows have a single global band number. Restore the local
        # row index and isolate only the markers within this bank's guard.
        units = {}
        for i, row in enumerate(group["grid"]):
            for name in row + group["edge_dummies"][i]:
                uid = name + "[0]"
                units[uid] = dict(snapshot["devices"][uid], row=i)
        box, loop = _guard_bounds(units.values(), tech, [])
        rings = [
            dict(r, rows=list(range(len(group["grid"]))))
            for r in snapshot["guard_rings"]
            if r.get("scope") == "devices" and db.Box(*r["bounds_nm"]) == loop
        ]
        local = dict(
            devices=units,
            matching=[group],
            terminals=[],
            guard_rings=rings,
            substrate=group["substrate"],
            metrics=dict(floorplan=dict(guard_scope="devices")),
        )
        results.append(_marker_evidence(local, tech, "res", units, markers & db.Region(box), layout))
    return results
