"""Clocked RTL implementation and digital hard IP for MG compositions."""

from mg.compat import schema_id
import json
import math
from pathlib import Path
import re
import shutil

from mg.composition import digest, integration_profile, local_path
from mg.macro import validate_identifier

PDK = "gf180mcuD"


def _number(x):
    return type(x) in (float, int) and math.isfinite(x)


def read_design(root, config):
    from mg.output_paths import _contained_path

    root = Path(root).resolve()
    path = _contained_path(root, local_path(root, config))
    if path.suffix != ".json":
        raise ValueError("expected an RTL JSON configuration")
    cfg = json.loads(path.read_text())
    keys = {"schema", "pdk", "top", "clock", "sources", "die_area"}
    from mg.pdk_profile import resolve

    if (
        not isinstance(cfg, dict)
        or not keys <= cfg.keys()
        or schema_id(cfg["schema"]) != "mg.rtl/1"
        or not isinstance(cfg["pdk"], str)
    ):
        raise ValueError("expected mg.rtl/1 with pdk, top, clock, sources and die_area")
    if cfg["pdk"] != PDK:
        profile = resolve(cfg["pdk"])
        if not profile.is_ihp and profile.name != "sky130A":
            raise ValueError("RTL requires gf180mcuD, sky130A, sg13g2 or sg13cmos5l")
        cfg["pdk"] = profile.name
    keys.add("spice_macros")
    if "testbench" in cfg and cfg.get("spice_macros"):
        from mg.native_ams import bench_path

        bench_path(root, cfg)
        keys.add("testbench")
    if cfg.keys() - keys:
        raise ValueError("unsupported RTL configuration fields")
    validate_identifier(cfg["top"], "top")
    clock = cfg["clock"]
    if (
        not isinstance(clock, dict)
        or set(clock) != {"port", "period_ns"}
        or not _number(clock["period_ns"])
        or clock["period_ns"] <= 0
    ):
        raise ValueError("clock needs port and a positive period_ns")
    validate_identifier(clock["port"], "clock")
    area = cfg["die_area"]
    if (
        not isinstance(area, list)
        or len(area) != 4
        or not all(map(_number, area))
        or area[:2] != [0, 0]
        or min(area[2:]) <= 0
    ):
        raise ValueError("die_area must be [0, 0, width_um, height_um]")
    if not isinstance(cfg["sources"], list) or not cfg["sources"]:
        raise ValueError("provide Verilog or SystemVerilog sources")
    sources = {}
    for rel in cfg["sources"]:
        if not isinstance(rel, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+\.(?:v|sv)", rel):
            raise ValueError("expected a repository-relative .v or .sv file")
        src = _contained_path(root, local_path(root, rel))
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:v|sv)", src.name) or src.name in sources:
            raise ValueError("RTL sources need unique .v or .sv basenames")
        if re.search(rb"`\s*include\b|\$readmem[hb]\b", src.read_bytes()):
            raise ValueError("provide self-contained synthesis sources without external file reads")
        sources[src.name] = src
    if "spice_macros" in cfg:
        from mg.ihp_librelane import check_macros

        check_macros(root, cfg)
    return cfg, sources


def prepare_rtl(root, config, outdir):
    cfg, sources = read_design(root, config)
    rtl = outdir / "rtl"
    rtl.mkdir(parents=True)
    hashes = {}
    for name, src in sources.items():
        shutil.copyfile(src, rtl / name)
        hashes[name] = digest(rtl / name)
        if hashes[name] != digest(src):
            raise ValueError("RTL changed during preparation")
    path = outdir / "config.json"
    data = recipe(cfg, hashes)
    if cfg["pdk"] != PDK or cfg.get("spice_macros"):
        from mg.ihp_librelane import prepare

        prepare(root, outdir, cfg, data)
    path.write_text(json.dumps(data, indent=2) + "\n")
    from mg.ip_package import installed_pdk

    return dict(
        config=str(path),
        design=cfg,
        rtl_sha256=hashes,
        rtl_order=list(hashes),
        pdk_build=installed_pdk(cfg["pdk"]),
    )


