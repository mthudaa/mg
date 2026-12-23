"""Per-module deliverables: LEF, Liberty, Verilog, and a manifest of everything.

The layout flow already produces GDS, SVG, the schematic and extracted netlists,
and the DRC / LVS / PEX reports. Integrating a block into a larger chip with
LibreLane needs three more views:

    LEF      abstract footprint and pin shapes, for the placer
    LIB      Liberty timing/power abstract, for the synthesiser
    Verilog  a black-box module declaration, so RTL can instantiate it

The Liberty view is an uncharacterized interface abstract, with directions
and supply pins but no timing arcs or invented capacitances. Physical macro
placement does not establish timing closure at analog/digital boundaries.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
import tempfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

__all__ = [
    "PortSpec",
    "classify_ports",
    "write_lef",
    "write_verilog",
    "write_lib",
    "write_all",
    "OutputSet",
    "write_macro_lef",
    "validate_macro_bundle",
]

_POWER = {"vdd", "vcc", "vpwr", "vdda", "vddio", "avdd"}
_GROUND = {"vss", "gnd", "vgnd", "vssa", "vssio", "agnd"}


@dataclass
class PortSpec:
    name: str
    direction: str  # "inout" | "input" | "output" | "power" | "ground"
    width: int = 1

    @property
    def is_supply(self) -> bool:
        return self.direction in ("power", "ground")

    @property
    def verilog_dir(self) -> str:
        return {"power": "inout", "ground": "inout"}.get(self.direction, self.direction)

    @property
    def liberty_dir(self) -> str:
        return {"power": "inout", "ground": "inout"}.get(self.direction, self.direction)


def classify_ports(ports: Sequence[str], directions: Optional[Dict[str, str]] = None) -> List[PortSpec]:
    """Label each subcircuit port.

    Supplies are recognised by name. Everything else defaults to `inout`,
    which is the correct and honest choice for an analog macro: the netlist
    records connectivity, not signal direction, and guessing input/output from
    a name would be inventing information. Pass `directions` to override.
    """
    out = []
    for p in ports:
        low = p.lower()
        if directions and p in directions:
            d = directions[p]
        elif low in _POWER:
            d = "power"
        elif low in _GROUND:
            d = "ground"
        else:
            d = "inout"
        out.append(PortSpec(p, d))
    return out


@dataclass
class OutputSet:
    """Where each generated view ended up. Missing views are recorded as None."""

    cell: str
    outdir: str
    files: Dict[str, Optional[str]] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)

    def present(self) -> Dict[str, str]:
        return {k: v for k, v in self.files.items() if v and os.path.isfile(v)}

    def missing(self) -> List[str]:
        return sorted(k for k, v in self.files.items() if not v or not os.path.isfile(v))

    def summary(self) -> str:
        have = self.present()
        return f"{self.cell}: {len(have)}/{len(self.files)} views [{', '.join(sorted(have))}]" + (
            f" missing: {', '.join(self.missing())}" if self.missing() else ""
        )


# ── LEF ────────────────────────────────────────────────────────────────


def write_lef(
    gds_path: str, cell: str, outdir: str, *, tech: Optional[str] = None, timeout: int = 300
) -> Optional[str]:
    """Generate an abstract LEF with Magic.

    Returns the path, or None with the reason recorded by the caller.
    """
    if shutil.which("magic") is None:
        return None
    gds_path = os.path.abspath(gds_path)
    outdir = os.path.abspath(outdir)
    os.makedirs(outdir, exist_ok=True)
    lef_path = os.path.join(outdir, f"{cell}.lef")
    tech = tech or os.environ.get("PDK", "gf180mcuD")

    script = os.path.join(outdir, "_write_lef.tcl")
    with open(script, "w") as f:
        # `gds readonly true` and `gds rescale false` make Magic emit an empty
        # macro (SIZE 0.005 BY 0.005, no pins). A plain read gives the real
        # abstract, so do not "optimise" those flags back in.
        f.write(
            "drc off\n"
            f"gds read {gds_path}\n"
            f"load {cell}\n"
            "select top cell\n"
            f"lef write {lef_path} -hide\n"
            "quit -noprompt\n"
        )
    pdkpath = os.environ.get("PDKPATH") or os.path.join(
        os.environ.get("PDK_ROOT", os.path.expanduser("~/.volare")), tech
    )
    rcfile = os.path.join(pdkpath, "libs.tech", "magic", f"{tech}.magicrc")
    cmd = ["magic", "-dnull", "-noconsole"]
    if os.path.isfile(rcfile):
        cmd += ["-rcfile", rcfile]
    cmd.append(script)
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=outdir)
    except Exception:
        return None
    if not os.path.isfile(lef_path):
        return None
    # An abstract with no pins means Magic loaded an empty cell; report that
    # as a failure rather than shipping a LEF the placer cannot use.
    text = open(lef_path).read()
    if "PIN " not in text:
        return None
    return lef_path


# ── Verilog ────────────────────────────────────────────────────────────


def write_verilog(cell: str, ports: Sequence[PortSpec], outdir: str) -> str:
    """Black-box module declaration for RTL integration."""
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"{cell}.v")

    def declaration(p):
        vector = f"[{p.width - 1}:0] " if p.width > 1 else ""
        return f"    {p.verilog_dir:<6} {vector}{p.name};"

    decls = "\n".join(declaration(p) for p in ports)
    plist = ",\n".join(f"    {p.name}" for p in ports)
    supplies = [p.name for p in ports if p.is_supply]
    with open(path, "w") as f:
        f.write(
            f"// Black-box declaration for macro `{cell}`.\n"
            f"// Generated by mg.outputs — there is no behavioural model here;\n"
            f"// the implementation is the GDS, and this exists so RTL and\n"
            f"// LibreLane can instantiate the block.\n"
            f"//\n"
            f"// Supplies ({len(supplies)}): {', '.join(supplies) or 'none'}\n"
            f"// Signal directions follow the interface. Unknown directions use inout.\n"
            f"\n"
            f"`timescale 1ns / 1ps\n"
            f"`default_nettype none\n\n"
            f"(* blackbox *)\n"
            f"module {cell} (\n{plist}\n);\n\n{decls}\n\n"
            f"endmodule\n\n"
            f"`default_nettype wire\n"
        )
    return path


# ── Liberty ────────────────────────────────────────────────────────────

# OpenSTA requires these even when a library contains no timing arcs.
LIBERTY_THRESHOLDS = """  input_threshold_pct_rise : 50;
  input_threshold_pct_fall : 50;
  output_threshold_pct_rise : 50;
  output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_rise : 20;
  slew_lower_threshold_pct_fall : 20;
  slew_upper_threshold_pct_rise : 80;
  slew_upper_threshold_pct_fall : 80;
