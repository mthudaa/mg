"""Chip-level integration: collect generated modules into a LibreLane run.

Each module produced by the layout flow ships a `<cell>.views.json` manifest
listing its GDS, LEF, Liberty, Verilog, netlists and reports. This module reads
those manifests and produces everything a LibreLane macro integration needs:

    <top>.v              top-level Verilog instantiating every module
    config.json          LibreLane configuration with the macros declared
    info.yaml            Chipathon project metadata
    lvs_config.json      per-module and integration LVS configuration
    macros.json          macro placement summary

LibreLane itself is invoked only if it is installed; when it is not, everything
above is still generated and the run is reported as NOT RUN rather than passed.
"""

from __future__ import annotations

from mg.compat import schema_id
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

__all__ = [
    "Module",
    "discover_modules",
    "build_composition",
    "write_top_verilog",
    "write_librelane_config",
    "write_info_yaml",
    "write_lvs_config",
    "run_librelane",
    "integrate",
]


@dataclass
class Module:
    """One generated block and the views it provides."""

    cell: str
    directory: str
    files: Dict[str, Optional[str]] = field(default_factory=dict)
    ports: List[Dict[str, str]] = field(default_factory=list)
    schema: str = "mg.views/1"
    pdk: Optional[str] = None
    interface: Dict = field(default_factory=dict)
    instance: Optional[str] = None
    manifest: Optional[str] = None  # path of the *.views.json this module was read from
    kind: Optional[str] = None

    @property
    def instance_name(self) -> str:
        return self.instance or f"u_{self.cell}"

    def path(self, view: str) -> Optional[str]:
        rel = self.files.get(view)
        if not rel:
            return None
        base = os.path.realpath(self.directory)
        p = os.path.realpath(os.path.join(base, rel))
        if os.path.commonpath([base, p]) != base:
            raise ValueError(f"view {view} escapes module directory")
        return p if os.path.isfile(p) else None

    @property
    def port_names(self) -> List[str]:
        return [p["name"] for p in self.ports]

    def missing(self, needed: Sequence[str]) -> List[str]:
        return [v for v in needed if not self.path(v)]


def _canonical_pdk(name):
    """Profile name for a PDK name or alias; an unknown name is returned unchanged."""
    if not name:
        return name
    from mg import pdk_profile

    try:
        return pdk_profile.load(name).name
    except pdk_profile.ProfileError:
        return name


def discover_modules(
    search_roots: Sequence[str], pdk: Optional[str] = None, undeclared: Optional[List[str]] = None
) -> List[Module]:
    """Find every module that published a views manifest.

    With `pdk`, only manifests that declare that PDK are kept (by canonical name, so an alias
    matches); a manifest that declares none is kept, since its PDK cannot be told, but it is not mixed
    in silently: when `pdk` is given, the manifest path of each such module is appended to the
    `undeclared` list (if one is passed) and `integrate` reports it. Without `pdk`
    every manifest is returned, as before. Manifests of another PDK are skipped here, so a search
    root that holds both PDKs no longer makes the configuration writer refuse the mixture.
    """
    wanted = _canonical_pdk(pdk)
    found: List[Module] = []
    for root in search_roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if not fn.endswith(".views.json"):
                    continue
                try:
                    data = json.load(open(os.path.join(dirpath, fn)))
                except Exception:
                    continue
                declared = data.get("pdk")
                if wanted and declared and _canonical_pdk(declared) != wanted:
                    continue
                if wanted and not declared and undeclared is not None:
                    undeclared.append(os.path.join(dirpath, fn))
                found.append(
                    Module(
                        cell=data.get("cell") or fn[:-11],
                        directory=dirpath,
                        files=data.get("files", {}),
                        ports=data.get("ports", []),
                        schema=schema_id(data.get("schema", "mg.views/1")),
                        pdk=declared,
                        interface=data.get("interface", {}),
                        kind=data.get("kind"),
                        manifest=os.path.join(dirpath, fn),
                    )
                )
    found.sort(key=lambda m: m.cell)
    return found


def _supply_connections(
    modules: Sequence[Module], supply_map=None, shared=("vdd", "vss")
) -> Dict[str, Dict[str, str]]:
    """Resolve explicit macro supplies; retain legacy behavior for old views."""
    supply_map = supply_map or {}
    instances = [m.instance_name for m in modules]
    if len(set(instances)) != len(instances):
        raise ValueError("macro instance names must be unique")
    if set(supply_map) - set(instances):
        raise ValueError("supply map contains unknown macro instances")
    signal_list = [
        f"{m.instance_name}_{p['name']}" if m.instance else f"{m.cell}_{p['name']}"
        for m in modules
        for p in m.ports
        if p.get("direction") not in ("power", "ground")
    ]
    signal_names = set(signal_list)
    if len(signal_list) != len(signal_names) or signal_names.intersection(instances):
        raise ValueError("generated signal names collide; choose distinct instance/port names")
    reserved_names = set(instances) | signal_names
    resolved, grounds = {}, set()
    from mg.macro import validate_identifier

    for m in modules:
        validate_identifier(m.cell, 'macro name')
        validate_identifier(m.instance_name, 'macro instance')
        for port in m.ports:
            validate_identifier(port['name'], 'macro port')
        supplies = [p for p in m.ports if p.get("direction") in ("power", "ground")]
        supplied = supply_map.get(m.instance_name)
        if m.schema == "mg.views/2" and supplied is None:
            raise ValueError(f"explicit supply map required for {m.instance_name}")
        if supplied is not None and set(supplied) != {p["name"] for p in supplies}:
            raise ValueError(f"supply map must cover exactly the supply ports of {m.instance_name}")
        connections = {}
        for p in supplies:
            target = (
                supplied[p["name"]] if supplied is not None else shared[0 if p["direction"] == "power" else 1]
            )
            validate_identifier(target, 'supply net')
            if target in reserved_names:
                raise ValueError("mapped supply target collides with generated signal or instance namespace")
            connections[p["name"]] = target
            if p["direction"] == "ground":
                grounds.add(target)
        power_nets = {connections[p["name"]] for p in supplies if p["direction"] == "power"}
        ground_nets = {connections[p["name"]] for p in supplies if p["direction"] == "ground"}
        if power_nets & ground_nets:
            raise ValueError("macro power and ground must be different nets")
        if m.schema == "mg.views/2" and (not power_nets or not ground_nets):
            raise ValueError("macro interface must declare power and ground supply ports")
        resolved[m.instance_name] = connections
    if len(grounds) > 1:
        raise ValueError("macro substrate grounds must map to one common VSS net")
    return resolved


