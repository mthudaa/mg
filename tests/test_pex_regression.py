"""A real PEX feedback loop, measured on real artifacts.

Uses the current inverter fixture biased at its own trip point, where it is a
genuine small-signal amplifier. Layout parasitics cost it roughly 60% of its
bandwidth while leaving DC gain untouched — capacitive loading, which is
exactly the degradation the PEX-aware loop exists to respond to.

Nothing here is a made-up specification. The targets are chosen from the
measured pre-layout and post-layout values so that one of them genuinely
straddles the layout boundary: it passes before layout and fails after. That
is what forces the second optimization loop to run.

An explicit MG_PEX_REGRESSION_DIR selects an existing verified artifact pair.
Otherwise generate and verify the current fixture once for this test class.
Skip only when required native tools/PDK are unavailable, never because an
arbitrary historical output directory is missing.
"""

import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg.flow import (DesignFlow, DesignPoint, FlowConfig, FlowHooks,   # noqa: E402
                      LayoutResult, Outcome, Failure, Stage)
from mg.specs import Spec, evaluate_specs, compare_degradation        # noqa: E402
from mg.flow_runtime import measure_ac_metrics                        # noqa: E402

CELL = "inverter"
SUPPLIES = {"vdd": 3.3, "vss": 0.0}


def _evidence_dir(prefix):
    from mg.output_paths import output_root
    root = output_root() / "qualification" / "pex"
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))


def _generate_fixture():
    """Exercise the public checked flow and retain its fresh sign-off evidence."""
    root = _evidence_dir("inverter-layout-")
    proc = subprocess.run(
        [str(REPO / "scripts" / "mg"), "layout", "generate",
         "tests/netlists/inverter.spice", "--pdk", "gf180mcuD", "--wait-s", "180"],
        cwd=REPO, env={**os.environ, "MG_OUT": str(root)},
        capture_output=True, text=True, timeout=210)
    result = json.loads(proc.stdout)
    (root / "layout-result.json").write_text(json.dumps(result, indent=2))
    if proc.returncode or result["status"] != "PASS":
        raise AssertionError(f"fresh inverter physical verification failed: {result['summary']}; "
                             f"evidence: {root}")
    artifacts = result["artifacts"]
    return tuple(REPO / artifacts[key] for key in ("sch_spice", "pex_spice"))


def _regression_artifacts(override=None, generate=None):
    directory = os.environ.get("MG_PEX_REGRESSION_DIR", "") if override is None else override
    if directory:
        pair = tuple(Path(directory) / f"{CELL}{suffix}" for suffix in (".spice", ".pex.spice"))
    else:
        pair = (generate or _generate_fixture)()
    for path in pair:
        if not path.is_file():
            raise FileNotFoundError(f"required PEX regression artifact missing: {path}")
    return pair


def _require_native_tools(generating):
    proc = subprocess.run([str(REPO / "scripts" / "mg"), "doctor"],
                          cwd=REPO, capture_output=True, text=True, timeout=30)
    metrics = json.loads(proc.stdout)["metrics"]
    if not metrics["pdks"]["gf180mcuD"]["installed"] or not metrics["tools"]["ngspice"]["ok"]:
        raise unittest.SkipTest("native gf180mcuD models and ngspice are required")
    if generating:
        required = ("layout", "drc_magic", "drc_klayout", "lvs", "pex")
        missing = [stage for stage in required if not metrics["stages"].get(stage)]
        if missing:
            raise unittest.SkipTest("native checked inverter generation unavailable: " + ", ".join(missing))


def _trip_point(netlist, workdir="outputs/sim"):
    """The self-bias point: where the inverter has its maximum small-signal gain."""
    from mg.analysis import Testbench
    tb = Testbench(netlist, CELL, supplies=SUPPLIES, pdk="gf180mcuD", workdir=str(workdir))
    tb.sources = {"in": "DC 0"}
    d = tb.dc("in", 0, 3.3, 0.02)
    vin, vout = d.x, d.get("out")
    i = max(range(1, len(vin) - 1),
            key=lambda k: abs((vout[k + 1] - vout[k - 1]) /
                              (vin[k + 1] - vin[k - 1])))
    return vin[i]