def recipe(cfg, sources):
    if cfg["pdk"] != PDK:
        from mg.ihp_librelane import ihp_recipe

        return ihp_recipe(cfg, sources)
    # Reserve Metal5 for the parent PDN. MG contacts vertical Metal4
    # columns at crossings with same-domain horizontal Metal5 straps.
    profile = integration_profile(PDK)
    tech = profile.integration_section("librelane")
    library = profile.std_cell_library
    return dict(
        DESIGN_NAME=cfg["top"],
        PDK=PDK,
        STD_CELL_LIBRARY=library,
        VERILOG_FILES=["dir::rtl/" + name for name in sources],
        CLOCK_PORT=cfg["clock"]["port"],
        CLOCK_PERIOD=cfg["clock"]["period_ns"],
        VDD_PIN_VOLTAGE=tech["voltage_v"],
        DEFAULT_CORNER=tech["corner"],
        STA_CORNERS=[tech["corner"]],
        TIMING_VIOLATION_CORNERS=[tech["corner"]],
        LIB={tech["lib_key"]: [tech["lib_file"].format(library=library)]},
        FP_SIZING="absolute",
        DIE_AREA=cfg["die_area"],
        PL_TARGET_DENSITY_PCT=40,
        RUN_LINTER=True,
        RUN_CVC=False,
        PDN_MULTILAYER=False,
        RT_MAX_LAYER="Metal4",
        **tech["views2_pdn"],
    )


def _ports(header, interface, name, clock, *, require_met4=True):
    """Reconcile Yosys buses, actual LEF bits and physical supply roles."""
    from mg.composite_bundle import physical_ports

    ports = []
    for pin, spec in header["modules"][name]["ports"].items():
        validate_identifier(pin, "pin")
        if spec.get("offset") or spec.get("upto"):
            raise ValueError("compositions require descending zero-based buses")
        ports.append(dict(name=pin, direction=spec["direction"], kind="digital", width=len(spec["bits"])))
    if not any(p["name"] == clock and p["direction"] == "input" and p["width"] == 1 for p in ports):
        raise ValueError("clock must be a scalar input")
    for kind in ("power", "ground"):
        supplies = [p["name"] for p in interface["pins"] if p["kind"] == kind]
        if len(supplies) != 1:
            raise ValueError("expected one power and one ground pin")
        ports.append(dict(name=supplies[0], direction=kind, kind=kind))
    for p in interface["pins"]:
        if (
            require_met4
            and p["kind"] in ("power", "ground")
            and {s["layer"] for s in p["shapes"]} != {"met4"}
        ):
            raise ValueError("digital macro power and ground require Metal4 access")
    bits = physical_ports(ports)
    if len(bits) != len(interface["pins"]):
        raise ValueError("RTL and LEF port counts differ")
    for p in interface["pins"]:
        spec = bits.get(p["name"])
        if (
            not spec
            or spec["kind"] != p["kind"]
            or (p["kind"] == "digital" and spec["direction"] != p["direction"])
        ):
            raise ValueError("RTL and LEF port names or directions differ")
    return ports


def _timing(metrics):
    from mg.agent.handlers.ams import sta_report
    from mg.integrate import LIBRELANE_REQUIRED_CHECKS

    corner = integration_profile(PDK).integration_section("librelane")["corner"]
    sta = sta_report(metrics)
    if sta["status"] != "PASS" or set(sta["corners"]) != {corner}:
        raise ValueError("nominal setup and hold evidence missing or failing")
    values = json.loads(metrics.read_text())
    for check in (
        *LIBRELANE_REQUIRED_CHECKS,
        "route__antenna_violation__count",
        "synthesis__check_error__count",
    ):
        if not _number(values.get(check)) or values[check] != 0:
            raise ValueError(f"missing or failed {check}")
    if any(abs(sta["corners"][corner]["metrics"][k]) >= 1e20 for k in ("setup__ws", "hold__ws")):
        raise ValueError("missing constrained timing paths")
    return dict(
        status="PASS",
        characterized=False,
        model="OpenSTA",
        corner=corner,
        metrics=sta["corners"][corner]["metrics"],
    )


