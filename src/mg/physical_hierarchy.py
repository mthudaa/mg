"""Bottom-up checked GDS compilation of parameter-specialized SPICE cells."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess

import klayout.db as db

from mg.component_library import bind
from mg.hierarchy_views import parent_lef, audit_library, compare_hierarchy
from mg.component_layout import Fabric
from mg.composition import digest
from mg.composite_bundle import lef_interface


@dataclass
class Cell:
    cell: str
    ports: list
    path: Path
    interface: dict
    kind: str
    schematic: str
    pex: str
    definition: str = ""
    interconnect: dict | None = None
    dependencies: tuple[str, ...] = ()
    contains_rf: bool = False

    @property
    def mapping(self):
        return {pin["name"].lower(): pin["name"] for pin in self.interface["pins"]}


def save(path, data):
    path.write_text(json.dumps(data, default=str, indent=2) + "\n")


def signature(row, children):
    payload = [
        row["cell"],
        row["ports"],
        row["leaves"],
        [(call["instance"], call["nodes"], child.cell) for call, child in children],
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def check_pin_order(cell):
    """Subcircuit connections are positional, including in the extracted view."""
    from mg.spice_parser import _logical_lines

    expected = [cell.cell.lower(), *(port.lower() for port in cell.ports)]
    for kind, text in (("schematic", cell.schematic), ("PEX", cell.pex)):
        headers = [
            line.lower().split()[1:] for line in _logical_lines(text) if line.lower().startswith(".subckt ")
        ]
        if expected not in headers:
            raise ValueError(f"{cell.cell}: {kind} subcircuit pin order differs from the layout")


def export_parent(cell, definitions):
    """Make the block independently simulatable with its reachable masters."""
    reachable = {cell.cell}

    def include(current):
        for name in current.dependencies:
            if name not in reachable:
                reachable.add(name)
                include(definitions[name])

    include(cell)
    order = [cell] + [c for name, c in definitions.items() if name in reachable and c is not cell]
    cell.path.with_suffix(".spice").write_text("\n".join(c.schematic for c in order))
    cell.path.with_suffix(".hier.pex.spice").write_text("\n".join(c.pex for c in order))


def active(name, ports, lines, folder, profile):
    from mg.pipeline import spice_to_gds_with_checks

    folder.mkdir(parents=True, exist_ok=True)
    source = "\n".join([f".subckt {name} {' '.join(ports)}", *lines, f".ends {name}", ""])
    (folder / "source.spice").write_text(source)
    result = spice_to_gds_with_checks(
        source, pdk=profile.name, outdir=str(folder), placement_config={"routing_style": "hybrid"}, pex_mode=3
    )
    save(folder / "verification.json", result)
    if not result["all_pass"] or not result["pex_evidence"]["valid"]:
        raise ValueError(
            f"{name}: leaf DRC/LVS/connectivity/full RC failed, see {folder.name}/verification.json"
        )
    interface = lef_interface((folder / f"{name}.lef").read_text(), pdk=profile.name)
    return Cell(
        name,
        ports,
        Path(result["gds_path"]),
        interface,
        "active",
        (folder / f"{name}.spice").read_text(),
        Path(result["pex"]["pex_path"]).read_text(),
    )


def interface_for(fab):
    pins = []
    level = "met3" if fab.pdk == "sky130A" else "met2"
    for port in fab.ports:
        x, y = fab.pin_boxes[port]
        pins.append(
            dict(
                name=port,
                shapes=[
                    dict(
                        layer=level,
                        rect=[(x - 400) / 1000, (y - 400) / 1000, (x + 400) / 1000, (y + 400) / 1000],
                    )
                ],
            )
        )
    bounds = [0, 0, (fab.top.bbox().right + 1000) / 1000, (fab.top.bbox().top + 1000) / 1000]
    return dict(bounds=bounds, pins=pins)


def assemble_cell(name, ports, items, folder, profile, library, *, fixture=False):
    folder.mkdir(exist_ok=True, parents=True)
    output = Cell(name, ports, folder / f"{name}.gds", {}, "parent", "", "")
    # A wrapper can hide a winding several levels below its M2 ports.
    output.contains_rf = any(child.contains_rf for _, child, _ in items)
    fab = Fabric(output, profile.name, library=library)
    nets = dict.fromkeys(ports)
    calls = []
    for instance, child, nodes in items:
        if len(nodes) != len(child.ports):
            raise ValueError(f"{instance}: invalid child terminal count")
        nets.update(dict.fromkeys(n for pin, n in zip(child.ports, nodes) if pin.lower() in child.mapping))
        calls.append(" ".join([instance, *nodes, child.cell]))
    fab.tracks = {net: 3000 + 4000 * i for i, net in enumerate(nets)}
    fab.base = 4000 * (len(nets) + 1)
    access = {port: 3000 + 4000 * i for i, port in enumerate(ports)}
    adjacent = not fixture and not output.contains_rf and len(items) == 2
    nested = adjacent and all(child.kind == "parent" for _, child, _ in items)
    active_pair = adjacent and all(child.kind == "active" for _, child, _ in items)
    if fixture:
        fab.current += 4000 * len(ports)
    elif not output.contains_rf:
        # Leave one micron at the origin of each reusable cell. Repeating
        # a large empty left margin would compound the gap at every level.
        fab.current = 1000
    for instance, child, nodes in items:
        mapping = {
            child.mapping[pin.lower()]: net
            for pin, net in zip(child.ports, nodes)
            if pin.lower() in child.mapping
        }
        fab.place(
            instance,
            child.cell,
            child.path,
            digest(child.path),
            child.interface,
            mapping,
            core=child.kind == "active",
            nested=child.kind == "parent",
            contains_rf=child.contains_rf,
            line=child.kind.endswith("line"),
            defer_access=nested,
        )
    from mg.hierarchy_routes import route_adjacent

    if not ((nested or active_pair) and route_adjacent(fab, profile.conventions, nested=nested)):
        if nested:
            for net, drops in fab.columns.items():
                for i, (x, y, _) in enumerate(drops):
                    fab.via(net, 2, 3, x, y)
                    drops[i] = (x, y, 3)
        fab.route(access, compact=not fixture)
    for x, y in fab.pin_boxes.values():
        fab.top.shapes(
            fab.layout.layer(fab.metals[2][0], {"gf180mcuD": 10, "sky130A": 16}.get(profile.name, 2))
        ).insert(db.Box(x - 400, y - 400, x + 400, y + 400))
    fab.top.write(str(output.path))
    fab.children[name] = fab.top
    verification = fab.verify(output.path)
    output.interface = interface_for(fab)
    output.schematic = "\n".join([f".subckt {name} {' '.join(ports)}", *calls, f".ends {name}", ""])
    parent_lef(output, profile)
    output.dependencies = tuple(dict.fromkeys(child.cell for _, child, _ in items))
    save(folder / "interface.json", output.interface)
    save(folder / "routing.json", dict(verification=verification, placements=fab.placements))
    from mg.hierarchical_pex import extract

    output.interconnect = extract(output, items, fab, profile)
    return output


def build(plan, profile, outdir, components, em_ports):
    from mg.netlist_check import validate_layout_netlist

    root = Path(outdir).resolve()
    root.mkdir(exist_ok=True, parents=True)
    parts = {}
    if components is not None:
        parts = bind(plan["flat_netlist"], components, profile).parts
        if any(p.kind == "diode_n" and not p.native for p in parts.values()):
            raise ValueError("Use flat component assembly for GF180 antenna clamps")
    else:
        validate_layout_netlist(plan["flat_netlist"], profile)
    top = plan["top"]
    rows = plan["hierarchy"]
    if len(rows) < 2:
        raise ValueError("Physical hierarchy requires at least one instantiated subcircuit")
    if len({r["path"] for r in rows}) != len(rows):
        raise ValueError("Ambiguous hierarchy paths")
    for r in rows:
        ids = [r["cell"], *r["ports"], *(i["instance"] for i in r["children"] + r["leaves"])]
        if not all(re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name) for name in ids):
            raise ValueError("Use identifier names for hierarchy cells, instances and terminals")
    if em_ports is not None:
        from mg.assembly_em import fixtures

        fixtures(em_ports, {p: (0, 3000 + 4000 * i) for i, p in enumerate(rows[0]["ports"])}, 0)
        if any(
            leaf["model"].lower() not in parts or parts[leaf["model"].lower()].native
            for row in rows
            for leaf in row["leaves"]
        ):
            raise ValueError(
                "Use a metal-only hierarchy for EM. Active terminals need a separate excitation model"
            )
    layout = db.Layout()
    layout.dbu = 0.001
    library = (layout, {})
    cache, paths, definitions, views = {}, {}, {}, {}
    extras = {}
    for part in parts.values():
        if part.native:
            continue
        pins = [p if p != "GND_REF" else "GND" for p in part.formal]
        from mg.planar_pex import compare

        leaf = root / "cells" / part.cell
        leaf.mkdir(exist_ok=True, parents=True)
        compare({"cell": part.cell, "kind": part.kind}, profile, part.gds, leaf, {})
        definitions[part.cell] = Cell(
            part.cell, pins, part.gds, part.interface, part.kind, part.model, part.model, contains_rf=True
        )
    for row in reversed(rows):
        children = [(call, paths[call["path"]]) for call in row["children"]]
        key = signature(row, children)
        if key in cache:
            paths[row["path"]] = cache[key]
            continue
        name = top if not row["path"] else "h_" + row["cell"][:15] + "_" + key[:10]
        if name.lower() in {n.lower() for n in definitions}:
            raise ValueError("Physical cell name collision")
        folder = root if not row["path"] else root / "cells" / name
        ports = row["ports"]
        local = {p.lower(): p for p in ports}
        items = []
        for call, child in children:
            items.append((call["instance"], child, [local.get(n, n) for n in call["nodes"]]))
        lines, used = [], {}
        for leaf in row["leaves"]:
            nodes = [local.get(n, n) for n in leaf["nodes"]]
            part = parts.get(leaf["model"].lower())
            if part and not part.native:
                items.append((leaf["instance"], definitions[part.cell], nodes))
                continue
            used.update(dict.fromkeys(nodes))
            inst = leaf["instance"]
            if part:
                primitive = part.model.splitlines()[1].split()
                mapping = dict(zip(part.physical, nodes))
                inst = inst if primitive[0][0] == "X" else primitive[0][0] + inst
                lines.append(" ".join([inst, *(mapping.get(k, k) for k in primitive[1:])]))
            else:
                lines.append(" ".join([inst, *nodes, leaf["model"], *leaf["params"]]))
        if lines and not items:
            cell = active(name, ports, lines, folder, profile)
        else:
            if lines:
                exposed = set(ports).union(*(nodes for _, _, nodes in items))
                pins = [n for n in used if n in exposed]
                # A PMOS-only local core still needs a substrate guard.
                # Draw its supply only from an unambiguous parent ground.
                ground = [n for n in ports if n.upper() in profile.conventions["ground_names"]]
                if len(ground) == 1 and not any(
                    n.upper() in profile.conventions["ground_names"] for n in pins
                ):
                    pins.extend(ground)
                core_name = "core_" + key[:12]
                if core_name.lower() in {n.lower() for n in definitions} | {top.lower()}:
                    raise ValueError("Physical core name collision")
                core = active(core_name, pins, lines, root / "cells" / core_name, profile)
                definitions[core_name] = core
                items.append(("Xcore_" + key[:10], core, pins))
            if not items:
                raise ValueError(f"{name}: empty physical subcircuit")
            extras[name] = [child.cell for _, child, _ in items[len(children) :]]
            cell = assemble_cell(
                name, ports, items, folder, profile, library, fixture=not row["path"] and em_ports is not None
            )
        cell.definition = row["cell"]
        cache[key] = paths[row["path"]] = definitions[name] = cell
    cell = paths[""]
    expected = Counter(c.cell for c in paths.values())
    for instance in paths.values():
        expected.update(extras.get(instance.cell, []))
    audit = audit_library(cell.path, definitions, expected)
    schematic = root / f"{top}.spice"
    for c in definitions.values():
        if c.kind in ("active", "parent"):
            check_pin_order(c)
        if c.kind == "parent":
            export_parent(c, definitions)
    hierarchy_pex = root / f"{top}.hier.pex.spice"
    import gdstk

    svg = root / f"{top}.svg"
    gdstk.read_gds(str(cell.path)).top_level()[0].write_svg(str(svg))
    for name, c in definitions.items():
        views[name] = dict(
            source=c.definition,
            dependencies=c.dependencies,
            kind=c.kind,
            gds=str(c.path),
            gds_sha256=digest(c.path),
            pins=c.ports,
            interface=c.interface,
            interconnect=c.interconnect,
        )
        if c.kind in ("active", "parent"):
            views[name].update(
                lef=str(c.path.with_suffix(".lef")),
                schematic=str(c.path.with_suffix(".spice")),
                pex=str(c.path.with_suffix(".hier.pex.spice" if c.kind == "parent" else ".pex.spice")),
            )
    report = dict(
        top=top,
        pdk=profile.name,
        cells=views,
        readback=audit,
        paths={p: c.cell for p, c in paths.items()},
        occurrences=len(rows),
        unique_subcircuits=len(cache),
        reused=len(rows) - len(cache),
    )
    report["hierarchical_pex"] = str(hierarchy_pex)
    report["hierarchical_pex_sha256"] = digest(hierarchy_pex)
    report["hierarchical_rc"] = dict(
        resistors=sum(
            c.interconnect["resistors"] * expected[c.cell] for c in definitions.values() if c.interconnect
        ),
        capacitors=sum(
            c.interconnect["capacitors"] * expected[c.cell] for c in definitions.values() if c.interconnect
        ),
        scope="Interconnect elements across parent instances, excluding leaf models",
    )
    report["parent_lvs"] = all(c.interconnect["match"] for c in definitions.values() if c.kind == "parent")
    save(root / "physical.json", report)
    return verify(profile, root, cell, definitions, schematic, svg, report, em_ports)


def verify(profile, root, cell, definitions, schematic, svg, report, em_ports):
    from mg.drc import run_dual_drc
    from mg.checks import run_lvs, run_pex
    from mg.pex_evidence import inspect_pex

    top = cell.cell
    gds = str(cell.path)
    rf = any(c.kind not in ("active", "parent") for c in definitions.values())
    with profile.env():
        drc = run_dual_drc(
            gds, cell_name=top, workdir=str(root), engines=profile.drc_engines, primary=profile.drc_primary
        ).as_dict()
        save(root / "drc.json", drc)
        lvs, pex, evidence = {}, {}, {}
        if not rf:
            lvs = run_lvs(gds, netlist_path=str(schematic), cell_name=top, workdir=str(root))
            extracted = root / f"{top}_extracted.spice"
            deck = extracted.read_text() if extracted.exists() else ""
            log = Path(lvs["report_path"]).read_text() if lvs.get("report_path") else ""
            audit = compare_hierarchy(deck, log, definitions)
            lvs.update(audit)
            lvs["hierarchical_match"] = bool(
                lvs["match"] and not any(audit.values()) and not lvs.get("summary", {}).get("property_errors")
            )
            save(root / "lvs.json", lvs)
            pex = run_pex(gds, cell_name=top, mode=3, workdir=str(root))
            evidence = inspect_pex(pex.get("pex_path"), top, 3)
            save(root / "pex.json", dict(pex=pex, evidence=evidence))
    if em_ports is not None:
        from mg.assembly_em import simulate

        locations = json.loads((root / "routing.json").read_text())["verification"]["ports_m2_nm"]
        try:
            report["em"] = simulate(root / "em", profile, cell.path, locations, em_ports)
        except (RuntimeError, ValueError, OSError, ArithmeticError, subprocess.TimeoutExpired) as exc:
            # Keep the independent geometry, DRC and RC evidence inspectable.
            report["em"] = dict(status="FAIL", reasons=[str(exc)], pdk=profile.name, terminals=em_ports)
            save(root / "em/report.json", report["em"])
    if rf:
        lvs = dict(
            match=None,
            status="PARTIAL",
            terminal_match=report["parent_lvs"],
            scope="Magic terminal groups at every boundary with independently verified leaf models",
        )
    save(root / "physical.json", report)
    passed = drc["verdict"] == "PASS" and lvs.get("hierarchical_match") and evidence.get("valid")
    result = dict(
        cell_name=top,
        gds_path=gds,
        svg_path=str(svg),
        schematic=str(schematic),
        metrics=report,
        drc_signoff=drc,
        lvs=lvs,
        pex=pex,
        pex_evidence=evidence,
        verification=dict(clean=True),
        all_pass=bool(passed),
        rf=rf,
    )
    save(root / "verification.json", result)
    return result
