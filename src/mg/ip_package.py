"""Canonical MG IP distribution layout, independent of the design flow."""

from __future__ import annotations

from mg.compat import schema_id, ihp_revision
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from mg.composition import digest
from mg.macro import validate_identifier
from mg.output_paths import _artifact_path, _artifact_view, _contained_path

SCHEMA = "mg.ip/2"
DEFAULT_VERSION = "1.0.0"
FOLDERS = (
    "source/rtl",
    "source/spice",
    "source/schematic",
    "source/constraints",
    "views/gds",
    "views/lef",
    "views/lib",
    "views/verilog",
    "views/spice",
    "views/spef",
    "views/sdf",
    "views/sdc",
    "views/def",
    "physical",
    "characterization",
    "verification/drc",
    "verification/lvs",
    "verification/pex",
    "verification/sta",
    "verification/simulation",
    "verification/pvt",
    "integration/librelane",
    "integration/openroad",
    "integration/ipxact",
    "specs",
    "evidence",
    "docs",
    "examples",
    "revisions",
    "dependencies",
)
LOCATIONS = {
    "dut_spice": "source/spice",
    "interface": "physical",
    "power_access": "physical",
    "gds": "views/gds",
    "lef": "views/lef",
    "def": "views/def",
    "sch_spice": "views/spice",
    "pex_spice": "views/spice",
    "extracted_spice": "views/spice",
    "verilog": "views/verilog",
    "nl": "views/verilog",
    "pnl": "views/verilog",
    "spef": "views/spef",
    "sdf": "views/sdf",
    "sdc": "views/sdc",
    "svg": "docs",
    "integration_guide": "docs",
    "instantiation": "examples",
    "librelane_config": "integration/librelane",
    "drc_report": "verification/drc",
    "lvs_report": "verification/lvs",
    "metrics": "verification/sta",
    "qualification": "evidence",
    "analog_policy": "verification",
    "header": "physical",
}


