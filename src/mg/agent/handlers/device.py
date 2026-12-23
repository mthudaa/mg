"""Local device catalogue and standalone device generation."""

import json
import subprocess

from mg import device_generator as dev
from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import ensure_pdk
from mg.agent.handlers.flow import _call
from mg.composition import digest
from mg.ip_package import installed_pdk
from mg.pdk_profile import by_name, resolve


def catalog(args, ctx):
    pdk = resolve(args.get("pdk", dev.GF)).name
    r = Result(tool="device.list")
    r.metrics = dict(
        pdk=pdk,
        native={k: v[1] for k, v in dev.native_catalog(pdk).items()},
        planar=list(dev.PLANAR),
        installed=by_name(pdk).installed(),
    )
    return r.set("PASS", f"{pdk} standalone device generators, see pdk info for routed layout support")


def generate(args, ctx):
    if args.get("kind") == "all-planar":
        return _matrix(args, ctx, library=True)
    r = Result(tool="device.generate")
    try:
        spec = dev.spec_for(dict(args, pdk=resolve(args.get("pdk", dev.GF)).name))
    except ValueError as exc:
        return r.set("FAIL", "Invalid device parameters").issue(
            "DEVICE_INPUT", str(exc), hint="Use device list and check dimensions for the selected PDK"
        )
    profile = by_name(spec["pdk"])
    if not ensure_pdk(profile, r):
        return r
    root = ctx.run_dir.resolve()
    source = root / "source"
    source.mkdir(exist_ok=True, parents=True)
    files = {}
    native = "model" in spec
    try:
        ctx.stage("PDK primitive" if native else "planar layout")
        build = installed_pdk(profile.name)
        data = dev.native(spec, profile, source) if native else dev.planar(spec)
        interface, coverage = dev.export(spec, data, root, files)
        if not native:
            coverage["connectivity"] = dev.verify_planar(files["gds"], spec, interface)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return r.set("FAIL", "Device generation failed").issue(
            "DEVICE_EXPORT",
            str(exc),
            hint="Check the selected PDK and supported dimensions. For Magic PCells see source/magic.log",
        )
    checks = dict(
        pins=coverage,
        drc=dict(status="NOT RUN"),
        lvs=dict(status="NOT RUN" if native else "NOT AVAILABLE"),
        simulation=dict(status="NOT RUN" if native else "NOT AVAILABLE"),
    )
    if not native:
        checks["pex"] = dict(status="NOT RUN")
        checks["simulation"] = dict(status="NOT RUN")
    if not args.get("preview_only"):
        for stage in ("drc", "lvs") if native else ("drc",):
            inputs = dict(gds=str(files["gds"]), cell=spec["cell"], pdk=profile.name)
            if stage == "lvs":
                inputs["netlist"] = str(files.get("lvs_reference", files["spice"]))
            result = _call("verify." + stage, inputs, ctx, stage)
            checks[stage] = dict(status=result.status)
            if stage == "drc":
                engines = result.metrics.get("engines", {})
                checks[stage]["engines"] = engines
                if result.status == "PASS" and not all(
                    engines.get(e, {}).get("violations") == 0 and engines[e].get("status") == "CLEAN"
                    for e in ("magic", "klayout")
                ):
                    checks[stage]["status"] = "FAIL"
                    r.issue("DEVICE_DRC", "Missing clean dual DRC results", hint="Review drc/result.json")
            else:
                checks[stage].update(
                    match=result.metrics.get("match"), property_errors=result.metrics.get("property_errors")
                )
            r.issues.extend(result.issues)
            path = root / stage / "result.json"
            path.write_text(result.to_json(pretty=True) + "\n")
            files[stage] = path
        if not native:
            from mg import planar_spice

            stage = "pex"
            try:
                ctx.stage("Planar GDS resistance and Magic capacitance")
                checks[stage] = planar_spice.extract_rc(spec, interface, profile, root, files)
                stage = "simulation"
                ctx.stage("Standalone SPICE include and ngspice port test")
                checks[stage] = planar_spice.export_model(spec, interface, profile, root, files)
            except (ValueError, RuntimeError, ArithmeticError, OSError, subprocess.SubprocessError) as exc:
                checks[stage] = dict(status="FAIL", reason=str(exc))
                r.issue("DEVICE_" + stage.upper(), str(exc), hint="Inspect pex and views/spice logs")
        if native:
            ctx.stage("ngspice nominal device response")
            try:
                checks["simulation"] = dev.simulate(spec, interface, profile, root, files)
            except FileNotFoundError as exc:
                checks["simulation"] = dict(status="NOT AVAILABLE", reason=str(exc))
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                checks["simulation"] = dict(status="FAIL", reason=str(exc))
            if checks["simulation"]["status"] != "PASS":
                r.issue(
                    "DEVICE_SIM",
                    checks["simulation"].get("reason", "Missing or out-of-range response"),
                    hint="Inspect sim/ngspice.log and the PDK simulation models",
                )
    required = ["pins", "drc", "simulation", "lvs" if native else "pex"]
    states = {checks[key]["status"] for key in required}
    status = (
        "NOT RUN"
        if args.get("preview_only")
        else ("PASS" if states == {"PASS"} else "FAIL" if "FAIL" in states else "PARTIAL")
    )
    scope = (
        "PDK device geometry, LVS and nominal response" if native else "planar geometry, RC and SPICE model"
    )
    doc = dict(
        schema="mg.device/1",
        generator=("gLayout" if spec["kind"] in ("nmos_lv", "pmos_lv") else "PDK" if native else "planar"),
        spec=spec,
        pdk=profile.name,
        pdk_version=build["version"],
        pdk_build=build,
        interface=interface,
        checks=checks,
        status=status,
        scope=scope,
        files={k: str(p.relative_to(root)) for k, p in files.items()},
        hashes={k: digest(p) for k, p in files.items()},
    )
    files["manifest"] = root / "device.json"
    files["manifest"].write_text(json.dumps(doc, indent=2) + "\n")
    r.artifacts.update({k: runio.rel(p) for k, p in files.items()})
    r.metrics.update(
        spec,
        generator=doc["generator"],
        pdk_version=build["version"],
        bounds_um=interface["bounds"],
        pins=[pin["name"] for pin in interface["pins"]],
        checks=checks,
    )
    return r.set(
        status,
        f"{spec['cell']} ({profile.name}, {scope}) "
        + ", ".join(f"{k} {checks[k]['status']}" for k in checks),
    )


