"""Local etch breaks on gate-connected hybrid tracks, before final sign-off.

Also sizes the protection diodes for windings on the top metal, where no jumper
can separate the gate from the metal being etched.
"""

import math
import re

import klayout.db as db

# GF180 ANT.16: metal side area / (gate area + factor * diode area) <= 400.
# The factor is 2 for thin gates and 15 for thick gates.
_TOP_METAL_RULES = {"ANT.16_i_ANT.6": 2, "ANT.16_ii_ANT.6": 15}
_ANTENNA_LIMIT = 400
_DIODE_MARGIN = 1.1
_DIODE_MIN_SIDE_NM = 1400  # room for the via stack on the cathode


def diode_sides(circuit, assembly, profile):
    """Smallest square diode, in um, for each gate net that violates ANT.16 on Metal5.

    Returns an empty dictionary when the assembly has any other violation, so a
    diode is never offered as the answer to a different problem.
    """
    import xml.etree.ElementTree as ET
    from mg.netlist_check import check_netlist

    rows = assembly["drc_signoff"]["results"]
    rules = {rule for row in rows for rule in row.get("rules", {})}
    if not rules or not rules <= _TOP_METAL_RULES.keys() or not circuit.core:
        return {}
    gates = set()
    for device in check_netlist(circuit.core, profile)["devices"]:
        if device["kind"] in ("nmos", "pmos"):
            gates.add(dict(zip(profile.device(device["model"]).terminals, device["nodes"]))["g"])
    windings = {item["name"]: item for item in circuit.instances if not circuit.parts[item["model"]].native}
    sides = {}
    for row in rows:
        if not row.get("rules"):
            continue
        for marker in ET.parse(row["report_path"]).iter("item"):
            factor = _TOP_METAL_RULES[(marker.findtext("category") or "").strip("'")]
            values = [v.text or "" for v in marker.iter("value")]
            measured = {k: float(v) for k, v in re.findall(r"\[#(\w+)\] float: (\S+)", " ".join(values))}
            needed = (measured["ANT_PERIMETER"] / _ANTENNA_LIMIT - measured["GATE_AREA"]) / factor
            needed = (needed - measured["DIODES_AREA"]) * _DIODE_MARGIN
            side = max(_DIODE_MIN_SIDE_NM, math.ceil(math.sqrt(max(needed, 0)) * 100) * 10) / 1000
            shape = db.DPolygon.from_s(values[0].removeprefix("polygon: "))
            for place in assembly["metrics"]["placements"]:
                if place["instance"] not in windings:
                    continue
                (x, y), (w, h) = place["origin_nm"], place["size_nm"]
                box = db.DBox(x, y - h if place["mirrored"] else y, x + w, y if place["mirrored"] else y + h)
                if box.enlarged(-1000).overlaps(shape.bbox() * 1000):
                    for net in gates & set(windings[place["instance"]]["pins"].values()):
                        sides[net] = max(side, sides.get(net, 0))
    return sides


def _bridge(a, route):
    """Lift one short section to M4. Preserve all taps and the two end caps."""
    net, level = route["net"], route["layer"]
    axis = level - 2
    start, end = sorted((route["start_nm"], route["end_nm"]))
    lo, hi = start[axis], end[axis]
    if hi - lo < 7500 or start[1 - axis] != end[1 - axis]:
        return None

    def point(pos):
        return [start[0], pos] if axis else [pos, start[1]]

    def shapes(mask):
        return a.cell.shapes(a.layout.layer(*mask))

    # Only replace a unique standard-width wire. A merged branch, a
    # terminal, another route or a via inside the gap must veto the cut.
    old = db.Box(*start, *end).enlarged(230)
    layer = shapes(a.t.metals[level])
    targets = [s for s in layer.each_overlapping(old) if s.is_box() and s.box == old]
    if len(targets) != 1:
        return None
    target = targets[0]
    keep = [xy for _, _, k, *xy in a.terminals if k == level]
    for fraction in (0.5, 0.25, 0.75, 0.12, 0.88):
        mid = round((lo + fraction * (hi - lo)) / 10) * 10
        if min(mid - lo, hi - mid) < 3000:
            continue
        p, q = point(mid - 1250), point(mid + 1250)
        corridor = db.Box(*p, *q).enlarged(740)
        if any(corridor.contains(db.Point(*xy)) for xy in keep):
            continue
        if any(s != target for s in layer.each_overlapping(corridor)):
            continue
        if any(box.overlaps(corridor) for _, _, box in a.pins.values()):
            continue
        masks = [a.t.metals[k] for k in range(level + 1, 5)] + list(a.t.vias[level - 2 : 3])
        if any(any(True for _ in shapes(mask).each_overlapping(corridor)) for mask in masks):
            continue
        if a.t.cap_marker and any(
            True for _ in shapes(a.t.cap_marker).each_overlapping(corridor.enlarged(1500))
        ):
            continue
        layer.erase(target)
        a.routes.remove(route)
        a.length[net][level] -= hi - lo
        a.wire(net, level, *start, p[axis])
        a.wire(net, level, *q, hi)
        for xy in (p, q):
            for k in range(level, 4):
                a.join(net, k, *xy, single=True)
            if level == 2:
                # The isolated intermediate pad must satisfy SKY130 met3.6
                # (at least 0.24 um²) even without a lateral M3 run.
                a.pad(a.t.metals[3], *xy, 260, 260)
        # M3 vertical runs use a local wrong-way M4 bridge.
        a.put(a.t.metals[4], db.Box(*p, *q).enlarged(230))
        a.routes.append(dict(net=net, layer=4, start_nm=p, end_nm=q))
        a.length[net][4] += 2500
        return dict(net=net, from_layer=level, to_layer=4, start_nm=p, end_nm=q)
    return None


def jump(a, spec, sizes, layers):
    """Choose the longest clear run of each gate net on each flagged layer.

    A jumper changes intermediate etch connectivity only. Never waive the
    foundry antenna check or assume protection on the final metal.
    """
    if not isinstance(layers, list) or any(type(i) is not int or i not in (2, 3) for i in layers):
        raise ValueError("antenna_jump_layers must list lower metals 2 and/or 3")
    gates = {d["nodes"][1].lower() for d in spec["devices"] if d["name"] in sizes}
    supplies = {n.lower() for n, (_, use, _) in a.pins.items() if use in ("POWER", "GROUND")}
    candidates = {}
    gates -= supplies
    for route in a.routes:
        net, level = route["net"], route["layer"]
        if level in layers and net.lower() in gates:
            candidates.setdefault((net, level), []).append(route)

    def length(r):
        return sum(abs(x - y) for x, y in zip(r["end_nm"], r["start_nm"]))

    changes = []
    for runs in candidates.values():
        for route in sorted(runs, key=length, reverse=True):
            bridge = _bridge(a, route)
            if bridge:
                changes.append(bridge)
                break
    return changes