def ip_version(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", value):
        raise ValueError("ip_version must be MAJOR.MINOR.PATCH")
    return value


def installed_pdk(pdk):
    """Identify the active build. The PDK variant and open_pdks revision are independent."""
    from mg.pdk_profile import by_name

    profile = by_name(pdk)
    if profile.is_ihp:
        revision = ihp_revision(profile.path().parent)
        if revision.is_file() and re.fullmatch(r"[0-9a-f]{40}", revision.read_text().strip()):
            return dict(
                id=profile.name,
                version=revision.read_text().strip(),
                source="IHP-Open-PDK",
                sources_sha256=hashlib.sha256(revision.read_bytes()).hexdigest(),
            )
    sources = profile.path() / "SOURCES"
    if not sources.is_file():
        return unknown_pdk(profile.name)
    raw = sources.read_bytes()
    revisions = set(re.findall(rb"(?m)^open_pdks[ \t]+([a-fA-F0-9]{40})[ \t]*\r?$", raw))
    checksum = hashlib.sha256(raw).hexdigest()
    if len(revisions) > 1:
        raise ValueError("ambiguous open_pdks revision in SOURCES")
    return dict(
        id=profile.name,
        version=next(iter(revisions)).decode().lower() if revisions else checksum,
        source="open_pdks" if revisions else "sources_sha256",
        sources_sha256=checksum,
    )


def unknown_pdk(pdk):
    return dict(id=pdk, version="unknown", source="unrecorded", sources_sha256=None)


def identity(m):
    pdk = m["pdk"]
    info = m.get("pdk_build", unknown_pdk(pdk))
    if (
        not isinstance(info, dict)
        or info.get("id") != pdk
        or pdk not in ("gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l")
    ):
        raise ValueError("invalid PDK identity")
    version = info.get("version")
    if info != unknown_pdk(pdk):
        if (info.get("source") == "IHP-Open-PDK") != pdk.startswith("ihp-"):
            raise ValueError("PDK revision source mismatch")
        checksum = info.get("sources_sha256", "")
        if not re.fullmatch(r"[a-f0-9]{64}", checksum or "") or not (
            (
                info.get("source") in ("open_pdks", "IHP-Open-PDK")
                and re.fullmatch(r"[a-f0-9]{40}", version or "")
            )
            or (info.get("source") == "sources_sha256" and version == checksum)
        ):
            raise ValueError("invalid PDK revision")
    if m.get("pdk_version", version) != version:
        raise ValueError("PDK version mismatch")
    return info


def require_compatible(m, local):
    build = identity(m)
    if build["id"] != local["id"] or (build["version"] != "unknown" and build != local):
        raise ValueError(
            f"PDK mismatch for {m['cell']}: expected {build['id']} {build['version']}, "
            f"active {local['id']} {local['version']}"
        )


def category(m):
    return {None: "analog", "analog": "analog", "rtl": "digital", "composite": "mixed-signal"}[m.get("kind")]


def directory(m, version):
    name = validate_identifier(m["cell"], "IP cell")
    build = identity(m)
    return f"{name}-{build['id']}-{build['version'][:12]}-v{ip_version(version)}-ip"


def location(m, key):
    if re.fullmatch(r"macro/[A-Za-z_][A-Za-z0-9_]*/[a-z_]+", key):
        return "dependencies/" + key.split("/")[1]
    if re.fullmatch(r"(lib|sdf)/[A-Za-z0-9_]+", key):
        return "views/" + key
    if key.startswith("simulation/"):
        return "verification/simulation"
    if key.startswith("rtl/"):
        return "source/rtl"
    if key == "lib":
        corner = m["timing"].get("corner")
        if not corner:
            corner = (
                "interface"
                if category(m) == "analog" and not m["timing"].get("characterized")
                else "unspecified"
            )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", corner):
            raise ValueError("unsafe Liberty corner")
        return "views/lib/" + corner
    return LOCATIONS.get(key, "evidence")


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def _relative(config, path):
    return "dir::" + Path(os.path.relpath(path, config.parent)).as_posix()


def _recipe(m, dest, original):
    """Relocate the actual design recipe, including already-packaged inputs."""
    paths = {k: dest / rel for k, rel in m["files"].items() if rel}
    cfg = paths["librelane_config"]
    data = json.loads(cfg.read_text())
    refs = {}
    for key, path in paths.items():
        old = original[key]
        refs[old.resolve()] = _relative(cfg, path)

    def rewrite(value):
        if isinstance(value, list):
            return [rewrite(v) for v in value]
        if isinstance(value, dict):
            return {k: rewrite(v) for k, v in value.items()}
        if isinstance(value, str) and value.startswith("dir::"):
            old = (original["librelane_config"].parent / value[5:]).resolve()
            if old not in refs:
                raise ValueError(f"unresolved LibreLane reference {value}")
            return refs[old]
        return value

    write_json(cfg, rewrite(data))


def _component_xml(m, version):
    """IP-XACT 2014 component identity and logical ports (no bus protocols inferred)."""
    element = ET.Element
    add = ET.SubElement
    component = element(
        "ipxact:component", {"xmlns:ipxact": "http://www.accellera.org/XMLSchema/IPXACT/1685-2014"}
    )
    for key, value in (
        ("vendor", "mbg.local" if m.get("package_schema") == "mbg.ip/2" else "mg.local"),
        ("library", m["pdk"]),
        ("name", m["cell"]),
        ("version", version),
    ):
        add(component, "ipxact:" + key).text = value
    ports = add(add(component, "ipxact:model"), "ipxact:ports")
    for pin in m["ports"]:
        port = add(ports, "ipxact:port")
        add(port, "ipxact:name").text = pin["name"]
        wire = add(port, "ipxact:wire")
        add(wire, "ipxact:direction").text = {"input": "in", "output": "out"}.get(pin["direction"], "inout")
        if pin.get("width", 1) > 1:
            vector = add(add(wire, "ipxact:vectors"), "ipxact:vector")
            add(vector, "ipxact:left").text = str(pin["width"] - 1)
            add(vector, "ipxact:right").text = "0"
    ET.indent(component)
    return ET.tostring(component, encoding="utf-8", xml_declaration=True)


def _extras(m, version):
    # Validation reconstructs signed-off collateral byte for byte, including
    # the original namespace. Publishing always sets the current schema.
    schema = m.get("package_schema", SCHEMA)
    brand = "MBG" if schema == "mbg.ip/2" else "MG"
    variable = brand.lower() + "_ip"
    name = m["cell"]
    model = m["timing"]
    pins = ["| Pin | Direction | Width |", "|---|---|---:|"]
    pins += [f"| {p['name']} | {p['direction']} | {p.get('width', 1)} |" for p in m["ports"]]
    overview = (
        f"# {name} {version}\n\n{category(m)} IP for {m['pdk']}. "
        f"PDK revision `{m['pdk_version']}` ({m['pdk_build']['source']}).\n\n"
        f"Use `{name}.views.json` for {brand} composition and `manifest.json` for package validation.\n"
    )
    openroad = [
        "# Source after loading the PDK technology LEF.",
        f"set {variable} [file normalize [file join [file dirname [info script]] ../..]]",
    ]
    for key, command in (("lef", "read_lef"), ("lib", "read_liberty")):
        if key == "lib" and not (model.get("characterized") or model.get("model") == "OpenSTA"):
            continue
        if m["files"].get(key):
            openroad.append(f"{command} [file join ${variable} {{{m['files'][key]}}}]")
    return {
        "README.md": overview + "\nSee [datasheet](docs/datasheet.md) and SHA256SUMS.\n",
        "CHANGELOG.md": f"# {name}\n\n## {version}\n\nPackaged with {schema}.\n",
        "docs/datasheet.md": overview + f"\nTiming status {model['status']}. "
        "Physical qualification and electrical performance are separate checks.\n\n" + "\n".join(pins) + "\n",
        "physical/pdk.json": m["pdk_build"],
        "specs/ports.json": m["ports"],
        "characterization/timing.json": model,
        "revisions/version.json": {"ip_version": version, "schema": schema},
        "integration/openroad/load.tcl": "\n".join(openroad) + "\n",
        "integration/ipxact/component.xml": _component_xml(m, version),
    }


def _safe_name(path):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+$-]*", path.name):
        raise ValueError("unsafe IP view filename")
    return path.name


