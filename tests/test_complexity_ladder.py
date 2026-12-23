"""Complexity ladder: where does this framework actually stop working?

Two things are measured here, and they answer different questions.

**Metrics** (always run, milliseconds) characterise every regression netlist:
device count, net count, max/avg net degree, matched groups, and how many
DISTINCT (W, L) pairs the design uses. That last column is the one that
matters, and it is the reason this file exists.

When the 12-MOS clocked comparator was found to fail, the obvious readings
were "too many devices" and "supply net too highly connected". Both are wrong,
and the numbers say so plainly: the 11-MOS StrongArm comparator has the SAME
maximum net degree -- 12 device terminals on vdd, 16 counting the power-rail
taps -- and it passed throughout. What separated them was device GEOMETRY.
Every one of the seven original reference designs used one or two distinct
(W, L) pairs; StrongArm used exactly one, eleven times. The clocked comparator
uses seven across twelve devices, which is what real analog sizing looks like.
Heterogeneous devices produce heterogeneous tap rings and row heights, and it
was that placement -- not the device count -- in which some body terminals
could find no legal via landing.

So no scalar threshold predicts failure, and a ladder that only grows device
count would have kept missing it. The ladder has to widen COVERAGE: more
topologies, more sizing diversity, more placements.

**Full verification** (standalone default, minutes) runs every rung through the real flow.

    python tests/test_complexity_ladder.py                 # full physical checks
    python tests/test_complexity_ladder.py --mode metrics  # structural checks only
    python tests/test_complexity_ladder.py --mode layout   # layout/connectivity only

MG_LADDER=metrics|layout|full is also supported. Pytest discovery retains the
fast structural default; explicitly set MG_LADDER=full to include the physical
ladder in a larger test invocation. Each physical design uses the MG CLI in an
isolated process; dependency diagnostics remain in its log, never suppressed.
PEX here means extraction, not post-layout simulation or tapeout qualification.

"""

import argparse
import json
import os
import subprocess
from datetime import datetime, timezone
from uuid import uuid4
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))

os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
os.environ.setdefault("PDK", "gf180mcuD")
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"],
                                              os.environ["PDK"]))

import fixtures                                                # noqa: E402

#: How many via drops power.py puts on each supply rail. Counted into the
#: effective degree because they are real terminals the router must reach.
RAIL_TAPS = 4

def parse_mode(value):
    value = value.lower()
    if value not in ("metrics", "layout", "full"):
        raise argparse.ArgumentTypeError("mode must be metrics, layout or full")
    return value


# Pytest imports must reject invalid configuration, never silently skip it.
# Standalone parsing below permits an explicit CLI mode to override the env.
MODE = parse_mode(os.environ.get("MG_LADDER", "metrics")) if __name__ != "__main__" else "metrics"


def complexity(name):
    """Structural metrics for one netlist. No layout, no PDK tools."""
    from mg.spice_parser import build_design_context, parse_netlist_with_pdk
    ctx = build_design_context(parse_netlist_with_pdk(fixtures.load(name)))
    degrees = {n: len(net.terminals) for n, net in ctx.nets.items()}
    supply = set(ctx.power_nets) | set(ctx.ground_nets)
    effective = {n: d + (RAIL_TAPS if n in supply else 0)
                 for n, d in degrees.items()}
    sizes = {(d.width, d.length) for d in ctx.devices.values() if d.is_mos}
    return {
        "name": name,
        "mos": sum(1 for d in ctx.devices.values() if d.is_mos),
        "devices": len(ctx.devices),
        "nets": len(ctx.nets),
        "max_degree": max(degrees.values()) if degrees else 0,
        "max_degree_with_rails": max(effective.values()) if effective else 0,
        "avg_degree": (sum(degrees.values()) / len(degrees)) if degrees else 0.0,
        "groups": len(ctx.matching_groups),
        "size_diversity": len(sizes),
    }


_RUN_WORKSPACE = None