def write_top_verilog(
    top: str,
    modules: Sequence[Module],
    outdir: str,
    *,
    shared: Sequence[str] = ("vdd", "vss"),
    supply_map: Optional[Dict[str, Dict[str, str]]] = None,
) -> str:
    """Instantiate macros, joining supplies only through resolved mappings."""
    from mg.macro import validate_identifier

    validate_identifier(top, 'top name')
    if top in {m.cell for m in modules}:
        raise ValueError("top module name collides with a macro definition")
    connections = _supply_connections(modules, supply_map, shared)
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"{top}.v")
    # Legacy interfaces keep their documented shared pair. New interfaces use
    # only explicitly named nets, so separate VDD domains cannot merge by name.
    top_ports = [] if any(m.schema == "mg.views/2" for m in modules) else list(shared)
    inst_lines = []
    for m in modules:
        conns = []
        for p in m.ports:
            name = p["name"]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name):
                raise ValueError(f"unsupported Verilog port name {name!r}")
            target = connections[m.instance_name].get(name)
            if target is None:
                target = f"{m.instance_name}_{name}" if m.instance else f"{m.cell}_{name}"
            if target not in top_ports:
                top_ports.append(target)
            conns.append(f"        .{name}({target})")
        inst_lines.append(f"    {m.cell} {m.instance_name} (\n" + ",\n".join(conns) + "\n    );")
    decls = "\n".join(f"    inout  {p};" for p in top_ports)
    plist = ",\n".join(f"    {p}" for p in top_ports)
    with open(path, "w") as stream:
        stream.write(
            f"// Macro integration example for {top}; physical PDN/routing must be run separately.\n"
            "`timescale 1ns / 1ps\n`default_nettype none\n\n"
            f"module {top} (\n{plist}\n);\n\n{decls}\n\n"
            + "\n\n".join(inst_lines)
            + "\n\nendmodule\n`default_nettype wire\n"
        )
    return path


def _module_size(module: Module):
    lef = module.path("lef")
    if not lef:
        raise ValueError(f"macro {module.cell} is missing required LEF")
    with open(lef) as stream:
        match = re.search(r"\bSIZE\s+([\d.eE+\-]+)\s+BY\s+([\d.eE+\-]+)", stream.read())
    if not match:
        raise ValueError(f"macro {module.cell} LEF has no size")
    w, h = map(float, match.groups())
    if not all(math.isfinite(v) and v > 0 for v in (w, h)):
        raise ValueError("macro dimensions must be positive and finite")
    return w, h


def _macro_placements(modules, placements, margin):
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("die margin must be finite and nonnegative")
    placements = placements or {}
    if set(placements) - {m.instance_name for m in modules}:
        raise ValueError("placement names an unknown macro instance")
    result, boxes, cursor = {}, [], margin
    for m in modules:
        w, h = _module_size(m)
        item = placements.get(m.instance_name, {})
        orientation = item.get("orientation", "N")
        # Quarter turns (W, E, FW, FE) are supported for every schema: the supply model in mg.pdn_bridge transforms
        # the pin rectangles with the OpenDB-verified rotations and the native regression runs them through LibreLane.
        if orientation not in ("N", "S", "FN", "FS", "W", "E", "FW", "FE"):
            raise ValueError(f"unsupported macro orientation {orientation}; use N, S, FN, FS, W, E, FW or FE")
        if orientation in ("E", "W", "FE", "FW"):
            w, h = h, w
        location = item.get("location", [cursor, margin])
        if len(location) != 2 or not all(
            isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in location
        ):
            raise ValueError("macro location requires two finite nonnegative coordinates")
        x, y = map(float, location)
        box = (x, y, x + w, y + h)
        for other_name, other in boxes:
            if x < other[2] and x + w > other[0] and y < other[3] and y + h > other[1]:
                raise ValueError(f"macro placement overlap: {m.instance_name} and {other_name}")
        boxes.append((m.instance_name, box))
        result[m.instance_name] = {"location": [x, y], "orientation": orientation}
        cursor = max(cursor, x + w + margin)
    area = [
        0,
        0,
        max((b[2] for _, b in boxes), default=100) + margin,
        max((b[3] for _, b in boxes), default=100) + margin,
    ]
    return result, area


def _librelane_integration(pdk: str) -> dict:
    """The profile's `integration.librelane` block, or {} for a PDK without one."""
    from mg import pdk_profile

    try:
        return pdk_profile.by_name(pdk).integration.get("librelane", {})
    except pdk_profile.ProfileError:
        return {}


#: The standard-cell library of a PDK with no `integration.librelane` block (and the historical default).
DEFAULT_STD_CELL_LIBRARY = "gf180mcu_fd_sc_mcu7t5v0"


def _std_cell_library(pdk: Optional[str], requested: Optional[str] = None) -> str:
    """`requested` if given, else the PDK profile's integration standard-cell library, else the GF180 one.

    A profile's library is its top-level `std_cell_library` when that is among the `integration.librelane`
    `std_cell_libraries`, otherwise the first one listed; a PDK without such a list keeps the GF180 library.
    """
    if requested:
        return requested
    from mg import pdk_profile

    try:
        profile = pdk_profile.by_name(pdk) if pdk else None
    except pdk_profile.ProfileError:
        profile = None
    libraries = (
        profile.integration.get("librelane", {}).get("std_cell_libraries") if profile else None
    ) or []
    if not libraries:
        return DEFAULT_STD_CELL_LIBRARY
    return profile.std_cell_library if profile.std_cell_library in libraries else libraries[0]


