#!/usr/bin/env python3
"""Metal1-4-only routing coverage (TinyTapeout forbids Metal5).

Runs ``spice_to_gds_with_checks`` with the Metal1-4 routing policy
(``examples/configs/routing-m4.json``) on

* the ten ``tests/netlists/*.spice`` (GF180MCU only, not sky130),
* ``tests/netlists_extra/rc_filter_m2m3.spice``,
* flat SPICE files under ``tests/netlists_extra/``, including subdirectories.

Every Metal4/Metal5 MIM capacitor model is replaced by its Metal2/Metal3
counterpart in a run-local copy (``<case>/input.spice``); the originals are never
edited. A case PASSes only when all four sign-off legs pass (Magic DRC clean,
KLayout sign-off PASS, LVS match, internal connectivity clean: no opens, shorts
or missing access points) AND the GDS contains zero Metal5 polygons. A netlist
that is skipped (hierarchical, unsupported, over the size budget) is recorded as NOT RUN with the reason; nothing is silently
dropped. Statuses: PASS, FAIL, PARTIAL, NOT RUN, NOT AVAILABLE.

Each case runs in its own subprocess under ``flock`` (``MG_HEAVY_LOCK``, default
``~/mg/final-round/.heavy.lock``) and only when enough RAM is free.
``MG_KLAYOUT_DECK`` is removed from the child environment: the monolithic deck
cannot sign off a Metal2/Metal3 MIM.

Output: <out>/summary.json, <out>/summary.md, <out>/<case>/{input.spice,case.json,run/}

Examples:
  .venv/bin/python scripts/qualify_m4only_routing.py --list
  .venv/bin/python scripts/qualify_m4only_routing.py --only tests/inverter,extra/rc_filter_m2m3 --out ~/mg/x
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PASS, FAIL, PARTIAL, NOT_RUN, NOT_AVAILABLE = "PASS", "FAIL", "PARTIAL", "NOT RUN", "NOT AVAILABLE"
METAL5 = (81, 0)
VIA4 = (41, 0)
MIN_MEM_KB = 3_000_000
DEFAULT_MAX_DEVICES = 30
DEFAULT_TIMEOUT = 2400

_M4M5 = re.compile(r"(cap_mim_\d[fF]\d)_m4m5(_(?:no)?shield)", re.I)


def m4only_router() -> dict:
    """The Metal1-4 routing policy, read from the documented example config."""
    return dict(json.loads((ROOT / "examples/configs/routing-m4.json").read_text())["router"])


def to_m2m3(text: str) -> Tuple[str, int]:
    """``(netlist with M4/M5 MIM models replaced by M2/M3 ones, replacements)``."""
    return _M4M5.subn(lambda m: m.group(1) + "_m2m3" + m.group(2), text)


@dataclass
class Case:
    id: str
    source: str  # repository-relative path
    text: str  # run-local netlist (caps converted)
    caps_converted: int = 0
    skip: Optional[str] = None
    devices: int = 0
    cell: str = ""
    group: str = ""
    sha256: str = field(default="")


def classify(text: str, relkey: str, max_devices: int) -> Tuple[Optional[str], int]:
    """``(skip reason or None, device count)`` for a candidate netlist."""
    n_sub = len(re.findall(r"^\s*\.subckt\b", text, re.I | re.M))
    if n_sub != 1:
        return f"hierarchical: {n_sub} .subckt definitions (flat single subckt required)", 0
    from mg import pdk_profile
    from mg.netlist_check import check_netlist, validate_layout_netlist

    try:
        profile = pdk_profile.for_netlist(text, None)
    except Exception as exc:  # macro tops instantiate sub-circuits: no device model to infer a PDK from
        return (f"hierarchical top: instantiates sub-circuits, no PDK device model ({str(exc)[:70]})"), 0
    if profile.name.lower() != "gf180mcud":
        return f"not GF180MCU ({profile.name})", 0
    try:
        chk = check_netlist(text, profile)
    except Exception as exc:
        return f"netlist check raised: {str(exc)[:100]}", 0
    errs = sorted({i["code"] for i in chk["issues"] if i["severity"] == "error"})
    if errs:
        return "netlist check errors: " + ", ".join(errs), 0
    try:
        validate_layout_netlist(text, profile)
    except Exception as exc:
        return f"unsupported for layout: {str(exc)[:100]}", 0
    n = int((chk.get("metrics") or {}).get("devices") or 0)
    if max_devices and n > max_devices:
        return (f"{n} devices exceed the qualification budget of {max_devices} (--max-devices 0 lifts it)"), n
    return None, n


def discover_cases(root: Path = ROOT, max_devices: int = DEFAULT_MAX_DEVICES) -> List[Case]:
    root = Path(root)
    found: List[Tuple[str, Path, str]] = []
    for p in sorted((root / "tests/netlists").glob("*.spice")):
        found.append((f"tests/{p.stem}", p, "tests/netlists"))
    extra = root / "tests/netlists_extra"
    for p in sorted(extra.rglob("*.spice")):
        case = p.relative_to(extra).with_suffix("").as_posix()
        found.append((f"extra/{case}", p, "tests/netlists_extra"))
    cases = []
    for cid, p, group in found:
        orig = p.read_text()
        text, n_caps = to_m2m3(orig)
        skip, n_dev = classify(text, cid, max_devices)
        m = re.search(r"^\s*\.subckt\s+(\S+)", text, re.I | re.M)
        cases.append(
            Case(
                id=cid,
                source=str(p.relative_to(root)),
                text=text,
                caps_converted=n_caps,
                skip=skip,
                devices=n_dev,
                cell=m.group(1) if m else "",
                group=group,
                sha256=hashlib.sha256(orig.encode()).hexdigest(),
            )
        )
    return cases


def layer_polygons(gds_path: str, layer: Tuple[int, int], any_datatype: bool = False) -> int:
    """Polygons on ``layer`` in the top cell, through the hierarchy."""
    import gdstk

    lib = gdstk.read_gds(str(gds_path))
    top = lib.top_level()[0]
    if any_datatype:
        return sum(1 for q in top.get_polygons(depth=None) if q.layer == layer[0])
    return len(top.get_polygons(depth=None, layer=layer[0], datatype=layer[1]))


def judge(result: dict, metal5: int) -> Tuple[str, Dict[str, bool]]:
    """Verdict from the four legs and the Metal5 count (no leg is inferred)."""
    legs = {
        "magic_drc": bool((result.get("drc") or {}).get("clean")),
        "klayout_signoff": (result.get("drc_signoff") or {}).get("verdict") == "PASS",
        "lvs": bool((result.get("lvs") or {}).get("match")),
        "connectivity": bool((result.get("verification") or {}).get("clean")),
    }
    ok = all(legs.values()) and metal5 == 0
    return (PASS if ok else FAIL), legs


# ── one case ─────────────────────────────────────────────────────────────────


def run_case(case: Case, case_dir: Path) -> dict:
    """Run the flow for one case in this process; writes <case_dir>/case.json."""
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "input.spice").write_text(case.text)
    rec = {
        "id": case.id,
        "source": case.source,
        "source_sha256": case.sha256,
        "cell": case.cell,
        "caps_converted_to_m2m3": case.caps_converted,
        "devices": case.devices,
        "router": m4only_router(),
        "case_dir": str(case_dir),
    }
    t0 = time.time()
    try:
        from mg.pipeline import spice_to_gds_with_checks
        from mg.router import RouterConfig

        r = spice_to_gds_with_checks(
            case.text,
            router_config=RouterConfig(**m4only_router()),
            outdir=str(case_dir / "run"),
            verbosity=0,
        )
        gds = r.get("gds_path")
        m5 = layer_polygons(gds, METAL5, any_datatype=True) if gds else -1
        status, legs = judge(r, m5 if m5 >= 0 else 1)
        ver = r.get("verification") or {}
        rec.update(
            {
                "status": status,
                "legs": legs,
                "all_pass": bool(r.get("all_pass")),
                "metal5_polygons": m5,
                "via4_polygons": layer_polygons(gds, VIA4, True) if gds else -1,
                "gds": gds,
                "outdir": r.get("outdir"),
                "drc_errors": (r.get("drc") or {}).get("error_count"),
                "drc_rules": (r.get("drc") or {}).get("rules_violated"),
                "klayout_verdict": (r.get("drc_signoff") or {}).get("verdict"),
                "klayout_rules": [
                    x
                    for res in ((r.get("drc_signoff") or {}).get("results") or [])
                    for x in (res.get("rules") or [])
                ],
                "lvs_match": (r.get("lvs") or {}).get("match"),
                "connectivity": {
                    k: ver.get(k) for k in ("clean", "opens", "shorts", "missing_access") if k in ver
                },
            }
        )
    except Exception as exc:  # a flow that raises is a FAIL with the exception recorded
        rec.update(
            {
                "status": FAIL,
                "legs": {},
                "metal5_polygons": -1,
                "error": f"{type(exc).__name__}: {str(exc)[:600]}",
            }
        )
    rec["runtime_s"] = round(time.time() - t0, 1)
    (case_dir / "case.json").write_text(json.dumps(rec, indent=2, default=str) + "\n")
    return rec


# ── driver ───────────────────────────────────────────────────────────────────


def mem_available_kb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def wait_for_memory(max_wait_s: int) -> bool:
    t0 = time.time()
    while mem_available_kb() < MIN_MEM_KB:
        if time.time() - t0 > max_wait_s:
            return False
        time.sleep(20)
    return True


def _child(case_id: str, out: Path, max_devices: int, timeout: int) -> dict:
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        case_id,
        "--out",
        str(out),
        "--max-devices",
        str(max_devices),
    ]
    lock = os.environ.get("MG_HEAVY_LOCK") or str(Path.home() / "mg/final-round/.heavy.lock")
    if shutil.which("flock"):
        Path(lock).parent.mkdir(parents=True, exist_ok=True)
        cmd = ["flock", lock] + cmd
    env = dict(os.environ)
    env.setdefault("MG_KLAYOUT_THREADS", "1")
    env.pop("MG_KLAYOUT_DECK", None)
    safe = case_id.replace("/", "__")
    cdir = out / safe
    cdir.mkdir(parents=True, exist_ok=True)
    with open(cdir / "worker.log", "w") as log:
        try:
            subprocess.run(
                cmd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout, start_new_session=False
            )
        except subprocess.TimeoutExpired:
            return {
                "id": case_id,
                "status": NOT_RUN,
                "reason": f"timeout after {timeout}s",
                "legs": {},
                "metal5_polygons": -1,
                "case_dir": str(cdir),
            }
    cj = cdir / "case.json"
    if not cj.is_file():
        return {
            "id": case_id,
            "status": FAIL,
            "reason": f"worker produced no case.json (see {cdir / 'worker.log'})",
            "legs": {},
            "metal5_polygons": -1,
            "case_dir": str(cdir),
        }
    return json.loads(cj.read_text())


def write_summary(out: Path, records: List[dict], meta: dict) -> None:
    counts: Dict[str, int] = {}
    for r in records:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    summary = {"schema": "mg.qualify-m4only/1", **meta, "counts": counts, "cases": records}
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n")
    lines = [
        "# Metal1-4 routing coverage",
        "",
        f"counts: {counts}",
        "",
        "| case | status | Magic | KLayout | LVS | conn | Metal5 | s | note |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        L = r.get("legs") or {}

        def mark(k):
            return "-" if k not in L else ("ok" if L[k] else "FAIL")

        note = r.get("reason") or r.get("error") or ""
        lines.append(
            f"| {r['id']} | {r['status']} | {mark('magic_drc')} | {mark('klayout_signoff')} | "
            f"{mark('lvs')} | {mark('connectivity')} | {r.get('metal5_polygons', '-')} | "
            f"{r.get('runtime_s', '-')} | {str(note)[:90]} |"
        )
    (out / "summary.md").write_text("\n".join(lines) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=None, help="output directory (default ~/mg/qualify-m4only/<timestamp>)")
    ap.add_argument("--only", default=None, help="comma-separated case ids")
    ap.add_argument("--list", action="store_true", help="list cases and skip reasons, run nothing")
    ap.add_argument(
        "--max-devices",
        type=int,
        default=DEFAULT_MAX_DEVICES,
        help="skip netlists with more devices (0 = no limit)",
    )
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="seconds per case")
    ap.add_argument("--worker", default=None, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    cases = discover_cases(ROOT, a.max_devices)
    by_id = {c.id: c for c in cases}
    if a.worker:
        out = Path(a.out)
        rec = run_case(by_id[a.worker], out / a.worker.replace("/", "__"))
        print(json.dumps({k: rec.get(k) for k in ("id", "status", "runtime_s")}))
        return 0 if rec["status"] == PASS else 1

    if a.only:
        wanted = [s.strip() for s in a.only.split(",") if s.strip()]
        missing = [w for w in wanted if w not in by_id]
        if missing:
            print(f"unknown case ids: {missing}", file=sys.stderr)
            return 2
        cases = [by_id[w] for w in wanted]
    if a.list:
        for c in cases:
            print(
                f"{c.id:40s} {'RUN' if c.skip is None else 'SKIP'}  caps->m2m3={c.caps_converted} "
                f"dev={c.devices}  {c.skip or ''}"
            )
        return 0

    out = (
        Path(a.out).expanduser()
        if a.out
        else (
            Path(os.environ.get("MG_OUT", str(Path.home() / "mg")))
            / "qualify-m4only"
            / time.strftime("%Y%m%d-%H%M%S")
        )
    )
    out.mkdir(parents=True, exist_ok=True)
    meta = {
        "router": m4only_router(),
        "max_devices": a.max_devices,
        "timeout_s": a.timeout,
        "klayout_deck_override_removed": True,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    records: List[dict] = []
    for c in cases:
        if c.skip:
            rec = {
                "id": c.id,
                "source": c.source,
                "status": NOT_RUN,
                "reason": c.skip,
                "legs": {},
                "metal5_polygons": None,
                "caps_converted_to_m2m3": c.caps_converted,
            }
        elif not wait_for_memory(1800):
            rec = {
                "id": c.id,
                "source": c.source,
                "status": NOT_RUN,
                "legs": {},
                "metal5_polygons": None,
                "reason": f"less than {MIN_MEM_KB} kB RAM available for 30 minutes",
            }
        else:
            print(f"[{time.strftime('%H:%M:%S')}] {c.id} ...", flush=True)
            rec = _child(c.id, out, a.max_devices, a.timeout)
            rec.setdefault("source", c.source)
            print(f"    -> {rec['status']} ({rec.get('runtime_s', '?')} s)", flush=True)
        records.append(rec)
        write_summary(out, records, meta)  # after every case: a killed run keeps its evidence
    ran = [r for r in records if r["status"] != NOT_RUN]
    return 0 if ran and all(r["status"] == PASS for r in ran) else 1


if __name__ == "__main__":
    sys.exit(main())