def _workspace():
    global _RUN_WORKSPACE
    if _RUN_WORKSPACE is None:
        from mg.output_paths import output_root
        base = Path(os.environ.get("MG_TEST_OUTPUT") or output_root() / "ladder")
        run = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6]
        _RUN_WORKSPACE = base / run
        _RUN_WORKSPACE.mkdir(parents=True, exist_ok=False)
    return _RUN_WORKSPACE


def run_layout(name, with_checks):
    """Run the supported CLI; preserve its result and exact verification artifacts."""
    t0 = time.perf_counter()
    args = {"netlist": str(Path(fixtures.path(name)).relative_to(REPO)),
            "pdk": "gf180mcuD", "verify": with_checks, "wait_s": 1800}
    command = [str(REPO / "scripts/mg"), "layout", "generate",
               "--args-json", json.dumps(args)]
    environment = dict(os.environ, MG_PYTHON=sys.executable)
    environment.setdefault("PYTHONWARNINGS", "default")  # retain dependency diagnostics in worker logs
    result_path = _workspace() / f"{name}.json"
    returncode = None
    try:
        process = subprocess.run(command, cwd=REPO, env=environment,
                                 capture_output=True, text=True, timeout=1860)
        returncode = process.returncode
        (_workspace() / f"{name}.cli.log").write_text(process.stderr)
        (_workspace() / f"{name}.cli.stdout.txt").write_text(process.stdout)
        envelope = json.loads(process.stdout)
        result_path.write_text(json.dumps(envelope, indent=2) + "\n")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        envelope = {"status": "FAIL", "summary": str(exc), "metrics": {}, "artifacts": {}}
        result_path.write_text(json.dumps(envelope, indent=2) + "\n")
    metrics = envelope.get("metrics") or {}
    artifacts = envelope.get("artifacts") or {}
    unified = metrics.get("routing_style") == "unified"
    if unified:
        metrics, artifacts = _unified_result(metrics, artifacts)
    required = ("gds", "lvs_report", "pex_spice", "drc_summary") if with_checks else ("gds",)
    ready = all(artifacts.get(key) and (REPO / artifacts[key]).is_file()
                and (REPO / artifacts[key]).stat().st_size > 0 for key in required)
    engine_checks = False
    if with_checks and artifacts.get("drc_summary"):
        try:
            report = json.loads((REPO / artifacts["drc_summary"]).read_text())
            report = report["drc_signoff"] if unified else report
            engines = {r["engine"]: r for r in report.get("results", [])}
            engine_checks = report.get("verdict") == "PASS" and all(
                engine in engines and engines[engine].get("status") == "CLEAN"
                and engines[engine].get("violations") == 0 for engine in ("magic", "klayout"))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            engine_checks = False
    return {
        "name": name, "seconds": time.perf_counter() - t0,
        "returncode": returncode, "engine_checks": engine_checks,
        "status": envelope.get("status", "FAIL"), "internal": metrics.get("internal_clean", False),
        "routed": metrics.get("routed_nets"), "total": metrics.get("total_nets"),
        "drc": "CLEAN" if metrics.get("drc_magic") == "DRC: CLEAN" else "NOT RUN" if not with_checks else "FAIL",
        "signoff": metrics.get("drc_signoff", "NOT RUN"),
        "lvs": "MATCH" if metrics.get("lvs_match") else "NOT RUN" if not with_checks else "MISMATCH",
        "pex": metrics.get("pex", False), "all_pass": metrics.get("all_pass", False),
        "artifacts_ready": ready, "artifacts": artifacts,
        "result": str(result_path.relative_to(REPO)) if result_path.is_relative_to(REPO) else str(result_path),
        "summary": envelope.get("summary", "No result"),
    }


