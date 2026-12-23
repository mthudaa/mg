"""Flat IHP analog backend for the checked pipeline. All geometry uses nm."""

from collections import defaultdict
import json
import re
from pathlib import Path

import klayout.db as db

from mg.ihp_placement import floorplan
from mg.ihp_tracks import direct_columns, plan_tracks
from mg.ihp_cells import MOS
from mg.macro import validate_identifier
from mg.netlist_check import validate_layout_netlist

# Shared lower stack of the two IHP processes.
METAL = (8, 10, 30, 50, 67, 126)
CUT = (19, 29, 49, 66, 125)

# Hybrid placement policy, independent of the process metal spacing rules.
MIN_VDD_GAP_NM = 500


def _check_supply_edges(islands, find, roots, devices, rails, errors):
    """Check the actual M3 bars and metal between the bars and MOS rows."""
    results = {}
    for net, spec in rails.items():
        top = spec["use"] == "POWER"
        kind = "pmos" if top else "nmos"
        row = [d for d in devices.values() if d["kind"] == kind]
        if not row:
            continue
        edge = max(d["y"] + d["h"] for d in row) if top else min(d["y"] for d in row)
        edge = round(edge * 1000)
        y, half = spec["y_nm"], spec["half_width_nm"]
        gap = (y - edge if top else edge - y) - half
        if gap < 0:
            errors.append(f"{net} rail overlaps outer diffusion")
            continue
        left = min(round(d["x"] * 1000) for d in row)
        right = max(round((d["x"] + d["w"]) * 1000) for d in row)
        bar = db.Region(db.Box(left, y - half, right, y + half))
        window = db.Region(db.Box(left, edge, right, y - half if top else y + half))
        free = window
        for layer, polygons in islands.items():
            for i, poly in enumerate(polygons):
                names = roots.get(find((layer, i)), set())
                if names == {net}:
                    if layer == 3:
                        bar -= db.Region(poly)
                        if top:
                            # A wider physical bar can cover the planned gap.
                            # Narrow vertical feeds only occupy part of the row.
                            free = free - db.Region(poly)
                elif not (window & db.Region(poly)).is_empty():
                    errors.append(f"Metal {layer} enters the {net} supply channel")
        if not bar.is_empty():
            errors.append(f"Incomplete M3 rail over {net} bank")
        if top:
            gap = 0 if free.is_empty() else free.bbox().top - edge
            if gap < MIN_VDD_GAP_NM:
                errors.append(f"{net} rail gap {gap} nm below {MIN_VDD_GAP_NM} nm minimum")
        results[net] = dict(
            gap_nm=gap,
            edge_nm=edge,
            bank_x_nm=(left + right) // 2,
            bank_left_nm=left,
            bank_right_nm=right,
            **spec,
        )
    return results


def _check_guard_gaps(power, guards, islands, errors):
    """Read the open strip between each MOS body loop and its supply bar."""
    for net, rail in power.items():
        top = rail["use"] == "POWER"
        edge = rail["edge_nm"]
        # Exclude outer substrate frames and side banks. The closest
        # enclosing same-net loop is the device guard, also inside DNW.
        banks = [
            b
            for g in guards
            if g["net"] == net
            for b in [db.Box(*g["bounds_nm"])]
            if b.bottom <= edge <= b.top and b.left <= rail["bank_x_nm"] <= b.right
        ]
        if not banks:
            errors.append(f"No enclosing {net} MOS guard ring")
            continue
        body = min(banks, key=lambda b: b.height())
        y = body.top if top else body.bottom
        left = max(body.left, rail["bank_left_nm"])
        right = min(body.right, rail["bank_right_nm"])
        # Subtract actual metal across the common span. Local supply
        # stripes can bridge the gap without moving a horizontal edge.
        window = db.Region(db.Box(left, y, right, rail["y_nm"]))
        ring = db.Region(db.Box(left, y - 270, right, y + 270))
        for level in (1, 3):
            for poly in islands[level]:
                window -= db.Region(poly)
                if level == 1:
                    ring -= db.Region(poly)
        if not ring.is_empty():
            errors.append(f"Incomplete M1 body ring under {net} rail")
        gap = window.bbox().height() if not window.is_empty() else 0
        rail["guard_gap_nm"] = gap
        if not 500 <= gap <= 1000 or (rail["y_nm"] > y) != top:
            errors.append(f"{net} rail to guard ring gap {gap} nm outside 500..1000 nm")


