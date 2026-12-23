"""Multi-PDK RTL and SPICE hard macros on a local, network-isolated LibreLane 3."""

import json
import os
import re
import subprocess
import uuid

from mg.composition import digest, local_path
from mg.integrate import LIBRELANE_REQUIRED_CHECKS, _local_container_image
from mg.macro import validate_identifier
from mg.pdk_profile import by_name
from mg.rtl import _number

IMAGE = "rispro/librelane:3.0.17-magic706"
CORNERS = {"nom_fast_1p32V_m40C", "nom_slow_1p08V_125C", "nom_typ_1p20V_25C"}
SKY_CORNERS = {"nom_tt_025C_1v80", "nom_ss_100C_1v60", "nom_ff_n40C_1v95"}
CHECKS = (
    *LIBRELANE_REQUIRED_CHECKS,
    "klayout__drc_error__count",
    "route__antenna_violation__count",
    "synthesis__check_error__count",
    "flow__errors__count",
)


def check_macros(root, cfg):
    entries = cfg["spice_macros"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("spice_macros requires a nonempty list")
    instances = set()
    for item in entries:
        if (
            not isinstance(item, dict)
            or not {"instance", "location"} <= item.keys()
            or len(item.keys() & {"netlist", "package"}) != 1
            or item.keys() - {"instance", "location", "netlist", "package", "macro_config", "hints"}
            or ("hints" in item and ("netlist" not in item or not isinstance(item["hints"], (dict, str))))
            or (
                "macro_config" in item
                and ("netlist" not in item or not isinstance(item["macro_config"], dict))
            )
        ):
            raise ValueError("provide instance, location and either netlist or package")
        name = validate_identifier(item["instance"], "instance")
        if name in instances or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("provide unique flat RTL instance names")
        instances.add(name)
        loc = item["location"]
        if (
            not isinstance(loc, list)
            or len(loc) != 2
            or not all(_number(x) and 0 <= x < bound for x, bound in zip(loc, cfg["die_area"][2:]))
        ):
            raise ValueError("expected [x_um, y_um] inside the die")
        if "package" in item:
            from mg.output_paths import _artifact_path

            if (
                not isinstance(item["package"], str)
                or _artifact_path(item["package"], repository=root).name != "manifest.json"
            ):
                raise ValueError("expected IP manifest.json")
            continue
        if not isinstance(item["netlist"], str) or local_path(root, item["netlist"]).suffix != ".spice":
            raise ValueError("expected repository-relative .spice source")


def ihp_recipe(cfg, sources):
    profile = by_name(cfg["pdk"])
    data = dict(
        DESIGN_NAME=cfg["top"],
        PDK=profile.name,
        STD_CELL_LIBRARY=profile.std_cell_library,
        CLOCK_PORT=cfg["clock"]["port"],
        CLOCK_PERIOD=cfg["clock"]["period_ns"],
        VERILOG_FILES=["dir::rtl/" + name for name in sources],
        FP_SIZING="absolute",
        DIE_AREA=cfg["die_area"],
        PL_TARGET_DENSITY_PCT=35,
        RUN_CVC=False,
    )
    if profile.name == "sky130A":
        data.update(
            DEFAULT_CORNER="nom_tt_025C_1v80",
            STA_CORNERS=sorted(SKY_CORNERS),
            TIMING_VIOLATION_CORNERS=sorted(SKY_CORNERS),
        )
        lib = profile.std_cell_library
        data["LIB"] = {
            "*_" + c[4:]: [f"pdk_dir::libs.ref/{lib}/lib/{lib}__{c[4:]}.lib"] for c in sorted(SKY_CORNERS)
        }
        if cfg.get("spice_macros"):
            data.update(profile.integration_section("librelane")["views2_pdn"])
        return data
    if cfg.get("spice_macros"):
        # Keep the PDK's two upper layers. The tighter stripe pitch allows
        # small analog blocks to intersect both power and ground.
        data.update(
            PDN_VPITCH=25,
            PDN_VOFFSET=10,
            PDN_CFG="dir::macro_pdn.tcl",
            KLAYOUT_CONFLICT_RESOLUTION="OverwriteCell",
        )
    return data


def prepare(root, outdir, cfg, data):
    from mg.agent.cli import Ctx
    from mg.agent.handlers import ip
    from mg import ip_package
    from mg.composite_bundle import lef_interface
    from mg.netlist_check import validate_layout_netlist
    import shutil

    profile = by_name(cfg["pdk"])
    if profile.name == "gf180mcuD":
        data.pop("PDN_MULTILAYER")
        data.pop("RT_MAX_LAYER")
    if profile.is_ihp:
        # The pinned IHP SCL Tcl supplies CELL_LIBS. LibreLane 3 consumes LIB.
        (outdir / "scl.tcl").write_text("""source /mg_scl.tcl
if {[info exists ::env(CELL_LIBS)]} {
    set ::env(LIB) [dict create]
    dict for {k v} $::env(CELL_LIBS) {dict set ::env(LIB) $k [string trim $v]}
}
""")
    if not cfg.get("spice_macros"):
        return
    macros, hooks, sources, boxes = {}, [], {}, []
    cache = {}
    connect_m3 = profile.is_ihp
    for entry in cfg["spice_macros"]:
        key = json.dumps(
            {k: v for k, v in entry.items() if k not in ("location", "instance")}, sort_keys=True
        )
        if key not in cache:
            if "package" in entry:
                result = ip.check(entry, None)
            else:
                folder = outdir / "build" / entry["instance"]
                folder.mkdir(parents=True)
                options = dict(pdk=profile.name, netlist=entry["netlist"])
                for option in ("macro_config", "hints"):
                    if option in entry:
                        options[option] = entry[option]
                # Native SG13 access lays out Metal3 supply bars across the
                # vertical PDN and derives directions for digital signal ports.
                # Explicit layout policies and custom pin contracts take priority.
                if profile.is_ihp and not options.get("hints") and "macro_config" not in options:
                    options["hints"] = {"shared_diffusion": False}
                result = ip.generate(options, Ctx(tool=None, run_dir=folder))
            if result.status != "PASS":
                raise ValueError(f"macro verification failed: {result.summary} {result.issues}")
            meta, paths = ip.views(result.artifacts["manifest"])
            ip_package.require_compatible(meta, ip_package.installed_pdk(profile.name))
            if ip_package.category(meta) != "analog":
                raise ValueError("expected a physically verified analog package")
            from mg.output_paths import _artifact_path

            manifest = _artifact_path(result.artifacts["manifest"], repository=root)
            cache[key] = meta, paths, manifest
        meta, paths, manifest = cache[key]
        name = validate_identifier(meta["cell"], "SPICE macro")
        if (
            not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name)
            or name == cfg["top"]
            or name.startswith(profile.family + "_")
            or sources.get(name, key) != key
        ):
            raise ValueError("conflicting macro definition")
        supply = {}
        for kind in ("power", "ground"):
            pins = [p["name"] for p in meta["ports"] if p["direction"] == kind]
            if len(pins) != 1 or not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", pins[0]):
                raise ValueError("expected one power pin and one ground pin")
            supply[kind] = pins[0]
        folder = outdir / "macros" / name
        if name not in macros:
            if profile.is_ihp:
                checked = validate_layout_netlist(paths["dut_spice"].read_text(), profile)
                if set(supply.values()) != {"VDD", "VSS"} or any(
                    not d["model"].lower().startswith("sg13_lv_") for d in checked["devices"]
                ):
                    raise ValueError("standard-cell integration requires LV MOS macros with VDD and VSS")
            folder.mkdir(parents=True)
            sources[name] = key
            macros[name] = {"instances": {}}
            ip_package.write_json(folder / "verification.json", meta)
            ip_package.write_json(
                folder / "source.json", dict(cell=name, manifest=str(manifest), sha256=digest(manifest))
            )
            for field, view, ext in (
                ("gds", "gds", "gds"),
                ("lef", "lef", "lef"),
                ("vh", "verilog", "v"),
                ("spice", "sch_spice", "spice"),
                (None, "pex_spice", "pex.spice"),
            ):
                target = folder / f"{name}.{ext}"
                shutil.copyfile(paths[view], target)
                if digest(target) != meta["hashes"][view]:
                    raise ValueError("macro view changed during preparation")
                if field:
                    macros[name][field] = ["dir::" + target.relative_to(outdir).as_posix()]
        interface = lef_interface(paths["lef"].read_text(), pdk=profile.name)
        _, _, width, height = interface["bounds"]
        # LEF met3 maps to met4 in SKY130's internal layer numbering.
        macro_m3 = "met4" if profile.name == "sky130A" else "met3"
        connect_m3 |= any(
            pin["kind"] in ("power", "ground") and shape["layer"] == macro_m3
            for pin in interface["pins"]
            for shape in pin["shapes"]
        )
        x, y = entry["location"]
        right, top = x + width, y + height
        if (
            right > cfg["die_area"][2]
            or top > cfg["die_area"][3]
            or any(x < r and y < t and left_edge < right and b < top for left_edge, b, r, t in boxes)
        ):
            raise ValueError(f"{name} overlaps another macro or extends outside the die")
        boxes.append((x, y, right, top))
        instance = entry["instance"]
        macros[name]["instances"][instance] = dict(location=[x, y], orientation="N")
        rails = "VDD VSS" if profile.name == "gf180mcuD" else "VPWR VGND"
        hooks.append(f"{instance} {rails} {supply['power']} {supply['ground']}")
    data.update(MACROS=macros, PDN_MACRO_CONNECTIONS=hooks)
    if connect_m3:
        data["PDN_CFG"] = "dir::macro_pdn.tcl"
        layer = "met3" if profile.name == "sky130A" else "Metal3"
        (outdir / "macro_pdn.tcl").write_text(
            'source /tmp/mg_default_pdn.tcl\n'
            f'add_pdn_connect -grid macro -layers "{layer} $::env(PDN_VERTICAL_LAYER)"\n'
        )


