"""sky130A KLayout DRC sign-off (foundry deck ``sky130A_mr.drc``).

Properties under test:

* the sky130 deck is found through the profile, and sky130 requires both
  Magic and KLayout, so ``all_pass`` can no longer be Magic-only;
* a deliberate met1 width violation is reported by rule, by the real deck;
* an engine that crashed, produced no report, or did not finish the deck is
  an ERROR, never a clean run;
* GF180 deck resolution and invocation are unchanged.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg import drc, pdk_profile                                    # noqa: E402
from mg.drc import DRCStatus, SignoffVerdict                       # noqa: E402

SKY = pdk_profile.load("sky130A")
HAVE_SKY = SKY.installed()
HAVE_DECK = HAVE_SKY and (SKY.path() / "libs.tech/klayout/drc/sky130A_mr.drc").is_file()
HAVE_KLAYOUT = bool(drc._config.resolve_klayout().ok)

COMPLETE_LOG = "Args:\n\tfeol: true\n\tbeol: true\nrelease 2024.2.11_01.09\n"
EMPTY_RDB = ('<?xml version="1.0" encoding="utf-8"?><report-database>'
             '<categories/><cells/><items/></report-database>')


def _gds_met1_narrow(path, width=0.10, cell="narrow"):
    """A GDS whose only shape is a met1 (68/20) wire narrower than 0.14 um."""
    import klayout.db as kdb
    ly = kdb.Layout()
    ly.dbu = 0.001
    top = ly.create_cell(cell)
    top.shapes(ly.layer(68, 20)).insert(kdb.DBox(0, 0, width, 1.0))
    ly.write(str(path))
    return cell


# ── profile and deck discovery ───────────────────────────────────────

def test_profile_requires_both_engines():
    assert SKY.drc_engines == ["magic", "klayout"]
    assert SKY.drc_primary == "klayout"
    assert SKY.verification["klayout_deck"].endswith("sky130A_mr.drc")


@pytest.mark.skipif(not HAVE_DECK, reason="sky130A deck not installed")
def test_sky130_deck_is_found():
    with SKY.env():
        deck = drc.sky130_klayout_deck()
    assert deck and Path(deck).name == "sky130A_mr.drc" and Path(deck).is_file()


def test_missing_klayout_is_not_a_pass_for_sky130():
    magic = drc.DRCResult(engine="magic", status=DRCStatus.CLEAN, violations=0, gds_sha256="x")
    absent = drc.DRCResult(engine="klayout", status=DRCStatus.NOT_CONFIGURED,
                           message="no deck", gds_sha256="x")
    s = drc.reconcile([magic, absent], primary=SKY.drc_primary, require=SKY.drc_engines)
    assert s.verdict != SignoffVerdict.PASS and not s.passed


# ── the real deck ────────────────────────────────────────────────────

@pytest.mark.skipif(not (HAVE_DECK and HAVE_KLAYOUT), reason="sky130A deck or KLayout missing")
def test_met1_width_violation_is_flagged_by_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_KLAYOUT_THREADS", "1")
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    gds = tmp_path / "narrow.gds"
    cell = _gds_met1_narrow(gds)
    with SKY.env():
        res = drc.KLayoutDRC().run(str(gds), cell, str(tmp_path / "w"))
    assert res.status == DRCStatus.FAIL, res.message
    assert res.rules.get("m1.1", 0) >= 1, res.rules
    assert res.report_path and os.path.isfile(res.report_path)
    assert res.deck_config["family"] == "sky130"


@pytest.mark.skipif(not (HAVE_DECK and HAVE_KLAYOUT), reason="sky130A deck or KLayout missing")
def test_legal_met1_width_is_not_flagged_as_m1_1(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_KLAYOUT_THREADS", "1")
    gds = tmp_path / "wide.gds"
    cell = _gds_met1_narrow(gds, width=0.50, cell="wide")
    with SKY.env():
        res = drc.KLayoutDRC().run(str(gds), cell, str(tmp_path / "w"))
    assert res.status in (DRCStatus.CLEAN, DRCStatus.FAIL), res.message
    assert "m1.1" not in res.rules


# ── an engine that did not finish is never clean ─────────────────────

def _fake_sky130(tmp_path, monkeypatch):
    pdk = tmp_path / "sky130A"
    deck = pdk / "libs.tech/klayout/drc/sky130A_mr.drc"
    deck.parent.mkdir(parents=True)
    deck.write_text("# deck fixture")
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    monkeypatch.setattr(drc._config, "pdk_config",
                        lambda: SimpleNamespace(path=pdk, pdk="sky130A"))
    monkeypatch.setattr(drc._config, "resolve_klayout",
                        lambda: SimpleNamespace(ok=True, path="/pinned/klayout",
                                                version=(0, 30, 10), version_string="0.30.10"))
    gds = tmp_path / "x.gds"
    gds.write_bytes(b"gds")
    return deck, gds


def _run_with(tmp_path, monkeypatch, *, write_report, returncode=0, output=COMPLETE_LOG):
    deck, gds = _fake_sky130(tmp_path, monkeypatch)
    seen = {}

    def fake_run_tool(tool, argv, **kw):
        seen["argv"] = list(argv)
        if write_report is not None:
            rep = [a.split("=", 1)[1] for a in argv if a.startswith("report=")][0]
            Path(rep).write_text(write_report)
        return {"status": "PASS" if returncode == 0 else "FAIL", "output": output,
                "returncode": returncode, "log": str(tmp_path / "klayout.log")}

    import mg.checks
    monkeypatch.setattr(mg.checks, "run_tool", fake_run_tool)
    res = drc.KLayoutDRC().run(str(gds), "x", str(tmp_path / "w"))
    return res, seen["argv"], deck


def test_no_report_is_error_not_clean(tmp_path, monkeypatch):
    res, _, _ = _run_with(tmp_path, monkeypatch, write_report=None)
    assert res.status == DRCStatus.ERROR and not res.clean


def test_crash_with_empty_report_is_error_not_clean(tmp_path, monkeypatch):
    res, _, _ = _run_with(tmp_path, monkeypatch, write_report=EMPTY_RDB, returncode=1)
    assert res.status == DRCStatus.ERROR and not res.clean


def test_deck_that_did_not_finish_is_error_not_clean(tmp_path, monkeypatch):
    res, _, _ = _run_with(tmp_path, monkeypatch, write_report=EMPTY_RDB,
                          output="Args:\nTraceback: ruby error\n")
    assert res.status == DRCStatus.ERROR and not res.clean


def test_malformed_report_is_error(tmp_path, monkeypatch):
    res, _, _ = _run_with(tmp_path, monkeypatch, write_report="<not xml")
    assert res.status == DRCStatus.ERROR


def test_finished_empty_report_is_clean_and_switches_are_explicit(tmp_path, monkeypatch):
    res, argv, deck = _run_with(tmp_path, monkeypatch, write_report=EMPTY_RDB)
    assert res.status == DRCStatus.CLEAN
    assert str(deck) in argv
    # The deck defaults feol/beol to OFF when omitted, which would silently
    # run nothing; every switch must therefore be passed explicitly.
    for want in ("feol=true", "beol=true", "offgrid=true", "seal=false",
                 "floating_met=false", "sram_exclude=false", "top_cell=x"):
        assert want in argv, want
    assert not any(a.startswith(("variant=", "decks=", "run_mode=")) for a in argv)
    assert res.deck_config["enabled"] == ["feol", "beol", "offgrid"]
    assert "seal" in " ".join(res.deck_config["disabled"])


def test_violations_are_counted_by_rule(tmp_path, monkeypatch):
    rdb = ('<?xml version="1.0"?><report-database><items>'
           '<item><category>m1.1</category></item><item><category>m1.1</category></item>'
           '<item><category>licon.1</category></item></items></report-database>')
    res, _, _ = _run_with(tmp_path, monkeypatch, write_report=rdb)
    assert res.status == DRCStatus.FAIL
    assert res.violations == 3 and res.rules == {"m1.1": 2, "licon.1": 1}


# ── GF180 is unchanged ───────────────────────────────────────────────

def test_gf180_deck_resolution_unchanged(tmp_path, monkeypatch):
    pdk = tmp_path / "gf180mcuD"
    deck = pdk / "libs.tech/klayout/tech/drc/gf180mcu.drc"
    deck.parent.mkdir(parents=True)
    deck.write_text("# gf180 deck")
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    cfg = SimpleNamespace(path=pdk, pdk="gf180mcuD")
    assert drc.klayout_deck(cfg) == str(deck)
    monkeypatch.setenv("MG_KLAYOUT_DECK", str(deck))
    assert drc.klayout_deck(cfg) == str(deck)
    monkeypatch.setenv("MG_KLAYOUT_DECK", str(tmp_path / "nope.drc"))
    assert drc.klayout_deck(cfg) is None


def test_gf180_invocation_unchanged(tmp_path, monkeypatch):
    pdk = tmp_path / "gf180mcuD"
    deck = pdk / "libs.tech/klayout/tech/drc/gf180mcu.drc"
    deck.parent.mkdir(parents=True)
    deck.write_text("# gf180 deck")
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    monkeypatch.setattr(drc._config, "pdk_config",
                        lambda: SimpleNamespace(path=pdk, pdk="gf180mcuD"))
    monkeypatch.setattr(drc._config, "resolve_klayout",
                        lambda: SimpleNamespace(ok=True, path="/pinned/klayout",
                                                version=(0, 30, 10), version_string="0.30.10"))
    gds = tmp_path / "x.gds"
    gds.write_bytes(b"gds")
    seen = {}

    def fake_run_tool(tool, argv, **kw):
        seen["argv"] = list(argv)
        rep = [a.split("=", 1)[1] for a in argv if a.startswith("report=")][0]
        Path(rep).write_text(EMPTY_RDB)
        return {"status": "PASS", "output": "", "returncode": 0, "log": None}

    import mg.checks
    monkeypatch.setattr(mg.checks, "run_tool", fake_run_tool)
    monkeypatch.setattr(drc.KLayoutDRC, "_mim_config", lambda *a, **k: None)
    res = drc.KLayoutDRC().run(str(gds), "x", str(tmp_path / "w"))
    argv = seen["argv"]
    assert res.status == DRCStatus.CLEAN
    assert argv[:4] == ["/pinned/klayout", "-b", "-r", str(deck)]
    for want in ("variant=D", "run_mode=deep", f"decks={drc.CELL_DECKS}", "workers=1",
                 "topcell=x"):
        assert want in argv, want
    assert not any(a.startswith(("feol=", "beol=", "seal=", "top_cell=")) for a in argv)
