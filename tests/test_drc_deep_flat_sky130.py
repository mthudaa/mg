"""sky130A KLayout sign-off: a deep FAIL is re-run flat with a run-local deck copy.

``mg.checks.run_tool`` is faked (no KLayout is run); the fake reads the deck it
is given, so the test sees which deck each mode used."""
import hashlib
import os
import re
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from mg import drc  # noqa: E402
from mg.drc import DRCStatus, KLayoutDRC  # noqa: E402

STD = "sky130_fd_sc_hd__nand2_8"
DECK_BODY = "# deck\nfeol = true\n%s\nreport(\"x\")\n"
OUT = "feol: true\nbeol: true\nrelease 0.30.10\n"


def _sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def _rdb(path, markers):
    items = "".join(
        f"<item><category>'{r}'</category><cell>{c}</cell>"
        f"<values><value>box: (1,1;2,2)</value></values></item>" for r, c in markers)
    with open(path, "w") as f:
        f.write("<?xml version='1.0'?><report-database><top-cell>top</top-cell>"
                f"<categories/><items>{items}</items></report-database>")


class Sky130DeepFlat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sky_deepflat_")
        self.pdk = os.path.join(self.tmp, "pdk")
        self.deck_dir = os.path.join(self.pdk, "libs.tech", "klayout", "drc")
        os.makedirs(self.deck_dir)
        self.deck = os.path.join(self.deck_dir, "sky130A_mr.drc")
        self.gds = os.path.join(self.tmp, "in.gds")
        open(self.gds, "wb").write(b"gds")
        self.work = os.path.join(self.tmp, "work")
        self.calls = []

    def _deck(self, lines="deep"):
        with open(self.deck, "w") as f:
            f.write(DECK_BODY % lines)

    def _run(self, deep, flat, *, deck="deep", flat_status="ok"):
        """deep/flat: [(rule, cell)] markers of each mode's report."""
        if not os.path.exists(self.deck) or deck != "deep":
            self._deck(deck)
        plan = {"deep": deep, "flat": flat}

        def run_tool(tool, argv, *, stage, workdir, timeout=None, **kw):
            deck_path = argv[argv.index("-r") + 1]
            report = next(a for a in argv if a.startswith("report="))[len("report="):]
            mode = "flat" if re.search(r"(?m)^flat$", open(deck_path).read()) else "deep"
            self.calls.append({"mode": mode, "deck": deck_path, "report": report,
                               "stage": stage})
            if mode == "flat" and flat_status == "error":
                return {"status": "ERROR", "message": "klayout flat blew up"}
            _rdb(report, plan[mode])
            return {"status": "PASS", "returncode": 0, "output": OUT,
                    "log": os.path.join(workdir, f"{stage}.log")}

        cfg = SimpleNamespace(pdk="sky130A", path=self.pdk)
        info = SimpleNamespace(ok=True, path="/x/klayout", version_string="0.30.10",
                               version=(0, 30, 10), reason="")
        with mock.patch.object(drc._config, "pdk_config", lambda *a, **k: cfg), \
                mock.patch.object(drc._config, "resolve_klayout", lambda *a, **k: info), \
                mock.patch("mg.checks.run_tool", run_tool):
            return KLayoutDRC().run(self.gds, "top", self.work)

    @staticmethod
    def _counts(markers):
        out = {}
        for r, _ in markers:
            out[r] = out.get(r, 0) + 1
        return out

    def test_clean_deep_does_not_run_flat(self):
        r = self._run([], [])
        self.assertEqual(r.status, DRCStatus.CLEAN)
        self.assertEqual([c["mode"] for c in self.calls], ["deep"])
        self.assertEqual(r.raw["run_modes"], ["deep"])
        self.assertEqual(self.calls[0]["deck"], self.deck)
        self.assertTrue(self.calls[0]["report"].endswith("top.klayout.lyrdb"))

    def test_deep_only_std_cell_markers_pass_with_discrepancy(self):
        deep = [("li.5", STD)] * 3
        r = self._run(deep, [])
        self.assertEqual([c["mode"] for c in self.calls], ["deep", "flat"])
        self.assertEqual(r.status, DRCStatus.CLEAN)
        dd = r.raw["deep_discrepancy"]
        self.assertEqual(dd["verdict_kept"], "flat")
        self.assertEqual(dd["rules"]["li.5"]["foundry_cells"], {STD: 3})
        self.assertTrue(dd["deep_report"].endswith("top.klayout.lyrdb"))
        self.assertTrue(dd["flat_report"].endswith("top.klayout.flat.lyrdb"))
        self.assertEqual(r.deck_config["verdict_mode"], "flat")
        self.assertEqual(r.deck_config["modes"], ["deep", "flat"])
        self.assertEqual(r.deck_config["klayout_version"], "0.30.10")
        self.assertEqual(r.as_dict()["reports"], [dd["flat_report"]])
        from mg.agent.envelope import Result
        from mg.agent.handlers.verify import add_deep_discrepancy
        res = Result(tool="verify.drc")
        add_deep_discrepancy(res, {"results": [r.as_dict()]})
        (issue,) = res.issues
        self.assertEqual((issue["code"], issue["severity"]),
                         ("KLAYOUT_DEEP_DISCREPANCY", "warning"))

    def test_flat_copy_has_one_line_changed_and_is_recorded(self):
        self._deck("deep")
        before = (open(self.deck).read(), os.stat(self.deck).st_mtime_ns)
        r = self._run([("li.5", STD)], [])
        flat_call = self.calls[1]
        self.assertNotEqual(flat_call["deck"], self.deck)
        self.assertTrue(flat_call["deck"].startswith(self.work))
        self.assertEqual(open(flat_call["deck"]).read(),
                         open(self.deck).read().replace("deep", "flat"))
        self.assertEqual((open(self.deck).read(), os.stat(self.deck).st_mtime_ns), before)
        self.assertNotEqual(flat_call["report"], self.calls[0]["report"])
        self.assertEqual(self.calls[0]["deck"], self.deck)
        fr = r.raw["flat_run"]
        self.assertEqual(fr["deck"], flat_call["deck"])
        self.assertEqual(fr["deck_sha256"], _sha(flat_call["deck"]))
        self.assertEqual(fr["installed_deck_sha256"], _sha(self.deck))
        dc = r.deck_config
        self.assertEqual(dc["flat_deck"], flat_call["deck"])
        self.assertEqual(dc["flat_deck_sha256"], _sha(flat_call["deck"]))
        self.assertEqual(dc["installed_deck_sha256"], _sha(self.deck))
        self.assertNotEqual(dc["flat_deck_sha256"], dc["installed_deck_sha256"])
        self.assertEqual(dc["family"], "sky130")

    def test_deep_only_in_designer_cell_keeps_fail(self):
        r = self._run([("m1.1", "top"), ("m1.1", "top")], [])
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertEqual(r.violations, 2)
        dd = r.raw["deep_discrepancy"]
        self.assertEqual(dd["verdict_kept"], "deep")
        self.assertEqual(dd["designer_cells"], ["top"])
        self.assertEqual(r.deck_config["verdict_mode"], "deep")
        self.assertTrue(r.report_path.endswith("top.klayout.lyrdb"))

    def test_flat_violations_stay_violations(self):
        deep = [("li.5", STD)] * 2 + [("m1.1", "mycell")] * 2
        r = self._run(deep, [("m1.1", "top")] * 2)
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertEqual(r.rules, {"m1.1": 2})
        self.assertTrue(r.report_path.endswith("top.klayout.flat.lyrdb"))
        dd = r.raw["deep_discrepancy"]
        self.assertEqual(dd["verdict_kept"], "flat")
        self.assertEqual(dd["rules"]["li.5"]["foundry_cells"], {STD: 2})

    def test_flat_error_keeps_deep_fail_with_reason(self):
        r = self._run([("li.5", STD)], [], flat_status="error")
        self.assertEqual([c["mode"] for c in self.calls], ["deep", "flat"])
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertIn("flat", r.message)
        self.assertIn("blew up", r.message)
        self.assertNotIn("deep_discrepancy", r.raw)
        self.assertEqual(r.raw["flat_run"]["verdict_kept"], "deep")
        self.assertEqual(r.deck_config["verdict_mode"], "deep")

    def _no_flat(self, deck):
        r = self._run([("li.5", STD)], [], deck=deck)
        self.assertEqual([c["mode"] for c in self.calls], ["deep"])
        self.assertEqual(r.status, DRCStatus.FAIL)
        self.assertIn("flat", r.message)
        self.assertIn("deep", r.message)
        self.assertEqual(r.raw["flat_run"]["verdict_kept"], "deep")
        self.assertEqual(r.raw["flat_run"]["status"], DRCStatus.ERROR)
        self.assertNotIn("deep_discrepancy", r.raw)
        self.assertEqual(r.deck_config["verdict_mode"], "deep")
        return r

    def test_deck_without_deep_line_is_not_run_flat(self):
        r = self._no_flat("tiles(4)")
        self.assertIn("0 ", r.message)
        self.assertEqual(r.raw["flat_run"]["installed_deck_sha256"], _sha(self.deck))

    def test_deck_with_two_deep_lines_is_not_run_flat(self):
        r = self._no_flat("deep\ndeep")
        self.assertIn("2 ", r.message)
        self.assertFalse(os.path.exists(os.path.join(self.work, "sky130A_mr.flat.drc")))


if __name__ == "__main__":
    unittest.main()