def characterize(args, ctx):
    from mg import device_characterization as char

    if args.get("kind") == "all":
        return _matrix(args, ctx)
    if str(args.get("name", "")).lower() == "mg_post":
        return (
            Result(tool="device.characterize")
            .set("FAIL", "Reserved PEX cell name")
            .issue("DEVICE_INPUT", "mg_post is reserved", hint="Choose a different cell name")
        )
    r = generate(args, ctx)
    r.tool = "device.characterize"
    if r.status != "PASS":
        return r
    root = ctx.run_dir.resolve()
    wd = root / "characterization"
    wd.mkdir()
    files = {"device": root / "device.json"}
    doc = json.loads(files["device"].read_text())
    spec, checks = doc["spec"], doc["checks"]
    profile = by_name(spec["pdk"])
    pins = r.metrics["pins"]
    native = "model" in spec
    gds = root / doc["files"]["gds"]
    checks["rc"] = {"status": "NOT RUN"}
    checks["sweep"] = {"status": "NOT RUN"}
    stage = "lvs"
    try:
        if native:
            lvs = checks["lvs"]
            lvs["scope"] = "Netgen device"
            if lvs.get("match") is not True or lvs.get("property_errors") is not False:
                raise ValueError("Netgen must match without property errors")
        else:
            from mg import planar_pex

            ctx.stage("Magic terminal LVS")
            checks["lvs"] = planar_pex.compare(spec, profile, gds, wd, files)
        stage = "rc"
        ctx.stage("GDS parasitic extraction")
        if native:
            ports, rows = char.extract(spec, profile, gds, wd, files)
            text, metrics = char.native_rc(spec, pins, ports, rows)
        else:
            # Reuse only this invocation's GDS-bound extraction. The RF
            # model is a separate view and must never enter the RC sweep.
            for key in ("gds", "pex", "pex_provenance", "rc_network"):
                if digest(root / doc["files"][key]) != doc["hashes"][key]:
                    raise ValueError("planar extraction changed after generation")
            files["raw_pex"] = root / doc["files"]["pex"]
            files["provenance"] = root / doc["files"]["pex_provenance"]
            text = (root / doc["files"]["rc_network"]).read_text()
            metrics = dict(checks["pex"])
            metrics.pop("status")
        files["network"] = wd / "extracted.spice"
        files["network"].write_text(text)
        checks[stage] = dict(status="PASS", **metrics)
        stage = "sweep"
        ctx.stage("ngspice characterization")
        if native:
            measured = char.native_sweep(spec, pins, ports, profile, root / doc["files"]["spice"], wd, files)
        else:
            measured = planar_pex.sweep(spec, pins, wd, files)
        checks[stage] = dict(status="PASS", **measured)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        checks[stage] = dict(status="FAIL", reason=str(exc))
        r.issue("DEVICE_" + stage.upper(), str(exc), hint="Inspect characterization logs and extracted views")
    missing = [key for key, path in files.items() if not path.is_file()]
    if missing:
        checks["artifacts"] = dict(status="FAIL", missing=missing)
        r.issue(
            "DEVICE_EVIDENCE",
            "Missing artifacts: " + ", ".join(missing),
            hint="Review the extraction and simulation logs",
        )
    status = "PASS" if all(c["status"] == "PASS" for c in checks.values()) else "FAIL"
    report = dict(
        schema="mg.device-characterization/1",
        spec=spec,
        pdk_version=doc["pdk_version"],
        checks=checks,
        status=status,
        files={k: str(p.relative_to(root)) for k, p in files.items()},
        hashes={k: digest(p) for k, p in files.items() if p.is_file()},
    )
    files["characterization"] = root / "characterization.json"
    files["characterization"].write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    r.artifacts.update({k: runio.rel(p) for k, p in files.items() if p.is_file()})
    r.metrics["checks"] = checks
    scope = "Netgen device" if native else "terminal interconnect"
    return r.set(
        status,
        f"{profile.name} {spec['kind']} ({scope} LVS) "
        + ", ".join(f"{k} {checks[k]['status']}" for k in ("drc", "lvs", "rc", "sweep")),
    )