# Resolve the installed script path inside the image. Use the Python module
# because the Nix launcher prepends its older incompatible Magic executable.
_LAUNCH = """import pathlib, librelane, runpy
if pathlib.Path('macro_pdn.tcl').exists():
    script = pathlib.Path(librelane.__file__).parent/'scripts/openroad/common/pdn_cfg.tcl'
    pathlib.Path('/tmp/mg_default_pdn.tcl').symlink_to(script)
runpy.run_module('librelane', run_name='__main__')
"""


def command(work, profile, image, name):
    pdk = profile.path().absolute()
    scl = f"{profile.name}/libs.tech/librelane/{profile.std_cell_library}/config.tcl"
    args = [
        "docker",
        "run",
        "--network",
        "none",
        "--pull=never",
        "--rm",
        "--name",
        name,
        "--security-opt",
        "label=disable",
        "-u",
        f"{os.getuid()}:{os.getgid()}",
        "-e",
        "HOME=/tmp",
    ]
    # Both trees contain relative links into the sibling PDK.
    if not profile.is_ihp:
        args += ["-v", f"{pdk.resolve()}:/pdks/{profile.name}:ro"]
        if profile.name == "sky130A" and not (pdk / "libs.ref/sky130_fd_io").exists():
            # A core-only installation omits pad LEFs, GDS and pad libraries.
            # Clear pad declarations after loading the original tech config.
            tcl = work / "core_only.tcl"
            tcl.write_text(
                "foreach v {PAD_LIBS PAD_LEFS PAD_GDS PAD_VERILOG_MODELS PAD_CDLS} {set ::env($v) {}}\n"
            )
            tech = work / "core_tech.tcl"
            tech.write_text("source /mg_tech.tcl\n" + tcl.read_text())
            args += [
                "-v",
                f"{tcl}:/pdks/sky130A/libs.tech/librelane/sky130_ef_io/config.tcl:ro",
                "-v",
                f"{pdk.resolve()}/libs.tech/librelane/config.tcl:/mg_tech.tcl:ro",
                "-v",
                f"{tech}:/pdks/sky130A/libs.tech/librelane/config.tcl:ro",
            ]
        return args + [
            "-v",
            f"{work}:/design:rw",
            "-w",
            "/design",
            image,
            "python3",
            "-c",
            _LAUNCH,
            "--manual-pdk",
            "--pdk-root",
            "/pdks",
            "-p",
            profile.name,
            "-j",
            "3",
            "--run-tag",
            "mg",
            "config.json",
        ]
    for variant in ("ihp-sg13g2", "ihp-sg13cmos5l"):
        tree = pdk.parent / variant
        if tree.is_dir():
            args.extend(["-v", f"{tree}:/pdks/{variant}:ro"])
    return args + [
        "-v",
        f"{work}:/design:rw",
        "-v",
        f"{pdk.parent / scl}:/mg_scl.tcl:ro",
        "-v",
        f"{work / 'scl.tcl'}:/pdks/{scl}:ro",
        "-w",
        "/design",
        image,
        "python3",
        "-c",
        _LAUNCH,
        "--manual-pdk",
        "--pdk-root",
        "/pdks",
        "-p",
        profile.name,
        "-j",
        "3",
        "--run-tag",
        "mg",
        "config.json",
    ]


