"""Topology-driven, guarded OTA arrays for the common IHP lower metal stack.

All distances are nm. Use the actual Magic PCell contacts and gate centres.
Never split a schematic finger to obtain a matching pattern.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import permutations

import klayout.db as db

from mg import device_generator as dev
from mg.ihp_cells import dimensions, nm


@dataclass
class OTA:
    tail: dict
    inputs: tuple
    mirror: tuple
    cascodes: tuple = ()


def recognize(checked, *, sizes=None):
    """Walk from the tail through the two branches, ordering the diode side first."""
    devices = checked["devices"]
    if len(devices) not in (5, 9):
        return
    names = {p.upper(): p for p in checked["metrics"]["ports"]}
    groups = defaultdict(list)
    for inst in devices:
        if inst["name"].upper().startswith("XDUMMY_") or (
            sizes is None and inst["model"].lower() not in ("sg13_lv_nmos", "sg13_lv_pmos")
        ):
            return
        nodes = tuple(names.get(n.upper(), n.upper()) for n in inst["nodes"])
        groups[inst["kind"]].append(
            dict(inst, nodes=nodes, size=sizes[inst["name"]] if sizes else dimensions(inst))
        )
    for tail in groups["nmos"]:
        common, bias, vss, bulk = tail["nodes"]
        if vss != bulk or common in names.values():
            continue
        inputs = [i for i in groups["nmos"] if i["nodes"][2:] == (common, vss)]
        if len(inputs) != 2:
            continue
        for pair in permutations(inputs):
            drains, gates = [tuple(d["nodes"][i] for d in pair) for i in (0, 1)]
            cascodes = ()
            if len(devices) == 9:

                def stack(kind, pin, nets):
                    return tuple(d for n in nets for d in groups[kind] if d["nodes"][pin] == n)

                nc = stack("nmos", 2, drains)
                if len(nc) != 2:
                    continue
                junctions = tuple(d["nodes"][0] for d in nc)
                pc = stack("pmos", 0, junctions)
                if len(pc) != 2 or any(a["nodes"][1] != b["nodes"][1] for a, b in (nc, pc)):
                    continue
                cascodes = (nc, pc)
                drains = tuple(d["nodes"][2] for d in pc)
            else:
                junctions = drains
            ref, out = junctions
            mirror = tuple(d for n in drains for d in groups["pmos"] if d["nodes"][:2] == (n, ref))
            if len(mirror) != 2:
                continue
            vdd = mirror[0]["nodes"][2]
            if any(d["nodes"][2:] != (vdd, vdd) for d in mirror):
                continue
            rows = (pair, *cascodes, mirror)
            if any(d["nodes"][3] != (vss if d["kind"] == "nmos" else vdd) for row in rows for d in row):
                continue
            if any(a["size"] != b["size"] for a, b in rows):
                continue
            ports = (*gates, bias, out, vdd, vss, *(row[0]["nodes"][1] for row in cascodes))
            if len(set(ports)) != len(ports) or set(ports) != set(names.values()):
                continue
            if len({n for d in devices for n in map(str.upper, d["nodes"])}) != 8 + 3 * len(cascodes):
                continue
            if len({d["name"].upper() for row in rows for d in row} | {tail["name"].upper()}) == len(devices):
                return OTA(tail, pair, mirror, cascodes)


STYLES = {
    "analog": (1550, 2350),
    "analog_dense": (1420, 2120),
    "analog_wide": (1750, 2600),
    "analog_close": (1500, 2400),
}


def analog_style(checked, hints=None, edits=None):
    hints = hints or {}
    if not isinstance(hints, dict):
        raise ValueError("IHP placement hints require an object")
    style = hints.get("routing_style")
    explicit = isinstance(style, str) and style in STYLES
    if (hints or edits is not None) and not explicit:
        return
    if set(hints) - {"routing_style"} or edits is not None:
        raise ValueError("Analog OTA template cannot override placement constraints")
    ota = recognize(checked)
    if ota:
        wt, lt, nt = ota.tail["size"]
        # Guard clearances, via enclosures and poly spacing for this pitch family.
        count = ota.inputs[0]["size"][2]
        if (
            nt == 1
            and count in (1, 2)
            and (not ota.cascodes or count == 2)
            and 1 <= wt <= 4
            and 0.4 <= lt <= 0.6
            and nm(wt) % 20 == 0
            and nm(lt) % 20 == 0
            and all(
                i["size"][2] == count
                and 1 <= i["size"][0] <= 4
                and 0.45 <= i["size"][1] <= 0.55
                and nm(i["size"][0]) % 20 == 0
                and nm(i["size"][1]) % 20 == 0
                for group in (ota.inputs, *ota.cascodes, ota.mirror)
                for i in group
            )
        ):
            return ota
    if explicit:
        raise ValueError("Analog routing requires a supported one- or two-finger differential OTA")


class Canvas:
    def __init__(self, profile, name, folder):
        self.layout = db.Layout()
        self.layout.dbu = 0.001
        self.cell = self.layout.create_cell(name)
        self.folder, self.profile = folder, profile
        self.tiles, self.devices, self.pins = {}, {}, {}
        self.terminals, self.shared, self.dummies = [], [], []
        self.routes = []
        self.vias = Counter()
        self.length = defaultdict(Counter)

    def draw(self, layer, shape, datatype=0):
        self.cell.shapes(self.layout.layer(layer, datatype)).insert(shape)

    def pad(self, layer, x, y, dx, dy):
        self.draw(layer, db.Box(x - dx, y - dy, x + dx, y + dy))

    def wire(self, net, layer, x, y, end, half=150):
        vertical = layer == 30
        x2, y2 = (x, end) if vertical else (end, y)
        self.draw(layer, db.Box(min(x, x2) - half, min(y, y2) - half, max(x, x2) + half, max(y, y2) + half))
        self.length[net][layer] += abs(end - (y if vertical else x))
        self.routes.append(dict(net=net, layer=layer, start_nm=[x, y], end_nm=[x2, y2]))

    def via(self, net, cut, x, y):
        self.pad(cut, x, y, 95, 95)
        self.vias[net] += 1
        if cut == 19:
            self.pad(8, x, y, 165, 105)

    def double(self, net, cut, x, y, horizontal=False):
        for offset in (-210, 210):
            self.via(net, cut, x + offset if horizontal else x, y if horizontal else y + offset)
        for layer in {19: (8, 10), 29: (10, 30), 49: (30, 50)}[cut]:
            if layer == 8:
                self.pad(layer, x, y, 375 if horizontal else 165, 105 if horizontal else 315)
            else:
                self.pad(layer, x, y, 360 if horizontal else 150, 150 if horizontal else 360)

    def bridge(self, net, x, y, sign):
        # Four parallel Via3 cuts stay on their own side of the row.
        for offset in (250, 670, 1090, 1510):
            self.via(net, 49, x, y + sign * offset)
        for layer in (30, 50):
            self.pad(layer, x, y + sign * 880, 150, 780)

    def pin(self, net, box, direction="INPUT", use="SIGNAL"):
        self.draw(30, box)
        self.draw(30, box, 2)
        self.draw(30, db.Text(net, db.Trans(box.center())), 25)
        self.pins[net] = direction, use, box
        self.terminals.append((net, net, 30, box.center().x, box.center().y))

    def primitive(self, inst, ng):
        w, length_um, _ = inst["size"]
        key = inst["kind"], w, length_um, ng
        if key not in self.tiles:
            folder = self.folder / "pcells" / str(len(self.tiles))
            folder.mkdir(parents=True, exist_ok=True)
            spec = dev.spec_for(
                dict(pdk=self.profile.name, kind=inst["kind"] + "_lv", width_um=w, length_um=length_um)
            )
            layout, cell = dev.pcell(spec, self.profile, folder, gates=ng)
            cell.flatten(True)
            if layout.dbu != 0.001:
                raise ValueError("OTA template expects 1 nm database units")
            points = {
                s.text.string.upper(): (s.text.x, s.text.y)
                for s in cell.shapes(layout.layer(8, 25)).each()
                if s.is_text()
            }
            layers = {
                layout.get_info(i).layer: db.Region(cell.shapes(i)).merged()
                for i in layout.layer_indexes()
                if layout.get_info(i).datatype == 0
            }
            self.tiles[key] = layers, points, cell.bbox()
        return self.tiles[key]

    def place(self, group, x, y, row, k=0, reflect=False):
        layers, points, box = self.primitive(group[0], len(group))
        transform = db.Trans(2, True, x, y) if reflect else db.Trans(x, y)
        for layer, shapes in layers.items():
            self.draw(layer, shapes.transformed(transform))
        pair = len(group) == 2
        gx, gy = points["G0" if pair else "G"]
        dx = points["D0" if pair else "D"][0]
        sx = points["S1" if pair else "S"][0]
        if reflect:
            dx, sx = -dx, -sx
        by = points["B"][1]
        members = []
        for j, inst in enumerate(group):
            uid = f"{inst['name']}[{k}]"
            members.append(uid)
            sign = 1 - 2 * j
            for offset in (-gy, gy):
                self.pad(8, x + sign * gx, y + offset, 230, 105)
            left, right = (0 if j else box.left), (0 if pair and not j else box.right)
            terms = dict(zip("DGSB", inst["nodes"]))
            self.devices[uid] = dict(
                kind=inst["kind"],
                model=inst["model"],
                row=row,
                center_nm=[x + sign * gx, y],
                x=(x + left) / 1000,
                y=(y + box.bottom) / 1000,
                w=(right - left) / 1000,
                h=box.height() / 1000,
                terminals=terms,
                orientation="MY" if j or reflect else "R0",
            )
            for t, (px, py) in zip("DGSB", [(sign * dx, 0), (sign * gx, gy), (sx, 0), (0, by)]):
                self.terminals.append((uid + "." + t, terms[t], 8, x + px, y + py))
        if pair:
            self.shared.append(dict(members=members, net=terms["S"], center_nm=[x, y]))
        return -dx, -gx, gy, layers[8].bbox().right - 80

    def dummy(self, inst, x, y, row, side):
        bulk = inst["nodes"][3]
        name = f"XDUMMY_{row}_{'R' if side > 0 else 'L'}"
        w, length_um, _ = inst["size"]
        self.dummies.append(
            dict(name=name, net=bulk, model=inst["model"], w=w, l=length_um, **{"for": inst["name"]})
        )
        dx, _, gy, ring = self.place([dict(inst, name=name, nodes=[bulk] * 4)], x, y, row)
        self.pad(8, x, y, ring, 100)
        self.pad(8, x, y, 100, gy)

    def ring(self, cx, height, vss):
        for layer, half in ((1, 160), (14, 240), (8, 160)):
            outside = db.Box(600, 600, 2 * cx - 600, height - 600)
            self.draw(layer, db.Region(outside.enlarged(half)) - db.Region(outside.enlarged(-half)))
        for x in (600, 2 * cx - 600):
            for y in range(600, height - 900, 400):
                self.pad(6, x, y, 80, 80)
            self.pad(6, x, height - 600, 80, 80)
            self.terminals.append(("substrate", vss, 8, x, 600))
        for y in (600, height - 600):
            for x in range(1000, 2 * cx - 900, 400):
                self.pad(6, x, y, 80, 80)


def _single_row(c, group, cx, y, row, drain, gate, dummy):
    """Mirror two separate primitives. Inner sources meet at a single M3 tap."""
    offset = 1580
    source, bulk = group[0]["nodes"][2:]
    for sign, inst in zip((-1, 1), group):
        net, g = inst["nodes"][:2]
        x = cx + sign * offset
        dx, _, gy, ring = c.place([inst], x, y, row, reflect=sign > 0)
        d, s = x + sign * abs(dx), x - sign * abs(dx)
        edge = cx + sign * dummy
        c.dummy(inst, edge, y, row, sign)
        c.wire(bulk, 8, x + sign * ring, y, cx + sign * (cx - 600) if row == 1 else edge, 100)
        c.double(source, 19, s, y)
        c.double(net, 19, d, y)
        c.draw(10, db.Box(min(d, cx + sign * drain) - 150, y - 360, max(d, cx + sign * drain) + 150, y + 360))
        c.wire(net, 10, d, y, cx + sign * drain)
        c.double(net, 29, cx + sign * drain, y)
        c.double(g, 19, x, y + gy, True)
        if row == 1:
            c.wire(g, 10, x, y + gy, cx + sign * gate)
            c.double(g, 29, cx + sign * gate, y + gy)
            x = cx + sign * gate
            c.pin(g, db.Box(x - 250, y + gy - 500, x + 250, y + gy + 500))
    c.wire(bulk, 8, cx - offset + ring, y, cx + offset - ring, 100)
    c.wire(source, 10, cx - offset + abs(dx), y, cx + offset - abs(dx))
    c.double(source, 29, cx, y)
    if row == 2:
        c.wire(g, 10, cx + offset, y + gy, cx - drain)
        c.double(g, 29, cx - drain, y + gy)
    return gy


def _cascode_row(c, group, cx, y, row, drain, junction, dummy, cross):
    """Independent sources face inward. Two pairs of M4 tracks swap branches."""
    offset = drain + 1070
    for sign, inst in zip((-1, 1), group):
        net, gate, source, bulk = inst["nodes"]
        x = cx + sign * offset
        dx, _, gy, ring = c.place([inst], x, y, row, (row - 1) % 2, reflect=sign > 0)
        edge = cx + sign * dummy
        c.dummy(inst, edge, y, row, sign)
        c.wire(bulk, 8, x + sign * ring, y, cx + sign * (cx - 600) if row <= 4 else edge, 100)
        c.double(gate, 19, x, y + gy, True)
        for n, pos, trunk, height in (
            (source, x - sign * abs(dx), drain, 460),
            (net, x + sign * abs(dx), junction, 1420),
        ):
            rail = cx + (-sign if cross else sign) * trunk
            c.double(n, 19, pos, y)
            if cross:
                yy = y + sign * height
                c.double(n, 29, pos, y)
                c.wire(n, 30, pos, y, yy)
                c.double(n, 49, pos, yy)
                c.wire(n, 50, pos, yy, rail)
                c.double(n, 49, rail, yy)
            else:
                c.wire(n, 10, pos, y, rail)
                c.double(n, 29, rail, y)
    c.wire(bulk, 8, cx - offset + ring, y, cx + offset - ring, 100)
    c.wire(gate, 10, cx - offset, y + gy, cx + offset)
    c.double(gate, 29, cx, y + gy)
    return gy


def build_ota(ota, profile, name, folder, path, write_views, plan_only, hints, uses):
    from mg.ihp_layout import finish

    c = Canvas(profile, name, folder)
    style = hints.get("routing_style", "analog")
    drain, gate = STYLES[style]
    cx, dummy = 6000, 3250
    tail, bias, vss, _ = ota.tail["nodes"]
    _, ref, vdd, _ = ota.mirror[0]["nodes"]
    out = (ota.cascodes[0] if ota.cascodes else ota.inputs)[1]["nodes"][0]
    pair = [d["nodes"][1] for d in ota.inputs]
    count = ota.inputs[0]["size"][2]
    stages = (ota.inputs, *ota.cascodes, ota.mirror)
    groups = [(ota.tail,)] + [stage for stage in stages for _ in range(count)]
    roles = ["input", *(["n_cascode", "p_cascode"] if ota.cascodes else []), "mirror"]
    split = len(groups) // 2
    last = len(groups) - 1
    swapped = {1, last} if count == 2 else set()
    junction = drain
    if ota.cascodes:
        cx, dummy = 9900, 5950
        junction = drain + 2200
        swapped.update((4, 5))
    if count == 1:
        cx, dummy = 7450, 4700
        drain, gate = drain + 950, gate + 1150
        junction = drain
    ys = []
    top = 1300
    for row, group in enumerate(groups):
        box = c.primitive(group[0], 1 if 2 < row < last - 1 else min(count, len(group)))[2]
        ys.append(top - box.bottom)
        top = ys[-1] + box.top + (900 if row == split else 600)
    power = top + 400
    height = power + 1600
    c.ring(cx, height, vss)
    well = c.primitive(ota.mirror[0], 1)[2]
    bottom = c.primitive(groups[split + 1][0], 1)[2].bottom
    c.draw(
        31, db.Box(cx - dummy + well.left, ys[split + 1] + bottom, cx + dummy + well.right, ys[-1] + well.top)
    )
    for net, y, use in ((vss, 600, "GROUND"), (vdd, power, "POWER")):
        c.pin(net, db.Box(700, y - 400, 2 * cx - 700, y + 400), "INOUT", uses.get(net.upper(), use))
        for side in (-1, 1):
            x = cx + side * dummy
            if net == vdd:
                c.draw(8, db.Box(x - 100, ys[split + 1], x + 100, y + 100))
            for cut in (19, 29):
                c.double(net, cut, x, y, True)

    for row, group in enumerate(groups):
        y = ys[row]
        if row and count == 1:
            gy = _single_row(c, group, cx, y, row, drain, gate, dummy)
            continue
        cross = row in swapped
        ordered = group[::-1] if cross else group
        if 2 < row < last - 1:
            gy = _cascode_row(c, ordered, cx, y, row, drain, junction, dummy, cross)
            if row in (4, 6):
                g = group[0]["nodes"][1]
                c.wire(g, 30, cx, ys[row - 1] + gy, y + gy)
                mid = (ys[row - 1] + y) // 2 + gy
                c.pin(g, db.Box(cx - 250, mid - 500, cx + 250, mid + 500))
            continue
        dx, gx, gy, ring = c.place(ordered, cx, y, row, int(row > 0 and row % 2 == 0))
        nmos = row <= split
        for side in (-1, 1):
            edge = cx + side * dummy
            if row:
                c.dummy(group[0], edge, y, row, side)
            c.wire(
                vss if nmos else vdd, 8, cx + side * ring, y, cx + side * (cx - 600) if nmos else edge, 100
            )
        if row == 0:
            c.wire(vss, 8, cx + dx, y, cx + ring, 100)
            c.via(tail, 19, cx - dx, y)
            c.wire(tail, 10, cx - dx, y, cx)
            c.via(tail, 29, cx, y)
            c.double(bias, 19, cx, y + gy, True)
            c.wire(bias, 10, cx, y + gy, cx - 1050)
            c.double(bias, 29, cx - 1050, y + gy)
            c.pin(bias, db.Box(cx - 1050 - 260, y + gy - 450, cx - 1050 + 260, y + gy + 450))
            continue
        source = tail if nmos else vdd
        c.double(source, 19, cx, y)
        c.double(source, 29, cx, y)
        for j, inst in enumerate(ordered):
            sign = 2 * j - 1
            net, g = inst["nodes"][:2]
            x = cx + sign * dx
            rail = cx + sign * (-drain if cross else drain)
            c.double(net, 19, x, y)
            if cross:
                # Two isolated M4 crossovers pass over the shared source.
                yy = y + sign * 460
                c.double(net, 29, x, y)
                c.wire(net, 30, x, y, yy)
                c.bridge(net, x, y, sign)
                c.wire(net, 50, x, yy, rail)
                c.bridge(net, rail, y, sign)
            else:
                c.wire(net, 10, x, y, rail)
                c.double(net, 29, rail, y)
            x = cx + sign * gx
            yy = y + gy
            if nmos:
                # Opposite gate contacts balance both branches even across
                # the swapped row. Poly connects the two physical gate pads.
                direction = -1 if g == pair[0] else 1
                yy = y - direction * gy
                uid = f"{inst['name']}[{row - 1}].G"
                idx = next(i for i, t in enumerate(c.terminals) if t[0] == uid)
                c.terminals[idx] = (uid, g, 8, x, yy)
                c.wire(g, 10, x, yy, cx + direction * gate)
                c.double(g, 29, cx + direction * gate, yy)
            c.double(g, 19, x + sign * 70, yy, True)
        if not nmos:
            c.wire(ref, 10, cx + gx, y + gy, cx - junction)
            c.via(ref, 29, cx - junction, y + gy)

    c.wire(tail, 30, cx, ys[0], ys[count], 180)
    c.wire(vdd, 30, cx, ys[-count], power, 180)
    shift = 460 if count == 2 else 0
    if ota.cascodes:
        for side, n, p in zip((-1, 1), ota.inputs, ota.mirror):
            x = cx + side * drain
            c.wire(n["nodes"][0], 30, x, ys[1] - side * shift, ys[4] - side * shift)
            c.wire(p["nodes"][0], 30, x, ys[5] - side * shift, ys[-1] - side * shift)
        c.wire(ref, 30, cx - junction, ys[3], ys[-1] + gy)
        c.wire(out, 30, cx + junction, ys[3], ys[6])
    else:
        c.wire(ref, 30, cx - drain, ys[1] + shift, ys[-1] + gy)
        c.wire(out, 30, cx + drain, ys[1] - shift, ys[-1] - shift)
    middle = (ys[split] + ys[split + 1]) // 2
    c.pin(out, db.Box(cx + junction - 250, middle - 500, cx + junction + 250, middle + 500), "OUTPUT")
    matching = []
    if count == 2:
        ngy = c.primitive(ota.inputs[0], 2)[1]["G0"][1]
        for sign, net in zip((-1, 1), pair):
            x = cx + sign * gate
            y = (ys[1] + ys[2]) // 2
            c.wire(net, 30, x, ys[1] - sign * ngy, ys[2] - sign * ngy)
            c.pin(net, db.Box(x - 250, y - 500, x + 250, y + 500))
        for index, group in enumerate(stages):
            rows = (2 * index + 1, 2 * index + 2)
            names = [d["name"] for d in group]
            grid = [names[::-1] if r in swapped else names for r in rows]
            centers = [
                [sum(c.devices[f"{n}[{k}]"]["center_nm"][i] for k in (0, 1)) / 2 for i in (0, 1)]
                for n in names
            ]
            matching.append(
                dict(
                    devices=names,
                    pattern=sum(grid, []),
                    grid=grid,
                    centroids_nm=centers,
                    common_centroid=centers[0] == centers[1],
                )
            )
    p, n = pair
    lp, ln = [sum(c.length[g].values()) / 1000 for g in pair]
    lengths = {
        f"Metal{i}": sum(v[layer] for v in c.length.values()) / 1000
        for i, layer in enumerate((8, 10, 30, 50), 1)
    }
    metrics = dict(
        routing_style=style,
        topology="telescopic" if ota.cascodes else "five_transistor",
        route_length_um=lengths,
        width_um=2 * cx / 1000,
        height_um=height / 1000,
        units=len(c.devices),
        nets=len(c.length),
        rows=len(groups),
        shared_diffusions=len(c.shared),
        vertical_trunks=4 + 2 * (count - 1) + 3 * len(ota.cascodes),
        vias=sum(c.vias.values()),
        dummy_count=len(c.dummies),
        common_centroids=sum(m["common_centroid"] for m in matching),
        diff_pairs=[
            dict(
                p=p,
                n=n,
                length_p_um=lp,
                length_n_um=ln,
                mismatch_um=abs(lp - ln),
                vias_p=c.vias[p],
                vias_n=c.vias[n],
                scope="Metal2 gate access and Metal3 spines",
            )
        ],
    )
    size = [2 * cx / 1000, height / 1000]
    snap = dict(
        backend="ihp",
        pdk=profile.name,
        cell=name,
        metrics=metrics,
        devices=c.devices,
        terminals=c.terminals,
        bbox=[0, 0, *size],
        size_um=size,
        matching=matching,
        shared_diffusion=c.shared,
        hints=hints,
        failures=[],
        routing=c.routes,
        dummy_instances=c.dummies,
        nets={n: dict(routed=None) for n in c.length},
        row_roles=["tail"] + [role for role in roles for _ in range(count)],
    )
    return finish(c.layout, c.cell, folder, path, write_views, plan_only, c.pins, snap)
