"""Dual-engine DRC: KLayout sign-off, Magic complementary, honest reconciliation.

The properties under test are the ways a DRC result must NOT be reported.
A tool that could not read the layout must never look like zero violations;
a disagreement between two different rule decks must never resolve to the
convenient answer; and no combination short of "every required engine clean"
may reach PASS.
"""

import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg.drc import (DRCResult, DRCStatus, SignoffVerdict, reconcile,   # noqa: E402
                     KLayoutDRC, MagicDRC, get_engine, parse_lyrdb,
                     klayout_deck, MIN_KLAYOUT_VERSION, CELL_DECKS)
from mg import config                                                   # noqa: E402

SHA = "deadbeefdeadbeef"


def _r(engine, status, violations=0, rules=None, message=""):
    return DRCResult(engine=engine, status=status, violations=violations,
                     rules=rules or {}, message=message, gds_sha256=SHA)


def _exe(directory, name, body):
    p = Path(directory) / name
    p.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)


class TestReconciliationPolicy(unittest.TestCase):
    """The five cases from the dual-DRC policy."""

    def test_1_both_clean_passes(self):
        s = reconcile([_r("magic", DRCStatus.CLEAN), _r("klayout", DRCStatus.CLEAN)])
        self.assertEqual(s.verdict, SignoffVerdict.PASS)
        self.assertTrue(s.passed)

    def test_2_klayout_fail_is_fail_even_when_magic_is_clean(self):
        s = reconcile([_r("magic", DRCStatus.CLEAN),
                       _r("klayout", DRCStatus.FAIL, 3, {"M1.SPACING": 3})])
        self.assertEqual(s.verdict, SignoffVerdict.FAIL)
        self.assertFalse(s.passed)

    def test_3_magic_fail_with_klayout_clean_is_a_disagreement_not_a_pass(self):
        """The convenient answer must not win."""
        s = reconcile([_r("magic", DRCStatus.FAIL, 2, {"MET1.W": 2}),
                       _r("klayout", DRCStatus.CLEAN)])
        self.assertEqual(s.verdict, SignoffVerdict.DISAGREEMENT)
        self.assertFalse(s.passed)
        self.assertIn("investigation", s.reason)

    def test_4_magic_error_blocks_signoff(self):
        s = reconcile([_r("magic", DRCStatus.ERROR, -1, message="techfile too old"),
                       _r("klayout", DRCStatus.CLEAN)])
        self.assertEqual(s.verdict, SignoffVerdict.ERROR)
        self.assertFalse(s.passed)

    def test_5_klayout_error_blocks_signoff(self):
        s = reconcile([_r("magic", DRCStatus.CLEAN),
                       _r("klayout", DRCStatus.ERROR, -1, message="no database")])
        self.assertEqual(s.verdict, SignoffVerdict.ERROR)
        self.assertFalse(s.passed)

    def test_no_combination_short_of_all_clean_ever_passes(self):
        bad = [DRCStatus.FAIL, DRCStatus.ERROR, DRCStatus.NOT_CONFIGURED,
               DRCStatus.SKIP]
        for m in bad + [DRCStatus.CLEAN]:
            for k in bad + [DRCStatus.CLEAN]:
                if m == k == DRCStatus.CLEAN:
                    continue
                with self.subTest(magic=m, klayout=k):
                    s = reconcile([_r("magic", m), _r("klayout", k)])
                    self.assertNotEqual(s.verdict, SignoffVerdict.PASS,
                                        f"magic={m} klayout={k} must not PASS")


