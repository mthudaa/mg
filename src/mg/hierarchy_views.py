"""Reusable parent abstracts and audits of serialized hierarchy definitions."""

from collections import Counter
import re

import klayout.db as db

from mg.assembly_em import names
from mg.composite_bundle import lef_interface


def parent_lef(cell, profile):
    """Reserve the interior on all routing layers except exported M2 pins."""
    layers, _ = names(profile)
    layers[1] = "met1" if profile.name == "sky130A" else "Metal1"
    width, height = cell.interface["bounds"][2:]
    lines = [
        "VERSION 5.8 ;",
        f"MACRO {cell.cell}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  SIZE {width:.3f} BY {height:.3f} ;",
    ]
    outline = db.Region(db.Box(0, 0, round(width * 1000), round(height * 1000)))
    access = db.Region()
    for pin in cell.interface["pins"]:
        label = pin["name"]
        x, y, u, v = pin["shapes"][0]["rect"]
        access.insert(db.Box(*[round(c * 1000) for c in (x, y, u, v)]))
        use = {"VDD": "POWER", "VSS": "GROUND", "GND": "GROUND"}.get(label.upper(), "SIGNAL")
        lines.extend(
            [
                f"  PIN {label}",
                "    DIRECTION INOUT ;",
                f"    USE {use} ;",
                "    PORT",
                f"      LAYER {layers[2]} ;",
                f"        RECT {x:.3f} {y:.3f} {u:.3f} {v:.3f} ;",
                "    END",
                f"  END {label}",
            ]
        )
    lines.append("  OBS")
    for i, layer in sorted(layers.items()):
        lines.append(f"    LAYER {layer} ;")
        blocked = outline - access if i == 2 else outline
        for polygon in blocked.decompose_trapezoids_to_region().each():
            if not polygon.is_box():
                raise ValueError("Nonrectangular obstruction in hierarchical LEF")
            b = polygon.bbox()
            lines.append(
                f"      RECT {b.left / 1000:.3f} {b.bottom / 1000:.3f} {b.right / 1000:.3f} {b.top / 1000:.3f} ;"
            )
    lines.extend(["  END", f"END {cell.cell}", "END LIBRARY", ""])
    target = cell.path.with_suffix(".lef")
    target.write_text("\n".join(lines))
    loaded = lef_interface(target.read_text(), pdk=profile.name)
    if [(p["name"], p["shapes"]) for p in loaded["pins"]] != [
        (p["name"], p["shapes"]) for p in cell.interface["pins"]
    ]:
        raise ValueError("Parent LEF pin readback failed")
    return target


def audit_library(top_path, definitions, occurrences):
    """Every occurrence must resolve to the same saved master and local masks."""
    layout = db.Layout()
    layout.read(str(top_path))
    if layout.dbu != 0.001:
        raise ValueError("Physical hierarchy changed database units")
    top = layout.top_cell()
    counts = Counter()

    def visit(cell):
        counts[cell.name] += 1
        if counts[cell.name] > occurrences.get(cell.name, 0):
            raise ValueError(f"Unexpected physical occurrence of {cell.name}")
        for inst in cell.each_inst():
            if inst.cell.name in definitions:
                if inst.is_regular_array() or inst.is_complex() or inst.trans.rot != db.Trans.R0.rot:
                    raise ValueError("Unexpected child transform in GDS")
                visit(inst.cell)

    visit(top)
    if counts != Counter(occurrences):
        raise ValueError("Missing or duplicate physical occurrence")
    for name, cell in definitions.items():
        if name == top.name:
            continue
        master = db.Layout()
        master.read(str(cell.path))
        original = master.top_cell()
        saved = layout.cell(name)
        if not saved or original.name != name or master.dbu != layout.dbu:
            raise ValueError(f"Missing physical master {name}")
        pairs = {(info.layer, info.datatype) for lib in (layout, master) for info in lib.layer_infos()}
        for pair in pairs:
            a = original.shapes(master.layer(*pair))
            b = saved.shapes(layout.layer(*pair))
            if sorted(str(s) for s in a.each()) != sorted(str(s) for s in b.each()):
                raise ValueError(f"{name}: local mask or label changed on {pair}")

        def refs(parent):
            return sorted((inst.cell.name, str(inst.trans)) for inst in parent.each_inst())

        if refs(original) != refs(saved):
            raise ValueError(f"{name}: child references changed")
    return dict(status="PASS", instances=dict(counts), masters=len(definitions))


def compare_hierarchy(deck, netgen_log, definitions):
    """Reject a flat fallback even if an equivalent flattened circuit matched."""
    extracted = set(re.findall(r"(?im)^\.subckt\s+(\w+)", deck))
    compared = set(re.findall(r"(?im)^Device classes (\w+) and \1 are equivalent\.", netgen_log))
    expected = set(definitions)
    return dict(
        missing_subcircuits=sorted(expected - extracted), missing_comparisons=sorted(expected - compared)
    )
