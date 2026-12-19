"""Bind native physical views to versioned MG packages."""

import json
from pathlib import Path

from mg import ip_package as packages
from mg.composition import digest
from mg.composite_bundle import check_interface_geometry, lef_interface


def physical_interface(profile, cell, files):
    interface = lef_interface(files["lef"].read_text(), pdk=profile.name)
    layers = None
    if profile.is_ihp:
        layers = {key: profile.layer_gds(key) for key in profile.layer_map}
    check_interface_geometry(files["gds"], cell, interface, layers=layers, pdk=profile.name)
    return interface


def analog_views(profile, source, artifacts):
    """Write native analog views and return the absolute path of their manifest."""
    from mg.outputs import PortSpec, write_lib

    report = json.loads(Path(artifacts["report"]).read_text())
    if profile.name != report["pdk"] or not report["all_pass"] or not report["pex_evidence"]["valid"]:
        raise ValueError("invalid native layout evidence")
    cell = report["cell_name"]
    files = {k: Path(artifacts[k]) for k in ("gds", "lef", "verilog", "svg")}
    folder = files["gds"].parent
    files.update(
        sch_spice=Path(artifacts["spice"]),
        pex_spice=Path(artifacts["pex"]),
        extracted_spice=folder / f"{cell}_extracted.spice",
        dut_spice=folder / f"{cell}.dut.spice",
        interface=folder / "interface.json",
        librelane_config=folder / "librelane.json",
        instantiation=folder / f"{cell}.inst.v",
        drc_report=Path(report["drc"]["report_path"]),
        lvs_report=Path(report["lvs"]["report_path"]),
    )
    files["dut_spice"].write_text(source)
    interface = physical_interface(profile, cell, files)
    composition = "composition_access" in report["metrics"]
    if composition:
        # Also provide the single-rectangle contract checked independently by
        # the hierarchical qualifier against LEF, GDS, Verilog and SPICE.
        interface["boundary_layer"] = list(profile.macro_boundary_layer)
        for pin in interface["pins"]:
            (shape,) = pin["shapes"]
            pin.update(layer=shape["layer"], rect=shape["rect"])
        guide = folder / "MACRO_INTEGRATION.md"
        guide.write_text(
            f"# Integrating {cell} on {profile.name}\n\n"
            "Instantiate the Verilog black box with explicit supply connections. "
            "Use the LEF for placement and GDS for stream-out. Align the Metal4 "
            "power pads to the same-net Metal5 straps and verify the routed grid. "
            "The AMS8 reference grid uses 12 µm pitch and 6 µm between supply centres. "
            "The interface Liberty has no characterized timing arcs. Run top-level "
            "DRC, LVS and digital STA separately and simulate the extracted circuit.\n"
        )
        files["integration_guide"] = guide
    packages.write_json(files["interface"], interface)
    ports = [
        dict(name=p["name"], direction=p["direction"] if p["kind"] == "digital" else p["kind"])
        for p in interface["pins"]
    ]
    files["lib"] = Path(write_lib(cell, [PortSpec(**p) for p in ports], str(folder)))
    pins = ", ".join(
        f".{p['name']}({p['name']})"
        for p in ports
        if composition or p["direction"] not in ("power", "ground")
    )
    files["instantiation"].write_text(f"{cell} u_{cell} ({pins});\n")
    macro = {
        key: ["dir::" + files[k].name]
        for key, k in (("gds", "gds"), ("lef", "lef"), ("vh", "verilog"), ("spice", "sch_spice"))
    }
    packages.write_json(files["librelane_config"], dict(PDK=profile.name, MACROS={cell: macro}))
    prov = {k: report[k] for k in ("verified_gds_sha256", "verification", "drc", "drc_signoff", "lvs", "pex")}
    prov["gds_sha256"] = digest(files["gds"])
    meta = dict(
        schema="mg.views/2",
        pdk=profile.name,
        cell=cell,
        ports=ports,
        interface=interface,
        pdk_build=packages.installed_pdk(profile.name),
        validation=dict(status="PASS"),
        timing=dict(status="NOT RUN", characterized=False),
        provenance=prov,
        files={k: p.name for k, p in files.items()},
        hashes={k: digest(p) for k, p in files.items()},
    )
    # CLI artifacts may be relative to the design's working directory.
    # IP readers interpret relative manifest paths from the repository root.
    target = folder.absolute() / f"{cell}.views.json"
    packages.write_json(target, meta)
    return target