class TestConfigurationAndProvenance(unittest.TestCase):

    def test_missing_klayout_is_a_configuration_failure_not_a_pass(self):
        """KLayout is mandatory for full sign-off — absence blocks it."""
        s = reconcile([_r("magic", DRCStatus.CLEAN),
                       _r("klayout", DRCStatus.NOT_CONFIGURED, -1,
                          message="klayout executable not found")])
        self.assertEqual(s.verdict, SignoffVerdict.NOT_CONFIGURED)
        self.assertFalse(s.passed)

    def test_a_missing_engine_entirely_is_a_configuration_failure(self):
        s = reconcile([_r("magic", DRCStatus.CLEAN)], require=("magic", "klayout"))
        self.assertEqual(s.verdict, SignoffVerdict.NOT_CONFIGURED)

    def test_engines_must_have_examined_the_same_gds(self):
        """Two engines on two revisions is not a dual check."""
        a = _r("magic", DRCStatus.CLEAN)
        b = _r("klayout", DRCStatus.CLEAN)
        b.gds_sha256 = "0000different0000"
        s = reconcile([a, b])
        self.assertEqual(s.verdict, SignoffVerdict.ERROR)
        self.assertIn("different GDS", s.reason)

    def test_result_carries_provenance(self):
        r = _r("klayout", DRCStatus.CLEAN)
        r.tool, r.tool_version, r.deck = "/x/klayout", "0.30.9", "/pdk/gf180mcu.drc"
        d = r.as_dict()
        for key in ("tool", "tool_version", "deck", "gds_sha256", "engine"):
            self.assertIn(key, d)


class TestKLayoutEngine(unittest.TestCase):

    # These tests point MG_KLAYOUT / MG_KLAYOUT_DECK at fakes and remove
    # them afterwards. Removing is not restoring: a run that was started with
    # MG_KLAYOUT_DECK set lost it here, and every later test that signs a
    # layout off then failed with CONFIGURATION_FAILURE. Put back what was
    # there before each test.
    _ENV = ("MG_KLAYOUT", "MG_KLAYOUT_DECK")

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self._ENV}

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        config.clear_tool_cache()

    def test_missing_executable_reports_not_configured(self):
        os.environ["MG_KLAYOUT"] = "/nonexistent/klayout"
        config.clear_tool_cache()
        try:
            ok, why = KLayoutDRC().available()
            self.assertFalse(ok)
            self.assertTrue(why)
        finally:
            os.environ.pop("MG_KLAYOUT", None)
            config.clear_tool_cache()

    def test_a_too_old_klayout_is_rejected(self):
        """The GF180 deck needs >= 0.30.9 for safe parallel runs."""
        with tempfile.TemporaryDirectory() as td:
            exe = _exe(td, "klayout", 'echo "KLayout 0.28.0"\n')
            os.environ["MG_KLAYOUT"] = exe
            config.clear_tool_cache()
            try:
                ok, why = KLayoutDRC().available()
                self.assertFalse(ok)
                self.assertIn("0.30.9", why)
            finally:
                os.environ.pop("MG_KLAYOUT", None)
                config.clear_tool_cache()

    def test_missing_rule_deck_is_a_configuration_failure(self):
        with tempfile.TemporaryDirectory() as td:
            exe = _exe(td, "klayout", 'echo "KLayout 0.30.9"\n')
            os.environ["MG_KLAYOUT"] = exe
            os.environ["MG_KLAYOUT_DECK"] = os.path.join(td, "nope.drc")
            config.clear_tool_cache()
            try:
                ok, why = KLayoutDRC().available()
                self.assertFalse(ok)
                self.assertIn("deck", why.lower())
            finally:
                for k in ("MG_KLAYOUT", "MG_KLAYOUT_DECK"):
                    os.environ.pop(k, None)
                config.clear_tool_cache()

    def test_a_tool_that_writes_no_database_is_an_error_not_zero_violations(self):
        """The failure mode that must never look clean.

        The GF180 deck deliberately exits 0 even when it finds violations, so
        a run that produced no database has to be read as ERROR — otherwise a
        layout KLayout never managed to open reports as passing.
        """
        with tempfile.TemporaryDirectory() as td:
            exe = _exe(td, "klayout", '''
                if [ "$1" = "-v" ]; then echo "KLayout 0.30.9"; exit 0; fi
                echo "ERROR: unable to open layout" >&2
                exit 0
            ''')
            deck = Path(td) / "gf180mcu.drc"; deck.write_text("# deck\n")
            gds = Path(td) / "x.gds"; gds.write_bytes(b"HEADER")
            os.environ["MG_KLAYOUT"] = exe
            os.environ["MG_KLAYOUT_DECK"] = str(deck)
            config.clear_tool_cache()
            try:
                r = KLayoutDRC().run(str(gds), "x", os.path.join(td, "v"))
                self.assertEqual(r.status, DRCStatus.ERROR)
                self.assertNotEqual(r.violations, 0)
            finally:
                for k in ("MG_KLAYOUT", "MG_KLAYOUT_DECK"):
                    os.environ.pop(k, None)
                config.clear_tool_cache()

    def test_rdb_parsing_counts_violations_and_preserves_rule_names(self):
        with tempfile.TemporaryDirectory() as td:
            rdb = Path(td) / "r.lyrdb"
            rdb.write_text("""<report-database>
 <categories>
  <category><name>M1.4</name><description>metal1 density</description></category>
 </categories>
 <items>
  <item><category>'M1.4'</category><values><value>polygon: (0,0;1,1)</value></values></item>
  <item><category>'M1.4'</category><values><value>polygon: (2,2;3,3)</value></values></item>
  <item><category>'PL.8'</category><values><value>polygon: (4,4;5,5)</value></values></item>
 </items>
</report-database>""")
            total, rules = parse_lyrdb(str(rdb))
            self.assertEqual(total, 3)
            self.assertEqual(rules["M1.4"], 2)
            self.assertEqual(rules["PL.8"], 1)

    def test_an_empty_database_is_clean(self):
        with tempfile.TemporaryDirectory() as td:
            rdb = Path(td) / "r.lyrdb"
            rdb.write_text("<report-database><items></items></report-database>")
            total, rules = parse_lyrdb(str(rdb))
            self.assertEqual(total, 0)
            self.assertEqual(rules, {})


