"""Bind flat SPICE X instances to versioned MG component views.

Only an explicit caller-supplied catalogue can cause manifest reads. SPICE
never supplies file names, include statements or generator commands.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re

from mg.compat import schema_id
from mg.composition import digest
from mg.output_paths import _contained_path, _reject_secrets

_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,63}")
_NODE = re.compile(r"[a-zA-Z0-9_]+")
_VALUE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?[fpnumk]?", re.I)


@dataclass
class Part:
    cell: str
    kind: str
    formal: list[str]
    physical: list[str]
    interface: dict
    model: str
    gds: Path
    hashes: dict
    native: bool
    spec: dict | None = None
    rc: str | None = None


@dataclass
class Schematic:
    cell: str
    pdk: str
    version: str
    ports: list[str]
    instances: list[dict]
    parts: dict[str, Part]
    source: str
    core: str | None
    core_ports: list[str]

    def report(self):
        return dict(
            cell=self.cell,
            pdk=self.pdk,
            pdk_version=self.version,
            ports=self.ports,
            core_ports=self.core_ports,
            components={
                name: dict(
                    kind=p.kind,
                    spice_pins=p.formal,
                    layout_pins=p.physical,
                    hashes=p.hashes,
                    implementation="core" if p.native else "gds",
                )
                for name, p in self.parts.items()
            },
            instances=self.instances,
        )


def _path(value):
    if not isinstance(value, str) or ".." in Path(value).parts:
        raise ValueError("Use a component path without parent traversal")
    path = Path(value).expanduser()
    _reject_secrets(path)
    _reject_secrets(path.resolve())
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected a regular file for {path.name}")
    return path.resolve()


def _view(root, doc, key):
    ref = Path(doc["files"][key])
    suffix = {"rc_network": ".spice", "pex_provenance": ".json", "pex": ".spice"}.get(key, "." + key)
    if ref.is_absolute() or ".." in ref.parts or ref.suffix != suffix:
        raise ValueError(f"Invalid {key} reference")
    path = _contained_path(root, _path(str(root / ref)))
    if digest(path) != doc["hashes"][key]:
        raise ValueError(f"{key} digest changed")
    return path


def _check_model(text, cell, pins):
    """Restrict passive includes to the numeric R/L/C/K dialect MG emits."""
    lines = [s.split() for s in text.splitlines() if s.strip() and not s.lstrip().startswith("*")]
    if len(lines) < 3 or lines[0] != [".subckt", cell, *pins] or lines[-1] != [".ends", cell]:
        raise ValueError(f"{cell}: SPICE signature disagrees with the physical pin order")
    names = set()
    for row in lines[1:-1]:
        if (
            len(row) != 4
            or row[0][0] not in "RLCK"
            or row[0].lower() in names
            or not all(_NODE.fullmatch(token) for token in row[:3])
            or not _VALUE.fullmatch(row[3])
            or not math.isfinite(float(row[3].rstrip("fpnumk")))
        ):
            raise ValueError(f"{cell}: unsupported model statement")
        names.add(row[0].lower())


def _load(path, name, pdk, version):
    from mg import device_generator as dev
    from mg.composite_bundle import lef_interface

    if path.name not in {"device.json", "inductor.json"}:
        raise ValueError("Expected device.json or inductor.json")
    doc = json.loads(path.read_text())
    spec = doc["spec"]
    schema = schema_id(doc["schema"])
    if doc["status"] != "PASS" or doc["pdk"] != pdk or doc["pdk_version"] != version:
        raise ValueError(f"{name}: require PASS and the selected PDK build")
    if not isinstance(spec["cell"], str) or spec["cell"].lower() != name or spec.get("pdk", pdk) != pdk:
        raise ValueError(f"{name}: manifest cell or PDK mismatch")
    files = {k: _view(path.parent, doc, k) for k in ("spice", "gds", "lef")}
    if any(doc["checks"][k]["status"] != "PASS" for k in ("simulation", "drc")):
        raise ValueError(f"{name}: missing DRC or simulation evidence")
    interface = lef_interface(files["lef"].read_text(), pdk=pdk)
    physical = [pin["name"] for pin in interface["pins"]]
    native = False
    if schema == "mg.device/1":
        kind = spec["kind"]
        if kind not in dev.PLANAR and kind not in dev.native_catalog(pdk):
            raise ValueError(f"{name}: unknown generated device")
        native = kind not in dev.PLANAR
        if doc["checks"]["lvs" if native else "pex"]["status"] != "PASS":
            raise ValueError(f"{name}: incomplete device verification")
        if physical != [p["name"] for p in doc["interface"]["pins"]]:
            raise ValueError(f"{name}: inconsistent terminal order")
        if not native:
            dev.verify_planar(files["gds"], spec, doc["interface"])
    elif schema == "mg.inductor/1" and pdk == dev.GF:
        from mg.inductor import check_geometry

        kind = "spiral"
        check_geometry(spec, files["gds"])
        if physical != ["P", "N"]:
            raise ValueError("Expected coil pins P N")
    else:
        raise ValueError(f"{name}: unsupported manifest schema")
    model = files["spice"].read_text()
    formal = list(physical)
    if kind.endswith("line"):
        formal = ["GND_REF" if pin == "GND" else pin for pin in physical]
    if kind == "mom_cap":
        formal.append("SUB")
    if not all(_NAME.fullmatch(pin) for pin in physical) or len(set(physical)) != len(physical):
        raise ValueError(f"{name}: invalid or repeated physical pin name")
    if native:
        if spec["model"] != dev.native_catalog(pdk)[kind][1] or model != dev.reference(spec, physical):
            raise ValueError(f"{name}: unexpected native model")
    else:
        _check_model(model, spec["cell"], formal)
    # An explicitly instantiated GF180 antenna clamp uses its checked
    # PCell as a physical leaf. Never add a load to a schematic implicitly.
    if pdk == dev.GF and kind == "diode_n":
        if physical != ["A", "K"] or doc["checks"]["lvs"].get("property_errors", True):
            raise ValueError(f"{name}: require verified anode and cathode")
        native = False
    if schema == "mg.device/1" and kind in dev.PLANAR and "rc_network" in doc["files"]:
        for key in ("rc_network", "pex_provenance", "pex"):
            files[key] = _view(path.parent, doc, key)
        provenance = json.loads(files["pex_provenance"].read_text())
        if provenance.get("gds_sha256") != digest(files["gds"]) or provenance.get("cell") != spec["cell"]:
            raise ValueError(f"{name}: winding extraction does not match the selected GDS")
    return Part(
        spec["cell"],
        kind,
        formal,
        physical,
        interface,
        model,
        files["gds"],
        {k: doc["hashes"][k] for k in files},
        native,
        spec,
        files["rc_network"].read_text() if "rc_network" in files else None,
    )


def _catalogue(value):
    root = Path.cwd()
    if isinstance(value, str):
        source = _path(value)
        if source.suffix != ".json":
            raise ValueError("Expected a JSON component catalogue")
        root = source.parent
        value = json.loads(source.read_text())
        if source.name in {"inductor.json", "device.json"} and isinstance(value, dict) and "spec" in value:
            spec = value["spec"]
            if not isinstance(spec, dict) or not isinstance(spec.get("cell"), str):
                raise ValueError("Component manifest has no valid cell name")
            value = {spec["cell"]: source.name}
    if not isinstance(value, dict) or not value:
        raise ValueError("components must map generated cell names to manifest paths")
    catalog = {}
    for name, path in value.items():
        if (
            not isinstance(name, str)
            or name.lower() == "mg_active_core"
            or not _NAME.fullmatch(name)
            or name.lower() in catalog
            or not isinstance(path, str)
        ):
            raise ValueError(f"Invalid or duplicate component entry {name}")
        catalog[name.lower()] = root / Path(path).expanduser()
    return catalog


def bind(text, value, profile):
    """Resolve a single top and promote shared internal nodes to core ports."""
    from mg.ip_package import installed_pdk
    from mg.netlist_check import check_netlist
    from mg.spice_parser import _logical_lines

    catalog = _catalogue(value)
    if catalog.keys() & {model.lower() for model in profile.devices}:
        raise ValueError("Generated components cannot override PDK models")
    version = installed_pdk(profile.name)["version"]
    rows = [line.split() for line in _logical_lines(text)]
    if len(rows) < 3 or len(rows[0]) < 3 or rows[0][0].lower() != ".subckt" or rows[-1][0].lower() != ".ends":
        raise ValueError("Expected one flat .subckt with explicit ports and .ends")
    _, cell, *ports = rows[0]
    if (
        not _NAME.fullmatch(cell)
        or cell.lower() in catalog
        or cell.lower() == "mg_active_core"
        or [s.lower() for s in rows[-1][1:]] not in ([], [cell.lower()])
    ):
        raise ValueError("Invalid or conflicting top cell name")
    spelling = {n.lower(): n for n in ports}
    if "0" in ports or len(spelling) != len(ports) or not all(_NODE.fullmatch(n) for n in ports):
        raise ValueError("Duplicate or invalid top-level port")
    devices, parts, instances, core_lines = [], {}, [], []
    seen, rf_nets, core_nets = set(), set(), set()
    degree = Counter()
    for row in rows[1:-1]:
        inst = row[0]
        if not _NODE.fullmatch(inst) or not inst.lower().startswith("x") or inst.lower() in seen:
            raise ValueError(f"{inst}: use unique X instances and no directives")
        seen.add(inst.lower())
        i = next((j for j, token in enumerate(row) if "=" in token), len(row)) - 1
        if i < 2 or not _NAME.fullmatch(row[i]) or not all(_NODE.fullmatch(n) for n in row[1:i]):
            raise ValueError(f"{inst}: invalid nodes or model")
        key = row[i].lower()
        nodes = [spelling.setdefault(n.lower(), n) for n in row[1:i]]
        degree.update(nodes)
        devices.append(" ".join(row))
        if key in catalog:
            if key not in parts:
                parts[key] = _load(_path(str(catalog[key])), key, profile.name, version)
            part = parts[key]
            if len(nodes) != len(part.formal) or i != len(row) - 1:
                raise ValueError(f"{inst}: expected {' '.join(part.formal)} and no parameter overrides")
            mapping = dict(zip(part.physical, nodes))
            instances.append(dict(name=inst, model=key, pins=mapping, nodes=nodes))
            if not part.native:
                if part.kind == "mom_cap" and nodes[-1].lower() not in {"vss", "gnd", "0"}:
                    raise ValueError(f"{inst}: MOM SUB is a reference only, use VSS, GND or 0")
                if part.kind == "diode_n" and nodes[0].upper() not in profile.conventions["ground_names"]:
                    raise ValueError("Antenna diode anode requires a substrate ground pin")
                rf_nets.update(mapping.values())
                continue
            # Rebuild the native device with the checked core placer. Keep
            # the wrapper intact in the simulation schematic.
            primitive = part.model.splitlines()[1].split()
            new_name = inst if primitive[0][0] == "X" else primitive[0][0] + inst
            row = [new_name, *(mapping.get(t, t) for t in primitive[1:])]
        core_lines.append(" ".join(row))
        core_nets.update(nodes)
    if not parts:
        raise ValueError("No X instance uses a component from the catalogue")
    for n in spelling.values():
        if n == "0":
            continue
        if not degree[n] or (degree[n] == 1 and n not in ports):
            raise ValueError(f"Unconnected net {n}")
    core_ports = [n for n in spelling.values() if n in core_nets and (n in ports or n in rf_nets)]
    if set(ports) - rf_nets - core_nets:
        raise ValueError("A reference-only SUB pin cannot provide an external physical terminal")
    core = None
    if core_lines:
        core_name = "mg_active_core" if rf_nets else cell
        core = "\n".join(
            [f".subckt {core_name} {' '.join(core_ports)}", *core_lines, f".ends {core_name}", ""]
        )
        issues = check_netlist(core, profile)["issues"]
        errors = [
            i["message"] for i in issues if i["severity"] == "error" or i["code"] == "LAYOUT_UNSUPPORTED"
        ]
        if errors:
            raise ValueError("Active core: " + "; ".join(errors))
    source = "\n".join([" ".join(rows[0]), *devices, ".ends " + cell, "", *(p.model for p in parts.values())])
    return Schematic(cell, profile.name, version, ports, instances, parts, source, core, core_ports)
