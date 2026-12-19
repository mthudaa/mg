"""Magic loads the requested top cell; LVS metrics are numeric; DRC, LVS and
PEX carry one input record.  No EDA tool is run (Magic is mocked)."""
import hashlib
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

import gdstk  # noqa: E402

from mg import checks  # noqa: E402


def _gds(d, stem="x_iter14", top="sar12b_top"):
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    c = lib.new_cell(top)
    c.add(gdstk.rectangle((0, 0), (1, 1)))
    p = os.path.join(d, stem + ".gds")
    lib.write_gds(p)
    return p


class StageGds(unittest.TestCase):
    def test_copy_named_after_the_cell_when_the_stem_differs(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d)
            staged = checks.stage_gds_for_cell(g, "sar12b_top", w)
            self.assertEqual(os.path.basename(staged), "sar12b_top.gds")
            self.assertEqual(checks.sha256_file(staged), checks.sha256_file(g))

    def test_no_copy_when_the_stem_already_is_the_cell(self):
        with tempfile.TemporaryDirectory() as d:
            g = _gds(d, stem="sar12b_top")
            self.assertEqual(checks.stage_gds_for_cell(g, "sar12b_top", d), g)

    def test_cell_not_in_gds_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            g = _gds(d)
            with self.assertRaises(checks.CellNotInGDS) as cm:
                checks.stage_gds_for_cell(g, "nope", d)
            self.assertIn("sar12b_top", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(d, "nope.gds")))

    def test_run_drc_runs_magic_on_the_named_cell(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d)
            seen = {}

            def fake_run_tool(name, cmd, **kw):
                seen["cmd"] = cmd
                stem = os.path.splitext(os.path.basename(cmd[-1]))[0]
                with open(os.path.join(w, f"{stem}.magic.drc.rpt"), "w") as f:
                    f.write("[INFO] COUNT: 0\n")
                return {"status": "PASS", "output": "", "log": None}

            with mock.patch.object(checks, "_check_env"), \
                    mock.patch.object(checks, "_check_script"), \
                    mock.patch.object(checks._config, "magic_bin", return_value="magic"), \
                    mock.patch("mg.mim_m2m3.prepare_compat", return_value=None), \
                    mock.patch.object(checks, "run_tool", side_effect=fake_run_tool):
                r = checks.run_drc(g, cell_name="sar12b_top", workdir=w)
                self.assertEqual(os.path.basename(seen["cmd"][-1]), "sar12b_top.gds")
                self.assertTrue(r["clean"])
                self.assertEqual(r["cell"], "sar12b_top")
                self.assertEqual(r["inputs"]["gds_sha256"], checks.sha256_file(g))
                self.assertEqual(len(r["inputs"]["gds_sha256"]), 64)
                bad = checks.run_drc(g, cell_name="other", workdir=w)
        self.assertFalse(bad["clean"])
        self.assertEqual(bad["status"], checks.ERROR)
        self.assertIn("sar12b_top", bad["layout_load_errors"][0])


    def test_a_different_existing_file_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d)
            other = os.path.join(w, "sar12b_top.gds")
            open(other, "wb").write(b"someone else's layout")
            staged = checks.stage_gds_for_cell(g, "sar12b_top", w)
            self.assertEqual(open(other, "rb").read(), b"someone else's layout")
            self.assertNotEqual(os.path.abspath(staged), os.path.abspath(other))
            self.assertEqual(os.path.basename(staged), "sar12b_top.gds")  # stem = cell
            self.assertEqual(checks.sha256_file(staged), checks.sha256_file(g))
            # an identical existing copy is reused, not duplicated
            again = checks.stage_gds_for_cell(g, "sar12b_top", w)
            self.assertEqual(again, staged)
            same = os.path.join(w, "c2")
            os.makedirs(same)
            first = checks.stage_gds_for_cell(g, "sar12b_top", same)
            self.assertEqual(first, os.path.join(same, "sar12b_top.gds"))


ARCHIVED_MISMATCH = """Subcircuit summary:
Circuit 1: bandgap_bias_top                |Circuit 2: bandgap_bias_top
-------------------------------------------|-------------------------------------------
nfet_06v0 (2448)                           |(no matching element)
pfet_06v0 (2448)                           |(no matching element)
pnp_05p00x05p00 (2)                        |pnp_05p00x05p00 (2)
ppolyf_u_1k (10->3)                        |ppolyf_u_1k (10->3)
nfet_03v3 (4)                              |nfet_03v3 (4)
pfet_03v3 (12->8)                          |pfet_03v3 (8)
pnp_10p00x10p00 (2->1)                     |pnp_10p00x10p00 (2->1)
(no matching element)                      |nfet_05v0 (2448)
(no matching element)                      |pfet_05v0 (2448)
Number of devices: 4914                    |Number of devices: 4914
Number of nets: 5156 **Mismatch**          |Number of nets: 4908 **Mismatch**
---------------------------------------------------------------------------------------
Netlists do not match.

Final result: Netlists do not match.
Port matching may fail to disambiguate symmetries.
"""