def _unified_result(metrics, artifacts):
    """Unified layouts (used for biased bodies) keep all checks in one report."""
    clean = metrics.get("internal") is True
    metrics = dict(metrics, internal_clean=clean, total_nets=metrics.get("nets"),
                   routed_nets=metrics.get("nets") if clean else None,
                   drc_magic="DRC: CLEAN" if metrics.get("drc") is True else "DRC: FAIL",
                   lvs_match=metrics.get("lvs") is True)
    report = artifacts.get("report")
    return metrics, dict(artifacts, lvs_report=report, drc_summary=report, pex_spice=artifacts.get("pex"))


def acceptance_failures(row, full):
    failures = []
    if row.get("status") not in ("PASS", "PARTIAL"):
        failures.append("layout command did not complete successfully")
    if not row.get("internal"):
        failures.append("internal connectivity/access checks did not pass")
    if not isinstance(row.get("total"), int) or row["total"] <= 0 or row.get("routed") != row["total"]:
        failures.append("not every net was routed")
    if not row.get("artifacts_ready"):
        failures.append("required verification artifact is missing or empty")
    if full:
        if row.get("returncode", 0) != 0:
            failures.append("MG CLI returned a nonzero exit code")
        if not row.get("engine_checks", True):
            failures.append("required DRC engine reports are missing, failed or nonzero")
        if row.get("status") != "PASS" or not row.get("all_pass"):
            failures.append("checked pipeline did not report PASS")
        if row.get("drc") != "CLEAN":
            failures.append("Magic DRC did not pass")
        if row.get("signoff") != "PASS":
            failures.append("dual-engine DRC sign-off did not pass")
        if row.get("lvs") != "MATCH":
            failures.append("LVS did not match")
        if not row.get("pex"):
            failures.append("PEX extraction did not pass")
    return failures


def cli_args(argv=None):
    parser = argparse.ArgumentParser(description="MG circuit complexity ladder (standalone default: full verification)")
    parser.add_argument("--mode", type=parse_mode, default=os.environ.get("MG_LADDER", "full"),
                        help="metrics: structural only; layout: internal checks; full: DRC/LVS/PEX")
    return parser.parse_known_args(argv)


def evaluate_design(name, full):
    """Always preserve a failed row, even when a checker raises unexpectedly."""
    start = time.perf_counter()
    c = {"name": name}
    try:
        c = complexity(name)
        r = run_layout(name, with_checks=full)
        r["failures"] = acceptance_failures(r, full)
    except Exception as exc:
        r = {"name": name, "status": "FAIL", "summary": f"{type(exc).__name__}: {exc}",
             "failures": [f"unexpected fixture/checker failure: {exc}"],
             "internal": False, "drc": "NOT RUN", "signoff": "NOT RUN",
             "lvs": "NOT RUN", "pex": False, "seconds": time.perf_counter() - start,
             "result": "See ladder summary for this exception"}
    return c, r


def summarize(rows, expected, mode):
    actual = [r["name"] for _, r in rows]
    missing = sorted(set(expected) - set(actual))
    complete = len(actual) == len(expected) and set(actual) == set(expected)
    return {
        "schema": "mg.complexity-ladder/1", "mode": mode,
        "status": "PASS" if rows and complete and all(not r["failures"] for _, r in rows) else "FAIL",
        "expected_designs": list(expected), "missing_designs": missing,
        "checks": "internal connectivity, Magic/KLayout DRC, LVS, PEX extraction" if mode == "full" else "layout and internal connectivity only",
        "post_layout_simulation": "NOT RUN",
        "rows": [dict(metrics=c, **r) for c, r in rows],
    }


