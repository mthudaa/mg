"""The monolithic GF180 KLayout deck (open_pdks 2fdf40d5): variant-F MIM sign-off,
deep -> flat re-run and provenance over the .rb rule files. No EDA tool is run."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import drc, mim_m2m3, pdk_profile

STD = "gf180mcu_fd_sc_mcu7t5v0__dffq_1"


def _lyrdb(path, markers):
    items = "".join(f"<item><category>'{r}'</category><cell>{c}</cell>"
                    "<values><value>box: (1,1;2,2)</value></values></item>" for r, c in markers)
    Path(path).write_text("<?xml version='1.0'?><report-database><top-cell>dut</top-cell>"
                          f"<categories/><items>{items}</items></report-database>")


def _pdk(tmp_path, monkeypatch, *, with_runner=False):
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    pdk = tmp_path / "pdk"
    tech = pdk / "libs.tech/klayout/tech/drc"
    (tech / "rule_decks").mkdir(parents=True)
    (tech / "testing").mkdir()
    (tech / "gf180mcu.drc").write_text("# monolithic deck\n")
    (tech / "options.rb").write_text("# options\n")
    (tech / "rule_decks/metal1.rb").write_text("# M1.1\n")
    (tech / "rule_decks/mim_a.rb").write_text("# MIM.1\n")
    (tech / "testing/fixture.rb").write_text("# not part of a run\n")
    if with_runner:
        runner = pdk / "libs.tech/klayout/drc/run_drc.py"
        runner.parent.mkdir(parents=True)
        runner.write_text("# split runner\n")
        (runner.parent / "rule_decks").mkdir()
        (runner.parent / "rule_decks/main.drc").write_text("# main\n")
    monkeypatch.setattr(drc._config, "pdk_config",
                        lambda: SimpleNamespace(path=pdk, pdk="gf180mcuD"))
    monkeypatch.setattr(drc._config, "resolve_klayout",
                        lambda: SimpleNamespace(ok=True, path="/pinned/klayout",
                                                version=(0, 30, 10), version_string="0.30.10"))
    gds = tmp_path / "dut.gds"
    gds.write_bytes(b"gds")
    return tech / "gf180mcu.drc", gds


def _rd(argv):
    return dict(a.split("=", 1) for a in argv if "=" in a and not a.startswith("--"))


def _fake_tool(plan, calls):
    """plan: {mode: [(rule, cell)], "antenna": [...]}; records the -rd options of each run.

    The flat run is two passes (``decks=...,-antenna`` and ``decks=antenna``):
    the antenna pass takes ``plan["antenna"]``, the other pass ``plan["flat"]``.
    """
    def run(tool, argv, **kw):
        rd = _rd(argv)
        calls.append((argv, rd))
        key = "antenna" if rd["decks"] == "antenna" else rd["run_mode"]
        _lyrdb(rd["report"], plan.get(key, []))
        return {"status": "PASS", "returncode": 0, "log": None, "output": ""}
    return run


def test_ordinary_run_uses_the_monolithic_deck_and_reruns_flat_on_deep_fail(tmp_path, monkeypatch):
    deck, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool(
        {"deep": [("DF.6_MV", STD)] * 3, "flat": []}, calls))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    (_, deep), (flat_argv, flat), (_, antenna) = calls
    assert flat_argv[:4] == ["/pinned/klayout", "-b", "-r", str(deck)]
    assert (deep["run_mode"], flat["run_mode"], antenna["run_mode"]) == ("deep", "flat", "flat")
    assert deep["variant"] == flat["variant"] == "D" and deep["report"] != flat["report"]
    assert res.status == drc.DRCStatus.CLEAN and res.violations == 0
    assert res.raw["run_modes"] == ["deep", "flat"]
    assert res.raw["deep_discrepancy"]["verdict_kept"] == "flat"
    assert res.deck_config["deck_kind"] == "monolithic"
    assert res.deck_config["deck_sha256"] == pdk_profile.foundry_deck_digest(deck)


def test_designer_cell_deep_marker_keeps_the_deep_fail_with_the_monolithic_deck(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool(
        {"deep": [("M1.2a", "dut")], "flat": []}, calls))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.FAIL and res.raw["flat_run"]["verdict_kept"] == "deep"


def test_clean_deep_run_is_not_rerun(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool({"deep": [], "flat": []}, calls))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.CLEAN and len(calls) == 1


MIM = mim_m2m3.deck_config(pdk_profile.load("gf180mcuD"), {"m2m3": 1, "m4m5": 0})


@pytest.mark.parametrize("with_runner", [False, True])
def test_m2m3_mim_is_signed_off_with_the_monolithic_deck_at_variant_f(tmp_path, monkeypatch, with_runner):
    """The monolithic deck wins over a leftover split runner, in deep and flat."""
    deck, gds = _pdk(tmp_path, monkeypatch, with_runner=with_runner)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool({"deep": [], "flat": []}, calls))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda self, *a, **k: MIM)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.CLEAN, res.message
    assert [rd["run_mode"] for _, rd in calls] == ["deep", "flat", "flat"]
    for argv, rd in calls:
        assert argv[3] == str(deck) and "run_drc.py" not in " ".join(argv)
        assert (rd["variant"], rd["metal_top"], rd["mim_option"], rd["metal_level"]) == (
            "F", "9K", "A", "6LM")
    cfg = res.deck_config
    assert cfg["deck_kind"] == "monolithic" and cfg["deck_sha256"] == pdk_profile.foundry_deck_digest(deck)
    assert cfg["per_mode"] == {"deep": {"status": "CLEAN", "violations": 0},
                               "flat": {"status": "CLEAN", "violations": 0}}
    assert "NOT a variant D" in cfg["statement"]


def test_m2m3_mim_violation_in_either_mode_fails(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool(
        {"deep": [], "flat": [("MIM.1", "dut")]}, []))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda self, *a, **k: MIM)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.FAIL and res.rules == {"MIM.1": 1}


def test_split_runner_is_still_used_for_m2m3_mim_when_no_monolithic_deck(tmp_path, monkeypatch):
    deck, gds = _pdk(tmp_path, monkeypatch, with_runner=True)
    deck.unlink()                                   # earlier release: runner only
    seen = []

    def fake_foundry(self, res, runner, info, variant, gds_path, cell, workdir, timeout, mode="deep"):
        seen.append((Path(runner).name, variant, mode))
        res.status, res.violations, res.rules = drc.DRCStatus.CLEAN, 0, {}
        return res

    monkeypatch.setattr(drc.KLayoutDRC, "_run_foundry", fake_foundry)
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda self, *a, **k: MIM)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.CLEAN
    assert seen == [("run_drc.py", "F", "deep"), ("run_drc.py", "F", "flat")]
    assert res.deck_config["deck_kind"] == "split_runner"


def test_explicit_deck_override_never_signs_off_option_a(tmp_path, monkeypatch):
    deck, gds = _pdk(tmp_path, monkeypatch)
    monkeypatch.setenv("MG_KLAYOUT_DECK", str(deck))
    monkeypatch.setattr("mg.checks.run_tool", lambda *a, **k: pytest.fail("must not launch"))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda self, *a, **k: MIM)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.NOT_CONFIGURED and "variant=F" in res.message


def test_deck_digest_covers_rule_files_but_not_test_fixtures(tmp_path, monkeypatch):
    deck, _ = _pdk(tmp_path, monkeypatch)
    names = {p.name for p in pdk_profile.foundry_deck_files(deck)}
    assert names == {"gf180mcu.drc", "options.rb", "metal1.rb", "mim_a.rb"}
    before = pdk_profile.foundry_deck_digest(deck)
    (deck.parent / "testing/fixture.rb").write_text("# changed\n")
    assert pdk_profile.foundry_deck_digest(deck) == before          # fixtures are not hashed
    (deck.parent / "rule_decks/metal1.rb").write_text("# M1.1 changed\n")
    assert pdk_profile.foundry_deck_digest(deck) != before          # a rule edit is observable
    assert pdk_profile.foundry_deck_digest(tmp_path / "missing.drc") is None


def test_profile_provenance_hashes_rule_files_and_technology_includes(tmp_path):
    p = pdk_profile.load("gf180mcuD")
    root = tmp_path / p.name
    for rel in p.required_files:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("fixture:" + rel)
    tech = root / p.tech_file_rel
    tech.write_text("tech\n gf180mcuD\nend\ninclude gf180mcuD-extract\n")
    (tech.parent / "gf180mcuD-extract.tech").write_text("extract\nend\n")
    deck = root / p.foundry_file_rels[0]
    deck.parent.mkdir(parents=True, exist_ok=True)
    deck.write_text("# deck\n")
    (deck.parent / "rule_decks").mkdir()
    (deck.parent / "rule_decks/via.rb").write_text("# V1.1\n")
    files = p.provenance(root)["files"]
    assert any(i["path"].endswith("rule_decks/via.rb") for i in files["foundry"])
    assert [Path(i["path"]).name for i in files["technology_includes"]] == ["gf180mcuD-extract.tech"]


# ── a deck run that dies half way is an engine failure, never a verdict ────────

CRASH = ("2026-11-28 22:49:48 +0800: Memory Usage (576116K) : Executing rule DF.9\n"
         "2026-11-28 22:49:48 +0800: Memory Usage (576116K) : Executing rule DN.1\n"
         "--- stderr ---\n"
         "ERROR: In gf180mcu.drc: 'nets': The given layer is not an original layer used "
         "in netlist extraction in Region::nets\n"
         "ERROR: RuntimeError: 'nets': The given layer is not an original layer\n")


def _crashing_tool(plan, calls, crash_where, *, returncode=1, output=CRASH):
    """Like _fake_tool, but the passes selected by ``crash_where(rd)`` die with a log."""
    def run(tool, argv, **kw):
        rd = _rd(argv)
        calls.append(rd)
        key = "antenna" if rd["decks"] == "antenna" else rd["run_mode"]
        _lyrdb(rd["report"], plan.get(key, []))     # a partial report is left behind
        if crash_where(rd):
            return {"status": "FAIL", "returncode": returncode, "log": "/r/crash.log",
                    "output": output}
        return {"status": "PASS", "returncode": 0, "log": None, "output": ""}
    return run


def test_deck_failure_describes_error_text_last_rule_and_exit():
    f = drc.deck_failure(CRASH, 1, mode="flat", log="/r/x.log")
    assert f["code"] == "KLAYOUT_DECK_ERROR" and f["last_rule"] == "DN.1" and f["exit"] == 1
    assert "nets" in f["error"] and f["mode"] == "flat" and "no verdict" in f["message"]
    assert drc.deck_failure("ok\nExecuting rule A\n", 0) is None
    # an ERROR line with exit 0 and a non-zero exit with a quiet log are both failures
    assert drc.deck_failure("ERROR: boom\n", 0)["error"] == "ERROR: boom"
    assert drc.deck_failure("quiet\n", 3)["error"] == "KLayout exited 3"


def test_flat_crash_with_partial_markers_is_an_error_and_never_clears_deep(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    # deep reports 3 markers in a foundry cell (would normally be cleared by flat);
    # the flat main pass dies after writing a partial, empty-looking report
    monkeypatch.setattr("mg.checks.run_tool", _crashing_tool(
        {"deep": [("DF.6_MV", STD)] * 3, "flat": []}, calls,
        lambda rd: rd["run_mode"] == "flat"))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.FAIL            # the deep FAIL stands
    assert res.violations == 3
    flat = res.raw["flat_run"]
    assert flat["verdict_kept"] == "deep" and flat["status"] == drc.DRCStatus.ERROR
    assert flat["deck_error"]["code"] == "KLAYOUT_DECK_ERROR"
    assert flat["deck_error"]["last_rule"] == "DN.1"
    assert "deep_discrepancy" not in res.raw          # nothing was cleared
    assert drc.reconcile([res], require=("klayout",)).verdict == drc.SignoffVerdict.FAIL
    assert res.as_dict()["flat_run"]["deck_error"]["error"].startswith("ERROR")


def test_flat_crash_in_the_antenna_pass_is_an_error(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _crashing_tool(
        {"deep": [("DF.6_MV", STD)], "flat": []}, calls,
        lambda rd: rd["decks"] == "antenna"))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.raw["flat_run"]["status"] == drc.DRCStatus.ERROR
    assert res.raw["flat_run"]["verdict_kept"] == "deep" and res.status == drc.DRCStatus.FAIL


def test_deep_crash_is_an_error_not_a_fail_or_clean(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    for code, rc in (("ERROR line, exit 1", 1), ("ERROR line, exit 0", 0)):
        monkeypatch.setattr("mg.checks.run_tool", _crashing_tool(
            {"deep": [("M1.1", "dut")]}, calls, lambda rd: True, returncode=rc))
        monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
        res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
        assert res.status == drc.DRCStatus.ERROR, code
        assert not res.conclusive and res.raw["deck_error"]["mode"] == "deep"
    assert [rd["run_mode"] for rd in calls] == ["deep", "deep"]      # no flat after an error
    sig = drc.reconcile([res], require=("klayout",))
    assert sig.verdict == drc.SignoffVerdict.ERROR and "not a pass" in sig.reason


def test_mim_f_crash_in_either_mode_is_an_error(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    monkeypatch.setattr("mg.checks.run_tool", _crashing_tool(
        {}, [], lambda rd: rd["run_mode"] == "flat" and rd["decks"] == "antenna"))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda self, *a, **k: MIM)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.ERROR
    assert res.raw["deck_error"]["code"] == "KLAYOUT_DECK_ERROR"


# ── flat is two passes whose reports are merged ────────────────────────────────

def test_flat_split_command_lines_keep_the_existing_deck_selection(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool(
        {"deep": [("DF.6_MV", STD)], "flat": []}, calls))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert [(rd["run_mode"], rd["decks"]) for _, rd in calls] == [
        ("deep", "all,-density,-dummy"),                    # deep: unchanged, one pass
        ("flat", "all,-density,-dummy,-antenna"),           # density/dummy stay excluded
        ("flat", "antenna")]
    reports = [rd["report"] for _, rd in calls]
    assert len(set(reports)) == 3 and all(r.endswith(".lyrdb") for r in reports)


@pytest.mark.parametrize("decks,expected", [
    ("all,-density,-dummy", ("all,-density,-dummy,-antenna", "antenna")),
    ("all", ("all,-antenna", "antenna")),
    ("all,-antenna", None),                 # caller already excludes antenna: no split
    ("metal1,via1", None),                  # antenna not selected: nothing to split
])
def test_split_antenna_selection(decks, expected):
    assert drc._split_antenna(decks) == expected


def test_flat_passes_are_merged_with_summed_counts_and_both_commands_kept(tmp_path, monkeypatch):
    _, gds = _pdk(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("mg.checks.run_tool", _fake_tool(
        {"deep": [("M1.1", "dut")] * 2 + [("ANT.16_i_ANT.6", "dut")] * 16,
         "flat": [("M1.1", "dut")] * 2, "antenna": [("ANT.16_i_ANT.6", "dut")] * 16}, calls))
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "dut", str(tmp_path / "w"))
    assert res.status == drc.DRCStatus.FAIL and res.violations == 18
    assert res.rules == {"M1.1": 2, "ANT.16_i_ANT.6": 16}
    assert res.raw["run_modes"] == ["deep", "flat"]
    flat = res.raw["flat_run"]
    assert flat["violations"] == 18 and len(flat["passes"]) == 2
    assert [p["decks"] for p in flat["passes"]] == ["all,-density,-dummy,-antenna", "antenna"]
    assert all("-rd" in p["command"] and p["report"] for p in flat["passes"])
    merged = Path(flat["report"])
    assert merged.name == "dut.klayout.flat.lyrdb"
    assert drc.parse_lyrdb(str(merged)) == (18, {"M1.1": 2, "ANT.16_i_ANT.6": 16})


def test_merge_lyrdb_unites_categories_and_items(tmp_path):
    def db(name, cats, items):
        body = "".join(f"<category><name>{c}</name><description/></category>" for c in cats)
        its = "".join(f"<item><category>'{c}'</category><cell>dut</cell></item>" for c in items)
        path = tmp_path / name
        path.write_text("<?xml version='1.0'?><report-database><top-cell>dut</top-cell>"
                        f"<categories>{body}</categories><cells/><items>{its}</items></report-database>")
        return str(path)
    out = drc.merge_lyrdb([db("a.lyrdb", ["A", "B"], ["A"]), db("b.lyrdb", ["B", "C"], ["C", "C"])],
                          str(tmp_path / "m.lyrdb"))
    import xml.etree.ElementTree as ET
    root = ET.parse(out).getroot()
    assert sorted(c.findtext("name") for c in root.find("categories")) == ["A", "B", "C"]
    assert drc.parse_lyrdb(out) == (3, {"A": 1, "C": 2})
    other = tmp_path / "x.lyrdb"
    other.write_text("<report-database><top-cell>other</top-cell><items/></report-database>")
    with pytest.raises(ValueError, match="top cells"):
        drc.merge_lyrdb([db("c.lyrdb", ["A"], []), str(other)], str(tmp_path / "bad.lyrdb"))