def _matrix(args, ctx, *, rf=False, library=False):
    """Run each kind in a separate directory, preserving failures and evidence."""
    import csv

    pdk = resolve(args.get("pdk", dev.GF)).name
    tool = "device.functional" if rf else "device.characterize"
    r = Result(tool="device.generate" if library else tool)
    if pdk not in dev.PLANAR_PDKS or set(args) - {"pdk", "kind", "wait_s"}:
        return r.set("FAIL", "Invalid matrix request").issue(
            "DEVICE_INPUT",
            "all requires a supported PDK and default dimensions",
            hint="Use a single kind for custom devices",
        )
    if not ensure_pdk(by_name(pdk), r):
        return r
    entries = []
    kinds = dev.PLANAR if rf or library else (*dev.native_catalog(pdk), *dev.PLANAR)
    report_name = "functional.json" if rf else "characterization.json"
    if library:
        report_name = "device.json"
    for kind in kinds:
        options = dict(pdk=pdk, kind=kind)
        if rf:
            options["benchmark"] = True
        result = _call(r.tool, options, ctx, kind)
        folder = ctx.run_dir / kind
        (folder / "result.json").write_text(result.to_json(pretty=True) + "\n")
        checks = result.metrics.get("checks", {})
        report = folder / report_name
        row = dict(
            pdk=pdk,
            kind=kind,
            status=result.status,
            lvs_scope=checks.get("lvs", {}).get("scope", ""),
            **{k: checks.get(k, {}).get("status", "NOT RUN") for k in ("drc", "lvs", "rc", "sweep")},
            points=checks.get("sweep", {}).get("points", 0),
            total_c_ff=checks.get("rc", {}).get("total_c_ff"),
            max_delta_pct_of_peak=checks.get("sweep", {}).get("max_delta_pct_of_peak"),
            report=f"{kind}/{report_name}" if report.is_file() else "",
            sha256=digest(report) if report.is_file() else "",
        )
        if library:
            model = checks.get("simulation", {})
            row.update(
                simulation=model.get("status", "NOT RUN"),
                subckt=model.get("subckt"),
                pins=" ".join(model.get("pins", [])),
            )
            row.pop("points")
            row.pop("max_delta_pct_of_peak")
            row.pop("sweep")
            row["rc"] = checks.get("pex", {}).get("status", "NOT RUN")
            row["total_c_ff"] = checks.get("pex", {}).get("total_c_ff")
        if rf:
            test = result.metrics.get("functional", {})
            row.update(
                functional=test.get("status", "NOT RUN"),
                frequency_hz=test.get("frequency_hz"),
                solver=test.get("solver"),
                em_points=test.get("points"),
                max_abs_s_error=test.get("spice_model", {}).get("max_abs_s_error"),
            )
        if result.status != "PASS" or not row["sha256"]:
            if result.status == "PASS":
                row["status"] = "FAIL"
            r.issue("DEVICE_MATRIX", f"{kind} {result.summary}", hint=f"Review {kind}/result.json")
        entries.append(row)
    path = ctx.run_dir / "matrix.csv"
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(entries[0]))
        writer.writeheader()
        writer.writerows(entries)
    r.artifacts["matrix"] = runio.rel(path)
    passed = sum(e["status"] == "PASS" for e in entries)
    r.metrics.update(
        pdk=pdk,
        passed=passed,
        total=len(entries),
        native=0 if rf or library else len(dev.native_catalog(pdk)),
        planar=len(dev.PLANAR),
    )
    if library or (rf and passed == len(entries)):
        if passed != len(entries):
            return r.set("FAIL", f"{pdk} {passed}/{len(entries)} models passed, SPICE library incomplete")
        from mg import planar_spice

        try:
            include = planar_spice.combine(ctx.run_dir, pdk)
            if rf:
                fitted = planar_spice.combine(ctx.run_dir, pdk, em=True)
                r.artifacts["spice_em"] = runio.rel(fitted)
                r.metrics["spice_em_sha256"] = digest(fitted)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return r.set("FAIL", "Invalid planar library").issue(
                "DEVICE_LIBRARY", str(exc), hint="Inspect device manifests and per-kind SPICE files"
            )
        if library:
            catalog = ctx.run_dir / "components.json"
            catalog.write_text(
                json.dumps({f"mg_{kind}": f"{kind}/device.json" for kind in kinds}, indent=2) + "\n"
            )
            r.artifacts["components"] = runio.rel(catalog)
        r.artifacts["spice"] = runio.rel(include)
        r.metrics["spice_sha256"] = digest(include)
        if library:
            return r.set("PASS", f"{pdk} {passed} ngspice-tested planar subcircuits")
    return r.set(
        "PASS" if passed == len(entries) else "FAIL",
        f"{pdk} {passed}/{len(entries)} device sweeps, planar LVS covers terminal nets only",
    )