"""


def write_lib(
    cell: str,
    ports: Sequence[PortSpec],
    outdir: str,
    *,
    library_name: Optional[str] = None,
    default_cap: Optional[float] = None,
) -> str:
    """Uncharacterized interface abstract; unknown capacitances are omitted.

    ``default_cap`` is an explicit caller-provided value in pF, never an
    inferred measurement. This file contains no characterized timing arcs.
    """
    if default_cap is not None and (not math.isfinite(default_cap) or default_cap < 0):
        raise ValueError("capacitance must be finite and nonnegative")
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"{cell}.lib")
    blocks = []
    for p in ports:
        if p.is_supply:
            kind = "primary_power" if p.direction == "power" else "primary_ground"
            blocks.append(
                f"    pg_pin({p.name}) {{\n      voltage_name : {p.name};\n      pg_type : {kind};\n    }}"
            )
        else:
            cap = f"      capacitance : {default_cap};\n" if default_cap is not None else ""
            blocks.append(f"    pin({p.name}) {{\n      direction : {p.liberty_dir};\n{cap}    }}")
    with open(path, "w") as f:
        f.write(
            "/* Uncharacterized analog macro interface: no timing arcs or inferred capacitances. */\n"
            f"library ({library_name or cell + '_lib'}) {{\n"
            "  technology (cmos);\n  delay_model : table_lookup;\n"
            "  time_unit : \"1ns\";\n  voltage_unit : \"1V\";\n"
            "  current_unit : \"1mA\";\n  capacitive_load_unit (1, pf);\n"
            f"{LIBERTY_THRESHOLDS}  cell ({cell}) {{\n    is_macro_cell : true;\n"
            "    dont_touch : true;\n    dont_use : true;\n" + "\n".join(blocks) + "\n  }\n}\n"
        )
    return path


def _interface(result: Dict) -> Optional[Dict]:
    return result.get("macro_interface") or getattr(result.get("context"), "macro_interface", None)


def _macro_enabled(result: Dict) -> bool:
    cfg = result.get("macro_config")
    if hasattr(cfg, "as_dict"):
        cfg = cfg.as_dict()
    return bool((cfg or {}).get("enabled", False) or _interface(result))


def _result_profile(result: Dict):
    """The PDK profile a pipeline result was built with.

    ``result["pdk"]`` is authoritative; the context's gLayout PDK is the next
    witness. GF180 is the default only when the result names no PDK at all, so
    a sky130 result can never fall back to GF180 labels.
    """
    from mg.pdk_profile import resolve

    name = result.get("pdk") or getattr(getattr(result.get("context"), "pdk", None), "name", None)
    return resolve(name or "gf180mcuD")


def _result_pdk_name(result: Dict) -> str:
    return _result_profile(result).name


def _metal_layers(result: Dict) -> Dict[str, tuple]:
    pdk = getattr(result.get("context"), "pdk", None)
    if pdk is None:
        from mg.glayout_devices import mapped_pdk

        pdk = mapped_pdk(_result_profile(result))
    layers = getattr(pdk, "routing_metals", [f"met{i}" for i in range(1, 6)])
    return {key: tuple(pdk.get_glayer(key)) for key in layers}


def _gds_cell(result: Dict):
    import gdstk

    lib = gdstk.read_gds(result["gds_path"])
    cell = next((c for c in lib.cells if c.name == result["cell_name"]), None)
    if cell is None:
        raise ValueError("macro cell is absent from GDS")
    return cell


def _rect(rect):
    import gdstk

    if len(rect) != 4 or any(not math.isfinite(float(v)) for v in rect):
        raise ValueError("pin rectangle requires four finite coordinates")
    x0, y0, x1, y1 = map(float, rect)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("pin rectangle has nonpositive area")
    return gdstk.rectangle((x0, y0), (x1, y1))


def _access_reach(result: Dict, pin: Dict) -> float:
    """Bounded neighbourhood (um) in which connected same-layer metal is exposed as pin access geometry.

    0.6 um everywhere; a PDK profile may widen it for supply pins only (`macro.supply_access_envelope_um`). The export and
    the bundle validator read this one value, so the bound stays a real check."""
    if pin.get('direction') in ('power', 'ground') or pin.get('kind') in ('power', 'ground'):
        return float(_result_profile(result).data.get('macro', {}).get('supply_access_envelope_um', 0.6))
    return 0.6


def write_macro_lef(result: Dict, outdir: str) -> str:
    """LEF pins from the realized interface; obstructions from final GDS metal.

    Subtract pin openings from metal obstructions, preserving the actual
    polygon shape rather than blocking the entire macro bounding rectangle.
    """
    import gdstk

    iface = _interface(result)
    if not iface:
        raise ValueError("macro export requires a realized physical interface")
    bounds = list(map(float, iface["bounds"]))
    if len(bounds) != 4 or any(not math.isfinite(v) for v in bounds) or bounds[:2] != [0, 0]:
        raise ValueError("macro interface must use a normalized (0,0) origin")
    _, _, width, height = bounds
    if width <= 0 or height <= 0:
        raise ValueError("macro outline must have positive size")
    cell_name = result["cell_name"]
    polygons = _gds_cell(result).get_polygons()
    layers = _metal_layers(result)
    lef_layer = _result_profile(result).lef_layer

    def fmt(v):
        return format(float(v), ".9g")

    lines = [
        "VERSION 5.8 ;",
        'BUSBITCHARS "[]" ;',
        'DIVIDERCHAR "/" ;',
        "UNITS",
        "  DATABASE MICRONS 1000 ;",
        "END UNITS",
        f"MACRO {cell_name}",
        "  CLASS BLOCK ;",
        "  ORIGIN 0 0 ;",
        f"  SIZE {fmt(width)} BY {fmt(height)} ;",
        "  SYMMETRY X Y ;",
    ]
    openings = {}
    for pin in iface["pins"]:
        name, layer = pin["name"], pin["layer"]
        if layer not in layers:
            raise ValueError(f"unknown pin routing layer {layer}")
        shape = _rect(pin["rect"])
        openings.setdefault(layer, []).append(shape)
        # The physical router adds a same-net landing outside the requested
        # rectangle to avoid notches. Exporting that conductor as OBS boxes
        # the pin in, despite a valid visible rectangle. Expose only actual
        # connected metal inside a bounded perimeter neighborhood; never
        # clear arbitrary whitespace or disconnected neighboring metal.
        x0, y0, x1, y1 = pin['rect']
        # The PDK profile may widen the neighbourhood of a SUPPLY pin (`macro.supply_access_envelope_um`, default 0.6): the
        # sky130A supply pad extends up to 1.65 um past the pin rectangle, and a remainder left in OBS would be crossed by a
        # bridge (LibreLane's Checker.IllegalOverlap rejects Metal4 over a LEF obstruction, even of the same net).
        reach = _access_reach(result, pin)
        envelope = _rect(
            [max(0, x0 - reach), max(0, y0 - reach), min(width, x1 + reach), min(height, y1 + reach)]
        )
        nearby = gdstk.boolean(
            [p for p in polygons if (p.layer, p.datatype) == layers[layer]],
            [envelope],
            'and',
            precision=0.001,
        )
        access = []
        for conductor in nearby:
            if gdstk.boolean([conductor], [shape], 'and', precision=0.001) and gdstk.boolean(
                [conductor], [shape], 'not', precision=0.001
            ):
                access.append(conductor)
        pin['access_shapes'] = [
            dict(layer=layer, polygon=[[float(x), float(y)] for x, y in p.points]) for p in access
        ]
        openings[layer].extend(access)
        direction = pin.get("direction", "inout")
        use = {"power": "POWER", "ground": "GROUND"}.get(direction, "SIGNAL")
        direction = "INOUT" if direction in ("power", "ground") else direction.upper()
        if direction not in ("INPUT", "OUTPUT", "INOUT"):
            raise ValueError(f"invalid direction for {name}: {direction}")
        lines += [
            f"  PIN {name}",
            f"    DIRECTION {direction} ;",
            f"    USE {use} ;",
            "    PORT",
            f"      LAYER {lef_layer(layer)} ;",
            "      RECT " + " ".join(fmt(v) for v in pin["rect"]) + " ;",
        ]
        for conductor in access:
            lines.append(
                '      POLYGON ' + ' '.join(f'{fmt(x)} {fmt(y)}' for x, y in conductor.points) + ' ;'
            )
        lines += ["    END", f"  END {name}"]
    lines.append("  OBS")
    for layer, spec in layers.items():
        metal = [p for p in polygons if (p.layer, p.datatype) == spec]
        if not metal:
            continue
        obstacles = gdstk.boolean(metal, openings.get(layer, []), "not", precision=0.001)
        if not obstacles:
            continue
        lines.append(f"    LAYER {lef_layer(layer)} ;")
        for polygon in obstacles:
            points = " ".join(f"{fmt(x)} {fmt(y)}" for x, y in polygon.points)
            lines.append(f"    POLYGON {points} ;")
    lines += ["  END", f"END {cell_name}", "END LIBRARY", ""]
    path = os.path.join(outdir, f"{cell_name}.lef")
    with open(path, "w") as f:
        f.write("\n".join(lines))
    return path


def _atomic_json(path: str, data, *, default=None) -> None:
    """Publish a complete manifest for concurrent readers."""
    with tempfile.NamedTemporaryFile(
        mode="w", dir=os.path.dirname(path), prefix=".manifest-", suffix=".tmp", delete=False
    ) as stream:
        json.dump(data, stream, indent=2, sort_keys=True, default=default)
        stream.write("\n")
        temporary = stream.name
    os.replace(temporary, path)


def _digest(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _record_verification_artifacts(result: Dict, out: OutputSet) -> None:
    """Archive optional deck/terminal-order adaptations alongside their hashes.

    Installed PDK files are copied as evidence, never edited. These artifacts
    are required only when a checker reports a compatibility transformation.
    """
    seen = {}

    def record(key, path):
        if not path or not os.path.isfile(path):
            return
        source = os.path.realpath(path)
        if source in seen:
            out.files[key] = seen[source]
            return
        directory = os.path.join(out.outdir, "verification_support")
        os.makedirs(directory, exist_ok=True)
        destination = os.path.join(directory, key + os.path.splitext(path)[1])
        if os.path.realpath(destination) != source:
            shutil.copyfile(source, destination)
        out.files[key] = destination
        seen[source] = destination

    for kind in ("lvs", "pex"):
        check = result.get(kind) or {}
        normalization = check.get("bjt_normalization") or check.get("pnp_normalization") or {}
        if normalization.get("checked_count", 0) or normalization.get("count", 0):
            for field, suffix in (
                ("raw_path", "raw_spice"),
                ("normalized_path", "normalized_spice"),
                ("manifest", "normalization_manifest"),
            ):
                record(f"{kind}_{suffix}", normalization.get(field))
    defaults = (result.get("lvs") or {}).get("bjt_lvs_defaults") or {}
    if defaults.get("checked_count", 0):
        for field in ("source_layout", "source_schematic", "layout", "schematic"):
            record("lvs_bjt_defaults_" + field, defaults.get(field + "_path"))
        record("lvs_bjt_defaults_manifest", defaults.get("manifest"))
    checks = [("magic", result.get("drc") or {})]
    checks += [
        (f"signoff_{i}", check)
        for i, check in enumerate((result.get("drc_signoff") or {}).get("results", []))
    ]
    for prefix, check in checks:
        compatibility = check.get("compatibility") or {}
        for field in ("original_tech", "patched_tech", "rcfile", "manifest"):
            record(f"{prefix}_{field}", compatibility.get(field))
    # LVS and PEX use the same naming; a file they share with DRC is recorded once.
    for kind in ("lvs", "pex"):
        compatibility = (result.get(kind) or {}).get("compatibility") or {}
        for field in ("original_tech", "patched_tech", "rcfile", "manifest", "wrapper"):
            record(f"{kind}_{field}", compatibility.get(field))
    record(
        "lvs_netgen_manifest", ((result.get("lvs") or {}).get("netgen_compatibility") or {}).get("manifest")
    )


def _provenance_fields(value):
    # Full command transcripts already have report/log artifacts; avoid
    # duplicating unbounded output into every machine-readable macro manifest.
    if isinstance(value, dict):
        return {
            k: _provenance_fields(v)
            for k, v in value.items()
            if k not in ("log", "stdout", "stderr", "stdout_tail", "stderr_tail")
        }
    if isinstance(value, (list, tuple)):
        return [_provenance_fields(v) for v in value]
    return value


def _check_physical_pins(result: Dict) -> List[str]:
    import gdstk

    issues = []
    iface = _interface(result)
    if not iface:
        return ["realized physical interface is absent"]
    pins = iface.get("pins", [])
    expected = list(getattr(result.get("context"), "top_ports", []) or [])
    names = [p["name"] for p in pins]
    if len(names) != len(set(names)) or set(names) != set(expected):
        issues.append("physical pin names do not match macro schematic ports")
    try:
        bounds = [float(v) for v in iface["bounds"]]
        outline = _rect(bounds)
        if bounds[:2] != [0, 0]:
            issues.append("macro origin is not normalized")
        cell = _gds_cell(result)
        polygons, labels = cell.get_polygons(), cell.get_labels()
        boundary_layer = iface.get("boundary_layer")
        if not isinstance(boundary_layer, (list, tuple)) or len(boundary_layer) != 2:
            issues.append("macro interface does not declare its PDK PR boundary layer")
        else:
            boundaries = [p for p in polygons if (p.layer, p.datatype) == tuple(boundary_layer)]
            if not boundaries or gdstk.boolean([outline], boundaries, "not", precision=0.001):
                issues.append("GDS PR boundary does not cover the declared macro outline")
        layers = _metal_layers(result)
        bb = cell.bounding_box()
        if (
            bb is None
            or bb[0][0] < -0.001
            or bb[0][1] < -0.001
            or bb[1][0] > bounds[2] + 0.001
            or bb[1][1] > bounds[3] + 0.001
        ):
            issues.append("GDS geometry lies outside the declared macro outline")
        for pin in pins:
            shape = _rect(pin["rect"])
            if gdstk.boolean([shape], [outline], "not", precision=0.001):
                issues.append(f"pin {pin['name']} lies outside macro outline")
            spec = layers.get(pin["layer"])
            metal = [p for p in polygons if (p.layer, p.datatype) == spec]
            uncovered = gdstk.boolean([shape], metal, "not", precision=0.001)
            if uncovered and sum(p.area() for p in uncovered) > 1e-6:
                issues.append(f"pin {pin['name']} is not covered by final GDS metal")
            for access in pin.get('access_shapes', []):
                region = gdstk.Polygon(access['polygon'])
                if access.get('layer') != pin['layer'] or gdstk.boolean(
                    [region], metal, 'not', precision=0.001
                ):
                    issues.append(f"pin {pin['name']} access geometry is not covered by its GDS metal")
                if not gdstk.boolean([region], [shape], 'and', precision=0.001):
                    issues.append(f"pin {pin['name']} access geometry is disconnected from its declared pin")
                x0, y0, x1, y1 = pin['rect']
                reach = _access_reach(result, pin)
                envelope = _rect(
                    [
                        max(0, x0 - reach),
                        max(0, y0 - reach),
                        min(bounds[2], x1 + reach),
                        min(bounds[3], y1 + reach),
                    ]
                )
                if gdstk.boolean([region], [envelope], 'not', precision=0.001):
                    issues.append(f"pin {pin['name']} access geometry exceeds its bounded neighborhood")
            x0, y0, x1, y1 = pin["rect"]
            if not any(
                label.text == pin["name"]
                and spec
                and label.layer == spec[0]
                and x0 - 1e-6 <= label.origin[0] <= x1 + 1e-6
                and y0 - 1e-6 <= label.origin[1] <= y1 + 1e-6
                for label in labels
            ):
                issues.append(f"pin {pin['name']} has no matching GDS label on its physical shape")
    except Exception as exc:
        issues.append(f"physical pin inspection failed: {type(exc).__name__}: {exc}")
    return issues


def validate_macro_bundle(result: Dict, out: Optional[OutputSet], *, persist: bool = True) -> Dict:
    """Separate view consistency, block sign-off and actual integration results.

    Publishing a LibreLane recipe never marks integration as executed. A hash
    change to any published view invalidates the interface bundle.
    """
    out = out or OutputSet(cell=result.get("cell_name", "top"), outdir=result.get("outdir", "."))
    issues = []
    required = (
        "gds",
        "lef",
        "verilog",
        "sch_spice",
        "manifest",
        "librelane_config",
        "instantiation",
        "integration_guide",
    )
    issues += [
        f"required macro view missing: {key}"
        for key in required
        if not out.files.get(key) or not os.path.isfile(out.files[key])
    ]
    issues += _check_physical_pins(result)
    lef_layer = _result_profile(result).lef_layer
    iface = _interface(result) or {}
    expected = {p["name"] for p in iface.get("pins", [])}
    try:
        manifest = json.load(open(out.files["manifest"]))
        for key, value in manifest.get("hashes", {}).items():
            path = out.files.get(key)
            if not path or not os.path.isfile(path) or _digest(path) != value:
                issues.append(f"published {key} hash does not match current view")
        if manifest.get("interface") != iface:
            issues.append("published physical interface differs from the realized interface")
        lef = open(out.files["lef"]).read()
        size = re.search(r"\bSIZE\s+([\d.eE+\-]+)\s+BY\s+([\d.eE+\-]+)", lef)
        if not size or any(
            abs(float(a) - float(b)) > 1e-6 for a, b in zip(size.groups(), iface["bounds"][2:])
        ):
            issues.append("LEF dimensions differ from macro outline")
        if not re.search(r"\bORIGIN\s+0(?:\.0*)?\s+0(?:\.0*)?\s*;", lef):
            issues.append("LEF origin is not normalized")
        if set(re.findall(r"^\s*PIN\s+(\S+)", lef, re.M)) != expected:
            issues.append("LEF pin-name parity failed")
        for pin in iface.get("pins", []):
            block = re.search(
                r"\bPIN\s+" + re.escape(pin["name"]) + r"\s+(.*?)\bEND\s+" + re.escape(pin["name"]) + r"\b",
                lef,
                re.S,
            )
            if not block:
                continue
            match = re.search(
                r"\bRECT\s+([\d.eE+\-]+)\s+([\d.eE+\-]+)\s+([\d.eE+\-]+)\s+([\d.eE+\-]+)", block[1]
            )
            if (
                not match
                or any(abs(float(v) - float(w)) > 1e-6 for v, w in zip(match.groups(), pin["rect"]))
                or not re.search(r"\bLAYER\s+" + re.escape(lef_layer(pin["layer"])) + r"\s*;", block[1])
            ):
                issues.append(f"LEF physical shape mismatch for {pin['name']}")
        verilog = open(out.files["verilog"]).read()
        declared = set(re.findall(r"^\s*(?:input|output|inout)\s+(\w+)\s*;", verilog, re.M))
        if declared != expected:
            issues.append("Verilog pin-name parity failed")
        spice = open(out.files["sch_spice"]).read()
        ports = re.search(r"^\s*\.subckt\s+" + re.escape(out.cell) + r"\s+([^\n]+)", spice, re.I | re.M)
        if not ports or set(ports[1].split()) != expected:
            issues.append("SPICE pin-name parity failed")
        libpath = out.files.get("lib")
        if libpath and os.path.isfile(libpath):
            liberty = open(libpath).read()
            if set(re.findall(r"\b(?:pg_pin|pin)\s*\(\s*([^\s)]+)\s*\)", liberty)) != expected:
                issues.append("Liberty pin-name parity failed")
    except Exception as exc:
        issues.append(f"macro view validation failed: {type(exc).__name__}: {exc}")
    block_issues = []
    checks = [result.get("verification"), result.get("drc"), result.get("drc_signoff"), result.get("lvs")]
    if not all(checks):
        block_status = "NOT RUN"
        block_issues.append("required block verification did not run")
    elif not (
        checks[0].get("clean")
        and checks[1].get("clean")
        and checks[2].get("verdict") == "PASS"
        and checks[3].get("match")
    ):
        block_status = "FAIL"
        block_issues.append("internal connectivity, DRC or LVS did not pass")
    else:
        pex = (result.get("pex") or {}).get("pex_path")
        if not pex or not os.path.isfile(pex):
            block_issues.append("extracted parasitic netlist is absent")
        for key in ("drc_report", "lvs_report"):
            if not out.files.get(key) or not os.path.isfile(out.files[key]):
                block_issues.append(f"supporting {key} artifact is absent")
        for kind in ("lvs", "pex"):
            check = result.get(kind) or {}
            normalization = check.get("bjt_normalization") or check.get("pnp_normalization") or {}
            if normalization.get("status") == "FAIL":
                block_issues.append(f"{kind} BJT terminal-order qualification failed")
            if normalization.get("checked_count", 0) or normalization.get("count", 0):
                for suffix in ("raw_spice", "normalized_spice", "normalization_manifest"):
                    key = f"{kind}_{suffix}"
                    if not out.files.get(key) or not os.path.isfile(out.files[key]):
                        block_issues.append(f"required normalization evidence missing: {key}")
        defaults = (result.get("lvs") or {}).get("bjt_lvs_defaults") or {}
        if defaults.get("status") == "FAIL":
            block_issues.append("LVS BJT default qualification failed")
        if defaults.get("checked_count", 0):
            for suffix in ("source_layout", "source_schematic", "layout", "schematic", "manifest"):
                key = "lvs_bjt_defaults_" + suffix
                if not out.files.get(key) or not os.path.isfile(out.files[key]):
                    block_issues.append(f"required BJT default evidence missing: {key}")
        compatibility_checks = [("magic", result.get("drc") or {})]
        compatibility_checks += [
            (f"signoff_{i}", item)
            for i, item in enumerate((result.get("drc_signoff") or {}).get("results", []))
        ]
        for prefix, check in compatibility_checks:
            compat = check.get("compatibility") or {}
            if compat.get("patch") == "ihp-magic-cif-bloat-all":
                # This build changes the Magic interpreter, not the deck.
                # Verify the actual binaries and archived provenance rather
                # than requiring technology files which were never patched.
                try:
                    engine = Path(compat["engine"])
                    library = engine.parent.parent / "lib/magic/tcl/tclmagic.so"
                    evidence = json.loads(Path(out.files[f"{prefix}_manifest"]).read_text())
                    if (
                        evidence != compat
                        or compat["deck_modified"] is not False
                        or compat["installed_pdk_modified"] is not False
                        or _digest(engine) != compat["binary_sha256"]
                        or _digest(library) != compat["library_sha256"]
                        or _digest(compat["stock"]) != compat["stock_sha256"]
                    ):
                        block_issues.append(f"invalid {prefix} HBT checker evidence")
                except (KeyError, ValueError, TypeError, OSError):
                    block_issues.append(f"missing {prefix} HBT checker evidence")
            elif compat:
                for suffix in ("original_tech", "patched_tech", "rcfile", "manifest"):
                    key = f"{prefix}_{suffix}"
                    if not out.files.get(key) or not os.path.isfile(out.files[key]):
                        block_issues.append(f"required checker compatibility evidence missing: {key}")
        signed_hash = checks[2].get("gds_sha256")
        delivered_hash = _digest(out.files["gds"]) if out.files.get("gds") else None
        # drc.py records a documented 16-character SHA256 display prefix;
        # newer manifests additionally preserve the full pre-check digest.
        signed_matches = bool(
            isinstance(signed_hash, str)
            and delivered_hash
            and len(signed_hash) in (16, 64)
            and re.fullmatch(r"[0-9a-f]+", signed_hash)
            and signed_hash == delivered_hash[: len(signed_hash)]
        )
        full_verified = result.get("verified_gds_sha256")
        full_mismatch = bool(full_verified and full_verified != delivered_hash)
        if not signed_hash:
            block_issues.append("DRC sign-off has no GDS hash provenance")
        elif not signed_matches:
            block_issues.append("DRC sign-off GDS hash differs from delivered GDS")
        if full_mismatch:
            block_issues.append("full verified GDS hash differs from delivered GDS")
        block_status = (
            "FAIL"
            if (signed_hash and not signed_matches) or full_mismatch
            else "PARTIAL"
            if block_issues
            else "PASS"
        )
    interface_status = "FAIL" if issues else "PASS"
    status = (
        "FAIL"
        if interface_status == "FAIL" or block_status == "FAIL"
        else "PASS"
        if block_status == "PASS"
        else "PARTIAL"
    )
    verdict = {
        "status": status,
        "ready": status == "PASS",
        "issues": issues + block_issues,
        "interface": {"status": interface_status, "issues": issues},
        "physical": {"status": block_status, "issues": block_issues},
        "integration": {
            "status": "NOT RUN",
            "reason": "recipe generated; LibreLane execution is a separate stage",
        },
        "timing": {"status": "NOT RUN", "reason": "no timing characterization requested"},
    }
    manifest_path = out.files.get("manifest")
    if persist and manifest_path and os.path.isfile(manifest_path):
        data = json.load(open(manifest_path))
        data["validation"] = verdict
        _atomic_json(manifest_path, data)
    return verdict


_GF180_RUNNER_NOTES = (
    "Use the version-pinned runner from the checkout:\n\n"
    "```bash\n"
    ".venv/bin/python scripts/qualify_macro_integration.py "
    "--manifest <repository-relative-cell.views.json> "
    "--outdir outputs/macro-integration/my-case\n"
    "```\n\n"
    "The runner instantiates one supplied macro twice (or accepts two "
    "--manifest arguments), maps separate VDD domains to common VSS, "
    "and supports --orientations S FS for rotation/mirror qualification. "
    "It preserves routed OpenDB and source GDS, expresses DEF SPECIAL "
    "power-pin rectangles in absolute integer coordinates before both "
    "stream-out engines read them, and records equal global-geometry "
    "hashes before/after this format normalization. This avoids the "
    "installed GF180 importers' separate rounding of half-grid operands; "
    "no physical geometry or check is waived. The complete flow retains "
    "XOR and LVS and additionally checks the delivered GDS with MG's "
    "Magic and KLayout decks. Repeated runs keep numbered run directories.\n"
)


def _runner_notes(profile) -> str:
    """The integration-runner paragraph of the guide, per PDK.

    scripts/qualify_macro_integration.py runs the PDKs whose profile carries an
    `integration` block (gf180mcuD and sky130A), selected with --pdk; a PDK
    without one must not be pointed at it.
    """
    if profile.name == "gf180mcuD":
        return _GF180_RUNNER_NOTES
    if profile.integration:
        return (
            "Use the version-pinned runner from the checkout, selecting this PDK explicitly "
            "(a manifest of another PDK is rejected):\n\n"
            "```bash\n"
            ".venv/bin/python scripts/qualify_macro_integration.py "
            f"--pdk {profile.name} "
            "--manifest <repository-relative-cell.views.json> "
            "--outdir outputs/macro-integration/my-case\n"
            "```\n\n"
            f"The runner is qualified for {profile.name} through its profile `integration` block "
            "(LibreLane library, corner, PDN layers and bridge constants). "
            "The generated config.json sets no PDN pitch or halo tuning for this "
            "PDK; the runner supplies it. These views are an unexecuted starting recipe "
            "until that run passes.\n"
        )
    return (
        f"No LibreLane integration runner is qualified for {profile.name}: "
        "scripts/qualify_macro_integration.py needs an `integration` block in the PDK profile. "
        "The generated config.json sets no PDN pitch or halo tuning for this "
        "PDK, so treat it as an unexecuted starting recipe.\n"
    )


def _integration_recipe(profile) -> dict:
    if profile.name == "gf180mcuD":
        return {
            "status": "NOT RUN",
            "runner": "scripts/qualify_macro_integration.py",
            "def_normalization": "absolute-special-pin-origins",
        }
    if profile.integration:
        return {
            "status": "NOT RUN",
            "runner": "scripts/qualify_macro_integration.py",
            "runner_args": ["--pdk", profile.name],
        }
    return {
        "status": "NOT RUN",
        "runner": None,
        "reason": f"no integration runner is qualified for {profile.name}",
    }


# ── orchestration ──────────────────────────────────────────────────────


def write_all(
    result: Dict,
    *,
    outdir: Optional[str] = None,
    directions: Optional[Dict[str, str]] = None,
    verbosity: int = 1,
) -> OutputSet:
    """Produce every view for a completed pipeline result.

    `result` is what spice_to_gds_with_checks() returned. Views already written
    by the flow (GDS, SVG, netlists, reports) are recorded rather than redone.
    """
    cell = result.get("cell_name") or "top"
    outdir = os.path.abspath(outdir or result.get("outdir") or ".")
    os.makedirs(outdir, exist_ok=True)
    out = OutputSet(cell=cell, outdir=outdir)

    ctx = result.get("context")
    ports = list(getattr(ctx, "top_ports", []) or [])
    if not ports:
        out.notes.append("no subcircuit ports found; LEF/LIB/Verilog pins will be empty")
    iface = _interface(result)
    macro = _macro_enabled(result)
    if macro and not iface:
        raise ValueError("macro export requires realized interface metadata")
    if iface:
        directions = {p["name"]: p.get("direction", "inout") for p in iface["pins"]}
    specs = classify_ports(ports, directions)

    def _find(*names):
        for n in names:
            p = os.path.join(outdir, n)
            if os.path.isfile(p):
                return p
        return None

    out.files["gds"] = result.get("gds_path") or _find(f"{cell}.gds")
    out.files["svg"] = result.get("svg_path") or _find(f"{cell}.svg")
    out.files["sch_spice"] = _find(f"{cell}.spice")
    out.files["pex_spice"] = (result.get("pex", {}) or {}).get("pex_path") or _find(f"{cell}.pex.spice")
    out.files["lvs_report"] = (result.get("lvs", {}) or {}).get("report_path") or _find(f"{cell}.lvs.out")
    out.files["drc_report"] = (result.get("drc", {}) or {}).get("report_path") or _find(
        f"{cell}.magic.drc.rpt", f"{cell}.drc.rpt"
    )
    out.files["extracted_spice"] = _find(f"{cell}_extracted.spice")

    out.files["verilog"] = write_verilog(cell, specs, outdir)
    out.files["lib"] = write_lib(cell, specs, outdir)

    lef = (
        (
            write_macro_lef(result, outdir)
            if macro
            else write_lef(out.files["gds"], cell, outdir, tech=_result_pdk_name(result))
        )
        if out.files["gds"]
        else None
    )
    out.files["lef"] = lef
    if lef is None:
        out.notes.append("LEF not generated (Magic unavailable or the write failed)")

    if macro:
        _record_verification_artifacts(result, out)
        # The macro reference may have a ring-only supply port absent in the
        # original DUT. Preserve the original separately; never rewrite it.
        if result.get("macro_netlist"):
            reference = os.path.join(outdir, f"{cell}.spice")
            # The pipeline may have canonicalized passive parameters before
            # LVS. Never alter that checked reference during view emission.
            if not os.path.isfile(reference):
                with open(reference, "w") as stream:
                    stream.write(result["macro_netlist"])
            out.files["sch_spice"] = reference
        if result.get("original_netlist"):
            original = os.path.join(outdir, f"{cell}.dut-original.spice")
            with open(original, "w") as stream:
                stream.write(result["original_netlist"])
            out.files["dut_spice"] = original
        interface_path = os.path.join(outdir, f"{cell}.interface.json")
        with open(interface_path, "w") as stream:
            json.dump(iface, stream, indent=2, sort_keys=True)
            stream.write("\n")
        out.files["interface"] = interface_path
        from mg.integrate import Module, write_top_verilog, write_librelane_config

        module = Module(
            cell,
            outdir,
            dict(out.files),
            [{"name": p.name, "direction": p.direction} for p in specs],
            schema="mg.views/2",
            pdk=_result_pdk_name(result),
        )
        supply_map = {f"u_{cell}": {p.name: p.name for p in specs if p.is_supply}}
        out.files["instantiation"] = write_top_verilog(
            f"{cell}_integration", [module], outdir, supply_map=supply_map
        )
        out.files["librelane_config"] = write_librelane_config(
            f"{cell}_integration",
            [module],
            outdir,
            pdk=_result_pdk_name(result),
            supply_map=supply_map,
            std_cell_library=_result_profile(result).std_cell_library,
        )
        guide = os.path.join(outdir, "MACRO_INTEGRATION.md")
        with open(guide, "w") as stream:
            stream.write(
                f"# Integrating {cell}\n\n"
                "GDS and LEF describe the final macro. The .v file is a black box, "
                "not a behavioral model. Use the generated instantiation and config.json "
                "as a single-macro example. Declare each instance's supply mapping "
                "explicitly when integrating multiple macros; all substrate grounds "
                "must use one common VSS net. Supply mapping is not a metal connection: "
                "run LibreLane PDN generation and verify the routed top.\n\n"
                "The Liberty file is uncharacterized and provides no timing arcs or "
                "inferred capacitances. A successful physical bundle is not timing or "
                "tapeout sign-off. Review interface isolation coverage, original DUT "
                "mapping, and DRC/LVS/PEX reports. Generating this example does not "
                "execute LibreLane.\n\n" + _runner_notes(_result_profile(result))
            )
        out.files["integration_guide"] = guide

    manifest = os.path.join(outdir, f"{cell}.views.json")
    data = {
        "cell": cell,
        "ports": [{"name": p.name, "direction": p.direction} for p in specs],
        "files": {k: (os.path.relpath(v, outdir) if v else None) for k, v in out.files.items()},
        "notes": out.notes,
    }
    if macro:
        from mg.ip_package import installed_pdk

        data.update(
            schema="mg.views/2",
            pdk=result.get("pdk"),
            interface=iface,
            pdk_build=installed_pdk(_result_pdk_name(result)),
            hashes={k: _digest(v) for k, v in out.present().items()},
            timing={"status": "NOT RUN", "characterized": False},
            integration_recipe=_integration_recipe(_result_profile(result)),
            wrapper=result.get("macro_wrapper", {}),
            provenance={
                "gds_sha256": _digest(out.files["gds"]),
                "verified_gds_sha256": result.get("verified_gds_sha256"),
                "verification": _provenance_fields(result.get("verification")),
                "drc": _provenance_fields(result.get("drc")),
                "drc_signoff": _provenance_fields(result.get("drc_signoff")),
                "lvs": _provenance_fields(result.get("lvs")),
                "pex": _provenance_fields(result.get("pex")),
            },
        )
    _atomic_json(manifest, data, default=str)
    out.files["manifest"] = manifest

    if verbosity:
        print(f"  [OUTPUTS] {out.summary()}")
        for n in out.notes:
            print(f"  [OUTPUTS] note: {n}")
    return out