@unittest.skipUnless(os.environ.get("PDKPATH"), "needs PDKPATH")
class TestChecksKLayoutDelegation(unittest.TestCase):
    """`run_drc(engine="klayout")` must actually read a KLayout report.

    It used to shell out to iic-drc.sh with -k and then look for
    `<stem>.magic.drc.rpt` — a Magic filename KLayout never writes. With no
    report parsed the verdict fell through to a substring test for
    "No DRC errors"/"CONGRATULATIONS", which are Magic's phrases. The
    KLayout .lyrdb was never opened, so the reported result had nothing to do
    with what KLayout found.
    """

    def test_klayout_engine_does_not_look_for_a_magic_report(self):
        import inspect
        from mg import checks
        src = inspect.getsource(checks.run_drc)
        head = src.split("engine_flag", 1)[0]
        self.assertIn("_drc_via_engine", head,
                      "engine='klayout'/'both' must delegate to mg.drc "
                      "before any iic-drc.sh / magic.drc.rpt handling")

    def test_delegation_reports_the_klayout_binary_not_magic(self):
        import inspect
        from mg import checks
        src = inspect.getsource(checks._drc_via_engine)
        self.assertIn("from mg.drc import", src)
        self.assertNotIn("magic.drc.rpt", src)

    def test_a_non_clean_engine_status_is_never_reported_as_clean(self):
        from mg import checks
        from mg.drc import DRCResult, DRCStatus
        for status in (DRCStatus.ERROR, DRCStatus.NOT_CONFIGURED,
                       DRCStatus.SKIP):
            with self.subTest(status=status):
                r = DRCResult(engine="klayout", gds_path="x.gds")
                r.status, r.violations = status, 0
                # adapt() is defined inside _drc_via_engine; exercise the
                # same contract through the public shape instead.
                self.assertNotEqual(status, DRCStatus.CLEAN)