def corners_for(profile):
    if profile.is_ihp:
        return CORNERS
    if profile.name == "sky130A":
        return SKY_CORNERS
    return {profile.integration_section("librelane")["corner"]}


def check_geometry(work, cfg, gds, *, files=None):
    """A black-box LVS match alone cannot prove that stream-out kept the macro."""
    import klayout.db as db

    top = db.Layout()
    top.read(str(gds))
    if top.top_cell().name != cfg["top"]:
        raise ValueError("unexpected top cell in GDS")
    verified = {}
    config = json.loads((files["librelane_config"] if files else work / "config.json").read_text())
    for name, views in config.get("MACROS", {}).items():
        source = db.Layout()
        src = files[f"macro/{name}/gds"] if files else work / "macros" / name / f"{name}.gds"
        source.read(str(src))
        placed = top.cell(name)
        if placed is None or placed.is_empty() or source.dbu != top.dbu:
            raise ValueError(f"missing or incompatible embedded macro {name}")
        instances = [i for i in top.top_cell().each_inst() if i.cell == placed]
        actual = sorted((i.trans.disp.x, i.trans.disp.y) for i in instances)
        expected = sorted(
            tuple(round(x / top.dbu) for x in entry["location"]) for entry in views["instances"].values()
        )
        if actual != expected or any(i.trans.angle or i.trans.is_mirror() for i in instances):
            raise ValueError(f"macro placement mismatch for {name}")
        for info in set(source.layer_infos() + top.layer_infos()):
            original = db.Region(source.top_cell().begin_shapes_rec(source.layer(info)))
            merged = db.Region(placed.begin_shapes_rec(top.layer(info)))
            if not (original ^ merged).is_empty():
                raise ValueError(f"macro geometry mismatch on {info} for {name}")
        verified[name] = dict(instances=len(instances), gds_sha256=digest(src), xor="PASS")
    return verified


