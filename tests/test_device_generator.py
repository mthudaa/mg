"""Regression checks for the stand-alone device catalogue, views and guardrails."""
import json
from types import SimpleNamespace

import pytest

from mg import device_generator as dev
from mg import magic_compat
from mg.agent import registry
from mg.agent.handlers import device as handler
from mg.composition import digest
from mg.pdk_profile import by_name


def test_discovery_is_separate_from_router():
    assert registry.load_handler(registry.get("device.generate")) is handler.generate
    assert {"device_generate", "device_list"} <= {t["name"] for t in registry.mcp_tools()}
    for pdk in dev.NATIVE:
        result = handler.catalog({"pdk": pdk}, None)
        assert result.status == "PASS"
        assert {"diode_n", "diode_p", "nmos_hv", "pmos_hv", "moscap_n", "metal_res",
                "diff_res_n"} <= set(result.metrics["native"])
    assert "npn" not in dev.NATIVE[dev.GF]
    assert not by_name(dev.GF).device("nfet_06v0").layout


@pytest.mark.parametrize("args", [
    {"kind": "unknown"}, {"kind": "npn"}, {"kind": "diode_n", "name": "../x"},
    {"kind": "nmos_hv", "name": "nfet_06v0"}, {"kind": "pmos_hv", "length_um": 0.54},
    {"kind": "spiral", "turns": 0}, {"kind": "balun", "outer_um": 40},
    {"kind": "transmission_line", "fingers": 4}, {"kind": "mom_cap", "fingers": 9},
    {"kind": "mom_cap", "length_um": 10, "spacing_um": 15},
    {"kind": "loop_antenna", "turns": 2}, {"kind": "moscap_n", "width_um": 1.005},
    {"kind": "varactor_p", "pdk": dev.SKY}, {"kind": "diode_n", "pdk": "not_a_pdk"},
    {"kind": "poly_0p35", "pdk": dev.SKY, "width_um": 1},
])
def test_invalid_inputs(args):
    with pytest.raises(ValueError):
        dev.spec_for(args)


@pytest.mark.parametrize("pdk", [dev.GF, dev.SKY])
@pytest.mark.parametrize("kind", dev.PLANAR)
def test_planar_geometry(tmp_path, kind, pdk):
    spec = dev.spec_for(dict(kind=kind, pdk=pdk))
    files = {}
    interface, check = dev.export(spec, dev.planar(spec), tmp_path, files)
    assert check["status"] == "PASS"
    assert interface["bounds"][:2] == [0, 0]
    result = dev.verify_planar(files["gds"], spec, interface)
    assert result["status"] == "PASS"
    assert all("PIN " + pin["name"] in files["lef"].read_text() for pin in interface["pins"])
    if kind in ("balun", "transformer"):
        assert len(result["groups"]) == 2 and result["via_count"] > 0
        assert ("CT" in result["groups"][1]) == (kind == "balun")
    if kind == "mom_cap":
        assert result["groups"] == [["P"], ["N"]]


@pytest.mark.parametrize("kind", ["spiral", "center_tapped_inductor", "balun", "transformer",
                                  "differential_inductor", "loop_antenna"])
def test_square_windings(tmp_path, kind):
    spec = dev.spec_for(dict(kind=kind, shape="square", width_um=4, outer_um=120))
    files = {}
    interface, _ = dev.export(spec, dev.planar(spec), tmp_path, files)
    dev.verify_planar(files["gds"], spec, interface)


def test_missing_underpass_contacts_rejected(tmp_path):
    spec = dev.spec_for(dict(kind="balun"))
    layout, cell, pins = dev.planar(spec)
    cell.shapes(layout.layer(*dev.via_layer(dev.GF, 3))).clear()
    files = {}
    interface, _ = dev.export(spec, (layout, cell, pins), tmp_path, files)
    with pytest.raises(ValueError, match="floating conductor"):
        dev.verify_planar(files["gds"], spec, interface)


def test_shorted_fingers_rejected(tmp_path):
    spec = dev.spec_for(dict(kind="mom_cap"))
    layout, cell, pins = dev.planar(spec)
    cell.shapes(layout.layer(*dev.metal(dev.GF, 4))).insert(dev.db.Box(0, 0, 33000, 1000))
    files = {}
    interface, _ = dev.export(spec, (layout, cell, pins), tmp_path, files)
    with pytest.raises(ValueError):
        dev.verify_planar(files["gds"], spec, interface)