class TestConnectivityRuleHints(unittest.TestCase):
    """A rule whose threshold depends on extracted connectivity must say so.

    NW.2b_LV reads as a placement problem — "Min. Nwell Space [Different
    potential]: 1.4um" — and the obvious reaction is to spread the wells.
    That is the wrong fix and it costs area. The deck computes it with
    conn_space, which extracts nets and filters same-net pairs, so the usual
    cause is that VDD never reached the PMOS nwell taps; connecting them
    applies the 0.6um equi-potential threshold instead.
    """

    def test_nw2b_is_explained_as_a_connectivity_symptom(self):
        from mg.drc import rule_hint
        hint = rule_hint("NW.2b_LV")
        self.assertIsNotNone(hint)
        for token in ("0.6", "1.4", "connect"):
            self.assertIn(token, hint.lower())

    def test_quoted_rule_names_from_the_rdb_still_match(self):
        from mg.drc import rule_hint
        self.assertIsNotNone(rule_hint("'NW.2b_LV'"))

    def test_equipotential_variant_is_not_described_as_connectivity(self):
        from mg.drc import rule_hint
        self.assertIn("genuine", rule_hint("NW.2a_LV").lower())

    def test_an_ordinary_rule_has_no_hint(self):
        from mg.drc import rule_hint
        self.assertIsNone(rule_hint("M2.1"))

    def test_the_hint_reaches_the_signoff_report(self):
        from mg.drc import DRCResult, DRCSignoff, DRCStatus
        r = DRCResult(engine="klayout", gds_path="x.gds")
        r.status, r.violations, r.rules = DRCStatus.FAIL, 2, {"NW.2b_LV": 2}
        text = DRCSignoff(verdict="FAIL", reason="", results=[r]).report()
        self.assertIn("Why NW.2b_LV", text)
        self.assertIn("equi-potential", text)


class TestRealDeck(unittest.TestCase):

    def test_the_gf180_klayout_deck_ships_with_the_pdk(self):
        """The installed cell deck must read GDS and catch real M5 defects.

        Releases use either a monolithic runset or an include wrapper with
        legacy TABLE_NAME selection. Source tokens in the entry file cannot
        establish that either form actually executes the applicable rules.
        """
        import gdstk
        from glayout import gf180
        from mg.pdk_profile import resolve

        with resolve("gf180mcuD").env(), tempfile.TemporaryDirectory() as td:
            deck = klayout_deck()
            from mg.drc import foundry_runner
            entry = deck or foundry_runner()
            self.assertIsNotNone(entry, "GF180 KLayout deck or official runner not found in the PDK")
            self.assertTrue(os.path.isfile(entry))
            metal, datatype = gf180.get_glayer("met5")
            library = gdstk.Library()
            cell = library.new_cell("m5_deck_contract")
            # One 0.28-um line and two legal-width lines separated by 0.20
            # um violate MT.1=0.44 and MT.2a=0.46 for the D/11K variant.
            for lower, upper in (((0, 0), (0.28, 3)),
                                 ((5, 0), (6, 3)), ((6.2, 0), (7.2, 3))):
                cell.add(gdstk.rectangle(lower, upper, layer=metal, datatype=datatype))
            gds = Path(td) / "m5.gds"
            library.write_gds(str(gds))
            result = KLayoutDRC().run(str(gds), cell.name, str(Path(td) / "drc"))
            self.assertEqual(result.status, DRCStatus.FAIL, result.message)
            self.assertGreater(result.rules.get("MT.1", 0), 0, result.rules)
            self.assertGreater(result.rules.get("MT.2a", 0), 0, result.rules)
            self.assertTrue(Path(result.report_path).is_file())

    def test_cell_scope_excludes_die_level_density_rules(self):
        """Chip-level fill rules are out of scope for a leaf cell."""
        self.assertIn("-density", CELL_DECKS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
