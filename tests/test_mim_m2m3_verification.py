"""Verification of the Metal2/Metal3 MIM: run-local patches, deck configuration.

The patch is applied only to a layout that contains such a capacitor, is
written to the run directory with provenance, and never touches the installed
PDK. The KLayout sign-off names the deck configuration it used.
"""
import hashlib
import json
import uuid
from pathlib import Path

import pytest

from mg import config, mim_m2m3, passives, pdk_profile
from mg.drc import DRCStatus, KLayoutDRC


needs_magic = pytest.mark.skipif(not config.resolve_magic().ok, reason="Magic not available")
needs_klayout = pytest.mark.skipif(not config.resolve_klayout().ok, reason="KLayout not available")


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def write_cap(tmp_path, stack, size=5.0, name=None):
    c = passives.mim_cap(size, stack=stack).copy()
    # a unique, shell-safe name: gdsfactory suffixes a repeated name with "$N"
    c.name = f"{name or 'mim_' + stack}_{uuid.uuid4().hex[:8]}"
    path = tmp_path / f"{c.name}.gds"
    # foundry database unit: the process-wide gdsfactory precision becomes 5 nm
    # once another test has activated the glayout gf180 PDK (deck rule DBU)
    from mg.utils import write_gds_foundry
    write_gds_foundry(c, path)
    import gdstk
    # gdsfactory may suffix the cell name ("$4") when a name repeats in a process
    return str(path), gdstk.read_gds(str(path)).top_level()[0].name


@pytest.fixture
def cfg():
    c = config.pdk_config()
    if not Path(c.magic_techfile).is_file():
        pytest.skip("gf180mcuD Magic technology not installed")
    return c



def test_stack_detection_is_geometric(tmp_path):
    g23, c23 = write_cap(tmp_path, "m2m3")
    g45, c45 = write_cap(tmp_path, "m4m5")
    assert mim_m2m3.detect_cap_stacks(g23, c23) == {"m2m3": 1, "m4m5": 0, "other": 0}
    assert mim_m2m3.detect_cap_stacks(g45, c45) == {"m2m3": 0, "m4m5": 1, "other": 0}


def test_patch_is_not_applied_without_an_m2m3_cap(tmp_path, cfg):
    g45, c45 = write_cap(tmp_path, "m4m5")
    assert mim_m2m3.prepare_compat(tmp_path / "w", g45, cfg, cell=c45, m2m3_only=True) is None
    rec = mim_m2m3.prepare_compat(tmp_path / "w2", g45, cfg, cell=c45)
    assert rec is None or rec["patch"] == "gf180-native-nbase-missing-nwell"
    assert not any("mimcap2" in p.read_text() for p in (tmp_path).rglob("*.tech"))


def test_patch_is_run_local_with_provenance_and_leaves_the_pdk_alone(tmp_path, cfg):
    original = Path(cfg.magic_techfile)
    before = sha(original)
    g, name = write_cap(tmp_path, "m2m3")
    rec = mim_m2m3.prepare_compat(tmp_path / "run", g, cfg, cell=name,
                                  netlist_text="XC1 a b cap_mim_1f5_m2m3_noshield c_width=5u c_length=5u")
    assert sha(original) == before
    assert rec["patch"] == "gf180-mim-m2m3" and rec["installed_pdk_modified"] is False
    assert rec["model"] == "cap_mim_1f5_m2m3_noshield" and rec["model_source"] == "netlist"
    patched = Path(rec["patched_tech"])
    assert tmp_path in patched.parents and patched != original
    assert sha(patched) == rec["patched_sha256"] and sha(original) == rec["original_sha256"]
    text = patched.read_text()
    assert "device csubcircuit cap_mim_1f5_m2m3_noshield *mimcap2 *m2" in text
    assert "mimcap2" not in original.read_text()
    assert Path(rec["rcfile"]).read_text().count("tech load") == 1
    manifest = json.loads(Path(rec["manifest"]).read_text())
    assert manifest["patches"][-1]["name"] == "gf180-mim-m2m3"
    assert manifest["patches"][-1]["output_sha256"] == rec["patched_sha256"]


def test_model_defaults_are_recorded(tmp_path, cfg):
    g, name = write_cap(tmp_path, "m2m3")
    rec = mim_m2m3.prepare_compat(tmp_path / "r", g, cfg, cell=name)
    assert (rec["model"], rec["model_source"]) == ("cap_mim_2f0_m2m3_noshield", "default")
    with pytest.raises(mim_m2m3.MimPatchError):
        mim_m2m3.resolve_model(None, "XC1 a b cap_mim_1f0_m2m3_noshield\nXC2 a b cap_mim_2f0_m2m3_noshield")


def test_unexpected_technology_text_is_refused_not_guessed():
    with pytest.raises(mim_m2m3.MimPatchError, match="anchor"):
        mim_m2m3.patch_magic_tech("tech\n gf180\nend\n")
    with pytest.raises(mim_m2m3.MimPatchError):
        mim_m2m3.patch_magic_tech("x", "cap_mim_2f0_m4m5_noshield")


def test_netgen_setup_patch_registers_the_class(tmp_path, cfg):
    setup = Path(cfg.path) / "libs.tech/netgen/gf180mcuD_setup.tcl"
    if not setup.is_file():
        pytest.skip("netgen setup not installed")
    before = sha(setup)
    text, rec = mim_m2m3.netgen_setup_compat(setup.read_text(), tmp_path, model="cap_mim_2f0_m2m3_noshield",
                                             original_path=str(setup))
    assert "lappend devices cap_mim_2f0_m2m3_noshield\n" in text
    assert sha(setup) == before and rec["installed_pdk_modified"] is False
    assert Path(rec["manifest"]).is_file() and tmp_path in Path(rec["manifest"]).parents