def normalized_recipe(files):
    """Bind every local reference to its view, independent of package location."""
    cfg = files["librelane_config"]
    refs = {p.resolve(): key for key, p in files.items()}

    def normalize(value):
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()}
        if isinstance(value, str) and value.startswith("dir::"):
            path = (cfg.parent / value[5:]).resolve()
            if path not in refs:
                raise ValueError("recipe references a file outside the packaged views")
            return "view::" + refs[path]
        return value

    return normalize(json.loads(cfg.read_text()))


def _digital_evidence(cfg, files, build):
    from mg.ihp_librelane import check_geometry, evaluate, corners_for
    from mg.pdk_profile import by_name
    from mg.rtl import _ports
    from mg.pex_evidence import inspect_pex

    profile = by_name(cfg["pdk"])
    name = cfg["top"]
    recipe = normalized_recipe(files)
    sources = ["rtl/" + Path(p).name for p in cfg["sources"]]
    clock = cfg["clock"]
    if (
        recipe["DESIGN_NAME"] != name
        or recipe["PDK"] != profile.name
        or recipe["STD_CELL_LIBRARY"] != profile.std_cell_library
        or recipe["CLOCK_PORT"] != clock["port"]
        or recipe["CLOCK_PERIOD"] != clock["period_ns"]
        or recipe["VERILOG_FILES"] != ["view::" + k for k in sources]
    ):
        raise ValueError("implementation recipe mismatch")
    entries = cfg.get("spice_macros", [])
    expected = {e["instance"]: e["location"] for e in entries}
    actual = {}
    for child, item in recipe.get("MACROS", {}).items():
        prefix = f"macro/{child}/"
        child_meta = json.loads(files[prefix + "verification"].read_text())
        if child_meta["cell"] != child or packages.category(child_meta) != "analog":
            raise ValueError("invalid embedded macro")
        packages.require_compatible(child_meta, build)
        for key, view in (
            ("gds", "gds"),
            ("lef", "lef"),
            ("vh", "verilog"),
            ("spice", "sch_spice"),
            ("pex", "pex_spice"),
        ):
            if digest(files[prefix + key]) != child_meta["hashes"][view] or (
                key != "pex" and item[key] != ["view::" + prefix + key]
            ):
                raise ValueError("embedded IP source mismatch")
        if not inspect_pex(files[prefix + "pex"], child, 3)["valid"]:
            raise ValueError("incomplete macro full RC")
        for instance, ref in item["instances"].items():
            if ref["orientation"] != "N" or instance in actual:
                raise ValueError("invalid instance orientation or duplicate")
            actual[instance] = ref["location"]
    if cfg.get("testbench"):
        simulation = json.loads(files["simulation/functional.json"].read_text())
        if (
            simulation["pdk"] != profile.name
            or simulation["corner"] != profile.default_corner
            or simulation["vdd"] != profile.supply_v
            or simulation["temperature_c"] != 27
            or simulation["testbench_sha256"] != digest(files["simulation/tb.v"])
            or simulation["model_sha256"] != digest(files["simulation/models.v"])
            or set(simulation["macros"]) != set(recipe["MACROS"])
        ):
            raise ValueError("functional evidence does not match the design")
        for child, table in simulation["macros"].items():
            if table["pex_sha256"] != digest(files[f"macro/{child}/pex"]) or len(table["table"]) != 2 ** len(
                table["inputs"]
            ):
                raise ValueError("incorrect PEX logic evidence")
        for mode, keys in (("rtl", sources), ("gates", ["nl"])):
            row = simulation["simulations"][mode]
            log = files[f"simulation/{mode}.log"]
            if (
                row["status"] != "PASS"
                or row["log_sha256"] != digest(log)
                or any(row["sources"][files[k].name] != digest(files[k]) for k in keys)
            ):
                raise ValueError("inconsistent simulation provenance")
    if actual != expected or len(actual) != len(entries):
        raise ValueError("SPICE macro placement differs from requested locations")
    corners = corners_for(profile)
    nominal = recipe.get("DEFAULT_CORNER", "nom_typ_1p20V_25C")
    for key in ("lib", "sdf"):
        for corner in corners:
            if not files[key if corner == nominal else key + "/" + corner].stat().st_size:
                raise ValueError("missing corner view")
    evidence = evaluate(files["metrics"], len(entries), corners)
    evidence["digital_sta"].pop("source", None)
    evidence["embedded"] = check_geometry(None, cfg, files["gds"], files=files)
    interface = physical_interface(profile, name, files)
    ports = _ports(
        json.loads(files["header"].read_text()), interface, name, clock["port"], require_met4=False
    )
    timing = dict(
        status="PASS",
        model="OpenSTA",
        characterized=False,
        corner=nominal,
        corners=sorted(corners),
        scope=evidence["timing_scope"],
    )
    return dict(
        schema="mg.views/2",
        backend="librelane",
        kind="composite" if entries else "rtl",
        pdk=profile.name,
        cell=name,
        pdk_build=build,
        std_cell_library=profile.std_cell_library,
        ports=ports,
        interface=interface,
        timing=timing,
        validation=dict(status="PASS", **evidence),
        provenance=dict(
            verified_gds_sha256=digest(files["gds"]),
            rtl_sha256={files[k].name: digest(files[k]) for k in sources},
        ),
    )