class LvsTopCircuit(unittest.TestCase):
    def _parse(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "r.out")
            open(p, "w").write(text)
            return checks._parse_lvs_summary(p)

    def test_topology_match_with_property_errors_stays_a_mismatch_with_reason(self):
        s = self._parse("Circuit 1 contains 2 devices, Circuit 2 contains 2 devices.\n"
                        "Number of devices: 2 | Number of devices: 2\n"
                        "Number of nets: 3 | Number of nets: 3\n"
                        "Circuits match uniquely.\nProperty errors were found.\n"
                        "Final result: Circuits match uniquely.\n")
        self.assertTrue(s["topology_match"])
        self.assertTrue(s["property_errors"])
        self.assertFalse(s["match"])
        self.assertEqual(s["mismatch_counts_reason"], "property errors only (see report)")
        clean = self._parse("Circuits match uniquely.\nFinal result: Circuits match uniquely.\n")
        self.assertTrue(clean["match"])
        self.assertIsNone(clean["mismatch_counts_reason"])

    def test_archived_device_type_mismatch_never_reads_as_zero(self):
        s = self._parse(ARCHIVED_MISMATCH)
        self.assertFalse(s["match"])
        self.assertEqual(s["device_counts"], {"layout": 4914, "schematic": 4914})
        self.assertEqual(s["unmatched_devices"], {"layout": 4896, "schematic": 4896})
        self.assertEqual(s["device_mismatch"], 4896)
        self.assertEqual(s["net_mismatch"], 248)

    def test_equal_counts_but_no_match_is_null_with_reason(self):
        s = self._parse("Number of devices: 4 |Number of devices: 4\n"
                        "Number of nets: 6 |Number of nets: 6\n"
                        "Netlists do not match.\n\nFinal result: Netlists do not match.\n")
        self.assertIsNone(s["device_mismatch"])
        self.assertIsNone(s["net_mismatch"])
        self.assertTrue(s["counts_equal"])
        self.assertIn("counts equal", s["mismatch_counts_reason"])
        self.assertFalse(s["match"])

    def test_hierarchy_subcircuit_match_does_not_make_the_top_match(self):
        s = self._parse("Circuits match uniquely.\n"
                        "Number of devices: 2 |Number of devices: 2\n"
                        "Number of nets: 6 |Number of nets: 6\n"
                        "Netlists do not match.\n"
                        "Number of devices: 9 |Number of devices: 8\n"
                        "Number of nets: 7 |Number of nets: 7\n"
                        "Final result: Netlists do not match.\n")
        self.assertFalse(s["topology_match"])
        self.assertFalse(s["match"])
        self.assertEqual((s["device_mismatch"], s["net_mismatch"]), (1, 0))

    def test_hierarchy_top_match_after_a_failed_subcircuit_is_a_match(self):
        s = self._parse("Netlists do not match.\n"
                        "Number of devices: 2 |Number of devices: 3\n"
                        "Circuits match uniquely.\n"
                        "Final result: Circuits match uniquely.\n")
        self.assertTrue(s["topology_match"])
        self.assertTrue(s["match"])
        self.assertEqual((s["device_mismatch"], s["net_mismatch"]), (0, 0))


class LvsMetrics(unittest.TestCase):
    def _parse(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "r.out")
            open(p, "w").write(text)
            return checks._parse_lvs_summary(p)

    def test_unique_match_without_counts_is_zero(self):
        s = self._parse("Circuits match uniquely.\nFinal result: Circuits match uniquely.\n")
        self.assertEqual((s["device_mismatch"], s["net_mismatch"]), (0, 0))
        self.assertTrue(s["match"])

    def test_counts_without_space_after_the_bar_are_parsed(self):
        s = self._parse("Number of devices: 2     |Number of devices: 2\n"
                        "Number of nets: 6      |Number of nets: 6\n"
                        "Number of devices: 12 (1)   |Number of devices: 10 (1)\n"
                        "Number of nets: 9      |Number of nets: 9\n"
                        "Netlists do not match.\n")
        self.assertEqual(s["device_mismatch"], 2)
        self.assertEqual(s["net_mismatch"], 0)
        self.assertEqual(s["device_counts"], {"layout": 12, "schematic": 10})

    def test_unknown_is_null_with_a_reason_never_a_question_mark(self):
        s = self._parse("Netlists do not match.\n")
        self.assertIsNone(s["device_mismatch"])
        self.assertIsNone(s["net_mismatch"])
        self.assertTrue(s["mismatch_counts_reason"])
        s = checks._parse_lvs_summary(None)
        self.assertIsNone(s["device_mismatch"])
        self.assertTrue(s["mismatch_counts_reason"])