def validate_rtl_views(m, files):
    from mg.composite_bundle import _physical_evidence, check_interface_geometry, lef_interface

    name = validate_identifier(m["cell"], "top")
    required = {
        "gds",
        "lef",
        "verilog",
        "lib",
        "sdc",
        "sdf",
        "spef",
        "nl",
        "pnl",
        "sch_spice",
        "metrics",
        "qualification",
        "header",
        "power_access",
        "extracted_spice",
        "librelane_config",
    }
    if (
        schema_id(m.get("schema")) != "mg.views/2"
        or m.get("pdk") != PDK
        or m.get("kind") != "rtl"
        or m.get("std_cell_library") != integration_profile(PDK).std_cell_library
        or required - files.keys()
    ):
        raise ValueError("incomplete GF180 digital IP")
    report = json.loads(files["qualification"].read_text())
    _physical_evidence(report)
    case = report["case"]
    design = case["design"]
    if (
        report["integration"]["status"] != "PASS"
        or report["dual_drc"]["status"] != "PASS"
        or report["final_gds"]["sha256"] != digest(files["gds"])
        or design["top"] != name
        or design["pdk"] != PDK
        or m["validation"]["status"] != "PASS"
        or report["digital_sta"]["source_sha256"] != digest(files["metrics"])
        or m["timing"] != _timing(files["metrics"])
    ):
        raise ValueError("inconsistent RTL physical or timing evidence")
    expected = recipe(design, case["rtl_order"])
    if schema_id(m.get("package_schema")) == "mg.ip/2":
        expected["VERILOG_FILES"] = ["dir::../../source/rtl/" + name for name in case["rtl_order"]]
        if case.get("pdk_build") and m["pdk_build"] != case["pdk_build"]:
            raise ValueError("digital PDK differs from implementation evidence")
    if (
        set(case["rtl_order"]) != set(case["rtl_sha256"])
        or len(case["rtl_order"]) != len(case["rtl_sha256"])
        or report["digital_sta"]["status"] != "PASS"
        or m["provenance"]["verified_gds_sha256"] != digest(files["gds"])
        or report["source_validation"][0]["sha256"] != case["rtl_sha256"]
        or json.loads(files["librelane_config"].read_text()) != expected
    ):
        raise ValueError("inconsistent RTL source or implementation recipe")
    access = json.loads(files["power_access"].read_text())
    if (
        access["status"] != "PASS"
        or access["gds_sha256"] != digest(files["gds"])
        or access["revised_lef_sha256"] != digest(files["lef"])
    ):
        raise ValueError("power access evidence mismatch")
    if not case["rtl_sha256"] or any(
        digest(files["rtl/" + src]) != sha for src, sha in case["rtl_sha256"].items()
    ):
        raise ValueError("RTL source hash mismatch")
    interface = lef_interface(files["lef"].read_text())
    ports = _ports(json.loads(files["header"].read_text()), interface, name, design["clock"]["port"])
    if ports != m["ports"] or interface != m["interface"]:
        raise ValueError("digital IP interface mismatch")
    check_interface_geometry(files["gds"], name, interface)
    return m["validation"]


def verify_manifest(path):
    from mg.output_paths import _artifact_view

    m = json.loads(path.read_text())
    files = {k: _artifact_view(path, v) for k, v in m["files"].items()}
    if any(digest(f) != m["hashes"].get(k) for k, f in files.items()):
        raise ValueError("digital macro view hash mismatch")
    return validate_rtl_views(m, files)