def functional(args, ctx):
    from mg import inductor, inductor_em, planar_em

    r = Result(tool="device.functional")
    kind = args.get("kind")
    args = dict(args)
    if args.get("pdk"):
        args["pdk"] = resolve(args["pdk"]).name
    benchmark = args.pop("benchmark", False)
    if kind == "all":
        return _matrix(args, ctx, rf=True)
    if benchmark and kind in dev.PLANAR:
        if set(args) - {"pdk", "kind", "name", "wait_s"}:
            return r.set("FAIL", "Use custom options without benchmark").issue(
                "RF_INPUT",
                "benchmark presets specify geometry and excitation",
                hint="Remove benchmark to customize the test",
            )
        args.update(planar_em.benchmark(kind, args.get("pdk", dev.GF)))
    em = {
        k: v
        for k, v in args.items()
        if k.startswith("em_") or k in ("frequency_ghz", "substrate_s_m", "receiver")
    }
    options = {k: v for k, v in args.items() if k not in em}
    try:
        if kind not in dev.PLANAR:
            raise ValueError("functional requires a planar device")
        if "receiver" in em and (kind != "loop_antenna" or em["receiver"] not in ("coplanar", "coaxial")):
            raise ValueError("receiver placement requires a loop antenna")
        if kind == "mom_cap" and em:
            raise ValueError("MOM uses the 1 MHz RC benchmark only")
        target = options.pop("target_nh", None)
        if target is not None:
            if kind != "spiral" or options.get("pdk", dev.GF) != dev.GF:
                raise ValueError("target_nh requires a GF180 spiral")
            options["outer_um"] = inductor.dimensions(dict(options, target_nh=target))["outer_um"]
        spec = dev.spec_for(options)
        if target is not None:
            spec["target_nh"] = target
        if kind != "mom_cap":
            spec["frequency_ghz"] = inductor._number(em.get("frequency_ghz", 1.0), "frequency_ghz", 0.01, 50)
            # Preserve the validated one-port GF180 spiral stimulus.
            spiral = kind == "spiral"
            em.setdefault("em_pulse", "baseband" if spiral else "modulated")
            em.setdefault("em_excitation_ghz", 200 if spiral else 400)
            em.setdefault("em_end_db", -36 if spiral else -45)
            if em["em_pulse"] not in ("baseband", "modulated", "offset"):
                raise ValueError("invalid excitation pulse")
            if "em_port_ohm" in em:
                inductor._number(em["em_port_ohm"], "em_port_ohm", 25, 500)
            inductor_em.settings(em, spec)
    except ValueError as exc:
        return r.set("FAIL", "Invalid functional test").issue(
            "RF_INPUT", str(exc), hint="Check planar kind, geometry and sweep limits"
        )
    r = characterize(options, ctx)
    r.tool = "device.functional"
    if r.status != "PASS":
        return r
    root = ctx.run_dir.resolve()
    folder = root / "functional"
    folder.mkdir()
    files = dict(characterization=root / "characterization.json")
    doc = json.loads(files["characterization"].read_text())
    device = json.loads((root / "device.json").read_text())
    gds = root / device["files"]["gds"]
    try:
        if digest(gds) != device["hashes"]["gds"] or digest(root / "device.json") != doc["hashes"]["device"]:
            raise ValueError("characterized layout has changed")
        if kind == "mom_cap":
            from mg.planar_response import mom_response

            test = mom_response(doc["checks"], root / doc["files"]["network"])
        else:
            ctx.stage("openEMS multiport FDTD")
            cfg = planar_em.deck(spec, device["interface"], by_name(spec["pdk"]), gds, em)
            runtimes = planar_em.solve(folder, cfg, files)
            from mg.planar_response import analyze

            test = analyze(folder, cfg, files)
            if digest(gds) != cfg["gds_sha256"] or not all(p.is_file() for p in files.values()):
                raise ValueError("layout changed or incomplete solver artifacts")
            test.update(runtimes=runtimes)
            if target is not None:
                error = abs(test["metrics"]["series"]["l_nh"] / target - 1)
                test["target_error_pct"] = error * 100
                if error > 0.1:
                    test["status"] = "PARTIAL"
                    test["reasons"].append("EM inductance outside 10% of sizing target")
    except (ValueError, RuntimeError, OSError, ArithmeticError, subprocess.SubprocessError) as exc:
        test = dict(
            status="NOT AVAILABLE" if isinstance(exc, FileNotFoundError) else "FAIL", reasons=[str(exc)]
        )
    if kind != "mom_cap" and test["status"] == "PASS":
        from mg import planar_spice

        ctx.stage("Fit and verify EM SPICE subcircuit")
        try:
            test["spice_model"] = planar_spice.export_em(spec, device["interface"], root, files)
        except (ValueError, RuntimeError, OSError, ArithmeticError, subprocess.SubprocessError) as exc:
            test["spice_model"] = dict(status="FAIL", reason=str(exc))
            test["status"] = "PARTIAL"
            test["reasons"].append("EM SPICE model: " + str(exc))
    report = dict(
        schema="mg.device-functional/1",
        spec=spec,
        pdk_version=doc["pdk_version"],
        gds_sha256=digest(gds),
        functional=test,
        status=test["status"],
        files={k: str(p.relative_to(root)) for k, p in files.items() if p.is_file()},
        hashes={k: digest(p) for k, p in files.items() if p.is_file()},
    )
    files["functional"] = root / "functional.json"
    files["functional"].write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    r.metrics["functional"] = test
    r.artifacts.update({k: runio.rel(p) for k, p in files.items() if "/" not in k and p.is_file()})
    if test["status"] != "PASS":
        r.issue("FUNCTIONAL", ", ".join(test["reasons"]), hint="Inspect functional.json and drive logs")
    return r.set(test["status"], f"{spec['pdk']} {kind} functional screen {test['status']}")