def validate(meta, files):
    report = json.loads(files["qualification"].read_text())
    hashes = {k: digest(p) for k, p in files.items() if k not in ("qualification", "librelane_config")}
    if (
        report["status"] != "PASS"
        or report["hashes"] != hashes
        or report["recipe"] != normalized_recipe(files)
        or not {"def", "nl", "pnl", "sdc", "spef", "spice", "verilog", "gds", "lef"} <= hashes.keys()
    ):
        raise ValueError("invalid LibreLane implementation evidence")
    checked = _digital_evidence(report["design"], files, report["pdk_build"])
    if any(meta[k] != v for k, v in checked.items()):
        raise ValueError("inconsistent digital or mixed-signal metadata")


def publish(run, cfg, metrics, paths, version, root):
    from mg.outputs import PortSpec, write_verilog
    from mg.pdk_profile import by_name
    from mg.ihp_librelane import corners_for

    work = run / "implementation"
    final = work / "runs/mg/final"
    name = cfg["top"]
    files = dict(
        paths,
        librelane_config=work / "config.json",
        header=final / f"json_h/{name}.h.json",
        sdc=final / f"sdc/{name}.sdc",
    )
    data = json.loads(files["librelane_config"].read_text())
    nominal = data.get("DEFAULT_CORNER", "nom_typ_1p20V_25C")
    for corner in sorted(corners_for(by_name(cfg["pdk"]))):
        for key in ("lib", "sdf"):
            files[key if corner == nominal else key + "/" + corner] = (
                final / key / corner / f"{name}__{corner}.{key}"
            )
    for source in metrics["rtl_sha256"]:
        files["rtl/" + source] = work / "rtl" / source
    if cfg.get("testbench"):
        for key in ("tb.v", "models.v", "rtl.log", "gates.log", "functional.json"):
            files["simulation/" + key] = work / "simulation" / key
    for script in ("macro_pdn", "scl", "core_tech", "core_only"):
        if (work / (script + ".tcl")).is_file():
            files[script] = work / (script + ".tcl")
    for child in data.get("MACROS", {}):
        for key, ext in (
            ("gds", "gds"),
            ("lef", "lef"),
            ("vh", "v"),
            ("spice", "spice"),
            ("pex", "pex.spice"),
        ):
            files[f"macro/{child}/{key}"] = work / "macros" / child / f"{child}.{ext}"
        files[f"macro/{child}/verification"] = work / "macros" / child / "verification.json"
    meta = _digital_evidence(cfg, files, metrics["pdk_build"])
    if data.get("MACROS"):
        meta["children"] = [
            json.loads((work / "macros" / child / "source.json").read_text()) for child in data["MACROS"]
        ]
    if meta["provenance"]["rtl_sha256"] != metrics["rtl_sha256"]:
        raise ValueError("RTL changed during qualification")
    pins = [PortSpec(p["name"], p["direction"], p.get("width", 1)) for p in meta["ports"]]
    files["verilog"] = Path(write_verilog(name, pins, str(work)))
    report = run / "qualification.json"
    packages.write_json(
        report,
        dict(
            status="PASS",
            design=cfg,
            metrics=metrics,
            pdk_build=metrics["pdk_build"],
            recipe=normalized_recipe(files),
            hashes={k: digest(p) for k, p in files.items() if k != "librelane_config"},
        ),
    )
    files["qualification"] = report
    meta["hashes"] = {k: digest(p) for k, p in files.items()}
    return packages.publish(meta, files, run, version=version, root=root)