def write_librelane_config(
    top: str,
    modules: Sequence[Module],
    outdir: str,
    *,
    pdk: str = "gf180mcuD",
    std_cell_library: Optional[str] = None,
    die_margin: float = 20.0,
    supply_map: Optional[Dict[str, Dict[str, str]]] = None,
    placements: Optional[Dict[str, Dict]] = None,
) -> str:
    """Declare macros and explicit PDN hookups; this does not execute PnR.

    `std_cell_library` defaults to the standard-cell library of `pdk` (see `_std_cell_library`).
    """
    std_cell_library = _std_cell_library(pdk, std_cell_library)
    connections = _supply_connections(modules, supply_map)
    resolved, area = _macro_placements(modules, placements, die_margin)
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, "config.json")

    def rel(p):
        return "dir::" + os.path.relpath(p, outdir)

    macros, hooks, vdds, grounds = {}, [], [], []
    for m in modules:
        if m.pdk and _canonical_pdk(m.pdk) != _canonical_pdk(pdk):
            raise ValueError(f"macro {m.cell} PDK {m.pdk} differs from {pdk}")
        gds, lef = m.path("gds"), m.path("lef")
        if not gds or not lef:
            raise ValueError(f"macro {m.cell} is missing required GDS or LEF")
        if m.cell in macros:
            if macros[m.cell]["gds"] != [rel(gds)]:
                raise ValueError(f"conflicting definitions of macro {m.cell}")
            entry = macros[m.cell]
        else:
            entry = {"gds": [rel(gds)], "lef": [rel(lef)], "instances": {}}
            if m.path("verilog"):
                entry["vh"] = [rel(m.path("verilog"))]
            # Only routed digital leaves supply an OpenSTA model at the selected
            # corner. Do not let interface-only analog Liberty enter STA.
            if m.schema == "mg.views/2" and m.kind == "rtl" and m.path("lib"):
                entry["lib"] = {_librelane_integration(pdk)["corner"]: [rel(m.path("lib"))]}
            elif m.schema != "mg.views/2" and m.path("lib"):
                entry["lib"] = {"*": [rel(m.path("lib"))]}
            if m.path("sch_spice"):
                entry["spice"] = [rel(m.path("sch_spice"))]
            macros[m.cell] = entry
        entry["instances"][m.instance_name] = resolved[m.instance_name]
        powers = [p["name"] for p in m.ports if p.get("direction") == "power"]
        ground_pins = [p["name"] for p in m.ports if p.get("direction") == "ground"]
        for power in powers:
            pn = connections[m.instance_name][power]
            if pn not in vdds:
                vdds.append(pn)
            for ground in ground_pins:
                gn = connections[m.instance_name][ground]
                if gn not in grounds:
                    grounds.append(gn)
                hooks.append(f"{re.escape(m.instance_name)} {pn} {gn} {power} {ground}")
    cfg = {
        "DESIGN_NAME": top,
        "VERILOG_FILES": [f"dir::{top}.v"],
        "PDK": pdk,
        "STD_CELL_LIBRARY": std_cell_library,
        "CLOCK_PORT": None,
        "CLOCK_PERIOD": 10,
        "MACROS": macros,
        "FP_SIZING": "absolute",
        "DIE_AREA": area,
        "PDN_MACRO_CONNECTIONS": hooks,
        "VDD_NETS": vdds,
        "GND_NETS": grounds * len(vdds),
        "PL_TARGET_DENSITY_PCT": 40,
        "RUN_LINTER": False,
        "RUN_CVC": False,
        "//": "Uncharacterized analog hard macros; generated recipe, not integration sign-off.",
    }
    integration = _librelane_integration(pdk)
    if integration:
        # open_pdks defaults the GF180 standard-cell library to 5V. MG's GF180
        # experiments are 3.3V; select the actual foundry 3.3V library rather
        # than changing only the corner name and matching no Liberty files.
        # sky130A selects its 1.8V tt corner the same way. Values come from the
        # PDK profile (`integration.librelane`).
        cfg.update(
            VDD_PIN_VOLTAGE=integration["voltage_v"],
            DEFAULT_CORNER=integration["corner"],
            STA_CORNERS=[integration["corner"]],
            LIB={integration["lib_key"]: [integration["lib_file"].format(library=std_cell_library)]},
        )
        if any(m.schema == "mg.views/2" for m in modules):
            # The foundry floorplan defaults have ~154um PG pitch, wider
            # than a small analog macro. With exposed horizontal top-metal power
            # bands, a denser PDN grid gives each domain a crossing via target.
            # GF180 keeps the installed 1.6/1.7um width/spacing defaults; a
            # profile that lists PDN widths/spacings pins them explicitly.
            cfg.update(integration["views2_pdn"])
        if any(m.kind == "rtl" for m in modules):
            # Magic renames duplicate standard cells in nested GDS to MP_*.
            # KLayout retains the PDK names shared by parent and leaf. Both
            # streams still run and must agree by XOR before qualification.
            cfg["PRIMARY_GDSII_STREAMOUT_TOOL"] = "klayout"
    with open(path, "w") as stream:
        json.dump(cfg, stream, indent=2, sort_keys=True)
        stream.write("\n")
    return path


def write_info_yaml(
    top: str,
    modules: Sequence[Module],
    outdir: str,
    *,
    title: str,
    team: str,
    description: str,
    discord: str = "",
    lvs_configs: Optional[Sequence[str]] = None,
) -> str:
    """Chipathon project metadata."""
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, "info.yaml")
    cfgs = list(lvs_configs or [f"lvs_config_{m.cell}.json" for m in modules])
    lines = [
        "# ----- ------ ----- ----- ------ ----- ----- ------ -----",
        "# Chipathon 2026: Project configuration",
        "# LICENSE: Apache License Version 2.0",
        "# http://www.apache.org/licenses/",
        "# ----- ------ ----- ----- ------ ----- ----- ------ -----",
        "#",
        "# Generated by mg.integrate — regenerate rather than hand-editing.",
        "",
        "project:",
        f'  title: "{title}"',
        f'  team: "{team}"',
        f'  discord: "{discord}"',
        f'  description: "{description}"',
        "  # Relative paths to the lvs_config.json files used for integration.",
        "  lvs_config:",
    ]
    lines += [f'    - "{c}"' for c in cfgs] or ['    []']
    lines += ["", "  modules:"]
    for m in modules:
        lines.append(f'    - name: "{m.cell}"')
        lines.append(f'      pins: [{", ".join(m.port_names)}]')
    return _write(path, "\n".join(lines) + "\n")


def write_lvs_config(
    module: Module,
    outdir: str,
    *,
    std_cell_library: Optional[str] = None,
    uprj_prefix: str = "$UPRJ_ROOT",
    repo_root: Optional[str] = None,
    pdk: Optional[str] = None,
) -> str:
    """LVS configuration for one module, in the Chipathon layout.

    `std_cell_library` defaults to the library of `pdk` (the module's own PDK when `pdk` is None; GF180 if neither is known).
    """
    std_cell_library = _std_cell_library(pdk or module.pdk, std_cell_library)
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"lvs_config_{module.cell}.json")

    def uprj(p: Optional[str]) -> str:
        if not p:
            return ""
        if repo_root:
            try:
                return f"{uprj_prefix}/{os.path.relpath(p, repo_root)}"
            except ValueError:
                pass
        return p

    cfg = {
        "STD_CELL_LIBRARY": std_cell_library,
        "INCLUDE_CONFIGS": ["$PDK_ROOT/tech/$PDK/lvs_config.base.json"],
        "TOP_SOURCE": module.cell,
        "TOP_LAYOUT": "$TOP_SOURCE",
        "EXTRACT_FLATGLOB": [""],
        "EXTRACT_ABSTRACT": [""],
        "LVS_FLATTEN": [""],
        "LVS_NOFLATTEN": [""],
        "LVS_IGNORE": [""],
        "LVS_SPICE_FILES": [uprj(module.path("sch_spice"))],
        "LVS_VERILOG_FILES": [""],
        "LAYOUT_FILE": uprj(module.path("gds")),
    }
    return _write(path, json.dumps(cfg, indent=2) + "\n")


def _write(path: str, text: str) -> str:
    with open(path, "w") as f:
        f.write(text)
    return path


#: The LibreLane image the integration flow runs in when no native LibreLane is installed (pinned by digest).
LIBRELANE_IMAGE = (
    "ghcr.io/librelane/librelane@sha256:24640bd645ae992fa22d4a3e18fde10d728763c78fb140184f9975aa6c7d3e5e"
)

#: Final-state checks every LibreLane integration must report as zero; a missing one is not a pass.
LIBRELANE_REQUIRED_CHECKS = (
    "route__drc_errors",
    "magic__drc_error__count",
    "design__lvs_error__count",
    "design__power_grid_violation__count",
    "design__xor_difference__count",
)


