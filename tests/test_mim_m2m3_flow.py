"""End to end: an M2/M3 MIM through spice_to_gds_with_checks, real tools."""
import hashlib
import json
from pathlib import Path

import pytest

from mg import config

pytestmark = pytest.mark.skipif(
    not (config.resolve_magic().ok and config.resolve_klayout().ok and config.resolve_netgen().ok),
    reason="Magic, KLayout and netgen are required")

NETLIST = Path(__file__).parent / "netlists_extra" / "rc_filter_m2m3.spice"


def _sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    from mg.pipeline import spice_to_gds_with_checks
    cfg = config.pdk_config()
    watched = [Path(cfg.magic_techfile), Path(cfg.path) / "libs.tech/netgen/gf180mcuD_setup.tcl"]
    before = [_sha(p) for p in watched if p.is_file()]
    r = spice_to_gds_with_checks(NETLIST.read_text(), outdir=str(tmp_path_factory.mktemp("m2m3")), verbosity=0)
    r["_pdk_unchanged"] = before == [_sha(p) for p in watched if p.is_file()]
    return r


def test_all_four_legs_pass(result):
    assert result["all_pass"], result.get("drc_report")
    assert result["lvs"]["match"] and result["verification"]["clean"]
    assert result["drc"]["clean"]


def test_signoff_states_its_deck_configuration(result):
    k = next(e for e in result["drc_signoff"]["results"] if e["engine"] == "klayout")
    dc = k["deck_config"]
    assert (dc["variant"], dc["mim_option"]) == ("F", "A")
    assert dc["per_mode"]["deep"]["status"] == dc["per_mode"]["flat"]["status"] == "CLEAN"
    assert dc["stacks"]["m2m3"] == 1


def test_patch_provenance_is_in_every_stage_that_needs_it(result):
    for stage in ("drc", "lvs", "pex"):
        rec = result[stage]["compatibility"]
        assert rec["patch"] == "gf180-mim-m2m3"
        # DRC does not depend on the density, so it has no schematic to read it from
        assert rec["model_source"] == ("default" if stage == "drc" else "netlist")
        assert _sha(rec["patched_tech"]) == rec["patched_sha256"]
        assert Path(rec["manifest"]).is_file()
    assert result["lvs"]["netgen_compatibility"]["added"].endswith("cap_mim_2f0_m2m3_noshield")
    assert result["_pdk_unchanged"]


def test_pex_netlist_contains_the_capacitor(result):
    text = Path(result["pex"]["pex_path"]).read_text()
    assert "cap_mim_2f0_m2m3_noshield" in text and "c_width=5u" in text.replace(" ", "")
