"""Reproduce the fixed GF180 screening matrix through the local MG CLI.

Run with the project Python. No user-provided sources or output paths.
Preserve the per-case evidence even when matching fails after a clean LVS.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from mg.agent.handlers.benchmark import CASES, fixture
from mg.output_paths import new_run_directory

ROOT = Path(__file__).resolve().parents[2]


def layout_args(cell):
    args = ["layout", "generate", "--netlist", str(fixture(cell).relative_to(ROOT)),
            "--layout-profile", "professional", "--wait-s", "3600"]
    if cell in ("current_mirror", "cascode_mirror"):
        args += ["--placement", json.dumps({"array_rows":2})]
    if cell in ("level_shifter", "telescopic_ota"):
        pairs = [(["inn","inp"],"S")] if cell=="telescopic_ota" else [(["a","ab"],"N"),(["y","yb"],"S")]
        args += ["--macro-config", json.dumps({
            "pins":{"vdd":{"edge":"W"}, "vss":{"edge":"E"}},
            "groups":[dict(pins=pins, edge=edge, symmetric=True) for pins,edge in pairs]})]
    if cell == "ota_two_stage":
        args += ["--macro-config", "{}"]
    if cell == "strongarm":
        args += ["--macro-config", "projects/ams8/spice/strongarm.json", "--router",
                 json.dumps({"routing_layers":["met2","met3","met4"],
                             "supply_rail_layer":"met4","access_layer":"met3"})]
    return args


def call(directory, stage, args):
    process = subprocess.run([str(ROOT/"scripts/mg"),*args],cwd=ROOT,
                             stdout=subprocess.PIPE,text=True)
    (directory/f"{stage}.json").write_text(process.stdout)
    if process.returncode == 4:
        if args[:2] == ["job", "wait"]:
            raise ValueError("job still running after wait, see saved job envelope")
        job = json.loads(process.stdout)["job"]["id"]
        return call(directory,stage+"_wait",["job","wait",job])
    result = json.loads(process.stdout)
    if result.get("schema")!="mg.result/1" or (process.returncode and result.get("status")=="PASS"):
        raise ValueError("inconsistent CLI status")
    return result


def run(cell, directory, *, isolation=None, rc_candidates=None):
    directory.mkdir()
    source = str(fixture(cell).relative_to(ROOT))
    check = call(directory, "check", ["netlist","check","--netlist",source])
    row = dict(cell=cell,check=check["status"],profile="NOT RUN",physical="NOT RUN",
               electrical="NOT RUN",counts={})
    if row["check"]!="PASS":
        return row
    args = layout_args(cell)
    if isolation:
        if "--macro-config" in args:
            index = args.index("--macro-config") + 1
            raw = args[index]
            config = json.loads(raw if raw.startswith("{") else (ROOT / raw).read_text())
            # The fixture may specify its original guard ring. Use only the
            # explicitly requested isolation policy for this experiment.
            config.pop("guardring", None)
            args[index] = json.dumps(config)
        args += ["--isolation", isolation]
    if rc_candidates:
        args += ["--rc-candidates", str(rc_candidates)]
    layout = call(directory, "layout", args)
    row["profile"] = layout["status"]
    metrics = layout["metrics"]
    if rc_candidates:
        row["rc_search"] = metrics.get("rc_search")
        row["rc"] = metrics.get("rc")
    if not metrics.get("all_pass") or not metrics.get("pex_evidence",{}).get("valid"):
        row["physical"] = "FAIL" if layout["status"]=="FAIL" else "NOT RUN"
        return row
    row["physical"] = "PASS"
    manifest = layout["artifacts"]["manifest"]
    result = call(directory, "pvt", ["benchmark","run","--case",cell,"--manifest",manifest,
                                      "--pvt","--wait-s","3600"])
    row.update(electrical=result["status"],counts=result["metrics"])
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case",choices=CASES,action="append")
    parser.add_argument("--isolation", choices=("dnwell", "auto"))
    parser.add_argument("--rc-candidates", type=int, choices=(2, 3, 4))
    args = parser.parse_args()
    out = new_run_directory("benchmarks","gf180mcuD")
    print(out,flush=True)
    rows = []
    for cell in dict.fromkeys(args.case or CASES):
        try:
            row = run(cell,out/cell, isolation=args.isolation, rc_candidates=args.rc_candidates)
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            row = {"cell":cell,"error":str(exc),"electrical":"NOT RUN"}
        rows.append(row)
        (out/"summary.json").write_text(json.dumps(rows,indent=2))
        print(json.dumps(row),flush=True)
    return int(any(row.get(k)!="PASS" for row in rows for k in ("check","profile","physical","electrical")))


if __name__=="__main__":
    sys.exit(main())