def _profile_env(pdk: Optional[str]):
    """The PDK profile's environment scope (PDK/PDKPATH/PDK_ROOT/STD_CELL_LIBRARY), or a no-op."""
    import contextlib
    from mg import pdk_profile

    try:
        return pdk_profile.by_name(pdk).env() if pdk else contextlib.nullcontext()
    except pdk_profile.ProfileError:
        return contextlib.nullcontext()


def _local_container_image(image: str, pdk: Optional[str] = None):
    """(available, reason): docker on a local Unix endpoint with `image` already present.

    With ``pdk``, the image's Magic must also be new enough for the installed
    techfile. An older Magic only prints an error, loses the design rules and
    can then loop forever while it reads a DEF file.

    Never pulls an image and never sends project data to a remote Docker daemon.
    """
    try:
        endpoint = subprocess.run(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout.strip()
    except FileNotFoundError:
        return False, "container runtime not found: docker is not installed"
    except subprocess.CalledProcessError:
        return False, "container runtime not usable: docker context inspect failed"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"container runtime unavailable: {exc}"
    if not os.environ.get("DOCKER_HOST", endpoint).startswith("unix://"):
        return False, "the container fallback requires a local Unix Docker endpoint"
    try:
        subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=15, check=True)
    except subprocess.CalledProcessError:
        return False, f"LibreLane image {image} is not present locally; it is not pulled automatically"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"LibreLane image check failed: {exc}"
    return _image_magic_supports(image, pdk) if pdk else (True, "")


def _image_magic_supports(image: str, pdk: str):
    """(supported, reason): compare the image's Magic with the installed techfile."""
    from mg import config

    with _profile_env(pdk):
        needed = config.required_magic_version()
    command = ["docker", "run", "--rm", "--network", "none", "--entrypoint", "magic", image, "--version"]
    try:
        output = subprocess.run(command, capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"cannot read the Magic version of {image}: {exc}"
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", output)
    if not found:
        return False, f"cannot read the Magic version of {image}"
    if tuple(map(int, found.groups())) >= needed:
        return True, ""
    return False, (
        f"Magic {found[0]} in {image} is older than {'.'.join(map(str, needed))}, which the installed "
        f"{pdk} techfile requires. Set MG_LIBRELANE_IMAGE_ID to a local image with a newer Magic "
        "(docs/guides/rtl.md)"
    )


def _bind_mounts_work(image: str, repo_root: str) -> bool:
    """Whether the daemon can bind-mount the checkout (it cannot when it runs on another host or in a VM)."""
    try:
        probe = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--mount",
                f"type=bind,src={repo_root},dst=/probe,readonly",
                image,
                "test",
                "-f",
                "/probe/pyproject.toml",
            ],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _gf180_magic_adapter(outdir: str, pdk_path, pdk: str, repo_root: str, config_path: str):
    """GF180 only: the audited native-nbase Magic technology adapter, with container-resolved paths.

    Mirrors scripts/qualify_macro_integration.prepare_container_magic and records MAGICRC/MAGIC_TECH in the
    configuration. Returns the adapter record, or None when the PDK needs none.
    """
    from types import SimpleNamespace
    from mg.container_workspace import container_path
    from mg.magic_compat import prepare_magic_technology

    cfg = SimpleNamespace(
        pdk=pdk,
        path=str(pdk_path),
        magic_techfile=str(Path(pdk_path) / f"libs.tech/magic/{pdk}.tech"),
        magicrc=str(Path(pdk_path) / f"libs.tech/magic/{pdk}.magicrc"),
    )
    record = prepare_magic_technology(outdir, cfg)
    if record is None:
        return None
    tech = container_path(record["patched_tech"], root=repo_root, outdir=outdir)
    if any(c in tech for c in "{}\n\r"):
        raise ValueError("unsupported Tcl path in container Magic adapter")
    rc = Path(record["rcfile"])
    rc.write_text("source {/pdk/" + pdk + "/libs.tech/magic/" + pdk + ".magicrc}\ntech load {" + tech + "}\n")
    record["container_rcfile"] = container_path(rc, root=repo_root, outdir=outdir)
    record["container_techfile"] = tech
    data = json.load(open(config_path))
    data.update(MAGICRC=record["container_rcfile"], MAGIC_TECH=tech)
    with open(config_path, "w") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
    return record


def _final_checks(run_dir: str, tag: str) -> Dict[str, object]:
    """Read the named final-state checks of a finished LibreLane run from disk.

    Returns {"status", "metrics", "violations", "missing", "source"}; PASS needs every required check present
    and zero, and no other LVS / power-grid / overlap / disconnected-pin violation metric.
    """
    path = os.path.join(run_dir, "runs", tag, "final", "metrics.json")
    if not os.path.isfile(path):
        return {"status": "NOT AVAILABLE", "reason": f"no final metrics at {path}", "source": path}
    metrics = json.load(open(path))
    required = {k: metrics.get(k) for k in LIBRELANE_REQUIRED_CHECKS}
    missing = [k for k, v in required.items() if v is None]
    other = {
        k: v
        for k, v in metrics.items()
        if isinstance(v, (int, float))
        and v
        and k not in required
        and re.search(
            r"lvs.*(error|difference|unmatched|fail)|power_grid_violation|illegal_overlap|disconnected", k
        )
    }
    bad = {k: v for k, v in required.items() if v not in (None, 0)}
    status = "PASS" if not missing and not bad and not other else "FAIL"
    return {
        "status": status,
        "metrics": required,
        "violations": {**bad, **other},
        "missing": missing,
        "source": path,
    }


def _config_library(config_path: str, pdk: str) -> str:
    try:
        return json.load(open(config_path))["STD_CELL_LIBRARY"]
    except (OSError, ValueError, KeyError):
        return _std_cell_library(pdk)