def _route_ends(routes, terminals, guards, power, via_centers, return_bus):
    """Find free ends of explicit Manhattan runs, including connected stubs."""
    contacts = defaultdict(list)
    for _, net, layer, x, y in terminals:
        contacts[net, layer].append((x, y))
    runs = defaultdict(list)
    for r in routes:
        if r["start_nm"] != r["end_nm"]:
            runs[r["net"], r["layer"]].append(db.Box(*r["start_nm"], *r["end_nm"]))
    loops = [(g["net"], db.Box(*g["bounds_nm"])) for g in guards]
    if return_bus:
        loops.append((return_bus["net"], db.Box(*return_bus["bounds_nm"])))
    dangling = []
    nearby = defaultdict(list)
    for level, centers in via_centers.items():
        for p in centers:
            nearby[level, p.x // 1000, p.y // 1000].append(p)

    def hits_via(layer, pt):
        return any(
            max(abs(p.x - pt.x), abs(p.y - pt.y)) <= 330
            for k in (layer, layer - 1)
            for x in range((pt.x - 330) // 1000, (pt.x + 330) // 1000 + 1)
            for y in range((pt.y - 330) // 1000, (pt.y + 330) // 1000 + 1)
            for p in nearby.get((k, x, y), ())
        )

    for (net, layer), segments in runs.items():
        for segment in segments:
            for pt in (segment.p1, segment.p2):
                if any(other is not segment and other.contains(pt) for other in segments):
                    continue
                if any(x == pt.x and y == pt.y for x, y in contacts[net, layer]):
                    continue
                if hits_via(layer, pt):
                    continue
                if layer == 1 and any(
                    n == net and box.enlarged(270).contains(pt) and not box.enlarged(-270).contains(pt)
                    for n, box in loops
                ):
                    continue
                if layer == 3 and power.get(net, {}).get("y_nm") == pt.y:
                    continue
                dangling.append(dict(net=net, layer=layer, xy_nm=[pt.x, pt.y]))
    return dangling


def _check_slot_sides(channels, devices, errors):
    """Compare routed channel positions against the actual active extents."""
    if not any("slot_side" in channel for channel in channels):
        return
    bounds = {}
    for device in (devices or {}).values():
        kind = device.get("kind")
        if kind not in ("pmos", "nmos"):
            continue
        key = device["row"], kind
        low, high = bounds.get(key, (float("inf"), -float("inf")))
        bounds[key] = (
            min(low, round(device["y"] * 1000)),
            max(high, round((device["y"] + device["h"]) * 1000)),
        )
    active = sorted(row for row, _ in bounds)
    for channel in channels:
        if "slot_side" not in channel:
            continue
        row, kind = channel["row"], channel["polarity"]
        policy = channel["slot_side"]
        default = "above" if kind == "nmos" else "below"
        first = row - int(channel.get("edge") == "top")
        last = row + int(channel.get("edge") == "bottom")
        dual = bool(active and active[0] < first and last < active[-1])
        if channel.get("centroid_perimeter"):
            # Only a complete standalone array can expose both outside
            # edges. Never waive the side checks of a mixed MOS stack.
            edges = [c.get("edge") for c in channels]
            if (
                edges not in (["split"], ["bottom", "top"])
                or active != [c["row"] for c in channels]
                or not all(c.get("centroid_perimeter") and (c["row"], kind) in bounds for c in channels)
            ):
                errors.append(f"Invalid standalone centroid on row {row}")
                continue
            default = {"bottom": "below", "top": "above", "split": "both"}[channel["edge"]]
            dual = default == "both"
        if (row, kind) not in bounds or policy != ("both" if dual else default):
            errors.append(f"Invalid {kind} slot orientation on row {row}")
            continue
        bottom, top = bounds[row, kind]
        for net, y in channel["tracks_nm"].items():
            side = channel.get("track_sides", {}).get(net, policy)
            above = side == "above"
            if (
                side not in ("above", "below")
                or (not dual and side != default)
                or (first != last and above != (row == last))
                or (above and y - 230 < top)
                or (not above and y + 230 > bottom)
            ):
                errors.append(f"{net} interconnect on wrong side of {kind} row {row}")


def _check_direct_feeds(power, channels, terminals, devices, islands, via_centers, errors):
    """Require a continuous M3 stripe and redundant cuts for boundary D/S sites."""
    for name, rail in power.items():
        if "direct_feeds" not in rail:
            continue
        inward = 1 if rail["use"] == "GROUND" else -1
        rows = {ch["row"] for ch in channels if ch.get("inward") == inward}
        sites = set()
        for uid, net, _, x, y in terminals:
            if net != name or not uid.endswith((".S", ".D")):
                continue
            d = devices.get(uid[:-2])
            if d and d["row"] in rows and not d.get("dummy"):
                sites.add((x, y))
        rail["edge_contacts"] = len(sites)
        rail["edge_columns"] = len({x for x, _ in sites})
        for x, y in sorted(sites):
            stripe = db.Region(db.Box(x - 200, y, x + 200, rail["y_nm"]))
            if not any((stripe - db.Region(poly)).is_empty() for poly in islands[3]):
                errors.append(f"Missing direct {name} feed at {x},{y}")
            for level in (1, 2):
                # A via pair is centred on the diffusion landing. Count
                # actual cut centres along either axis, excluding neighbours.
                count = sum(
                    (p.x == x or p.y == y) and abs(p.x - x) + abs(p.y - y) <= 300 for p in via_centers[level]
                )
                if count < 2:
                    errors.append(f"Insufficient Via{level} cuts for {name} at {x},{y}")


def _island_index(polygons, pitch=8000):
    """Index resistor contacts by tile. Keep long rails in a separate list.

    Return candidate indices in the original order. The caller still tests
    membership against exact polygons, including holes and boundary points.
    """
    buckets = defaultdict(list)
    long_runs = []
    for i, polygon in enumerate(polygons):
        box = polygon.bbox()
        left, right = box.left // pitch, box.right // pitch
        bottom, top = box.bottom // pitch, box.top // pitch
        if (right - left + 1) * (top - bottom + 1) > 64:
            long_runs.append(i)
            continue
        for x in range(left, right + 1):
            for y in range(bottom, top + 1):
                buckets[x, y].append(i)

    def candidates(point):
        local = buckets.get((point.x // pitch, point.y // pitch), ())
        return sorted([*local, *long_runs]) if long_runs else local

    return candidates


def verify_routes(
    path,
    terminals,
    devices=None,
    shared=(),
    *,
    tech=None,
    rails=None,
    channels=(),
    guards=None,
    routes=(),
    return_bus=None,
    isolation=None,
    bridge_plan=None,
):
    """Read back metal islands, union through actual cuts, compare net partitions."""
    layout = db.Layout()
    layout.read(str(path))
    cell = layout.top_cell()
    islands = {}
    parent = {}

    def find(key):
        while key != parent[key]:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    spatial = {}

    def locate(layer, point):
        if layer not in spatial:
            spatial[layer] = _island_index(islands[layer])
        for i in spatial[layer](point):
            if islands[layer][i].inside(point):
                return find((layer, i))
        return None

    metals = tech.metals if tech else {n: (n, 0) for n in METAL}
    cuts = tech.vias if tech else [(n, 0) for n in CUT]
    for layer, gds in metals.items():
        islands[layer] = list(db.Region(cell.shapes(layout.layer(*gds))).merged().each())
        for i in range(len(islands[layer])):
            parent[layer, i] = (layer, i)
    missing = []
    # In a SKY MIM the upper plate is a separate conductor above M3.
    # Cuts inside CAPM land there, not on the bottom M3 plate.
    mim = db.Region(cell.shapes(layout.layer(*tech.local[3]))) if tech and tech.local else None
    # GF180 option A. Via2 contacts inside FuseTop connect M3 to the
    # separate upper plate. Include the plate as a real conductor so that
    # distinct M3 islands touching one plate still short in this check.
    plate = getattr(tech, "mim_m2m3_plate", ())
    if plate and any("_m2m3_" in d.get("model", "").lower() for d in (devices or {}).values()):
        islands["plate"] = list(db.Region(cell.shapes(layout.layer(*plate))).merged().each())
        for i in range(len(islands["plate"])):
            parent["plate", i] = ("plate", i)
    via_centers = defaultdict(list)
    for i, cut in enumerate(cuts):
        for via in cell.shapes(layout.layer(*cut)).each():
            pt = via.bbox().center()
            if rails or routes:
                via_centers[i + 1].append(pt)
            if i == 2 and mim is not None and any(p.inside(pt) for p in mim.each()):
                continue
            a, b = [locate(layer, pt) for layer in list(metals)[i : i + 2]]
            if i == 1 and "plate" in islands:
                upper = locate("plate", pt)
                if upper is not None:
                    a = upper
            if a is None or b is None:
                missing.append(f"via{i + 1}@{pt}")
            else:
                parent[a] = b
    nets, roots = defaultdict(set), defaultdict(set)
    for name, net, layer, x, y in terminals:
        root = locate(layer, db.Point(x, y))
        if root is None:
            missing.append(name)
        else:
            nets[net].add(root)
            roots[root].add(net)
    opens = sorted(n for n, parts in nets.items() if len(parts) != 1)
    shorts = [sorted(group) for group in roots.values() if len(group) > 1]
    errors = []
    if devices is not None:
        active = db.Region(cell.shapes(layout.layer(*(tech.active if tech else (1, 0))))).merged()
        poly = db.Region(cell.shapes(layout.layer(*(tech.poly if tech else (5, 0)))))
        gates = [p.bbox().center() for p in (active & poly).merged().each()]
        if tech and any(d.get("dual_gate") for d in devices.values()):
            expected_contacts = db.Region()
            for uid, _, _, x, y in terminals:
                name, _, role = uid.rpartition(".")
                if role in ("G", "G2") and devices.get(name, {}).get("dual_gate"):
                    expected_contacts.insert(db.Box(x - 1, y - 1, x + 1, y + 1))
            for mask in (tech.poly, tech.contact, *tech.local[:2]):
                actual = db.Region(cell.begin_shapes_rec(layout.layer(*mask)))
                if not (expected_contacts - actual).is_empty():
                    errors.append(f"Missing dual gate connection on {mask}")
        expected = [d["center_nm"] for d in devices.values() if d["kind"] in MOS]
        if sorted(expected) != sorted([pt.x, pt.y] for pt in gates):
            errors.append("GDS channel count or position differs from placement")
        reference = [d for d in devices.values() if "channel_nm" in d]
        if reference:
            channel_shapes = db.Region()
            for device in reference:
                x, y = device["center_nm"]
                length, width = device["channel_nm"]
                channel_shapes.insert(
                    db.Box(x - length // 2, y - width // 2, x + length // 2, y + width // 2)
                )
            if len(reference) != len(expected) or not (channel_shapes ^ (active & poly)).is_empty():
                errors.append("GDS MOS channel differs from generator PCell")
        for pair in shared:
            points = [db.Point(*devices[m]["center_nm"]) for m in pair["members"]]
            points.append(db.Point(*pair["center_nm"]))
            if not any(all(region.inside(pt) for pt in points) for region in active.each()):
                errors.append("Disconnected active region for " + str(pair["members"]))
    power = _check_supply_edges(islands, find, roots, devices, rails or {}, errors)
    _check_slot_sides(channels, devices, errors)
    bridge_check = None
    if bridge_plan and tech:
        from mg.bridge_audit import audit_bridges

        try:
            bridge_check = audit_bridges(bridge_plan, guards or (), routes, tech, cell)
        except ValueError as exc:
            errors.append(str(exc))
    _check_direct_feeds(power, channels, terminals, devices, islands, via_centers, errors)
    floating = []
    if routes:
        for layer, index in parent:
            if not roots.get(find((layer, index))):
                box = islands[layer][index].bbox()
                floating.append(dict(layer=layer, bounds_nm=[box.left, box.bottom, box.right, box.top]))
    if floating:
        errors.append(f"{len(floating)} metal islands without a terminal")
    if guards is not None:
        _check_guard_gaps(power, guards, islands, errors)
    if isolation and isolation.get("effective") == "body_domains":
        from mg.body_domains import verify

        errors.extend(verify(layout, cell, tech, isolation, guards or (), devices))
    elif isolation and isolation.get("contains_dnwell"):
        from mg.hybrid_isolation import verify_masks

        errors.extend(
            verify_masks(
                layout,
                cell,
                tech,
                isolation,
                guards or (),
                devices=devices,
                terminals=terminals,
                rail_edge=not any("level" in ch for ch in channels),
            )
        )
    dangling = _route_ends(routes, terminals, guards or (), power, via_centers, return_bus)
    for item in dangling:
        errors.append(f"Free {item['net']} wire end on M{item['layer']} at {item['xy_nm']}")
    return dict(
        power_rails=power,
        bridge_check=bridge_check,
        dangling_ends=dangling,
        floating_metal=floating,
        clean=bool(terminals) and not (opens or shorts or missing or errors),
        placement_errors=errors,
        opens=opens,
        shorts=shorts,
        missing_access_points=missing,
    )


def _rect(box):
    return " ".join(f"{v / 1000:.3f}" for v in (box.left, box.bottom, box.right, box.top))


def _abstract(
    folder, cell, width, height, pins, upper_layers, *, metal="Metal", upper_box=None, supply_layer=3
):
    lines = [
        "VERSION 5.8 ;",
        "BUSBITCHARS \"[]\" ;",
        'DIVIDERCHAR "/" ;',
        f"MACRO {cell}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  SIZE {width / 1000:.3f} BY {height / 1000:.3f} ;",
        "  SYMMETRY X Y ;",
    ]
    boundary = db.Box(0, 0, width, height)
    obs = db.Region(boundary)
    for name, (direction, use, box) in pins.items():
        layer = 3 if use == "SIGNAL" else supply_layer
        lines.extend(
            [
                f"  PIN {name}",
                f"    DIRECTION {direction} ;",
                f"    USE {use} ;",
                "    PORT",
                f"      LAYER {metal}{layer} ;",
                f"        RECT {_rect(box)} ;",
                "    END",
                f"  END {name}",
            ]
        )
        if layer == 3:
            obs -= db.Region(box.enlarged(300))
    lines.extend(
        [
            "  OBS",
            f"    LAYER {metal}1 ;",
            f"      RECT {_rect(boundary)} ;",
            f"    LAYER {metal}2 ;",
            f"      RECT {_rect(boundary)} ;",
            f"    LAYER {metal}3 ;",
        ]
    )
    lines.extend(f"      RECT {_rect(poly.bbox())} ;" for poly in obs.decompose_trapezoids_to_region().each())
    for layer in upper_layers:
        lines.extend([f"    LAYER {layer} ;", f"      RECT {_rect(upper_box or boundary)} ;"])
    lines.extend(["  END", f"END {cell}", "END LIBRARY"])
    lef = folder / f"{cell}.lef"
    lef.write_text("\n".join(lines) + "\n")
    verilog = folder / f"{cell}.v"
    signals = [f"{d.lower()} {n}" for n, (d, use, _) in pins.items() if use == "SIGNAL"]
    supplies = [f"inout {n}" for n, (_, use, _) in pins.items() if use != "SIGNAL"]
    if supply_layer == 4:
        # MG compositions explicitly wire both rails during synthesis.
        header = ", ".join(pins)
        declarations = "\n".join(f"{direction.lower()} {name};" for name, (direction, _, _) in pins.items())
        verilog.write_text(f"module {cell}({header});\n{declarations}\nendmodule\n")
        return {"lef": str(lef), "verilog": str(verilog)}
    verilog.write_text(
        f"module {cell}(\n"
        + ",\n".join(signals)
        + ("\n`ifdef USE_POWER_PINS\n, " + ", ".join(supplies) + "\n`endif" if supplies else "")
        + "\n);\nendmodule\n"
    )
    return {"lef": str(lef), "verilog": str(verilog)}


def _bindings(tile):
    """Map physical electrodes to logical terminals, including the shared stripe."""
    for i, (inst, k) in enumerate(tile.units):
        kind = inst["kind"]
        if tile.shared:
            mid = tile.shared[i]
            keys = {mid: "MID", 2 - mid: f"X{i}", 1: f"G{i}", 3: "B"}
            pins = [keys[j] for j in range(4)]
        elif kind in MOS:
            pins = list("DGSB")
        elif kind == "cap":
            pins = ["C1", "C2"]
        elif kind == "res":
            pins = ["R1", "R2", "BN"]
        else:
            pins = ["C", "B", "E", "BN"][: len(inst["nodes"])]
        logical = list("DGSB") if kind in MOS else pins
        for term, key, net in zip(logical, pins, inst["nodes"], strict=True):
            layer, x, y, ex = tile.primitive.access[key]
            yield f"{inst['name']}[{k}].{term}", term, net, layer, tile.x + x, tile.y + y, tile.x + ex


def pair_metrics(ports, routes, trunks, compact):
    """Compare routed input/output bars, vertical branches and cut counts."""
    names = {name.lower(): name for name in ports}
    pairs = []

    def length(net):
        rows = [r for r in routes if r["net"] == net]
        branches = sum(r["y_nm"] - y for r in rows for _, y in r["drops_nm"])
        bars = sum(r["right_nm"] - r["left_nm"] for r in rows)
        ys = trunks.get(net, [])
        spine = max(ys) - min(ys) if ys else 0
        cuts = sum(len(r["drops_nm"]) for r in rows) * (2 if compact else 1) + len(ys)
        return (bars + branches + spine) / 1000, cuts

    for stem in ("in", "vin", "out", "vout"):
        if {stem + "p", stem + "n"} <= names.keys():
            p, n = names[stem + "p"], names[stem + "n"]
            a, va = length(p)
            b, vb = length(n)
            pairs.append(
                dict(
                    p=p,
                    n=n,
                    length_p_um=a,
                    length_n_um=b,
                    mismatch_um=abs(a - b),
                    vias_p=va,
                    vias_n=vb,
                    scope="M2 drops, M3 bars and M4 spines",
                )
            )
    return pairs


def compile_layout(
    text, profile, cell_name, outdir, gds_path, write_views, *, hints=None, plan_only=False, edits=None
):
    checked = validate_layout_netlist(text, profile)
    if re.search(r"(?im)^\s*\.(?!(?:subckt|ends|end)\b)", text):
        raise ValueError("IHP requires a self-contained subcircuit without directives")
    ports = checked["metrics"]["ports"]
    for port in ports:
        validate_identifier(port, "IHP port")
    names = {p.upper(): p for p in ports}
    if len(names) != len(ports):
        raise ValueError("IHP port names must be unique ignoring case")
    conv = profile.conventions
    uses = {n: use for key, use in (("ground_names", "GROUND"), ("supply_names", "POWER")) for n in conv[key]}
    folder = Path(outdir)
    from mg.ihp_analog import analog_style, build_ota

    analog = analog_style(checked, hints, edits)
    if analog:
        return build_ota(
            analog, profile, cell_name, folder, gds_path, write_views, plan_only, hints or {}, uses
        )
    tiles, bands, patterns, hints = floorplan(checked, profile, folder, hints, edits)
    layout = db.Layout()
    layout.dbu = 0.001
    cell = layout.create_cell(cell_name)

    def draw(layer, box, datatype=0):
        cell.shapes(layout.layer(layer, datatype)).insert(box)

    def pad(layer, x, y, dx, dy):
        draw(layer, db.Box(x - dx, y - dy, x + dx, y + dy))

    terminals, devices, shared = [], {}, []
    roles, centers = defaultdict(set), defaultdict(list)
    for t in tiles:
        source, primitive = t.primitive.layout, t.primitive.cell
        for layer in source.layer_indexes():
            shapes = db.Region(primitive.shapes(layer)).transformed(db.Trans(t.x, t.y))
            dest = cell.shapes(layout.layer(source.get_info(layer)))
            dest.insert(shapes)
            # SG13CMOS5L imports the PNP well by its PDK recognition tag.
            if source.get_info(layer).layer == 63:
                for tag in primitive.shapes(layer).each():
                    if tag.is_text():
                        dest.insert(tag.text.transformed(db.Trans(t.x, t.y)))
        if t.shared:
            shared.append(
                dict(
                    members=[f"{d['name']}[{k}]" for d, k in t.units],
                    net=t.units[0][0]["nodes"][t.shared[0]],
                    center_nm=[t.x, t.y],
                )
            )
        for i, (d, k) in enumerate(t.units):
            uid = f"{d['name']}[{k}]"
            gate = t.primitive.gates[i] if t.primitive.gates else 0
            center = [t.x + gate, t.y] if d["kind"] in MOS else [t.bounds.center().x, t.bounds.center().y]
            centers[d["name"]].append(center)
            left = t.x if t.shared and i else t.bounds.left
            right = t.x if t.shared and not i else t.bounds.right
            devices[uid] = dict(
                kind=d["kind"],
                model=d["model"],
                row=t.row,
                center_nm=center,
                x=left / 1000,
                y=t.bounds.bottom / 1000,
                w=(right - left) / 1000,
                h=t.bounds.height() / 1000,
                terminals={},
            )
        for uid, term, net, layer, x, y, ex in _bindings(t):
            n = names.setdefault(net, net)
            roles[n].add(term)
            devices[uid.rsplit(".", 1)[0]]["terminals"][term] = n
            terminals.append((uid, n, layer, x, y))
    matching = []
    for seq in patterns:
        group = list(dict.fromkeys(seq))
        centroids = [[sum(axis) / len(axis) for axis in zip(*centers[d])] for d in group]
        matching.append(
            dict(
                pattern=seq,
                devices=group,
                centroids_nm=centroids,
                common_centroid=centroids[0] == centroids[1],
            )
        )
    for rule in hints.get("array", []):
        if "common_centroid" not in rule:
            continue
        sides = rule["common_centroid"]
        centroids = []
        for side in sides:
            coords = [xy for name in side for xy in centers[name]]
            centroids.append([sum(axis) / len(axis) for axis in zip(*coords)])
        if centroids[0] != centroids[1]:
            raise ValueError("IHP array placement violates requested common centroid")
        matching.append(
            dict(pattern=rule["devices"], devices=sides, centroids_nm=centroids, common_centroid=True)
        )
    if not set(ports) <= roles.keys():
        raise ValueError("every IHP port must connect to a device terminal")
    # Reserve peripheral columns only for fanout or obstructed links.
    sites = defaultdict(list)
    for tile in tiles:
        for _, _, net, _, _, _, escape in _bindings(tile):
            sites[names[net]].append(escape)
    occurrences = defaultdict(list)
    for i, (band, _) in enumerate(bands):
        for net in {net for t in band for d, _ in t.units for net in d["nodes"]}:
            occurrences[names[net]].append(i)
    right = max(t.bounds.right for t in tiles)
    trunks = {n for n, v in occurrences.items() if len(v) > 1}
    blocked = [(shape.bbox().left, shape.bbox().right) for shape in cell.shapes(layout.layer(50, 0)).each()]
    links = direct_columns(sites, trunks, uses, blocked)
    peripheral = sorted(trunks - links.keys())
    from mg.vertical_tracks import pack_columns

    compact = hints.get("routing_style", "compact") == "compact"
    windows = {
        n: (occurrences[n][0], occurrences[n][-1]) for n in peripheral if compact and n.upper() not in uses
    }
    # Separate bands already include via and M4 end clearance.
    owners = pack_columns(peripheral, windows, 1)
    slots = {n: j for j, n in enumerate(dict.fromkeys(owners.values()))}
    trunks = {**links, **{n: right + 1200 + slots[owners[n]] * 800 for n in peripheral}}
    width = max(15740, max([right, *trunks.values()]) + 3900)
    pins = {}
    lengths = {"Metal2": 0, "Metal3": 0, "Metal4": 0}
    routing = []
    lanes_used = 0
    ends = defaultdict(list)
    for index, (band, track) in enumerate(bands):
        escapes = defaultdict(set)
        for t in band:
            for _, _, net, _, x, y, ex in _bindings(t):
                escapes[names[net]].add((ex, y))
        exposed = {net for net in escapes if net in ports and index == occurrences[net][-1]}
        lanes = plan_tracks(escapes, trunks, exposed, uses, width, compact)
        lanes_used += len(lanes)
        for lane in lanes:
            dy = 1100 if lane[0].power else 300
            track += dy
            for span in lane:
                net = span.net
                drops = sorted(escapes[net])
                if net in trunks:
                    ends[net].append(track)
                lengths["Metal2"] += sum(track - y for x, y in drops)
                lengths["Metal3"] += span.right - span.left
                routing.append(
                    dict(net=net, y_nm=track, left_nm=span.left, right_nm=span.right, drops_nm=drops)
                )
                if plan_only:
                    continue
                for x, y in drops:
                    if compact:
                        # Pair cuts along M2 to preserve the escape pitch.
                        # Four contacts fit within the wide power bars.
                        offsets = (-630, -210, 210, 630) if span.power else (-210, 210)
                        draw(10, db.Box(x - 150, y - 150, x + 150, track + offsets[-1] + 170))
                        if not span.power:
                            pad(30, x, track, 150, 380)
                        for offset in offsets:
                            pad(29, x, track + offset, 95, 95)
                    else:
                        draw(10, db.Box(x - 150, y - 150, x + 150, track + 150))
                        pad(29, x, track, 95, 95)
                if net in trunks:
                    pad(49, trunks[net], track, 95, 95)
                bar = db.Box(span.left, track - dy, span.right, track + dy)
                draw(30, bar)
                if span.pin_left is not None:
                    box = (
                        bar
                        if span.power
                        else db.Box(span.pin_left, track - dy, span.pin_left + 2100, track + dy)
                    )
                    draw(30, box, 2)
                    draw(30, db.Text(net, db.Trans(box.center())), 25)
                    terminals.append((net, net, 30, box.center().x, track))
                    direction = (
                        "INOUT"
                        if span.power
                        else "INPUT"
                        if roles[net] == {"G"}
                        else ("OUTPUT" if roles[net] <= {"D", "S", "G"} else "INOUT")
                    )
                    pins[net] = direction, uses.get(net.upper(), "SIGNAL"), box
            track += dy + (500 if compact and not lane[0].power else 800)
    lengths["Metal4"] = sum(max(ys) - min(ys) for ys in ends.values())
    height = track + 500
    metrics = dict(
        diff_pairs=pair_metrics(ports, routing, ends, compact),
        routing_style="compact" if compact else "reference",
        tracks=lanes_used,
        route_length_um={k: v / 1000 for k, v in lengths.items()},
        width_um=width / 1000,
        height_um=height / 1000,
        units=len(devices),
        nets=len(roles),
        rows=len(bands),
        shared_diffusions=len(shared),
        vertical_trunks=len(peripheral),
        vertical_columns=len(slots),
        direct_links_nm=links,
        common_centroids=sum(m["common_centroid"] for m in matching),
    )
    snap = dict(
        backend="ihp",
        pdk=profile.name,
        cell=cell_name,
        metrics=metrics,
        devices=devices,
        terminals=terminals,
        bbox=[0, 0, width / 1000, height / 1000],
        size_um=[width / 1000, height / 1000],
        matching=matching,
        shared_diffusion=shared,
        hints=hints,
        failures=[],
        routing=routing,
        nets={n: dict(routed=None) for n in roles},
    )
    if not plan_only:
        for n, x in trunks.items():
            draw(50, db.Box(x - 160, min(ends[n]) - 160, x + 160, max(ends[n]) + 160))
    return finish(layout, cell, folder, gds_path, write_views, plan_only, pins, snap)


def finish(layout, cell, folder, gds_path, write_views, plan_only, pins, snap, *, tech=None):
    metrics, devices, terminals = snap["metrics"], snap["devices"], snap["terminals"]
    width, height = (round(v * 1000) for v in snap["size_um"])
    shared, roles, cell_name = snap["shared_diffusion"], snap["nets"], snap["cell"]
    report = folder / "layout.json"
    if plan_only:
        from xml.sax.saxutils import escape

        preview = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}">',
            '<rect width="100%" height="100%" fill="#102339"/>',
        ]
        for name, device in devices.items():
            x, y, w, h = (round(1000 * device[key]) for key in ("x", "y", "w", "h"))
            y = height - y - h
            fill = {"pmos": "#e8b56d", "nmos": "#75c9b0"}.get(device["kind"], "#a6c1e8")
            size = min(460, w // max(1, len(name)), h // 3)
            preview.append(
                f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{fill}" '
                'stroke="#102339" stroke-width="45"/>'
            )
            preview.append(
                f'<text x="{x + w // 2}" y="{y + h // 2}" text-anchor="middle" '
                f'font-size="{size}" font-family="monospace">{escape(name)}</text>'
            )
        for uid, net, _, x, y in terminals:
            preview.append(
                f'<circle cx="{x}" cy="{height - y}" r="80" fill="#bb2752">'
                f'<title>{escape(uid)} {escape(net)}</title></circle>'
            )
        (folder / "layout.svg").write_text("\n".join(preview + ["</svg>"]))
        report.write_text(json.dumps(snap, indent=2) + "\n")
        return snap
    boundary = tech.boundary if tech else (189, 4)
    cell.shapes(layout.layer(*boundary)).clear()
    cell.shapes(layout.layer(*boundary)).insert(db.Box(0, 0, width, height))
    layout.write(str(gds_path))
    verification = verify_routes(
        gds_path,
        terminals,
        devices,
        shared,
        tech=tech,
        rails=metrics.get("floorplan", {}).get("power_rails"),
        channels=metrics.get("floorplan", {}).get("channels", ()),
        guards=snap.get("guard_rings") if metrics.get("placement_style") == "hybrid" else None,
        routes=snap["routing"] if metrics.get("placement_style") == "hybrid" else (),
        return_bus=snap.get("return_bus"),
        isolation=metrics.get("isolation"),
        bridge_plan=metrics.get("floorplan"),
    )
    if tech and any(g.get("role") in ("series_resistor", "matched_resistor") for g in snap["matching"]):
        from mg.centroid import series_readback

        verification["resistor_arrays"] = series_readback(gds_path, snap, tech)
    snap["verification"] = verification
    snap["nets"] = {n: dict(routed=verification["clean"]) for n in roles}
    snap["failures"] = [
        dict(net=str(item), cause=key, detail="GDS connectivity", suggested_action="inspect GDS")
        for key in ("shorts", "opens", "missing_access_points", "placement_errors")
        for item in verification[key]
    ]
    report.write_text(json.dumps(snap, indent=2) + "\n")
    upper = [
        name
        for layer, name in zip(METAL[3:], ("Metal4", "Metal5", "TopMetal1"))
        if not cell.shapes(layout.layer(layer, 0)).is_empty()
    ]
    metal = tech.lef if tech else "Metal"
    if tech:
        # An unused fourth metal is the parent's PDN landing layer.
        # Advertising a full obstruction there blocks both M3 supply pins.
        upper = [
            name
            for mask, name in ((tech.metals[4], metal + "4"), *tech.upper)
            if not cell.shapes(layout.layer(*mask)).is_empty()
        ]
    supply_layer = 3
    upper_box = None
    if "composition_access" in metrics:
        access = metrics["composition_access"]
        upper_box = db.Box(*access["core_nm"])
        supply_layer = access["supply_layer"]
        if not access["core_m4"]:
            upper = [name for name in upper if name != metal + "4"]
    views = (
        _abstract(
            folder,
            cell_name,
            width,
            height,
            pins,
            upper,
            metal=metal,
            upper_box=upper_box,
            supply_layer=supply_layer,
        )
        if write_views
        else {}
    )
    return dict(
        pdk=snap["pdk"],
        metrics=metrics,
        verification=verification,
        dummy_instances=snap.get("dummy_instances", []),
        views=dict(views, layout=str(report)),
    )