class TestRealPEXDegradation(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        override = os.environ.get("MG_PEX_REGRESSION_DIR", "")
        if override:
            cls.sch_path, cls.pex_path = _regression_artifacts(override)
        _require_native_tools(generating=not override)
        if not override:
            cls.sch_path, cls.pex_path = _regression_artifacts(override="")
        evidence = _evidence_dir("inverter-measure-")
        sch = cls.sch_path.read_text()
        cls.bias = _trip_point(sch, workdir=evidence / "bias")
        kw = dict(out_node="out", in_node="in", supplies=SUPPLIES,
                  bias={"in": f"DC {cls.bias:.4f}"})
        cls.pre = measure_ac_metrics(sch, CELL, workdir=str(evidence / "pre"), **kw)
        cls.post = measure_ac_metrics(cls.pex_path.read_text(), CELL, workdir=str(evidence / "post"), **kw)
        (evidence / "metrics.json").write_text(json.dumps({
            "schematic": str(cls.sch_path.relative_to(REPO)) if cls.sch_path.is_relative_to(REPO) else str(cls.sch_path),
            "pex": str(cls.pex_path.relative_to(REPO)) if cls.pex_path.is_relative_to(REPO) else str(cls.pex_path),
            "bias_v": cls.bias, "pre": cls.pre, "post": cls.post}, indent=2))

    def test_both_netlists_simulate(self):
        self.assertIn("gain_db", self.pre, "pre-layout simulation produced nothing")
        self.assertIn("gain_db", self.post, "PEX simulation produced nothing")

    def test_parasitics_cost_bandwidth_but_not_dc_gain(self):
        """The signature of capacitive loading, confirmed on real extraction."""
        self.assertAlmostEqual(self.pre["gain_db"], self.post["gain_db"], delta=1.0,
                               msg="DC gain should be nearly unchanged by parasitic C")
        self.assertLess(self.post["bw_hz"], self.pre["bw_hz"] * 0.9,
                        "extraction produced no measurable bandwidth loss — "
                        "is the PEX netlist actually parasitic-annotated?")

    def test_degradation_analysis_identifies_bandwidth_as_the_problem(self):
        specs = [Spec("gain_db", ">=", 30.0, " dB"),
                 Spec("bw_hz", ">=", 100e6, " Hz")]
        pre = evaluate_specs(self.pre, specs, "pre_layout")
        post = evaluate_specs(self.post, specs, "pex")

        self.assertTrue(pre.passed, "the target should pass BEFORE layout")
        self.assertFalse(post.passed, "the target should fail AFTER extraction")

        deg = compare_degradation(pre, post, specs)
        worst = deg[0]
        self.assertEqual(worst.name, "bw_hz")
        self.assertTrue(worst.worsened)
        self.assertLess(worst.delta_pct, -10.0)

    def test_flow_enters_pex_optimization_on_a_real_spec_miss(self):
        """The end-to-end behaviour: a real PEX miss must start loop B.

        Layout regeneration is stubbed with the measured values so the test
        stays deterministic and quick; the measurements driving it are real.
        """
        specs = [Spec("gain_db", ">=", 30.0, " dB"),
                 Spec("bw_hz", ">=", 100e6, " Hz")]
        tuned = []
        attempts = {"n": 0}

        def simulate_pex(design, layout):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return self.post                       # measured, fails bw
            # after widening the critical net, model the recovered bandwidth
            better = dict(self.post)
            better["bw_hz"] = self.pre["bw_hz"] * 0.95
            return better

        def tune_post(design, report, degradation):
            tuned.append([d.name for d in degradation if d.worsened])
            return design.evolve(layout={"critical_net_width": 0.5})

        hooks = FlowHooks(
            simulate_pre=lambda d: self.pre,
            build_layout=lambda d: LayoutResult(
                ok=True, drc=Outcome.PASS, lvs=Outcome.PASS,
                pex_extraction=Outcome.PASS, pex_netlist=str(self.pex_path)),
            simulate_pex=simulate_pex, tune_post=tune_post)

        res = DesignFlow(hooks, FlowConfig(specs=specs, verbosity=0)).run(
            DesignPoint(cell=CELL, netlist=self.sch_path.read_text()))

        self.assertEqual(res.status, Outcome.PASS)
        self.assertEqual(res.stage, Stage.COMPLETE)
        self.assertEqual(len(res.pex), 2, "the PEX loop did not iterate")
        self.assertFalse(res.pex[0].spec_pass)
        self.assertTrue(res.pex[1].spec_pass)
        self.assertTrue(tuned and "bw_hz" in tuned[0],
                        "the tuner was not told which metric degraded")


class ArtifactSelectionTests(unittest.TestCase):
    """A missing historical output directory must never suppress the test."""

    def test_explicit_directory_selects_its_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            pair = tuple(Path(tmp) / f"inverter{suffix}" for suffix in (".spice", ".pex.spice"))
            for path in pair:
                path.write_text("* test artifact\n")
            self.assertEqual(_regression_artifacts(override=tmp), pair)

    def test_missing_explicit_artifact_fails_instead_of_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(FileNotFoundError, "inverter.spice"):
                _regression_artifacts(override=tmp)

    def test_no_override_generates_current_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            pair = tuple(Path(tmp) / f"inverter{suffix}" for suffix in (".spice", ".pex.spice"))
            for path in pair:
                path.write_text("* freshly generated test artifact\n")
            calls = []
            def generate():
                calls.append("generated")
                return pair
            self.assertEqual(_regression_artifacts(override="", generate=generate), pair)
            self.assertEqual(calls, ["generated"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