def test_mixed_layout_has_no_configuration(tmp_path, cfg):
    import gdstk
    a, an = write_cap(tmp_path, "m2m3", name="cap_a")
    b, bn = write_cap(tmp_path, "m4m5", name="cap_b")
    lib = gdstk.Library()
    top = lib.new_cell("mixed")
    for path, name, dx in ((a, an, 0), (b, bn, 60)):
        sub = gdstk.read_gds(path)
        for cell in sub.cells:
            if cell.name not in {c.name for c in lib.cells}:
                lib.add(cell)
        top.add(gdstk.Reference(next(c for c in lib.cells if c.name == name), (dx, 0)))
    out = tmp_path / "mixed.gds"
    lib.write_gds(str(out))
    stacks = mim_m2m3.detect_cap_stacks(str(out), "mixed")
    assert stacks["m2m3"] == 1 and stacks["m4m5"] == 1
    with pytest.raises(mim_m2m3.MimPatchError, match="mixes"):
        mim_m2m3.deck_config(pdk_profile.load("gf180mcuD"), stacks)
    with pytest.raises(mim_m2m3.MimPatchError, match="mixes"):
        mim_m2m3.prepare_compat(tmp_path / "r", str(out), cfg, cell="mixed")
    res = KLayoutDRC().run(str(out), "mixed", str(tmp_path / "k"))
    assert res.status == DRCStatus.ERROR and "mixes" in res.message


def test_deck_configuration_selection():
    prof = pdk_profile.load("gf180mcuD")
    assert mim_m2m3.deck_config(prof, {"m2m3": 0, "m4m5": 3, "other": 0}) is None
    cfg = mim_m2m3.deck_config(prof, {"m2m3": 2, "m4m5": 0, "other": 0})
    assert (cfg["variant"], cfg["mim_option"], cfg["modes"]) == ("F", "A", ["deep", "flat"])
    assert mim_m2m3.ordinary_deck_config("D") == {
        "variant": "D", "metal_top": "11K", "mim_option": "B", "metal_level": "5LM", "modes": ["deep"]}


@needs_klayout
def test_monolithic_deck_override_is_not_silently_used(tmp_path, monkeypatch):
    g, name = write_cap(tmp_path, "m2m3")
    fake = tmp_path / "gf180mcu.drc"
    fake.write_text("# not a deck\n")
    monkeypatch.setenv("MG_KLAYOUT_DECK", str(fake))
    res = KLayoutDRC().run(g, name, str(tmp_path / "k"))
    assert res.status == DRCStatus.NOT_CONFIGURED
    assert "variant=F" in res.message


@needs_magic
def test_magic_extracts_the_m2m3_capacitor_only_with_the_patch(tmp_path, cfg):
    from mg.checks import extract_layout_netlist
    g, name = write_cap(tmp_path, "m2m3", size=6.0)
    import gdstk
    lib = gdstk.read_gds(g)
    top = next(c for c in lib.cells if c.name == name)
    off = 3.0 + passives._A_PLATE_EXT + passives._A_PORT_GAP + passives._A_PAD / 2     # pad centres
    top.add(gdstk.Label("a", (-off, 0), layer=42, texttype=10), gdstk.Label("b", (off, 0), layer=42, texttype=10))
    lib.write_gds(g)
    r = extract_layout_netlist(g, name, str(tmp_path / "x"), netlist_text=
                               "XC1 a b cap_mim_2f0_m2m3_noshield c_width=6u c_length=6u")
    assert r["compatibility"]["patch"] == "gf180-mim-m2m3"
    body = Path(r["netlist_path"]).read_text() if r["netlist_path"] else r["message"]
    assert "cap_mim_2f0_m2m3_noshield" in body, body
    assert "c_width=6" in body.replace(" ", "")


@needs_klayout
def test_signoff_names_deck_configuration_and_runs_both_modes(tmp_path):
    from mg.drc import run_dual_drc
    g, name = write_cap(tmp_path, "m2m3", size=5.0)
    s = run_dual_drc(g, cell_name=name, workdir=str(tmp_path / "w"), engines=("klayout",), verbosity=0)
    d = s.as_dict()["results"][0]
    assert s.verdict == "PASS", d
    assert d["deck_config"]["variant"] == "F" and d["deck_config"]["mim_option"] == "A"
    assert d["deck_config"]["per_mode"] == {"deep": {"status": "CLEAN", "violations": 0},
                                            "flat": {"status": "CLEAN", "violations": 0}}
    assert "NOT a variant D" in d["deck_config"]["statement"]


@needs_klayout
def test_unrelated_metal2_beside_the_plate_fails_mim1(tmp_path):
    """The rule the router keep-out exists for is real in the deck."""
    import gdstk
    from mg.drc import run_dual_drc
    g, name = write_cap(tmp_path, "m2m3", size=5.0, name="mim1_probe")
    lib = gdstk.read_gds(g)
    top = next(c for c in lib.cells if c.name == name)
    (x0, y0), (x1, y1) = top.bounding_box()
    # 0.5 um from the Metal2 plate edge (plate edge is at 2.5 + 1.1)
    px = 2.5 + passives._A_PLATE_EXT
    top.add(gdstk.rectangle((px + 0.5, -0.3), (px + 1.5, 0.3), layer=36, datatype=0))
    out = tmp_path / "probe.gds"
    lib.write_gds(str(out))
    s = run_dual_drc(str(out), cell_name=name, workdir=str(tmp_path / "w"), engines=("klayout",), verbosity=0)
    assert s.verdict == "FAIL"
    assert "MIM.1" in s.results[0].rules
