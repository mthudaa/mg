"""IHP stack selection, model dispatch and local qualification checks."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import gdstk
import pytest

from mg import device_generator as dev, pdk_profile as profiles
from mg.agent.cli import UsageError
from mg.agent.handlers.verify import profile_for_gds
from mg.analysis import Testbench as Bench
from mg.netlist_check import check_netlist

INV = """.subckt inv A Y VDD VSS
XN Y A VSS VSS sg13_lv_nmos w=1u l=0.13u ng=1
XP Y A VDD VDD sg13_lv_pmos w=2u l=0.13u ng=1
.ends inv
"""
PDKS = [dev.G2, dev.CMOS]


@pytest.mark.parametrize("alias,name", [("SG13G2", dev.G2), ("SG13CMOS", dev.CMOS),
                                        ("sg13cmos5l", dev.CMOS), ("ihp-sg13cmos", dev.CMOS)])
def test_choose_stack(alias, name):
    prof = profiles.for_netlist(INV, alias)
    assert prof.name == name and prof.supply_v == 1.2
    assert not prof.glayout_pdk and len(prof.models(layout_only=True)) == (12 if name == dev.G2 else 9)
    assert len(prof.layer_map) == (7 if name == dev.G2 else 5)
    assert prof.layer_gds("met5") == ((67, 0) if name == dev.G2 else (126, 0))
    assert bool(prof.device("npn13G2")) == bool(prof.device("cap_cmim")) == (name == dev.G2)
    before = os.getenv("PDK")
    with prof.env():
        assert os.environ["PDK"] == name
        assert os.environ["STD_CELL_LIBRARY"] == prof.family+"_stdcell"
    assert os.getenv("PDK") == before


def test_ambiguous_and_mixed_models():
    with pytest.raises(profiles.AmbiguousIHP):
        profiles.for_netlist(INV)
    with pytest.raises(profiles.ProfileError):
        profiles.for_netlist(INV, "sky130A")
    incompatible = INV.replace("sg13_lv_nmos", "nfet_03v3")
    with pytest.raises(profiles.ProfileError):
        profiles.for_netlist(incompatible, dev.CMOS)
    hbt = ".subckt h C B E S\nXQ1 C B E S npn13G2\n.ends"
    assert profiles.for_netlist(hbt).name == dev.G2
    with pytest.raises(profiles.ProfileError):
        profiles.for_netlist(hbt, dev.CMOS)
    with pytest.raises(profiles.ProfileError):
        profiles.resolve("sg13g2").model_sections(["mos"], "bad")


@pytest.mark.parametrize("name", PDKS)
def test_gate_dimensions_and_deck(name):
    profile = profiles.by_name(name)
    codes = lambda source: {e["code"] for e in check_netlist(source, profile)["issues"]}
    assert not codes(INV)
    assert "FINGER_COUNT" in codes(INV.replace("ng=1", "nf=2"))
    assert "SIZE_RANGE" in codes(INV.replace("ng=1", "ng=8"))
    assert "UNIT_MISSING" in codes(INV.replace("1u", "1"))
    tb = Bench(INV.replace("lv_pmos", "hv_pmos"), "inv", pdk=name, corner="ss")
    assert [Path(line.split("'")[1]).name for line in tb.lib_lines()] == [
        "cornerMOSlv.lib", "cornerMOShv.lib"]
    assert all(line.endswith("mos_ss") for line in tb.lib_lines())
    assert any("psp103_nqs.osdi" in line for line in profile.spiceinit)
    assert profile.model_sections(["bjt", "res"], "ff") == [
        ("cornerRES.lib", "res_typ"),
        ("cornerHBT.lib", "hbt_typ") if name == dev.G2 else ("cornerPNP.lib", "typ")]


def test_gds_shared_metal_requires_pdk(tmp_path):
    lib = gdstk.Library()
    cell = lib.new_cell("lower")
    for i in (8, 30):
        cell.add(gdstk.rectangle((0, 0), (1, 2), layer=i))
    gds = tmp_path/"inv.gds"
    lib.write_gds(gds)
    for args in ({}, {"pdk": "gf180mcuD"}):
        with pytest.raises(UsageError):
            profile_for_gds(args, gds)
    assert profile_for_gds({"pdk": "sg13cmos"}, gds).name == dev.CMOS
    cell.add(gdstk.rectangle((0, 0), (4, 4), layer=134))
    lib.write_gds(gds)
    with pytest.raises(UsageError):
        profile_for_gds({"pdk": "sg13cmos"}, gds)
    assert profile_for_gds({"pdk": "sg13g2"}, gds).name == dev.G2


@pytest.mark.parametrize("name", PDKS)
@pytest.mark.parametrize("kind", dev.PLANAR)
def test_ihp_planar_geometry(name, kind, tmp_path):
    spec = dev.spec_for(dict(kind=kind, pdk=name))
    files = {}
    interface, coverage = dev.export(spec, dev.planar(spec), tmp_path, files)
    assert coverage["status"] == "PASS"
    assert dev.verify_planar(files["gds"], spec, interface)["status"] == "PASS"
    assert dev.metal(name, 5) == ((134, 0) if name == dev.G2 else (126, 0))
    assert dev.via_layer(name, 5) == ((133, 0) if name == dev.G2 else (125, 0))
    assert "TopMetal2" not in files["lef"].read_text() or name == dev.G2


@pytest.mark.parametrize("name", PDKS)
def test_ihp_pex_models_and_simulator(tmp_path, name):
    from mg.inductor import sheet_parameters
    from mg.planar_em import stack
    profile = profiles.by_name(name)
    if not profile.installed() or not shutil.which("ngspice"):
        pytest.skip("needs installed IHP OSDI models and ngspice")
    assert profile.validate_path() == profile.path().resolve()
    assert stack(profile)[0][5]["thickness_um"] == (3 if name == dev.G2 else 2)
    assert sheet_parameters(profile, ["TopMetal1"])[1]["TopMetal1"] == .018
    deck = tmp_path/"inv.spice"
    deck.write_text(INV)
    cli = Path(__file__).resolve().parents[1]/"scripts/mg"
    for value in (0, 1.2):
        result = subprocess.run([str(cli), "sim", "run", str(deck), "--pdk", name,
                                 "--supplies", json.dumps(dict(A=value, VDD=1.2, VSS=0)),
                                 "--analysis", "op", "--probes", "Y"], capture_output=True,
                                text=True, timeout=60, env=dict(os.environ, MG_OUT=str(tmp_path),
                                MG_NGSPICE_THREADS="1", OMP_NUM_THREADS="1"))
        data = json.loads(result.stdout)
        assert data["status"] == "PASS", data["summary"]
        assert data["metrics"]["op"]["Y"] == pytest.approx(1.2-value, abs=.001)


@pytest.mark.parametrize("name", PDKS)
def test_outside_cell_drc_marker(tmp_path, name):
    """A width marker can be completely outside a one-rectangle top cell."""
    from mg import config
    profile = profiles.by_name(name)
    if not profile.installed():
        pytest.skip("needs installed IHP PDK")
    with profile.env():
        if not config.resolve_magic().ok or not config.resolve_klayout().ok:
            pytest.skip("needs Magic and KLayout")
    lib = gdstk.Library()
    lib.new_cell("narrow").add(gdstk.rectangle((0, 0), (.05, 5), layer=8))
    gds = tmp_path/"narrow.gds"
    lib.write_gds(gds)
    cli = Path(__file__).resolve().parents[1]/"scripts/mg"
    result = subprocess.run([str(cli), "verify", "drc", str(gds), "--pdk", name, "--wait-s", "180"],
                            capture_output=True, text=True, timeout=200, env=dict(os.environ, MG_OUT=str(tmp_path)))
    data = json.loads(result.stdout)
    assert data["status"] == "FAIL", data["summary"]
    for engine in ("magic", "klayout"):
        assert data["metrics"]["engines"][engine]["violations"] > 0
