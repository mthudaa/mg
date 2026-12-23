"""Run the local multi-PDK RTL implementation and publish reusable digital IP."""

import json
import os
from pathlib import Path
import subprocess
import sys

from mg.agent import runio
from mg.agent.envelope import Result
from mg.config import repo_root
from mg.integrate import LIBRELANE_IMAGE, _local_container_image
from mg.rtl import PDK, prepare_rtl, publish, read_design


def generate(args, ctx):
    from mg.ip_package import ip_version, DEFAULT_VERSION

    version = ip_version(args.get("ip_version", DEFAULT_VERSION))
    root = Path(repo_root()).resolve()
    config = args["config"]
    try:
        design, _ = read_design(root, config)
    except (ValueError, OSError) as exc:
        return Result(tool="rtl.generate", status="FAIL", summary="Invalid RTL input").issue(
            "RTL_INPUT", str(exc), hint="Check the mg.rtl/1 config and repository-relative synthesis files"
        )
    timeout = args.get("timeout", 7200)
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")
    run = ctx.run_dir.resolve()
    if design["pdk"] != PDK or design.get("spice_macros"):
        from mg.ihp_librelane import generate

        return generate(root, config, run, args, ctx, timeout)
    r = Result(tool="rtl.generate", metrics={"pdk": PDK, "top": design["top"], "clock": design["clock"]})
    if args.get("prepare_only"):
        case = prepare_rtl(root, config, run)
        r.artifacts["config"] = runio.rel(case["config"])
        r.metrics["rtl_sha256"] = case["rtl_sha256"]
        return r.set("NOT RUN", "RTL snapshot and LibreLane configuration prepared")
    image = os.environ.get("MG_LIBRELANE_IMAGE_ID") or LIBRELANE_IMAGE
    available, reason = _local_container_image(image, PDK)
    if not available:
        return r.set("NOT AVAILABLE", reason)
    ctx.stage("librelane")
    command = [
        sys.executable,
        str(root / "scripts/qualify_macro_integration.py"),
        "--rtl-config",
        config,
        "--outdir",
        str(run),
        "--timeout",
        str(timeout),
    ]
    with (run / "runner.log").open("w") as log:
        proc = subprocess.run(command, cwd=root, stdout=log, stderr=subprocess.STDOUT)
    r.artifacts["log"] = runio.rel(run / "runner.log")
    report = run / "qualification.json"
    if not report.is_file():
        return r.set("FAIL", "RTL implementation produced no qualification report").issue(
            "RTL_RUNNER", "LibreLane runner failed", hint="Inspect runner.log and the phase logs"
        )
    data = json.loads(report.read_text())
    r.artifacts.update(qualification=runio.rel(report), config=runio.rel(run / "config.json"))
    r.metrics.update(
        physical=data["physical_status"], digital_sta=data.get("digital_sta", {"status": "NOT RUN"})
    )
    if data.get("final_gds"):
        r.artifacts["gds"] = data["final_gds"]["path"]
    if data["status"] != "PASS" or proc.returncode:
        status = data["status"] if data["status"] != "PASS" else "FAIL"
        return r.set(status, "RTL implementation did not pass all physical and timing checks").issue(
            "RTL_QUALIFICATION",
            data.get("integration", {}).get("reason", "Incomplete or failed checks"),
            hint="Inspect qualification.json and the phase logs",
        )
    ctx.stage("ip")
    try:
        manifest = publish(run, data, version=version)
    except (ValueError, OSError, KeyError) as exc:
        return r.set("FAIL", "Digital IP publication failed").issue(
            "RTL_PACKAGE", str(exc), hint="Inspect final views, timing, power pins and source hashes"
        )
    r.artifacts.update(package=runio.rel(manifest.parent / "manifest.json"), manifest=runio.rel(manifest))
    metadata = json.loads(manifest.read_text())
    r.metrics.update(
        ip_version=version, pdk_version=metadata["pdk_version"], schema=metadata["package_schema"]
    )
    for key, rel in metadata["files"].items():
        if key in ("gds", "lef", "lib", "spef", "sch_spice", "verilog", "nl", "pnl", "sdf", "sdc"):
            r.artifacts[key] = runio.rel(manifest.parent / rel)
    return r.set("PASS", f"{design['top']} routed and packaged with GF180 physical checks and nominal STA")
