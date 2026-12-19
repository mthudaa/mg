"""SPICE-driven optimization and sign-off regressions."""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg.full_auto import run_full_auto, AutoStatus, FullAutoConfig, SignoffGate
from mg.flow import FlowHooks, LayoutResult, Failure, Outcome
from mg.specs import Spec

SOURCE = (REPO / "tests/netlists/ota_5t.spice").read_text()
SPECS = [Spec("gain_db", ">=", 30.), Spec("bw_hz", ">=", 100e6)]

GOOD = {"gain_db": 40.0, "bw_hz": 150e6}
BAD = {"gain_db": 40.0, "bw_hz": 60e6}


def _layout(ok=True, drc="PASS", lvs="PASS", pex="PASS", gds=None, pexnet=None,
            failure=Failure.NONE, message="", drc_signoff="PASS"):
    """A layout result, including the dual-engine DRC verdict.

    The sign-off gate requires a reconciled Magic+KLayout verdict; a layout
    without one reports NOT RUN and correctly fails the gate. Fixtures must
    therefore model it explicitly rather than leaving it absent.
    """
    raw = {}
    if drc_signoff is not None:
        raw["drc_signoff"] = {"verdict": drc_signoff,
                              "reason": "fixture", "results": []}
    return LayoutResult(ok=ok, drc=drc, lvs=lvs, pex_extraction=pex,
                        gds_path=gds, pex_netlist=pexnet,
                        failure=failure, message=message, raw=raw)


def _files(td):
    gds = Path(td) / "d.gds"; gds.write_bytes(b"gds")
    pex = Path(td) / "d.pex.spice"; pex.write_text(".subckt d a b\n.ends\n")
    return str(gds), str(pex)


def _cfg(td, **kw):
    kw.setdefault("outdir", td)
    kw.setdefault("verbosity", 0)
    return FullAutoConfig(**kw)


class TestStructuredInputs(unittest.TestCase):
    def test_invalid_inputs_never_invoke_tools(self):
        hooks = FlowHooks(simulate_pre=self.fail, simulate_pex=self.fail, build_layout=self.fail)
        for netlist, specs in [("Design an OTA", SPECS), (SOURCE, []), (SOURCE, "gain >= 30")]:
            with self.assertRaises(ValueError):
                run_full_auto(hooks, netlist=netlist, specs=specs)
        with self.assertRaises(ValueError):
            run_full_auto(hooks, cell="wrong", netlist=SOURCE, specs=SPECS)
        with self.assertRaises(TypeError):
            run_full_auto("Design an OTA", hooks, netlist=SOURCE, specs=SPECS)

    def test_model_and_agent_apis_are_absent(self):
        import mg
        import mg.full_auto as auto
        for name in ("mg.llm", "mg.reviewers"):
            self.assertIsNone(importlib.util.find_spec(name))
        for name in ("generate_netlist_from_prompt", "llm_to_gds", "llm_to_gds_with_manifest"):
            self.assertNotIn(name, mg.__all__)
            self.assertFalse(hasattr(mg, name))
        self.assertFalse(hasattr(auto, "parse_request"))
        with self.assertRaises(TypeError):
            FullAutoConfig(reviewers=["external"])

    def test_retired_adapters_are_absent(self):
        for root in (".ai", ".agents", ".opencode", ".claude", "plugins/mbg-analog"):
            for skill in ("mbg-full-auto", "mbg-reviewers"):
                self.assertFalse((REPO / root / "skills" / skill / "SKILL.md").exists())
            for folder in ("commands", "workflows"):
                for command in ("mbg-full-auto.md", "mbg-partial-automate.md"):
                    self.assertFalse((REPO / root / folder / command).exists())

    def test_no_model_exports_in_pipeline(self):
        from mg import pipeline
        for name in ("_load_api_key", "generate_netlist_from_prompt", "llm_to_gds",
                     "llm_to_gds_with_manifest"):
            self.assertFalse(hasattr(pipeline, name))


class Test1_Success(unittest.TestCase):

    def test_full_auto_reaches_tapeout_ready(self):
        with tempfile.TemporaryDirectory() as td:
            gds, pex = _files(td)
            hooks = FlowHooks(simulate_pre=lambda d: GOOD,
                              build_layout=lambda d: _layout(gds=gds, pexnet=pex),
                              simulate_pex=lambda d, l: GOOD)
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=_cfg(td))

            self.assertEqual(res.status, AutoStatus.SUCCESS)
            self.assertTrue(res.tapeout_ready)
            self.assertTrue(res.signoff.passed)
            self.assertEqual(res.signoff.failures, [])
            # deliverables really were collected
            self.assertIn("gds", res.package)
            self.assertIn("pex_spice", res.package)
            self.assertTrue(os.path.isfile(res.package["gds"]))
            # and the report exists and names the status
            self.assertTrue(os.path.isfile(res.report_path))
            body = Path(res.report_path).read_text()
            self.assertIn("SUCCESS", body)
            self.assertIn("Sign-Off Gate", body)


class Test2_MeasuredRecovery(unittest.TestCase):

    def test_pex_failure_triggers_a_passing_revision(self):
        with tempfile.TemporaryDirectory() as td:
            gds, pex = _files(td)
            runs = {"n": 0}

            def simulate_pex(d, l):
                runs["n"] += 1
                return BAD if runs["n"] == 1 else GOOD

            hooks = FlowHooks(
                simulate_pre=lambda d: GOOD,
                build_layout=lambda d: _layout(gds=gds, pexnet=pex),
                simulate_pex=simulate_pex,
                tune_post=lambda d, r, deg: d.evolve(note="tuned"))
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=_cfg(td))

            self.assertEqual(res.status, AutoStatus.SUCCESS)
            self.assertEqual(len(res.flow.pex), 2)
            self.assertFalse(res.flow.pex[0].spec_pass)
            self.assertTrue(res.flow.pex[1].spec_pass)

            self.assertNotIn("reviews", res.as_dict())
            self.assertFalse((Path(td) / "review_history.json").exists())