def _run_in_image(
    config_path: str, *, pdk: str, repo_root: str, image: str, timeout: int
) -> Dict[str, object]:
    """Run LibreLane in the pinned image: read-only repository and PDK, a writable run directory only."""
    from mg import pdk_profile
    from mg.container_workspace import _mapped_config, container_path, execute_streamed
    from mg.output_paths import output_root

    ok, reason = _local_container_image(image, pdk)
    if not ok:
        return {"status": "NOT AVAILABLE", "reason": reason, "config": config_path}
    try:
        profile = pdk_profile.by_name(pdk)
        pdk_path = profile.path()
    except (pdk_profile.ProfileError, OSError, ValueError) as exc:
        return {
            "status": "NOT AVAILABLE",
            "reason": f"PDK {pdk} is not available: {exc}",
            "config": config_path,
        }
    if not Path(pdk_path).is_dir():
        return {
            "status": "NOT AVAILABLE",
            "reason": f"PDK directory {pdk_path} is not installed",
            "config": config_path,
        }
    root = Path(repo_root).resolve()
    outdir = Path(os.path.abspath(os.path.dirname(config_path)))
    config = Path(config_path).resolve()
    tag, attempt = "integration", 1
    while (outdir / "runs" / tag).exists():
        attempt += 1
        tag = f"integration-{attempt}"
    scl = _config_library(str(config), pdk)
    result: Dict[str, object] = {"image": image, "run_tag": tag, "config": str(config)}
    try:
        adapter = (
            _gf180_magic_adapter(str(outdir), pdk_path, profile.name, str(root), str(config))
            if profile.name == "gf180mcuD"
            else None
        )
    except (OSError, ValueError) as exc:
        return {**result, "status": "FAIL", "reason": f"Magic technology adapter failed: {exc}"}
    if adapter:
        result["magic_compatibility"] = {
            k: adapter[k] for k in ("patch", "original_sha256", "patched_sha256")
        }
    argv = [
        "librelane",
        "--manual-pdk",
        "--pdk-root",
        "/pdk",
        "--pdk",
        profile.name,
        "--scl",
        scl,
        "--jobs",
        "2",
        "--run-tag",
        tag,
        "--condensed",
    ]
    log = outdir / f"librelane-{tag}.log"
    transport = os.environ.get("MG_CONTAINER_TRANSPORT", "auto")
    use_bind = transport == "bind" or (transport == "auto" and _bind_mounts_work(image, str(root)))
    try:
        if not use_bind:
            execution = execute_streamed(
                argv + [str(config)],
                root=root,
                outdir=outdir,
                pdk=pdk_path,
                image=image,
                log=log,
                timeout=timeout,
                pdk_name=profile.name,
            )
        else:
            prefix = container_path(outdir, root=root, outdir=outdir)
            mounts = ["-v", f"{root}:/work:ro"]
            if not outdir.is_relative_to(root) and outdir.is_relative_to(output_root()):
                mounts += ["-v", f"{output_root()}:/generated:ro"]
            mounts += ["-v", f"{outdir}:{prefix}:rw", "-v", f"{pdk_path}:/pdk/{profile.name}:ro"]
            command = [
                "docker",
                "run",
                "--rm",
                "--security-opt",
                "label=disable",
                "--network",
                "none",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                *mounts,
                "-w",
                prefix,
                "-e",
                "HOME=/tmp",
                image,
                *argv,
                prefix + "/config.json",
            ]
            original = config.read_bytes()
            config.write_text(json.dumps(_mapped_config(json.loads(original), root, outdir), indent=2) + "\n")
            try:
                with log.open("w") as stream:
                    done = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
                execution = {
                    "status": "PASS" if done.returncode == 0 else "FAIL",
                    "returncode": done.returncode,
                    "transport": "bind",
                    "log": str(log),
                }
            finally:
                config.write_bytes(original)
    except subprocess.TimeoutExpired:
        return {**result, "status": "FAIL", "reason": f"timed out after {timeout}s", "log": str(log)}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {**result, "status": "FAIL", "reason": f"{type(exc).__name__}: {exc}", "log": str(log)}
    result.update({k: execution.get(k) for k in ("returncode", "transport", "log")})
    result["status"] = execution["status"]
    if result["status"] == "PASS":
        checks = _final_checks(str(outdir), tag)
        result["checks"] = checks
        if checks["status"] != "PASS":
            result["status"] = "FAIL"
            result["reason"] = (
                "LibreLane finished but its final checks are not all zero: "
                + (f"{checks['violations']} " if checks.get("violations") else "")
                + (f"missing {checks['missing']}" if checks.get("missing") else checks.get("reason", ""))
            )
    return result


def _native_librelane() -> Optional[str]:
    """The LibreLane executable to run on the host, or None to use the pinned image.

    A `librelane` on PATH is often only the Docker launcher (`pip install librelane`, as `install.sh` installs it):
    run without `--dockerized` it needs Yosys and OpenROAD on the host. It is therefore used natively only when
    those tools are present, or when MG_LIBRELANE_TRANSPORT=native forces it; MG_LIBRELANE_TRANSPORT=image
    always uses the digest-pinned image.
    """
    mode = os.environ.get("MG_LIBRELANE_TRANSPORT", "").strip().lower()
    if mode == "image":
        return None
    exe = shutil.which("librelane") or shutil.which("openlane")
    return exe if exe is not None and _host_can_run_librelane() else None


def _host_can_run_librelane() -> bool:
    """True when LibreLane may run on the host: forced native, or Yosys and OpenROAD are on PATH."""
    mode = os.environ.get("MG_LIBRELANE_TRANSPORT", "").strip().lower()
    if mode == "image":
        return False
    return mode == "native" or bool(shutil.which("openroad") and shutil.which("yosys"))


def run_librelane(
    config_path: str,
    *,
    timeout: int = 7200,
    pdk: str = "gf180mcuD",
    repo_root: Optional[str] = None,
    image: str = LIBRELANE_IMAGE,
) -> Dict[str, object]:
    """Run LibreLane on a generated configuration.

    A native LibreLane (a `librelane`/`openlane` binary or an importable module) is used when it exists;
    otherwise the digest-pinned image `image` is used with read-only repository and PDK mounts and a writable
    run directory. The status is PASS only for a finished flow whose final checks are all zero, FAIL for a
    flow that ran and did not, and NOT AVAILABLE (never FAIL) when neither a native LibreLane nor a usable
    local image exists. Generating a configuration is not running the flow.
    """
    exe = _native_librelane()
    if exe is None:
        try:
            if not _host_can_run_librelane():
                raise ImportError("no host Yosys/OpenROAD")
            import librelane  # noqa: F401

            cmd = ["python3", "-m", "librelane", config_path]
        except ImportError:
            if repo_root is None:
                repo_root = str(Path(__file__).resolve().parents[2])
            return _run_in_image(
                config_path, pdk=_canonical_pdk(pdk), repo_root=str(repo_root), image=image, timeout=timeout
            )
    else:
        cmd = [exe, config_path]
    try:
        with _profile_env(_canonical_pdk(pdk)):
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=os.path.dirname(os.path.abspath(config_path)),
            )
    except subprocess.TimeoutExpired:
        return {"status": "FAIL", "reason": f"timed out after {timeout}s"}
    except Exception as e:
        return {"status": "FAIL", "reason": f"{type(e).__name__}: {e}"}
    return {
        "status": "PASS" if r.returncode == 0 else "FAIL",
        "returncode": r.returncode,
        "transport": "native",
        "stdout_tail": (r.stdout or "")[-4000:],
        "stderr_tail": (r.stderr or "")[-4000:],
    }