class TestComplexityMetrics(unittest.TestCase):
    """Always-on: characterise every netlist and print the ladder."""

    def test_ladder_is_ordered_and_printed(self):
        rows = sorted((complexity(n) for n in fixtures.names()),
                      key=lambda r: (r["mos"], r["max_degree_with_rails"]))
        print(f"\n  {'design':18s} {'MOS':>4s} {'nets':>5s} {'maxdeg':>7s} "
              f"{'+rails':>7s} {'avgdeg':>7s} {'groups':>7s} {'sizes':>6s}")
        print("  " + "-" * 66)
        for r in rows:
            print(f"  {r['name']:18s} {r['mos']:4d} {r['nets']:5d} "
                  f"{r['max_degree']:7d} {r['max_degree_with_rails']:7d} "
                  f"{r['avg_degree']:7.2f} {r['groups']:7d} "
                  f"{r['size_diversity']:6d}")
        self.assertGreaterEqual(len(rows), 8)
        for r in rows:
            with self.subTest(design=r["name"]):
                self.assertGreater(r["nets"], 0)
                self.assertGreaterEqual(r["max_degree_with_rails"], r["max_degree"])

    def test_the_ladder_covers_more_than_one_device_geometry(self):
        """The suite must contain a design with heterogeneous sizing.

        This is the coverage gap that let the comparator through: with every
        design built from one or two (W, L) pairs, no test ever produced the
        kind of irregular floorplan in which a terminal loses its via landing.
        If this assertion ever fails, the ladder has drifted back to uniform
        arrays and stopped covering the case it exists for.
        """
        diversity = {n: complexity(n)["size_diversity"] for n in fixtures.names()}
        best = max(diversity.values())
        self.assertGreaterEqual(
            best, 4,
            "no regression netlist uses 4+ distinct (W, L) pairs; the ladder "
            f"has lost its heterogeneous-sizing coverage. Have: {diversity}")

    def test_device_count_alone_does_not_order_difficulty(self):
        """Guard the finding itself, so nobody re-derives 'too many devices'.

        strongarm (11 MOS) and cmp_2stage_clk (12 MOS) have the same maximum
        net degree. If a future change makes them differ, the explanation in
        this file's docstring needs revisiting rather than quietly rotting.
        """
        sa, cmp_ = complexity("strongarm"), complexity("cmp_2stage_clk")
        self.assertEqual(sa["max_degree"], cmp_["max_degree"])
        self.assertLess(sa["size_diversity"], cmp_["size_diversity"])


class TestLadderLayout(unittest.TestCase):
    """Standalone full verification; explicitly opt in during pytest discovery."""

    @classmethod
    def setUpClass(cls):
        if MODE not in ("layout", "full"):
            raise unittest.SkipTest("structural-only mode; use --mode full for DRC/LVS/PEX")
        cls.rows = []
        cls.expected = sorted(fixtures.names(), key=lambda n: complexity(n)["mos"])
        print(f"\nPhysical mode: {MODE}; reports: {_workspace()}", flush=True)

    @classmethod
    def tearDownClass(cls):
        result = summarize(cls.rows, cls.expected, MODE)
        rows = result["rows"]
        path = _workspace() / "summary.json"
        path.write_text(json.dumps(result, indent=2) + "\n")
        print(f"\nLadder {result['status']}: {len(rows)} designs. Summary: {path}", flush=True)
        print("PEX is extraction only; electrical specifications are not evaluated.", flush=True)

    def test_every_rung_lays_out_with_clean_internal_connectivity(self):
        full = MODE == "full"
        for name in type(self).expected:
            with self.subTest(design=name):
                print(f"  {name}: running...", flush=True)
                c, r = evaluate_design(name, full)
                type(self).rows.append((c, r))
                print(f"  {name}: {'FAIL' if r['failures'] else 'PASS'} | "
                      f"Magic {r['drc']} | sign-off {r['signoff']} | LVS {r['lvs']} | "
                      f"PEX {'PASS' if r['pex'] else 'NOT RUN'} | {r['seconds']:.1f}s", flush=True)
                self.assertFalse(r["failures"], f"{name}: {'; '.join(r['failures'])}\n"
                                 f"{r['summary']}\nEvidence: {r['result']}")


if __name__ == "__main__":
    options, unittest_args = cli_args()
    MODE = options.mode
    print(f"Complexity ladder mode: {MODE}", flush=True)
    if MODE == "metrics":
        print("DRC, LVS and PEX: NOT RUN (structural metrics only).", flush=True)
    unittest.main(argv=[sys.argv[0], *unittest_args], verbosity=2)