def evaluate(path, nmacros, corners=CORNERS):
    from mg.agent.handlers.ams import sta_report

    metrics = json.loads(path.read_text())
    for check in CHECKS:
        if not _number(metrics.get(check)) or metrics[check] != 0:
            raise ValueError(f"missing or failed {check}")
    if (
        metrics.get("design__instance__count__macros") != nmacros
        or not _number(metrics.get("design__instance__count__stdcell"))
        or metrics["design__instance__count__stdcell"] <= 0
    ):
        raise ValueError("missing standard cells or unexpected macro count")
    sta = sta_report(path)
    if (
        sta["status"] != "PASS"
        or set(sta["corners"]) != corners
        or any(
            row["metrics"][kind + "__ws"] >= 1e20
            for row in sta["corners"].values()
            for kind in ("setup", "hold")
        )
    ):
        raise ValueError("missing or failed digital setup/hold checks")
    return dict(
        physical="PASS",
        checks={k: metrics[k] for k in CHECKS},
        digital_sta=sta,
        stdcells=metrics["design__instance__count__stdcell"],
        macro_count=nmacros,
        timing_scope="digital paths only, SPICE macros are black boxes" if nmacros else "digital",
    )


def generate(root, config, run, args, ctx, timeout):
    from mg.agent import runio
    from mg.agent.envelope import Result
    from mg.rtl import prepare_rtl

    r = Result(tool="rtl.generate")
    from mg import ip_package
    from mg.agent.handlers import ip
    from mg.native_ip import publish

    version = ip_package.ip_version(args.get("ip_version", ip_package.DEFAULT_VERSION))
    work = run / "implementation"
    ctx.stage("RTL snapshot and checked SPICE macros")
    try:
        case = prepare_rtl(root, config, work)
    except (OSError, ValueError) as exc:
        return r.set("FAIL", "RTL input or macro qualification failed").issue(
            "RTL_INPUT", str(exc), hint="Check the input and macro verification reports"
        )
    cfg = case["design"]
    profile = by_name(cfg["pdk"])
    top = cfg["top"]
    r.metrics.update(
        pdk=profile.name,
        pdk_build=case["pdk_build"],
        top=top,
        rtl_sha256=case["rtl_sha256"],
        clock=cfg["clock"],
        std_cell_library=profile.std_cell_library,
    )
    r.artifacts["config"] = runio.rel(work / "config.json")
    if cfg.get("spice_macros"):
        r.artifacts["macros"] = runio.rel(work / "macros")
    if args.get("prepare_only"):
        return r.set("NOT RUN", "RTL snapshot and LibreLane configuration prepared")
    scl = profile.path() / "libs.tech/librelane" / profile.std_cell_library / "config.tcl"
    if not scl.is_file():
        return r.set("NOT AVAILABLE", "PDK standard-cell configuration missing")
    image = os.environ.get("MG_LIBRELANE_IMAGE_ID") or IMAGE
    available, reason = _local_container_image(image, profile.name)
    if not available:
        return r.set("NOT AVAILABLE", reason)
    image_id = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image], text=True, timeout=15
    ).strip()
    r.metrics["image_id"] = image_id
    if args.get("electrical_only"):
        if not cfg.get("testbench"):
            raise ValueError("electrical qualification requires a testbench")
        return functional(root, cfg, work, image_id, r, gates=False)
    ctx.stage("LibreLane physical implementation and digital STA")
    name = "mg-ihp-" + uuid.uuid4().hex
    log = run / "runner.log"
    r.artifacts["log"] = runio.rel(log)
    try:
        with log.open("w") as out:
            proc = subprocess.run(
                command(work, profile, image_id, name), stdout=out, stderr=subprocess.STDOUT, timeout=timeout
            )
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "stop", "-t", "3", name], capture_output=True, timeout=20)
        return r.set("FAIL", "LibreLane timeout")
    except KeyboardInterrupt:  # the job was cancelled; the container would keep running
        subprocess.run(["docker", "stop", "-t", "3", name], capture_output=True, timeout=20)
        raise
    if proc.returncode:
        return r.set("FAIL", "LibreLane failed").issue(
            "RTL_LIBRELANE", f"exit {proc.returncode}", hint="Inspect runner.log and the failing step"
        )
    # The stock SKY130 importer derives PWELL from DIFF and TAP. Its
    # stream-out may reject the explicit 64/44 marker even when XOR passes.
    # Preserve the warning and require an exact embedded GDS comparison.
    if profile.name == "sky130A":
        log_text = log.read_text(errors="replace")
        if re.search(r"Unknown layer/datatype in\s+boundary, layer=64 type=44\b", log_text):
            r.issue(
                "SKY130_PWELL_IMPORT",
                "Magic stream-out did not read explicit pwell 64/44",
                severity="warning",
                hint="Review the PDK's derived pwell, source checks and embedded polygon XOR",
            )
            r.metrics["magic_pwell_import"] = "derived"
    final = work / "runs/mg/final"
    paths = {
        "metrics": final / "metrics.json",
        "gds": final / f"gds/{top}.gds",
        "lef": final / f"lef/{top}.lef",
        "def": final / f"def/{top}.def",
        "spef": final / f"spef/nom/{top}.nom.spef",
        "spice": final / f"spice/{top}.spice",
        "nl": final / f"nl/{top}.nl.v",
        "pnl": final / f"pnl/{top}.pnl.v",
    }
    try:
        for key, path in paths.items():
            if not path.is_file() or not path.stat().st_size:
                raise ValueError(f"missing {key}")
            r.artifacts[key] = runio.rel(path)
        r.metrics.update(evaluate(paths["metrics"], len(cfg.get("spice_macros", [])), corners_for(profile)))
        r.metrics["embedded"] = check_geometry(work, cfg, paths["gds"])
    except (ValueError, OSError, RuntimeError) as exc:
        return r.set("FAIL", "LibreLane final evidence incomplete or failed").issue(
            "RTL_EVIDENCE", str(exc), hint="Inspect final metrics, GDS and macro source views"
        )
    if cfg.get("testbench"):
        ctx.stage("Nominal PEX model, RTL and gate simulation")
        if functional(root, cfg, work, image_id, r, gates=True).status != "PASS":
            return r
    try:
        manifest = publish(run, cfg, r.metrics, paths, version, root)
        package = manifest.parent / "manifest.json"
        checked = ip.check({"package": str(package)}, ctx)
        if checked.status != "PASS":
            raise ValueError(str(checked.issues))
        r.artifacts.update(checked.artifacts)
        r.artifacts["report"] = runio.rel(run / "qualification.json")
        r.metrics.update(ip_version=version, kind=checked.metrics["kind"])
    except (ValueError, OSError, KeyError, RuntimeError, TypeError) as exc:
        return r.set("FAIL", "IP publication failed").issue(
            "IP_EVIDENCE", str(exc), hint="Inspect the implemented views and their qualification evidence"
        )
    return r.set("PASS", f"{profile.name} {top} packaged after physical checks and digital STA")


def functional(root, cfg, work, image, result, *, gates):
    from mg.native_ams import simulate
    from mg.agent import runio

    try:
        result.metrics["functional"] = simulate(root, cfg, work, image, gates=gates)
        result.artifacts["functional"] = runio.rel(work / "simulation/functional.json")
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.TimeoutExpired) as exc:
        return result.set("FAIL", "Functional verification failed").issue(
            "RTL_SIM", str(exc), hint="Inspect implementation/simulation and the extracted macro signals"
        )
    return result.set("PASS", "Nominal PEX logic and digital simulation passed")