def _copy(src, target, expected):
    if target.exists():
        raise ValueError(f"duplicate IP view {target.name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, target)
    if digest(target) != expected:
        raise ValueError(f"view changed during packaging: {src.name}")


def dependency_path(parent, child):
    # A digest is the stable key even when the original qualification used
    # absolute paths. Never follow the original path inside a relocated package.
    sha = child["sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("invalid child digest")
    return parent.parent / "dependencies" / sha / "child.views.json"


def _archive(parent, data, source, root, *, archived=False):
    """Freeze each child's exact original manifest and its hashed views."""
    entries = []
    archived = archived or schema_id(data.get("package_schema")) == SCHEMA
    for child in data.get("children", []):
        target = dependency_path(parent, child)
        if target.exists():
            continue
        if source and archived:
            original = _artifact_view(source, dependency_path(source, child).relative_to(source.parent))
        else:
            original = _artifact_path(child["manifest"], repository=root)
        _copy(original, target, child["sha256"])
        m = json.loads(target.read_text())
        if identity(data)["version"] != "unknown":
            require_compatible(m, identity(data))
        if m["pdk"] != data["pdk"]:
            raise ValueError("child and parent PDKs differ")
        for key, rel in m["files"].items():
            if not rel:
                continue
            view = _artifact_view(original, rel)
            _copy(view, _contained_path(target.parent, target.parent / rel), m["hashes"][key])
        entries.append(_dependency_entry(parent, target, m))
        _archive(target, m, original, root, archived=archived)
    return entries


def _dependency_entry(parent, target, m):
    return dict(
        cell=m["cell"],
        version=m.get("ip_version"),
        pdk=m["pdk"],
        pdk_version=identity(m)["version"],
        sha256=digest(target),
        views=target.relative_to(parent.parent).as_posix(),
    )


def _index(m, dependencies):
    return dict(
        schema=m.get("package_schema", SCHEMA),
        cell=m["cell"],
        kind=category(m),
        version=m["ip_version"],
        pdk=m["pdk"],
        pdk_version=m["pdk_version"],
        pdk_build=identity(m),
        views=m["cell"] + ".views.json",
        timing=m["timing"],
        integration="NOT RUN",
        dependencies=dependencies,
    )


def _content(value):
    if isinstance(value, bytes):
        return value
    if not isinstance(value, str):
        value = json.dumps(value, indent=2) + "\n"
    return value.encode()


def _regular_files(folder):
    result = set()
    for path in folder.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("IP package may contain only regular files and directories")
        if path.is_file() and path != folder / "SHA256SUMS":
            result.add(path)
    return result


def publish(metadata, files, run, *, version=DEFAULT_VERSION, root, source=None):
    """Copy immutable source views into a private staging directory, then rename once."""
    m = deepcopy(metadata)
    m["schema"] = schema_id(m["schema"])
    version = ip_version(version)
    build = identity(m)
    dest = Path(run) / directory(m, version)
    if dest.exists():
        raise ValueError("package destination already exists")
    with TemporaryDirectory(prefix=".ip-", dir=run) as tmp:
        stage = Path(tmp) / "package"
        for folder in FOLDERS:
            (stage / folder).mkdir(parents=True, exist_ok=True)
        m.update(package_schema=SCHEMA, ip_version=version, pdk_build=build, pdk_version=build["version"])
        m["files"] = {}
        for key, src in files.items():
            target = stage / location(m, key) / _safe_name(src)
            _copy(src, target, m["hashes"][key])
            m["files"][key] = target.relative_to(stage).as_posix()
        if "librelane_config" in files:
            _recipe(m, stage, files)
        if category(m) == "analog" and "lib" in files and not m["timing"].get("characterized"):
            from mg.outputs import LIBERTY_THRESHOLDS

            lib = stage / m["files"]["lib"]
            text = lib.read_text()
            marker = f"  cell ({m['cell']}) {{"
            if (
                text.startswith("/* Uncharacterized analog macro interface:")
                and text.count(marker) == 1
                and "threshold_pct_" not in text
            ):
                lib.write_text(text.replace(marker, LIBERTY_THRESHOLDS + marker))
        m["hashes"] = {k: digest(stage / rel) for k, rel in m["files"].items()}
        manifest = stage / (m["cell"] + ".views.json")
        # Resolve dependency inputs using the original view schema.
        dependencies = _archive(manifest, metadata, source, root)
        write_json(manifest, m)
        write_json(stage / "manifest.json", _index(m, dependencies))
        for rel, value in _extras(m, version).items():
            path = stage / rel
            if path.exists():
                raise ValueError(f"reserved IP file {rel}")
            path.write_bytes(_content(value))
        sums = [f"{digest(p)}  {p.relative_to(stage).as_posix()}\n" for p in sorted(_regular_files(stage))]
        (stage / "SHA256SUMS").write_text("".join(sums))
        validate_structure(stage / "manifest.json", m)
        stage.rename(dest)
    return dest / manifest.name


def validate_structure(index, m):
    """Check the v2 contract independently of absolute package location."""
    package = json.loads(index.read_text())
    folder = index.parent
    version = ip_version(m["ip_version"])
    if schema_id(m.get("package_schema")) != SCHEMA or schema_id(m.get("schema")) != "mg.views/2":
        raise ValueError("inconsistent IP schema")
    validate_identifier(m["cell"], "IP cell")
    dependencies = {}
    for child in m.get("children", []):
        target = dependency_path(index, child)
        member = _artifact_view(index, target.relative_to(folder))
        data = json.loads(member.read_text())
        dependencies[target] = _dependency_entry(index, member, data)
    if package != _index(m, list(dependencies.values())):
        raise ValueError("inconsistent IP package metadata or dependencies")
    if set(m["files"]) != set(m["hashes"]) or len(set(m["files"].values())) != len(m["files"]):
        raise ValueError("incomplete or duplicate IP views")
    for key, rel in m["files"].items():
        view = _artifact_view(index, rel)
        if rel != location(m, key) + "/" + _safe_name(view) or digest(view) != m["hashes"][key]:
            raise ValueError(f"nonstandard or stale {key} view")
    for rel, value in _extras(m, version).items():
        if _artifact_view(index, rel).read_bytes() != _content(value):
            raise ValueError(f"stale IP metadata: {rel}")
    listed = set()
    for row in _artifact_view(index, "SHA256SUMS").read_text().splitlines():
        sha, name = row.split("  ", 1)
        path = _artifact_view(index, name)
        if path in listed or digest(path) != sha:
            raise ValueError(f"duplicate or stale checksum for {name}")
        listed.add(path)
    if listed != _regular_files(folder):
        raise ValueError("package inventory differs from SHA256SUMS")
    return len(listed)