def centroid(args, ctx):
    """A routed SPICE bundle uses the same checked CLI path as an analog block."""
    from mg.centroid import bundle, readback
    from mg.unified_layout import ADAPTERS
    from pathlib import Path

    root = ctx.run_dir.resolve()
    profile = resolve(args.get("pdk", dev.GF))
    try:
        source, hints = bundle(
            profile,
            args["kind"],
            args.get("counts", [4, 4]),
            rows=args.get("rows"),
            cols=args.get("cols"),
            model=args.get("model"),
            width_um=args.get("width_um"),
            length_um=args.get("length_um"),
            connection=args.get("connection", "parallel"),
        )
    except ValueError as exc:
        return (
            Result(tool="device.centroid")
            .set("FAIL", str(exc))
            .issue("CENTROID_INPUT", str(exc), hint="Use matching units and a routed model for the PDK")
        )
    path = root / "bundle.spice"
    path.write_text(source)
    rules = root / "hints.json"
    rules.write_text(json.dumps(hints, indent=2))
    r = _call(
        "layout.generate",
        dict(netlist=str(path), hints=hints, pdk=profile.name, layout_profile="professional", pex_mode=3),
        ctx,
        "layout",
    )
    r.tool = "device.centroid"
    r.artifacts.update(source=runio.rel(path), hints=runio.rel(rules))
    if r.status == "PASS":
        snap = json.loads(Path(r.artifacts["layout"]).read_text())
        groups = snap["matching"]
        if len(groups) != 1 or not groups[0]["common_centroid"]:
            return r.set("FAIL", "Incomplete centroid evidence")
        try:
            geometry = readback(r.artifacts["gds"], snap, ADAPTERS[profile.name])
            if not geometry.get("guard_bounds_nm") or not geometry.get("dummy_units"):
                raise ValueError("Missing guarded centroid with edge dummies")
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            return r.set("FAIL", "Centroid readback failed").issue(
                "CENTROID_GEOMETRY", str(exc), hint="Check the unit grid and physical markers"
            )
        r.metrics["centroid"] = dict(groups[0], readback=geometry)
        if groups[0].get("role") == "series_resistor":
            from mg.resistor_array import array_svg

            annotated = root / "resistor_array.svg"
            annotated.write_text(array_svg(r.artifacts["gds"], snap, ADAPTERS[profile.name]))
            r.artifacts["array_svg"] = runio.rel(annotated)
            return _measure_string(r, ctx, profile.name, groups[0]["taps"][1:-1])
    return r