class InputRecord(unittest.TestCase):
    def test_full_digest_and_schematic(self):
        with tempfile.TemporaryDirectory() as d:
            g = _gds(d)
            n = os.path.join(d, "s.spice")
            open(n, "w").write(".subckt a\n.ends\n")
            rec = checks.input_provenance(g, "sar12b_top", schematic=n)
            self.assertEqual(rec["gds_sha256"], hashlib.sha256(open(g, "rb").read()).hexdigest())
            self.assertEqual(rec["schematic_sha256"], checks.sha256_file(n))
            self.assertEqual(rec["cell"], "sar12b_top")

    def test_kept_gds_copy_is_not_overwritten_by_a_different_file(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d)
            other = os.path.join(w, "sar12b_top.gds")
            open(other, "wb").write(b"different")
            kept = checks.keep_input_gds(g, "sar12b_top", w)
            self.assertEqual(os.path.basename(kept), "sar12b_top.input.gds")
            self.assertEqual(open(other, "rb").read(), b"different")
            self.assertEqual(checks.sha256_file(kept), checks.sha256_file(g))

    def test_kept_gds_copy_never_overwrites_a_different_input_copy(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d)
            open(os.path.join(w, "sar12b_top.gds"), "wb").write(b"one")
            earlier = os.path.join(w, "sar12b_top.input.gds")
            open(earlier, "wb").write(b"two")
            kept = checks.keep_input_gds(g, "sar12b_top", w)
            digest = checks.sha256_file(g)
            self.assertEqual(os.path.basename(kept), f"sar12b_top.input.{digest[:12]}.gds")
            self.assertEqual(open(earlier, "rb").read(), b"two")
            self.assertEqual(open(os.path.join(w, "sar12b_top.gds"), "rb").read(), b"one")
            self.assertEqual(checks.sha256_file(kept), digest)
            self.assertEqual(checks.keep_input_gds(g, "sar12b_top", w), kept)


class StaleMagicReport(unittest.TestCase):
    """A <cell>.magic.drc.rpt left by an earlier run is not this run's verdict."""

    def _run(self, w, g, rewrite):
        stale = os.path.join(w, "sar12b_top.magic.drc.rpt")

        def fake_tool(tool, cmd, **kw):
            if rewrite:
                with open(stale, "w") as f:
                    f.write("[INFO] COUNT: 3\n")
                os.utime(stale, ns=(1, 1 + 10**9))
            return {"status": "pass", "output": "", "log": None}
        from mg import mim_m2m3
        with mock.patch.object(checks, "_check_env"), \
                mock.patch.object(checks, "_check_script"), \
                mock.patch.object(checks, "run_tool", fake_tool), \
                mock.patch.object(checks._config, "magic_bin", lambda: "/x/magic"), \
                mock.patch.object(mim_m2m3, "prepare_compat", lambda *a, **k: None):
            return checks.run_drc(g, cell_name="sar12b_top", workdir=w)

    def test_stale_report_is_not_trusted(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d, stem="sar12b_top")
            stale = os.path.join(w, "sar12b_top.magic.drc.rpt")
            with open(stale, "w") as f:
                f.write("[INFO] COUNT: 0\n")
            r = self._run(w, g, rewrite=False)
            self.assertIsNone(r["report_path"])
            self.assertFalse(r["clean"])
            self.assertEqual(r["summary"], "DRC: NO REPORT PARSED")
            self.assertTrue(os.path.isfile(stale))          # not deleted

    def test_report_rewritten_by_this_run_is_read(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as w:
            g = _gds(d, stem="sar12b_top")
            with open(os.path.join(w, "sar12b_top.magic.drc.rpt"), "w") as f:
                f.write("[INFO] COUNT: 0\n")
            r = self._run(w, g, rewrite=True)
            self.assertTrue(r["report_path"].endswith("sar12b_top.magic.drc.rpt"))
            self.assertEqual(r["error_count"], 3)


if __name__ == "__main__":
    unittest.main()