def integrate(
    top: str,
    search_roots: Sequence[str],
    outdir: str,
    *,
    title: str = "AI-generated analog blocks",
    team: str = "",
    description: str = "",
    discord: str = "",
    pdk: str = "gf180mcuD",
    repo_root: Optional[str] = None,
    run: bool = False,
    verbosity: int = 1,
    supply_map: Optional[Dict[str, Dict[str, str]]] = None,
    placements: Optional[Dict[str, Dict]] = None,
) -> Dict[str, object]:
    """Discover modules and generate the full integration deliverable set.

    Only modules of `pdk` are integrated (see `discover_modules`); `run=True` runs LibreLane (natively, or in
    the pinned image) and, when it passes, signs the final GDS off in the PDK's own environment.
    """
    pdk = _canonical_pdk(pdk)
    os.makedirs(outdir, exist_ok=True)
    undeclared: List[str] = []
    modules = discover_modules(search_roots, pdk=pdk, undeclared=undeclared)
    notes = [
        f"{os.path.basename(p)} declares no pdk and was integrated as {pdk}; its PDK cannot be "
        f"verified (add a \"pdk\" field to its views manifest)"
        for p in undeclared
    ]
    if verbosity:
        print(f"  [INTEGRATE] {len(modules)} module(s) discovered")
        for note in notes:
            print(f"     WARNING: {note}")
        for m in modules:
            miss = m.missing(["gds", "lef", "lib", "verilog", "sch_spice"])
            print(
                f"     {m.cell:24s} pins={len(m.ports):2d}"
                + (f"  missing: {', '.join(miss)}" if miss else "  all views present")
            )
    if not modules:
        return {
            "modules": [],
            "status": "NOT RUN",
            "reason": f"no {pdk} *.views.json found under {list(search_roots)}",
        }

    if run and supply_map is None and all(m.schema == "mg.views/2" for m in modules):
        supply_map = _default_supply_map(modules)  # one vdd/vss domain; --supply-map overrides it
    out: Dict[str, object] = {"modules": [m.cell for m in modules]}
    if notes:
        out["undeclared_pdk"] = list(undeclared)
        out["warnings"] = notes
    out["top_verilog"] = write_top_verilog(top, modules, outdir, supply_map=supply_map)
    out["config"] = write_librelane_config(
        top, modules, outdir, pdk=pdk, supply_map=supply_map, placements=placements
    )
    out["lvs_configs"] = [write_lvs_config(m, outdir, repo_root=repo_root, pdk=pdk) for m in modules]
    out["info_yaml"] = write_info_yaml(
        top,
        modules,
        outdir,
        title=title,
        team=team,
        description=description or f"Integration of {len(modules)} generated analog blocks",
        discord=discord,
        lvs_configs=[os.path.basename(p) for p in out["lvs_configs"]],
    )
    out["macros"] = _write(
        os.path.join(outdir, "macros.json"),
        json.dumps(
            {m.cell: {"dir": m.directory, "pins": m.port_names} for m in modules}, indent=2, sort_keys=True
        )
        + "\n",
    )
    # Native assembly: produce the integration deliverables directly, so the
    # full view set exists whether or not LibreLane is installed. When
    # LibreLane does run it supersedes this with a proper PDN and floorplan.
    try:
        if any(m.schema == "mg.views/2" for m in modules):
            out["assembly"] = {
                "status": "NOT RUN",
                "reason": "native assembly cannot implement mapped macro PDN; execute LibreLane",
            }
            asm = None
        else:
            asm = assemble_gds(top, modules, outdir, verbosity=verbosity)
        if asm is not None:
            out["gds"] = asm["gds"]
            out["placements"] = asm["placements"]
            out["ports"] = asm["ports"]
            out["sch_spice"] = write_top_spice(top, modules, outdir, asm["ports"])
            out.update(_signoff_top(top, asm, outdir, verbosity=verbosity, pdk=pdk))
    except Exception as e:
        out["assembly"] = {"status": "FAIL", "reason": f"{type(e).__name__}: {e}"}
        if verbosity:
            print(f"  [INTEGRATE] assembly FAILED: {type(e).__name__}: {e}")

    if not run:
        out["librelane"] = {"status": "NOT RUN", "reason": "run=False; configuration generated only"}
    elif modules and all(m.schema == "mg.views/2" for m in modules):
        # Macros with a views/2 manifest are integrated by the proven qualification flow (aligned placement,
        # power-reach prediction, edge bridges, dual DRC, composite bundle), not by the generic recipe.
        out["librelane"] = _run_qualification_flow(
            top,
            modules,
            outdir,
            out,
            pdk=pdk,
            repo_root=repo_root,
            supply_map=supply_map,
            verbosity=verbosity,
        )
    else:
        out["librelane"] = run_librelane(out["config"], pdk=pdk, repo_root=repo_root)
    if verbosity:
        print(
            f"  [INTEGRATE] LibreLane: {out['librelane']['status']}"
            + (f" — {out['librelane'].get('reason', '')}" if out["librelane"].get("reason") else "")
        )
    return out


def _signoff_top(
    top: str, asm: Dict[str, object], outdir: str, *, verbosity: int = 1, pdk: Optional[str] = None
) -> Dict[str, object]:
    """LEF, LIB, DRC, LVS and PEX for the assembled top, in the environment of `pdk`.

    write_lef/write_lib/run_drc/run_lvs/run_pex read PDK/PDKPATH from the process environment, so the whole
    sign-off runs inside the PDK profile's environment (`pdk=None` keeps the ambient one, as before).
    The top LVS is transistor-level: the schematic inlines every macro's own subcircuit.

    Each step is independent: a missing tool records NOT RUN for that view and
    leaves the rest alone. Nothing here reports PASS on the strength of a file
    merely existing.
    """
    with _profile_env(pdk):
        return _signoff_top_in_env(top, asm, outdir, verbosity=verbosity, pdk=pdk)


def _signoff_top_in_env(
    top: str, asm: Dict[str, object], outdir: str, *, verbosity: int = 1, pdk: Optional[str] = None
) -> Dict[str, object]:
    from mg.outputs import classify_ports, write_lef, write_lib
    from mg.checks import run_drc, run_lvs, run_pex

    gds = asm["gds"]
    res: Dict[str, object] = {}
    directions = {p["name"]: p.get("direction", "inout") for p in asm["ports"]}
    specs = classify_ports(list(directions), directions)

    res["lef"] = write_lef(gds, top, outdir)
    res["lib"] = write_lib(top, specs, outdir)

    try:
        res["drc"] = run_drc(gds, cell_name=top, workdir=outdir)
    except Exception as e:
        res["drc"] = {"clean": False, "summary": f"DRC ERROR: {e}", "error_count": -1}
    try:
        res["lvs"] = run_lvs(gds, os.path.join(outdir, f"{top}.spice"), cell_name=top, workdir=outdir)
    except Exception as e:
        res["lvs"] = {"match": False, "summary": {"message": f"LVS ERROR: {e}"}}
    try:
        res["pex"] = run_pex(gds, cell_name=top, workdir=outdir)
    except Exception as e:
        res["pex"] = {"ok": False, "summary": f"PEX ERROR: {e}"}

    res["floating_grounds"] = _floating_grounds(outdir, top)
    res["lvs_note"] = (
        "Top-level LVS of mutually disconnected macros is expected to be "
        "inconclusive: with no PDN and no inter-block nets, the blocks are "
        "symmetric islands joined only by the substrate, and netgen cannot "
        "assign net classes uniquely. Each macro's OWN LVS is authoritative "
        "and is reported per module. Run the LibreLane flow (run=True) for a "
        "chip-level result — its power grid and I/O break the symmetry."
    )
    if verbosity:
        drc = res.get("drc") or {}
        lvs = (res.get("lvs") or {}).get("summary") or {}
        print(
            f"  [INTEGRATE] top DRC: {drc.get('summary', '?')} | "
            f"LVS: {lvs.get('message', lvs) if isinstance(lvs, dict) else lvs}"
        )
        for n in res["floating_grounds"]:
            print(
                f"  [INTEGRATE] WARNING: {n} — a pin declared as ground that "
                f"is NOT tied to the substrate. Magic split it off as its own "
                f"net, so it is floating, not grounded."
            )
    return res