def _measure_string(r, ctx, pdk, taps):
    """Run the same unloaded nominal divider bench on the source and full RC."""
    from mg.resistor_array import divider_metrics

    results = r.metrics["divider"] = {}
    for stage in ("source", "pex"):
        bench = _call(
            "sim.run",
            dict(
                netlist=r.artifacts[stage],
                pdk=pdk,
                analysis="op",
                post_layout=stage == "pex",
                supplies={"VREF": 1.0, "VSS": 0.0},
                probes=taps,
                confirm_op=True,
            ),
            ctx,
            "measure_" + stage,
        )
        for name, path in bench.artifacts.items():
            r.artifacts[f"{stage}_{name}"] = path
        if bench.status != "PASS":
            r.issues.extend(bench.issues)
            return r.set(bench.status, f"{stage} divider simulation: {bench.summary}")
        m = bench.metrics
        try:
            results[stage] = dict(
                divider_metrics(taps, m["op"], -m["supply_currents"]["VREF"]),
                conditions=m["conditions"],
                ramp_confirmed=m["op_confirmed"],
            )
        except (KeyError, ValueError, TypeError) as exc:
            return r.set("FAIL", "Incomplete divider measurement").issue(
                "DIVIDER_MEASURE", str(exc), hint="Inspect DC taps and source current"
            )
    r.summary += f", unloaded 1 V divider, peak tap error {results['pex']['max_tap_error_uv']:g} uV"
    return r