def test_mom_deck_check():
    text = ".subckt comb P N\nC0 N P 18f\nC1 P VSUBS 4f\nC2 N VSUBS 5f\n.ends"
    result = dev.mom_caps(text, "comb")
    assert result == pytest.approx(dict(np=18e-15, ps=4e-15, ns=5e-15), abs=1e-22)
    for invalid in (text.replace("N P", "N VSUBS"), text.replace("18f", "-1f"),
                    text.replace("C2", "X2"), text.replace(".ends", "")):
        with pytest.raises(ValueError):
            dev.mom_caps(invalid, "comb")


def test_pvar_import_fix_changes_only_specific_anchor():
    old = " templayer pfetarea DIFF\n and-not NPLUS\n and-not DUALGATE\n and POLY"
    text = old + "\n layer nwell pfetarea\n grow 310\n layer pvar POLY\n and DIFF\n and PPLUS\n and-not nwelldef"
    assert magic_compat.patch_pvar_import(old) == (old, False)
    fixed, applied = magic_compat.patch_pvar_import(text)
    assert applied and "and-not pvar_only" in fixed
    assert magic_compat.patch_pvar_import(fixed) == (fixed, False)


def test_sky_diode_units_are_separate():
    s = dev.spec_for(dict(kind="diode_n", pdk=dev.SKY))
    assert "area=2 perim=6" in dev.reference(s, ["A", "K"])
    assert "area=2e+12 perim=6000000" in dev.reference(s, ["A", "K"], magic_units=True)


def test_preview_and_hashes(tmp_path):
    profile = by_name(dev.GF)
    if not profile.installed():
        pytest.skip("needs installed GF180")
    ctx = SimpleNamespace(run_dir=tmp_path, stage=lambda msg: None)
    result = handler.generate(dict(kind="balun", preview_only=True), ctx)
    assert result.status == "NOT RUN"
    data = json.loads((tmp_path / "device.json").read_text())
    assert data["pdk"] == dev.GF
    assert data["checks"]["drc"]["status"] == "NOT RUN"
    assert data["checks"]["lvs"]["status"] == "NOT AVAILABLE"
    for key, rel in data["files"].items():
        assert data["hashes"][key] == digest(tmp_path / rel)


@pytest.mark.parametrize("pdk,kind", [(dev.GF, "diode_n"), (dev.GF, "nmos_hv"),
                                        (dev.GF, "varactor_p"), (dev.SKY, "poly_0p35")])
def test_real_pcell_terminals(tmp_path, pdk, kind):
    from mg import config
    profile = by_name(pdk)
    if not profile.installed() or not config.resolve_magic().ok:
        pytest.skip("needs local Magic and PDK")
    spec = dev.spec_for(dict(kind=kind, pdk=pdk))
    files = {}
    interface, coverage = dev.export(spec, dev.native(spec, profile, tmp_path), tmp_path, files)
    assert coverage["shapes_checked"] == len(interface["pins"])
    assert spec["model"] in files["spice"].read_text()
    if kind == "poly_0p35":
        assert magic_compat.narrow_urpm_cell(files["gds"], spec["cell"])
    if kind == "varactor_p":
        from mg.mim_m2m3 import detect_cap_stacks
        assert detect_cap_stacks(str(files["gds"]), spec["cell"], include_pvar=True)["pvar"] == 1


def test_short_pmos_landing_preserves_sd_clearance(tmp_path):
    from mg import config
    profile = by_name(dev.GF)
    if not profile.installed() or not config.resolve_magic().ok:
        pytest.skip("needs local Magic and PDK")
    spec = dev.spec_for(dict(kind="pmos_hv", width_um=4, length_um=0.55))
    layout, cell, pins = dev.native(spec, profile, tmp_path)
    region = dev.db.Region(cell.shapes(layout.layer(*dev.metal(dev.GF, 1)))).merged()
    assert pins["G"][1].area() >= 144400
    assert region.space_check(230).is_empty()