def _default_supply_map(modules: Sequence[Module]) -> Dict[str, Dict[str, str]]:
    """One power domain: every macro power pin on `vdd`, every ground pin on `vss`."""
    return {
        m.instance_name: {
            p["name"]: "vdd" if p.get("direction") == "power" else "vss"
            for p in m.ports
            if p.get("direction") in ("power", "ground")
        }
        for m in modules
    }


def build_composition(
    top: str,
    modules: Sequence[Module],
    *,
    pdk: str,
    supply_map: Optional[Dict[str, Dict[str, str]]] = None,
    repo_root: Optional[str] = None,
    margin: float = 60.0,
    gap: float = 40.0,
) -> Dict[str, object]:
    """An `mg.composition/1` that places the macros side by side and lets the composition aligner move each
    one to a position its supply pins reach (`placement.align_power`); no placement logic of its own.

    Supplies come from `supply_map` (explicit `{instance: {pin: net}}`) or one `vdd`/`vss` domain. Every signal
    pin becomes its own analog top-level port `<instance>_<pin>`; nothing between macros is wired.
    """
    if not modules:
        raise ValueError("no macros to compose")
    legacy = [m.cell for m in modules if m.schema != "mg.views/2"]
    if legacy:
        raise ValueError(f"composition needs mg.views/2 macros; legacy manifests: {legacy}")
    # supply_map is keyed by the generic recipe's instance names (u_<cell>); the composition instances are u0,
    # u1, ... in cell order, the naming the qualification and hierarchical-LVS tooling expects.
    supplies = _supply_connections(
        modules, _default_supply_map(modules) if supply_map is None else supply_map
    )
    root = Path(repo_root or Path(__file__).resolve().parents[2]).resolve()
    ports: Dict[str, Dict[str, str]] = {}
    children, x, tallest = [], margin, 0.0
    for index, m in enumerate(modules):
        if not m.manifest:
            raise ValueError(f"macro {m.cell} has no manifest path")
        width, height = _module_size(m)
        connections, kinds = {}, {}
        for pin in m.ports:
            name, direction = pin["name"], pin.get("direction", "inout")
            if direction in ("power", "ground"):
                net = supplies[m.instance_name][name]
                ports.setdefault(net, {"name": net, "kind": direction, "direction": "inout"})
                connections[name] = net
            else:
                net = f"{m.instance_name}_{name}"
                ports[net] = {
                    "name": net,
                    "kind": "analog",
                    "direction": direction if direction in ("input", "output") else "inout",
                }
                connections[name], kinds[name] = net, "analog"
        manifest = Path(m.manifest).resolve()
        children.append(
            {
                "instance": f"u{index}",
                "manifest": str(manifest.relative_to(root))
                if manifest.is_relative_to(root)
                else str(manifest),
                "connections": connections,
                "pin_kinds": kinds,
                "placement": {"location": [round(x, 3), margin], "orientation": "N", "align_power": True},
            }
        )
        x += width + gap
        tallest = max(tallest, height)
    # The aligner moves y by up to one strap pitch, so the die keeps a slack band above the tallest macro.
    die = [0, 0, round(x - gap + margin, 3), round(tallest + 2 * margin + 24.0, 3)]
    config = {
        "schema": "mg.composition/1",
        "name": top,
        "pdk": pdk,
        "die_area": die,
        "ports": sorted(ports.values(), key=lambda p: p["name"]),
        "children": children,
    }
    for child in children:
        child["placement"]["orientation"] = _aligning_orientation(config, child, root)
    return config


def _aligning_orientation(config: Dict[str, object], child: Dict[str, object], root: Path) -> str:
    """The first of N, FS (a vertical flip swaps a macro's top and bottom supply bands) at which the composition
    aligner finds a y that every supply pin of `child` reaches; N when neither does, so the qualification flow
    reports the refusal itself. Uses `composition.align_power_placements` unchanged."""
    from mg import composition

    for orientation in ("N", "FS"):
        trial = {
            **config,
            "children": [{**child, "placement": {**child["placement"], "orientation": orientation}}],
        }
        try:
            checked = composition.validate_composition(trial, root=root)
            composition.align_power_placements(
                checked,
                {
                    child["instance"]: {
                        k: v for k, v in trial["children"][0]["placement"].items() if k != "align_power"
                    }
                },
            )
            return orientation
        except ValueError:
            continue
    return "N"


def _run_qualification_flow(
    top: str,
    modules: Sequence[Module],
    outdir: str,
    out: Dict[str, object],
    *,
    pdk: str,
    repo_root: Optional[str],
    supply_map,
    verbosity: int = 1,
    timeout: int = 7200,
) -> Dict[str, object]:
    """Build the composition and run it through scripts/qualify_macro_integration.py, as `mg macro harden` does."""
    import sys

    root = Path(repo_root or Path(__file__).resolve().parents[2]).resolve()
    try:
        composition = build_composition(top, modules, pdk=pdk, supply_map=supply_map, repo_root=str(root))
    except ValueError as exc:
        return {"status": "FAIL", "flow": "composition", "reason": f"composition not built: {exc}"}
    path = Path(outdir).resolve() / "composition.json"
    path.write_text(json.dumps(composition, indent=2) + "\n")
    out["composition"] = str(path)
    qdir = Path(outdir).resolve() / "qualification"
    command = [
        sys.executable,
        str(root / "scripts" / "qualify_macro_integration.py"),
        "--composition",
        str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
        "--outdir",
        str(qdir),
        "--pdk",
        pdk,
        "--timeout",
        str(timeout),
    ]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, cwd=str(root), timeout=2 * timeout + 120
        )
    except subprocess.TimeoutExpired:
        return {"status": "FAIL", "flow": "composition", "reason": "qualification runner timed out"}
    (Path(outdir) / "qualification-runner.log").write_text(proc.stdout + proc.stderr)
    report = qdir / "qualification.json"
    if not report.is_file():
        return {
            "status": "FAIL",
            "flow": "composition",
            "reason": "the qualification runner produced no "
            "qualification.json: " + (proc.stderr or proc.stdout)[-400:],
            "returncode": proc.returncode,
        }
    data = json.loads(report.read_text())
    res = {
        "status": data.get("status", "FAIL"),
        "flow": "composition",
        "qualification": str(report),
        "composition": str(path),
        "macro_manifest": data.get("macro_manifest"),
        "integration": (data.get("integration") or {}).get("status"),
    }
    for key in ("issue", "reason"):
        if data.get(key):
            res["reason"] = data[key]
    if verbosity:
        print(f"  [INTEGRATE] composition qualification ({pdk}): {res['status']}")
    return res