class Test3_NonConvergence(unittest.TestCase):

    def test_repeated_failure_ends_bounded_with_a_failure_report(self):
        with tempfile.TemporaryDirectory() as td:
            gds, pex = _files(td)
            hooks = FlowHooks(
                simulate_pre=lambda d: GOOD,
                build_layout=lambda d: _layout(gds=gds, pexnet=pex),
                simulate_pex=lambda d, l: BAD,
                tune_post=lambda d, r, deg: d.evolve(note="t"))
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS,
                                config=_cfg(td, max_pex_iterations=3,
                                            patience=99))

            self.assertEqual(res.status, AutoStatus.NOT_CONVERGED)
            self.assertFalse(res.tapeout_ready)
            self.assertEqual(len(res.flow.pex), 3, "iteration bound ignored")
            # best design retained
            self.assertIsNotNone(res.flow.best_pex_iteration)
            # a non-convergence report, not a design report
            body = Path(res.report_path).read_text()
            self.assertIn("Non-Convergence Report", body)
            self.assertIn("What to do next", body)
            self.assertIn("NOT_CONVERGED", body)


class Test4_ToolFailure(unittest.TestCase):

    def test_a_tool_crash_never_yields_tapeout_ready(self):
        with tempfile.TemporaryDirectory() as td:
            def simulate_pex(d, l):
                raise RuntimeError("ngspice segfaulted")

            hooks = FlowHooks(simulate_pre=lambda d: GOOD,
                              build_layout=lambda d: _layout(),
                              simulate_pex=simulate_pex,
                              tune_post=lambda d, r, deg: d)
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=_cfg(td))

            self.assertEqual(res.status, AutoStatus.TOOL_FAILURE)
            self.assertFalse(res.tapeout_ready)
            self.assertEqual(res.package, {})
            self.assertIn("ngspice", res.message)

    def test_verification_failure_is_not_reported_as_success(self):
        with tempfile.TemporaryDirectory() as td:
            hooks = FlowHooks(
                simulate_pre=lambda d: GOOD,
                build_layout=lambda d: _layout(
                    ok=False, drc="FAIL", lvs=Outcome.SKIP, pex=Outcome.SKIP,
                    failure=Failure.VERIFICATION_FAILURE, message="12 DRC errors"),
                simulate_pex=lambda d, l: GOOD)
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=_cfg(td))
            self.assertEqual(res.status, AutoStatus.VERIFICATION_FAILURE)
            self.assertFalse(res.tapeout_ready)


class Test5_PhysicalEvidence(unittest.TestCase):

    def test_a_missing_dual_drc_verdict_blocks_tapeout(self):
        """Magic alone is no longer a sign-off."""
        with tempfile.TemporaryDirectory() as td:
            gds, pex = _files(td)
            hooks = FlowHooks(
                simulate_pre=lambda d: GOOD,
                build_layout=lambda d: _layout(gds=gds, pexnet=pex,
                                               drc_signoff=None),
                simulate_pex=lambda d, l: GOOD)
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=_cfg(td))
            gate = {c["condition"]: c["status"] for c in res.signoff.conditions}
            self.assertEqual(gate["DRC sign-off (Magic + KLayout)"], "NOT RUN")
            self.assertNotEqual(res.status, AutoStatus.SUCCESS)

    def test_a_failing_dual_drc_verdict_blocks_tapeout(self):
        with tempfile.TemporaryDirectory() as td:
            gds, pex = _files(td)
            for verdict in ("FAIL", "DRC_DISAGREEMENT", "ERROR",
                            "CONFIGURATION_FAILURE"):
                with self.subTest(verdict=verdict):
                    hooks = FlowHooks(
                        simulate_pre=lambda d: GOOD,
                        build_layout=lambda d, v=verdict: _layout(
                            gds=gds, pexnet=pex, drc_signoff=v),
                        simulate_pex=lambda d, l: GOOD)
                    res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=_cfg(td))
                    self.assertNotEqual(res.status, AutoStatus.SUCCESS,
                                        f"{verdict} must not be tapeout-ready")

    def test_an_unrun_analysis_is_never_counted_as_passed(self):
        with tempfile.TemporaryDirectory() as td:
            gds, pex = _files(td)
            hooks = FlowHooks(simulate_pre=lambda d: GOOD,
                              build_layout=lambda d: _layout(gds=gds, pexnet=pex),
                              simulate_pex=lambda d, l: GOOD)
            # ask for corners we do not actually simulate
            cfg = _cfg(td, gate=SignoffGate(require_corners=True,
                                            require_monte_carlo=True))
            res = run_full_auto(hooks, netlist=SOURCE, specs=SPECS, config=cfg)

            gate = {c["condition"]: c["status"] for c in res.signoff.conditions}
            self.assertEqual(gate["PVT corners"], "NOT RUN")
            self.assertEqual(gate["Monte Carlo / mismatch"], "NOT RUN")
            self.assertFalse(res.signoff.passed)
            self.assertNotEqual(res.status, AutoStatus.SUCCESS)
