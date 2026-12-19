"""Stand-alone passive generation. Keep electromagnetic qualification separate."""

import json
import subprocess

from mg import inductor as coil
from mg import inductor_em, inductor_pex
from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import ensure_pdk
from mg.agent.handlers.flow import _call
from mg.composite_bundle import check_interface_geometry, lef_interface
from mg.composition import digest
from mg.ip_package import installed_pdk
from mg.pdk_profile import by_name


def generate(args, ctx):
    r = Result(tool="inductor.generate")
    try:
        spec = coil.dimensions(args)
        settings = inductor_em.settings(args, spec)
    except ValueError as exc:
        return r.set("FAIL", "Invalid inductor specification").issue(
            "INDUCTOR_INPUT", str(exc), hint="Check winding dimensions, turns, target and PDK"
        )
    profile = by_name(coil.PDK)
    if not ensure_pdk(profile, r):
        return r
    name = spec["cell"]
    root = ctx.run_dir.resolve()
    files = {}
    for key, suffix in (("gds", "gds"), ("lef", "lef"), ("preview", "svg")):
        folder = root / ("docs" if key == "preview" else f"views/{key}")
        folder.mkdir(parents=True, exist_ok=True)
        files[key] = folder / f"{name}.{suffix}"
    spice = root / "views/spice"
    spice.mkdir(parents=True, exist_ok=True)
    ctx.stage("spiral geometry")
    try:
        build = installed_pdk(coil.PDK)
        geometry = coil.draw(spec, files["gds"])
        check = coil.check_geometry(spec, files["gds"])
        model = coil.electrical(spec, geometry, profile)
        coil.write_lef(spec, geometry, files["lef"])
        interface = lef_interface(files["lef"].read_text(), pdk=coil.PDK)
        if [pin["name"] for pin in interface["pins"]] != ["P", "N"]:
            raise ValueError("missing LEF terminal")
        pin_check = check_interface_geometry(files["gds"], name, interface, layers={"met5": coil.M5})
        coil.write_preview(spec, geometry, model, files["gds"], files["preview"])
        files["spice"], files["testbench"] = coil.write_model(spec, model, spice)
    except (ValueError, OSError, RuntimeError) as exc:
        return r.set("FAIL", "Inductor export failed").issue(
            "INDUCTOR_EXPORT", str(exc), hint="Check the installed nominal technology LEF and the geometry"
        )
    checks = dict(
        geometry=check,
        lef=pin_check,
        drc={"status": "NOT RUN"},
        simulation={"status": "NOT RUN"},
        lvs={"status": "NOT AVAILABLE"},
        pex={"status": "NOT RUN"},
        em={"status": "NOT RUN"},
    )
    if not args.get("preview_only"):
        ctx.stage("series RL impedance")
        try:
            checks["simulation"] = coil.simulate(files["testbench"], model)
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks["simulation"] = dict(status="FAIL", reason=str(exc))
        if (spice / "ngspice.log").is_file():
            files["simulation_log"] = spice / "ngspice.log"
        if checks["simulation"]["status"] != "PASS":
            r.issue("INDUCTOR_AC", checks["simulation"]["reason"], hint="Inspect views/spice/ngspice.log")
        drc = _call("verify.drc", dict(gds=str(files["gds"]), cell=name, pdk=coil.PDK), ctx, "verification")
        engines = drc.metrics.get("engines", {})
        checks["drc"] = dict(status=drc.status, engines=engines)
        if drc.status == "PASS" and not all(
            engines.get(key, {}).get("status") == "CLEAN" and engines[key].get("violations") == 0
            for key in ("magic", "klayout")
        ):
            checks["drc"]["status"] = "FAIL"
            r.issue(
                "INDUCTOR_DRC",
                "Missing clean results from both engines",
                hint="Inspect verification/result.json and the PDK decks",
            )
        files["drc_report"] = root / "verification/result.json"
        files["drc_report"].write_text(drc.to_json(pretty=True) + "\n")
        r.issues.extend(drc.issues)
        for key, title, function, options in (
            ("pex", "Magic substrate C, GDS sheet resistance and ngspice", inductor_pex.extract, ()),
            ("em", "openEMS FDTD", inductor_em.simulate, (settings,)),
        ):
            if args.get("skip_" + key):
                continue
            ctx.stage(title)
            try:
                checks[key] = function(spec, geometry, model, profile, *options, root / key, files)
            except (FileNotFoundError, ImportError) as exc:
                checks[key] = dict(status="NOT AVAILABLE", reasons=[str(exc)])
            except (ValueError, RuntimeError, OSError, ArithmeticError, subprocess.SubprocessError) as exc:
                checks[key] = dict(status="FAIL", reasons=[str(exc)])
            if checks[key]["status"] != "PASS":
                r.issue(
                    "INDUCTOR_" + key.upper(),
                    ", ".join(checks[key]["reasons"]),
                    hint=f"Review {key} evidence and docs/guides/inductor.md",
                )
            files[key + "_report"] = root / (key + ".json")
            files[key + "_report"].write_text(json.dumps(checks[key], indent=2) + "\n")
    if checks["em"]["status"] == "PASS":
        from mg import planar_spice

        try:
            checks["spice_em"] = planar_spice.export_spiral(spec, checks["em"], root, files)
        except (ValueError, RuntimeError, ArithmeticError, OSError, subprocess.SubprocessError) as exc:
            checks["spice_em"] = dict(status="FAIL", reason=str(exc))
            r.issue("INDUCTOR_SPICE_EM", str(exc), hint="Inspect views/spice_em and em.json")
    states = {checks[k]["status"] for k in ("drc", "simulation", "pex", "em")}
    if "spice_em" in checks:
        states.add(checks["spice_em"]["status"])
    if args.get("preview_only"):
        status, summary = "NOT RUN", "Geometry preview only. DRC, AC, RC extraction and EM skipped."
    elif states == {"PASS"}:
        status, summary = "PASS", "Dual DRC, geometry, RL, extracted RC and openEMS port checks passed."
    else:
        status = "FAIL" if "FAIL" in states else "PARTIAL"
        summary = ", ".join(
            f"{k} {checks[k]['status']}"
            for k in ("drc", "simulation", "pex", "em", "spice_em")
            if k in checks
        )
    data = dict(
        schema="mg.inductor/1",
        pdk=coil.PDK,
        pdk_version=build["version"],
        pdk_build=build,
        spec=spec,
        geometry=geometry,
        model=model,
        checks=checks,
        status=status,
        files={k: str(p.relative_to(root)) for k, p in files.items()},
        hashes={k: digest(p) for k, p in files.items()},
    )
    files["manifest"] = root / "inductor.json"
    files["manifest"].write_text(json.dumps(data, indent=2) + "\n")
    r.artifacts.update({k: runio.rel(p) for k, p in files.items()})
    r.metrics.update(
        spec,
        pdk=coil.PDK,
        pdk_version=build["version"],
        series_resistance_ohm=model["series_resistance_ohm"],
        series_rl_q=model["series_rl_q"],
        checks=checks,
        bounds_um=geometry["bounds"],
    )
    return r.set(status, f"{name} estimated {spec['estimated_nh']:.4g} nH. {summary}")