def _floating_grounds(outdir: str, top: str) -> List[str]:
    """Ground pins the layout did not actually connect to the substrate.

    Magic uniquifies a second net carrying an already-used label, so a
    ``vss_uq2`` in the extracted netlist means some block's "ground" is not
    tied to the substrate at all. That is a real defect and specific enough to
    name, rather than letting it surface as "top-level pin matching failed".
    """
    path = os.path.join(outdir, f"{top}_extracted_flat.spice")
    if not os.path.isfile(path):
        return []
    found: List[str] = []
    with open(path) as f:
        for line in f:
            low = line.lower()
            if not (low.startswith(".subckt") or low.startswith("+")):
                continue
            for tok in line.split():
                if re.match(rf"^{GLOBAL_GROUND}_uq\d+$", tok) and tok not in found:
                    found.append(tok)
    return found


# ── native assembly (no LibreLane required) ────────────────────────────

GLOBAL_GROUND = "vss"


def _module_pin_name(module: "Module", pin: str, direction: str = "inout") -> str:
    """Top-level name for one module pin.

    Ground is **global**: every macro sits in the same p-substrate, and each
    one ties its ground to that substrate, so those nets are physically one
    net whether or not a wire is drawn between them. Magic extracts them as
    one, so the schematic has to say so too — naming them separately made LVS
    fail with "top-level pin matching failed" for a merge that is real.

    Everything else, supplies included, is prefixed with its cell. Two blocks
    both having a pin called ``out`` is not a reason to join them, and nothing
    here draws a power grid, so a shared ``vdd`` would describe a net that
    does not exist in the layout. (The LibreLane flow does build a PDN; that
    is what `run=True` and the generated config are for.)
    """
    if direction == "ground":
        return GLOBAL_GROUND
    return f"{module.cell}_{pin}"


def _module_pin_names(module: "Module") -> List[str]:
    """Top-level net for each of a module's pins, in port order."""
    return [_module_pin_name(module, p["name"], p.get("direction", "inout")) for p in module.ports]


def assemble_gds(
    top: str, modules: Sequence["Module"], outdir: str, *, gap: float = 20.0, verbosity: int = 1
) -> Dict[str, object]:
    """Merge every module GDS into one top cell, in a row, and label its pins.

    Returns {"gds": path, "ports": [...], "placements": {...}}.
    """
    import gdstk

    os.makedirs(outdir, exist_ok=True)
    lib = gdstk.Library(name=top, unit=1e-6, precision=1e-9)  # GF180 DBU rule
    topcell = gdstk.Cell(top)
    lib.add(topcell)

    seen: set = set()
    placements: Dict[str, Dict[str, float]] = {}
    ports: List[Dict[str, str]] = []
    cursor = 0.0

    for m in modules:
        gds = m.path("gds")
        if not gds:
            continue
        src = gdstk.read_gds(gds)
        cells = list(src.cells)
        names = {c.name for c in cells}
        clash = names & seen
        if clash:
            raise ValueError(
                f"cell-name collision importing {gds}: {sorted(clash)}. "
                f"Two modules built from the same netlist name cannot be "
                f"integrated without renaming one of them."
            )
        seen |= names

        cell = None
        for c in cells:
            if c.name == m.cell:
                cell = c
                break
        if cell is None:
            top_level = src.top_level()
            if not top_level:
                continue
            cell = top_level[0]
        lib.add(*cells)

        (x0, y0), (x1, y1) = cell.bounding_box()
        dx, dy = cursor - x0, -y0
        topcell.add(gdstk.Reference(cell, origin=(dx, dy)))
        placements[m.cell] = {"x": dx, "y": dy, "w": x1 - x0, "h": y1 - y0}

        # Re-label each pin at its position in the merged frame, so LVS can
        # match the top-level netlist against the assembled layout.
        for lbl in cell.labels:
            for p in m.ports:
                if lbl.text == p["name"]:
                    topcell.add(
                        gdstk.Label(
                            _module_pin_name(m, p["name"], p.get("direction", "inout")),
                            (lbl.origin[0] + dx, lbl.origin[1] + dy),
                            layer=lbl.layer,
                            texttype=lbl.texttype,
                        )
                    )
                    break
        for p in m.ports:
            nm = _module_pin_name(m, p["name"], p.get("direction", "inout"))
            if any(q["name"] == nm for q in ports):
                continue  # the shared ground, already declared
            ports.append({"name": nm, "direction": p.get("direction", "inout")})
        cursor += (x1 - x0) + gap

    path = os.path.join(outdir, f"{top}.gds")
    lib.write_gds(path)
    if verbosity:
        print(f"  [INTEGRATE] assembled {len(placements)} macro(s) -> {path}")
    return {"gds": path, "ports": ports, "placements": placements}


def write_top_spice(
    top: str, modules: Sequence["Module"], outdir: str, ports: Sequence[Dict[str, str]]
) -> str:
    """Schematic netlist for the assembled top.

    Each module's own subcircuit definition is inlined so the file stands on
    its own for LVS; the top simply instantiates them side by side.
    """
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, f"{top}.spice")
    body: List[str] = []
    defs: List[str] = []

    for m in modules:
        sch = m.path("sch_spice")
        if sch:
            text = open(sch).read()
            keep = [ln for ln in text.splitlines() if not ln.strip().lower().startswith((".lib", ".include"))]
            defs.append("\n".join(keep).strip())
        pins = " ".join(_module_pin_names(m))
        body.append(f"X{m.cell} {pins} {m.cell}")

    names = " ".join(p["name"] for p in ports)
    with open(path, "w") as f:
        f.write(
            f"* Chip-level schematic for `{top}`.\n"
            f"* Generated by mg.integrate — {len(modules)} macro(s), placed\n"
            f"* side by side with no interconnect.\n"
            f"*\n"
            f"* Ground is one global net ({GLOBAL_GROUND}): the macros share a\n"
            f"* p-substrate and each ties its ground to it, so those nets are\n"
            f"* physically one whether or not a wire is drawn. Every other\n"
            f"* pin, vdd included, is <cell>_<pin> — nothing else is joined,\n"
            f"* because nothing else is joined in the layout either.\n\n"
            + "\n\n".join(defs)
            + "\n\n"
            + f".subckt {top} {names}\n"
            + "\n".join(f"  {b}" for b in body)
            + "\n.ends\n"
        )
    return path
