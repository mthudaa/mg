"""Hierarchical physical verification for generated winding assemblies.

A spiral is a distributed device. Recognize its PCell by polygon equality,
including cuts, then compare the extracted terminal graph. Do not merge its
pins or discard any winding short. This is not an EM performance check.
"""

from collections import defaultdict
import json
import math
import re

import klayout.db as db

from mg import device_generator as devices
from mg.composition import digest


def _masks(cell):
    layout = cell.layout()
    layers = {}
    for index in layout.layer_indexes():
        info = layout.get_info(index)
        region = db.Region(cell.begin_shapes_rec(index))
        if not region.is_empty():
            layers[info.layer, info.datatype] = region
    return layers


def _same_masks(actual, master):
    a, b = _masks(actual), _masks(master)
    if actual.layout().dbu != master.layout().dbu or a.keys() != b.keys():
        raise ValueError(f"{master.name}: different layers or units")
    for pair in a:
        if not (a[pair] ^ b[pair]).is_empty():
            raise ValueError(f"{master.name}: changed device geometry on {pair}")


def recognize_winding(cell, part):
    """Reject the wrong turns, dimensions, tap location or pin order."""
    from mg.component_layout import _stack

    pdk = part.spec["pdk"]
    metals, _ = _stack(pdk)
    layout, expected, pins = devices.planar(part.spec)
    box = expected.bbox()
    move = db.Trans(-box.left, -box.bottom)
    expected.transform(move)
    if list(pins) != part.formal:
        raise ValueError(f"{cell.name}: wrong winding pin order")
    for pin in part.interface["pins"]:
        level, rect = pins[pin["name"]]
        shape = pin["shapes"][0]
        actual = db.Box(*(round(1000 * v) for v in shape["rect"]))
        metal = int(shape["layer"].removeprefix("met")) - int(pdk == devices.SKY)
        if metals.get(metal) != devices.metal(pdk, level) or actual != rect.transformed(move):
            raise ValueError(f"{cell.name}: wrong winding terminal geometry")
    masks = _masks(cell)
    for pair, region in _masks(expected).items():
        if pair not in masks or not (masks[pair] ^ region).is_empty():
            raise ValueError(f"{cell.name}: winding PCell mismatch on {pair}")


def verify_devices(circuit, path, children, report):
    """Bind every saved instance to its independently checked master."""
    saved = db.Layout()
    saved.read(str(path))
    seen = {}
    if not report["terminal_lvs"]["match"] or report["gds_sha256"] != digest(path):
        raise ValueError("Missing terminal LVS or changed assembly")
    parts = {p.cell: p for p in circuit.parts.values()}
    for _, child, _ in children:
        name = child.cell
        if name in seen:
            continue
        source = db.Layout()
        source.read(str(child.path))
        cell = saved.cell(name)
        if cell is None:
            raise ValueError(f"{name}: missing physical instance")
        _same_masks(cell, source.top_cell())
        if child.kind == "active":
            expected = report["active_core"]["gds_sha256"]
            if report["active_core"]["lvs"] != "PASS":
                raise ValueError("Missing core device comparison")
        else:
            part = parts[name]
            expected = report["terminal_lvs"]["conductors"][name]["gds_sha256"]
            if part.kind != "diode_n":
                recognize_winding(cell, part)
        if digest(child.path) != expected:
            raise ValueError(f"{name}: stale leaf LVS")
        seen[name] = dict(kind=child.kind, gds_sha256=expected)
    return dict(
        status="PASS",
        match=True,
        gds_sha256=digest(path),
        masters=seen,
        instances=len(children),
        scope="Netgen active devices, exact winding PCells and Magic port graph",
    )


def check_rc_graph(text, children, ports):
    """Collapse only extracted parent resistors and compare each ordered pin."""
    graph = defaultdict(set)
    calls = {}
    for line in text.splitlines():
        row = line.split()
        if not row or row[0].startswith((".", "*")):
            continue
        if row[0].startswith("R"):
            _, a, b, value = row
            if not 0 < float(value) < math.inf:
                raise ValueError("Nonphysical parent resistance")
            graph[a].add(b)
            graph[b].add(a)
        elif row[0].startswith("X"):
            if row[0] in calls:
                raise ValueError("Duplicate extracted call")
            calls[row[0]] = row[1:]
        elif not row[0].startswith("C"):
            raise ValueError("Unknown device in parent RC network")
    targets = defaultdict(set)
    for net in ports:
        targets[net].add(net)
    for inst, child, actual in children:
        args = calls.pop(inst, [])
        if len(args) != len(actual) + 1 or args[-1] != child.cell:
            raise ValueError(f"{inst}: wrong PEX master or arity")
        for net, node in zip(actual, args[:-1], strict=True):
            targets[net].add(node)
    covered = set()
    for net, required in targets.items():
        pending, reach = [next(iter(required))], set()
        while pending:
            node = pending.pop()
            if node not in reach:
                reach.add(node)
                pending.extend(graph[node] - reach)
        if not required <= reach or covered & reach:
            raise ValueError(f"{net}: assembled RC short or open")
        covered.update(reach)
    if calls or set(graph) - covered:
        raise ValueError("Orphan device or parent RC island")


def _headers(text):
    unfolded = re.sub(r"\r?\n[ \t]*\+", " ", text)
    return [line.split() for line in unfolded.splitlines() if line.lower().startswith(".subckt ")]


def compose_pex(circuit, profile, parent, children, report):
    from mg.planar_spice import geometry_model

    root = parent.path.parent
    check_rc_graph(parent.pex, children, parent.ports)
    definitions = {}
    parts = {p.cell: p for p in circuit.parts.values()}
    for _, child, _ in children:
        if child.cell in definitions:
            continue
        if child.kind == "active":
            core = json.loads((root / "core/verification.json").read_text())
            if (
                not core["pex_evidence"]["valid"]
                or core["pex_evidence"]["mode"] != 3
                or core["verified_gds_sha256"] != digest(child.path)
            ):
                raise ValueError("Missing core full-RC extraction")
            text = (root / "core/mg_active_core.pex.spice").read_text()
        else:
            part = parts[child.cell]
            text = part.model
            if child.kind != "diode_n":
                actual = [line.split() for line in text.splitlines() if line.startswith(("R", "L", "C", "K"))]
                expected = geometry_model(part.spec, profile, part.rc)
                if actual != [line.split() for line in expected]:
                    raise ValueError(f"{child.cell}: model differs from extracted winding RC and geometry")
        headers = _headers(text)
        if headers != [[".subckt", child.cell, *child.ports]]:
            raise ValueError(f"{child.cell}: extracted pin order mismatch")
        definitions[child.cell] = text
    deck = root / (parent.cell + ".pex.spice")
    deck.write_text(
        "* Hierarchical RF extraction, no inter-master EM coupling\n"
        + "\n".join([parent.pex, *definitions.values()])
    )
    return dict(
        status="PASS",
        gds_sha256=report["gds_sha256"],
        sha256=digest(deck),
        path=deck.name,
        scope="Core RC3, parent RC, winding sheet R, coupled C and geometric L",
    )
