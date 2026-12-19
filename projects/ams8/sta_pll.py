"""Run conditional PLL digital STA on a locally qualified GF180 composition."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from mg.agent.handlers.benchmark import views
from mg.config import pdk_config, repo_root
from mg.output_paths import _artifact_path, _contained_path, new_run_directory


CELL = "gf180mcu_fd_sc_mcu7t5v0"
CORNERS = ("tt_025C_3v30", "ff_125C_3v60", "ff_n40C_3v60", "ss_125C_3v00", "ss_n40C_3v00")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evaluate(log):
    result = {"status": "FAIL", "violations": log.count("(VIOLATED)")}
    for mode in ("min", "max"):
        slack = re.findall(rf"^worst slack {mode}\s+(-?\d+\.\d+)\s*$", log, re.M)
        if len(slack) != 1:
            return result
        result[mode] = float(slack[0])
    if (not result["violations"] and min(result["min"], result["max"]) >= 0
            and "MG_DIGITAL_REPORT_COMPLETE" in log
            and "Found 0 unannotated drivers." in log
            and "Found 0 partially unannotated drivers." in log
            and "Error:" not in log and "Warning:" not in log):
        result["status"] = "PASS"
    return result


def run(qualification, vco_views=None):
    root = repo_root()
    report = _artifact_path(qualification, repository=root)
    if report.name != "qualification.json" or json.loads(report.read_text())["status"] != "PASS":
        raise ValueError("expected a passing physical qualification.json")
    folder = report.parent
    final = _contained_path(folder, folder / "runs/qualification/final")
    image = os.environ.get("MG_LIBRELANE_IMAGE_ID", "")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("set MG_LIBRELANE_IMAGE_ID to the local image digest")
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        text=True, timeout=10).strip()
    if not endpoint.startswith("unix://"):
        raise ValueError("local Docker socket required")
    script = root / "projects/ams8/tb/digital_sta.tcl"
    args = ["docker", "--host", endpoint, "run", "--pull=never", "--rm", "--network", "none",
            "--security-opt", "label=disable", "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{script}:/sta.tcl:ro", "-e", "FINAL=/final", "-e", "TOP=pll_top"]
    inputs = {}
    for name in ("nl/pll_top.nl.v", "sdc/pll_top.sdc"):
        path = _contained_path(final, final / name)
        inputs[name] = digest(path)
        args.extend(["-v", f"{path}:/final/{name}:ro"])
    sources = json.loads(_contained_path(folder, folder / "composition.json").read_text())["sources"]
    interfaces = []
    for source in sources:
        if "manifest" not in source:
            continue
        manifest = _artifact_path(source["manifest"], repository=root)
        if digest(manifest) != source["sha256"]:
            raise ValueError("stale macro manifest")
        data, files = views(manifest)
        if data["cell"] not in ("charge_pump", "loop_vco"):
            raise ValueError("unexpected PLL IP")
        if data["cell"] == "loop_vco" and vco_views:
            # Older pin-only packages lacked OpenSTA threshold declarations.
            # Never substitute a different physical implementation.
            updated, replacement = views(vco_views)
            if (updated["cell"] != data["cell"] or updated["timing"] != data["timing"]
                    or {k: v for k, v in updated["hashes"].items() if k != "lib"}
                    != {k: v for k, v in data["hashes"].items() if k != "lib"}):
                raise ValueError("refreshed VCO differs outside Liberty")
            from mg.outputs import LIBERTY_THRESHOLDS
            refreshed = replacement["lib"].read_text()
            if (refreshed.count(LIBERTY_THRESHOLDS) != 1 or
                    refreshed.replace(LIBERTY_THRESHOLDS, "") != files["lib"].read_text()):
                raise ValueError("VCO Liberty changes beyond thresholds")
            inputs["original_vco_lib"] = digest(files["lib"])
            files = replacement
        target = "/" + data["cell"] + ".lib"
        interfaces.append(target)
        inputs[target] = digest(files["lib"])
        args.extend(["-v", f"{files['lib']}:{target}:ro"])
    if sorted(interfaces) != ["/charge_pump.lib", "/loop_vco.lib"]:
        raise ValueError("missing PLL interface")
    args.extend(["-e", "IP_INTERFACES=" + " ".join(interfaces)])
    out = new_run_directory("pll_sta")
    libdir = pdk_config().root / "gf180mcuD/libs.ref" / CELL / "lib"
    results = {}
    for corner in CORNERS:
        lib = (libdir / f"{CELL}__{corner}.lib").resolve(strict=True)
        inputs[corner] = digest(lib)
        for rc in ("nom", "min", "max"):
            name = f"spef/{rc}/pll_top.{rc}.spef"
            spef = _contained_path(final, final / name)
            inputs[name] = digest(spef)
            cmd = args + ["-v", f"{spef}:/final/{name}:ro", "-v", f"{lib}:/std.lib:ro",
                          "-e", f"RC={rc}", "-e", "STDCELL_LIB=/std.lib", "--entrypoint",
                          "sta", image, "-no_init", "-exit", "/sta.tcl"]
            proc = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=120)
            tag = f"{corner}-{rc}"
            (out / f"{tag}.sta").write_text(proc.stdout)
            results[tag] = evaluate(proc.stdout)
            if proc.returncode:
                results[tag]["status"] = "FAIL"
    passed = sum(row["status"] == "PASS" for row in results.values())
    summary = dict(status="PASS" if passed == 15 else "FAIL", passed=passed,
                   macro_timing="NOT RUN", qualification=digest(report), image=image,
                   tcl=digest(script), inputs=inputs, corners=results)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(out / "summary.json")
    return int(passed != 15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qualification")
    parser.add_argument("--vco-views", help="VCO manifest with refreshed Liberty thresholds")
    options = parser.parse_args()
    raise SystemExit(run(options.qualification, options.vco_views))