def publish(run, report, *, version="1.0.0"):
    from mg.composite_bundle import lef_interface, logical_schematic, physical_ports
    from mg.macro_access import open_bottom_power_access
    from mg.outputs import PortSpec, write_verilog
    from mg.output_paths import _component, _contained_path

    case = report["case"]
    design = case["design"]
    name = validate_identifier(design["top"], "top")
    final = run / "runs" / _component(report["run_tag"]) / "final"
    profile = integration_profile(PDK)
    library = profile.std_cell_library
    corner = profile.integration_section("librelane")["corner"]
    temp = run / "implementation-views"
    temp.mkdir()
    files = {}

    def copy(key, path, folder):
        path = _contained_path(run, path)
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"missing {key} view")
        target = temp / folder / path.name
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(path, target)
        files[key] = target

    for key, rel in dict(
        gds=f"gds/{name}.gds",
        lef=f"lef/{name}.lef",
        nl=f"nl/{name}.nl.v",
        pnl=f"pnl/{name}.pnl.v",
        spef=f"spef/nom/{name}.nom.spef",
        sdc=f"sdc/{name}.sdc",
        lib=f"lib/{corner}/{name}__{corner}.lib",
        sdf=f"sdf/{corner}/{name}__{corner}.sdf",
        header=f"json_h/{name}.h.json",
        metrics="metrics.json",
    ).items():
        copy(key, final / rel, "views/" + key)
    copy("qualification", run / "qualification.json", "evidence")
    copy(
        "extracted_spice",
        final / "spice" / (report["run_tag"].removesuffix("-lvs") + "-normalized.spice"),
        "views/spice",
    )
    files["librelane_config"] = temp / "config.json"
    files["librelane_config"].write_text(json.dumps(recipe(design, case["rtl_order"]), indent=2) + "\n")
    for src in case["rtl_sha256"]:
        copy("rtl/" + src, run / "rtl" / _component(src), "rtl")
    revised, access = open_bottom_power_access(files["gds"], name, files["lef"].read_text())
    files["lef"].write_text(revised)
    files["power_access"] = temp / "evidence/power_access.json"
    files["power_access"].write_text(json.dumps(access, indent=2) + "\n")
    interface = lef_interface(revised)
    ports = _ports(json.loads(files["header"].read_text()), interface, name, design["clock"]["port"])
    lib = profile.path() / f"libs.ref/{library}/spice/{library}.spice"
    schematic, origin = logical_schematic(name, files["pnl"], library, lib, [lib.read_text()])
    if set(origin["ports"]) != set(physical_ports(ports)):
        raise ValueError("powered netlist and physical pin names differ")
    files["sch_spice"] = temp / "views/spice" / (name + ".spice")
    files["sch_spice"].write_text(schematic)
    specs = [PortSpec(p["name"], p["direction"], p.get("width", 1)) for p in ports]
    files["verilog"] = Path(write_verilog(name, specs, str(temp / "views/verilog")))
    meta = dict(
        schema="mg.views/2",
        kind="rtl",
        cell=name,
        pdk=PDK,
        interface=interface,
        ports=ports,
        files={k: p.relative_to(temp).as_posix() for k, p in files.items()},
        hashes={k: digest(p) for k, p in files.items()},
        timing=_timing(files["metrics"]),
        validation=dict(status="PASS", scope="RTL physical qualification and constrained nominal STA"),
        std_cell_library=library,
        std_cell_spice_sha256=digest(lib),
        logical_export=origin,
        provenance=dict(verified_gds_sha256=digest(files["gds"]), qualification_image=report["image"]),
    )
    validate_rtl_views(meta, files)
    from mg.ip_package import publish as package
    from mg.config import repo_root

    meta["pdk_build"] = case["pdk_build"]
    return package(meta, files, run, version=version, root=repo_root())
