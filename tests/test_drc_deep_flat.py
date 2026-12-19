"""KLayout foundry sign-off: a deep FAIL is re-run flat and the flat run decides.
The foundry runner is mocked; no EDA tool is run."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from mg import drc  # noqa: E402
from mg.drc import DRCResult, DRCStatus, KLayoutDRC  # noqa: E402

INFO = SimpleNamespace(version_string="0.30.10", path="/x/klayout")
DEEP = {"DF.6_MV": 9, "PL.5a_MV": 12, "PL.5b_MV": 6}


_TMP = tempfile.mkdtemp(prefix="deepflat_")


def _lyrdb(name, markers):
    """markers: [(rule, cell)] -> path of a KLayout RDB with top cell ``top``."""
    items = "".join(
        f"<item><category>'{r}'</category><cell>{c}</cell>"
        f"<values><value>box: (1,1;2,2)</value></values></item>" for r, c in markers)
    path = os.path.join(_TMP, name)
    with open(path, "w") as f:
        f.write("<?xml version='1.0'?><report-database><top-cell>top</top-cell>"
                f"<categories/><items>{items}</items></report-database>")
    return path


def _std_markers(rules=None):
    """Deep markers for DEEP: every one in a foundry standard cell."""
    return [(r, "gf180mcu_fd_sc_mcu7t5v0__dffq_1")
            for r, n in (rules or DEEP).items() for _ in range(n)]


def _fake(plan, deep_markers=None):
    """plan: {mode: (status, rules, message)}; records the modes it was run in."""
    modes = []
    deep_markers = _std_markers() if deep_markers is None else deep_markers

    def run(self, res, runner, info, variant, gds, cell, workdir, timeout, mode="deep"):
        modes.append(mode)
        status, rules, msg = plan[mode]
        res.status, res.rules, res.message = status, dict(rules), msg
        res.violations = sum(rules.values()) if status in (
            DRCStatus.FAIL, DRCStatus.CLEAN) else -1
        res.report_path = (_lyrdb("deep.lyrdb", deep_markers) if mode == "deep"
                           else f"/r/{mode}.lyrdb")
        res.raw["reports"] = [res.report_path]
        res.log_path = f"/r/{mode}.log"
        return res
    return run, modes


def _signoff(plan, deep_markers=None):
    run, modes = _fake(plan, deep_markers)
    res = DRCResult(engine="klayout", gds_path="/g.gds", gds_sha256="abc",
                    tool_version="0.30.10",
                    deck_config={"variant": "D", "modes": ["deep"]})
    with mock.patch.object(KLayoutDRC, "_run_foundry", run):
        out = KLayoutDRC()._run_foundry_signoff(res, "/runner", INFO, "D", "/g.gds",
                                                "top", "/w", None)
    return out, modes


class DeepFlat(unittest.TestCase):
    def test_deep_only_markers_pass_with_a_discrepancy(self):
        r, modes = _signoff({"deep": (DRCStatus.FAIL, DEEP, ""),
                             "flat": (DRCStatus.CLEAN, {}, "")})
        self.assertEqual(modes, ["deep", "flat"])
        self.assertEqual(r.status, DRCStatus.CLEAN)
        self.assertEqual(r.violations, 0)
        self.assertEqual(r.rules, {})
        dd = r.raw["deep_discrepancy"]
        self.assertEqual(set(dd["rules"]), set(DEEP))
        self.assertEqual((dd["rules"]["PL.5a_MV"]["deep"], dd["rules"]["PL.5a_MV"]["flat"]), (12, 0))
        self.assertTrue(dd["deep_report"].endswith("deep.lyrdb"))
        self.assertEqual(dd["verdict_kept"], "flat")
        self.assertEqual(dd["rules"]["PL.5a_MV"]["foundry_cells"],
                         {"gf180mcu_fd_sc_mcu7t5v0__dffq_1": 12})
        self.assertEqual(r.raw["run_modes"], ["deep", "flat"])
        self.assertEqual(r.deck_config["modes"], ["deep", "flat"])
        self.assertEqual(r.deck_config["klayout_version"], "0.30.10")
        self.assertEqual(r.as_dict()["reports"], ["/r/flat.lyrdb"])   # not the deep markers
        self.assertEqual(r.as_dict()["run_modes"], ["deep", "flat"])

    def test_deep_only_in_top_cell_keeps_the_fail(self):
        r, modes = _signoff({"deep": (DRCStatus.FAIL, {"DF.6_MV": 2}, ""),
                             "flat": (DRCStatus.CLEAN, {}, "")},
                            [("DF.6_MV", "top"), ("DF.6_MV", "top")])
        self.assertEqual(modes, ["deep", "flat"])
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertEqual(r.violations, 2)
        dd = r.raw["deep_discrepancy"]
        self.assertEqual(dd["verdict_kept"], "deep")
        self.assertEqual(dd["rules"]["DF.6_MV"]["designer_cells"], {"top": 2})
        self.assertIn("top", r.message)
        from mg.agent.envelope import Result
        from mg.agent.handlers.verify import add_deep_discrepancy
        res = Result(tool="verify.drc")
        add_deep_discrepancy(res, {"results": [r.as_dict()]})
        (issue,) = res.issues
        self.assertEqual(issue["severity"], "error")
        self.assertIn("designer cells", issue["message"])
        self.assertNotIn("foundry standard", issue["hint"])

    def test_deep_only_in_other_designer_cell_keeps_the_fail(self):
        r, _ = _signoff({"deep": (DRCStatus.FAIL, {"DF.6_MV": 1}, ""),
                         "flat": (DRCStatus.CLEAN, {}, "")}, [("DF.6_MV", "my_amp")])
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertEqual(r.raw["deep_discrepancy"]["designer_cells"], ["my_amp"])

    def test_unreadable_deep_report_is_not_assumed_foundry(self):
        r, _ = _signoff({"deep": (DRCStatus.FAIL, {"DF.6_MV": 1}, ""),
                         "flat": (DRCStatus.CLEAN, {}, "")}, [])
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertEqual(r.raw["deep_discrepancy"]["designer_cells"], ["<unattributed>"])

    def test_mixed_std_and_designer_cells_fail_and_list_both(self):
        r, _ = _signoff({"deep": (DRCStatus.FAIL, {"DF.6_MV": 3}, ""),
                         "flat": (DRCStatus.CLEAN, {}, "")},
                        [("DF.6_MV", "gf180mcu_fd_sc_mcu7t5v0__dffq_1"),
                         ("DF.6_MV", "gf180mcu_fd_io__asig_5p0"),
                         ("DF.6_MV", "top")])
        self.assertEqual(r.status, DRCStatus.FAIL)
        v = r.raw["deep_discrepancy"]["rules"]["DF.6_MV"]
        self.assertEqual(sorted(v["foundry_cells"]),
                         ["gf180mcu_fd_io__asig_5p0", "gf180mcu_fd_sc_mcu7t5v0__dffq_1"])
        self.assertEqual(v["designer_cells"], {"top": 1})
        self.assertEqual(v["designer_deep_only"], 1)
        from mg.agent.envelope import Result
        from mg.agent.handlers.verify import add_deep_discrepancy
        res = Result(tool="verify.drc")
        add_deep_discrepancy(res, {"results": [r.as_dict()]})
        msg = res.issues[0]["message"]
        self.assertIn("foundry cells: gf180mcu_fd_io__asig_5p0", msg)
        self.assertIn("designer cells: top x1", msg)

    def test_flat_violations_stay_violations(self):
        r, _ = _signoff({"deep": (DRCStatus.FAIL, DEEP, ""),
                         "flat": (DRCStatus.FAIL, {"DF.6_MV": 2}, "")})
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertEqual(r.violations, 2)
        self.assertEqual(r.rules, {"DF.6_MV": 2})
        dd = r.raw["deep_discrepancy"]["rules"]
        self.assertEqual((dd["DF.6_MV"]["deep"], dd["DF.6_MV"]["flat"]), (9, 2))
        self.assertEqual(dd["PL.5a_MV"]["flat"], 0)

    def test_flat_error_keeps_deep_fail_with_reason(self):
        for st in (DRCStatus.ERROR,):
            r, _ = _signoff({"deep": (DRCStatus.FAIL, DEEP, ""),
                             "flat": (st, {}, "klayout timed out after 3600s")})
            self.assertEqual(r.status, DRCStatus.FAIL)
            self.assertEqual(r.violations, 27)
            self.assertIn("flat", r.message)
            self.assertIn("timed out", r.message)
            self.assertNotIn("deep_discrepancy", r.raw)
            self.assertEqual(r.raw["flat_run"]["verdict_kept"], "deep")

    def test_clean_deep_does_not_rerun(self):
        r, modes = _signoff({"deep": (DRCStatus.CLEAN, {}, "")})
        self.assertEqual(modes, ["deep"])
        self.assertEqual(r.status, DRCStatus.CLEAN)
        self.assertEqual(r.raw["run_modes"], ["deep"])

    def test_deep_error_does_not_rerun(self):
        r, modes = _signoff({"deep": (DRCStatus.ERROR, {}, "boom")})
        self.assertEqual(modes, ["deep"])
        self.assertEqual(r.status, DRCStatus.ERROR)

    def test_envelope_warning_lists_the_rules(self):
        from mg.agent.envelope import Result
        from mg.agent.handlers.verify import add_deep_discrepancy
        r, _ = _signoff({"deep": (DRCStatus.FAIL, DEEP, ""),
                         "flat": (DRCStatus.CLEAN, {}, "")})
        res = Result(tool="verify.drc")
        add_deep_discrepancy(res, {"results": [r.as_dict()]})
        (issue,) = [i for i in res.issues if i["code"] == "KLAYOUT_DEEP_DISCREPANCY"]
        self.assertEqual(issue["severity"], "warning")
        for rule in DEEP:
            self.assertIn(rule, issue["message"])
        self.assertTrue(issue["deep_report"].endswith("deep.lyrdb"))
        self.assertIn("gf180mcu_fd_sc_mcu7t5v0__dffq_1", issue["message"])

    def test_pipeline_result_carries_the_discrepancy_without_changing_all_pass(self):
        from mg import pipeline
        r, _ = _signoff({"deep": (DRCStatus.FAIL, DEEP, ""),
                         "flat": (DRCStatus.CLEAN, {}, "")})
        res = {"verification": {"clean": True}, "drc": {"clean": True},
               "lvs": {"match": True},
               "drc_signoff": {"verdict": "PASS", "results": [r.as_dict()]}}
        pipeline._apply_signoff_verdict(res)
        self.assertTrue(res["all_pass"])
        (issue,) = res["issues"]
        self.assertEqual((issue["code"], issue["severity"]),
                         ("KLAYOUT_DEEP_DISCREPANCY", "warning"))
        res2 = {"verification": {"clean": True}, "drc": {"clean": True},
                "lvs": {"match": True}, "drc_signoff": {"verdict": "PASS", "results": []}}
        pipeline._apply_signoff_verdict(res2)
        self.assertTrue(res2["all_pass"])
        self.assertEqual(res2["issues"], [])

    def test_reconcile_passes_on_flat_clean(self):
        r, _ = _signoff({"deep": (DRCStatus.FAIL, DEEP, ""),
                         "flat": (DRCStatus.CLEAN, {}, "")})
        magic = DRCResult(engine="magic", status=DRCStatus.CLEAN, violations=0,
                          gds_sha256="abc")
        r.gds_sha256 = "abc"
        self.assertEqual(drc.reconcile([magic, r]).verdict, "PASS")


if __name__ == "__main__":
    unittest.main()
