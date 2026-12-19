"""Magic DRC for the Metal2/Metal3 MIM (foundry MIM option A).

The installed Magic technology has MIM rules for option B only. The run-local
``gf180-mim-m2m3`` patch adds the option-A rules Magic can express. Every rule
below is exercised both ways: the generated capacitor is clean, and a GDS that
breaks exactly that rule is flagged under the patch.

Rule numbers and values are those of ``klayout/tech/drc/rule_decks/mim_a.drc``
(see ``tests/test_mim_m2m3_geometry.py``, which re-parses that file).
"""
import uuid
from pathlib import Path

import pytest

from mg import config, passives
from mg.checks import run_drc

needs_magic = pytest.mark.skipif(not config.resolve_magic().ok, reason="Magic not available")

L_MET2, L_VIA2, L_MET3, L_CAPM, L_CAPDEF = (36, 0), (38, 0), (42, 0), (75, 0), (117, 5)


@pytest.fixture(autouse=True)
def _pdk():
    c = config.pdk_config()
    if not Path(c.magic_techfile).is_file():
        pytest.skip("gf180mcuD Magic technology not installed")


def _cap(tmp_path, size=6.0):
    """The generated M2/M3 capacitor as a gdstk (library, cell)."""
    import gdstk
    c = passives.mim_cap(size, stack="m2m3").copy()
    c.name = f"magic_mim_{uuid.uuid4().hex[:8]}"
    p = tmp_path / "gen.gds"
    c.write_gds(p)
    lib = gdstk.read_gds(str(p))
    return lib, lib.top_level()[0]


def _drop(cell, layer):
    for p in list(cell.polygons):
        if (p.layer, p.datatype) == layer:
            cell.remove(p)


def _rect(cell, layer, x0, y0, x1, y1):
    import gdstk
    cell.add(gdstk.rectangle((x0, y0), (x1, y1), layer=layer[0], datatype=layer[1]))


def _drc(tmp_path, lib, cell, name="probe"):
    # iic-drc.sh takes the top cell from the file name
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    out = d / f"{cell.name}.gds"
    lib.write_gds(str(out))
    wd = tmp_path / f"w_{name}"
    wd.mkdir(exist_ok=True)
    r = run_drc(str(out), cell_name=cell.name, workdir=str(wd))
    return r, " | ".join(r["rules_violated"])


def _geom(size):
    h = size / 2.0
    return h, h + passives._A_PLATE_EXT


@needs_magic
@pytest.mark.parametrize("size", [5.0, 6.0, 12.0])
def test_generated_capacitor_is_magic_clean_with_the_option_a_rules(tmp_path, size):
    lib, cell = _cap(tmp_path, size)
    r, rules = _drc(tmp_path, lib, cell, "clean")
    assert r["clean"] and r["error_count"] == 0, (r["error_count"], rules, r["summary"])


@needs_magic
def test_mim1_unrelated_metal2_near_the_plate(tmp_path):
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    _rect(cell, L_MET2, b + 0.5, 4.0, b + 1.5, 4.8)     # 0.5 um beside the plate, MIM.1 needs 1.2
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.1" in rules, rules


@needs_magic
def test_mim1_metal2_just_beyond_the_limit_is_clean(tmp_path):
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    _rect(cell, L_MET2, b + 1.25, 4.0, b + 2.25, 4.8)
    r, rules = _drc(tmp_path, lib, cell, "ok1")
    assert r["clean"], rules


@needs_magic
def test_mim2_bottom_plate_via_enclosure(tmp_path):
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    # Via2 0.1 um from the Metal2 plate edge (MIM.2 needs 0.4); 0.8 um from FuseTop
    _rect(cell, L_VIA2, b - 0.36, 2.0, b - 0.10, 2.26)
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.2" in rules, rules


@needs_magic
def test_mim3_bottom_plate_overlap_of_the_top_plate(tmp_path):
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    _drop(cell, L_MET2)
    e = 0.45                                             # MIM.3 needs 0.6
    _rect(cell, L_MET2, -h - e, -h - e, h + e, h + e)
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.3" in rules, rules


@needs_magic
def test_mim4_top_plate_overlap_of_a_top_plate_via(tmp_path):
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    # a top-plate Via2 0.2 um from the FuseTop edge (MIM.4 needs 0.4), with Metal3 on it
    _rect(cell, L_VIA2, h - 0.46, 0.0, h - 0.20, 0.26)
    _rect(cell, L_MET3, h - 0.56, -0.1, h - 0.06, 0.36)
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.4" in rules, rules


@needs_magic
def test_mim5_bottom_plate_via_too_close_to_the_top_plate(tmp_path):
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    # Via2 on the bottom plate 0.30 um from FuseTop (MIM.5 needs 0.4); outside CAPDEF (+0.2)
    _rect(cell, L_VIA2, h + 0.30, 2.0, h + 0.56, 2.26)
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.5" in rules, rules


@needs_magic
def test_mim6_unrelated_top_plates_too_close(tmp_path):
    lib, cell = _cap(tmp_path, 6.0)
    h, b = _geom(6.0)
    x0 = h + 0.4                                         # second plate 0.4 um away, MIM.6 needs 0.6
    _rect(cell, L_CAPM, x0, -h, x0 + 6.0, h)
    _rect(cell, L_CAPDEF, x0 - 0.2, -h - 0.2, x0 + 6.2, h + 0.2)
    _rect(cell, L_MET2, x0 - 1.1, -h - 1.1, x0 + 7.1, h + 1.1)
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.6" in rules, rules


@needs_magic
def test_mim6_plates_at_the_limit_are_clean_of_mim6(tmp_path):
    lib, cell = _cap(tmp_path, 6.0)
    h, b = _geom(6.0)
    x0 = h + 0.65
    _rect(cell, L_CAPM, x0, -h, x0 + 6.0, h)
    _rect(cell, L_CAPDEF, x0 - 0.2, -h - 0.2, x0 + 6.2, h + 0.2)
    _rect(cell, L_MET2, x0 - 1.1, -h - 1.1, x0 + 7.1, h + 1.1)
    r, rules = _drc(tmp_path, lib, cell, "ok6")
    assert "MIM.6" not in rules, rules


@needs_magic
def test_mim8a_minimum_top_plate_area(tmp_path):
    import gdstk
    lib = gdstk.Library()
    cell = lib.new_cell(f"small_{uuid.uuid4().hex[:6]}")
    s = 2.0                                              # 4 x 4 um = 16 um^2 < 25
    _rect(cell, L_CAPM, -s, -s, s, s)
    _rect(cell, L_CAPDEF, -s - 0.2, -s - 0.2, s + 0.2, s + 0.2)
    _rect(cell, L_MET2, -s - 1.1, -s - 1.1, s + 1.1, s + 1.1)
    _rect(cell, L_VIA2, -0.13, -0.13, 0.13, 0.13)
    _rect(cell, L_MET3, -1.0, -1.0, 1.0, 1.0)
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.8a" in rules, rules


@needs_magic
def test_mim10_no_via1_on_the_bottom_plate_under_fuse_top(tmp_path):
    lib, cell = _cap(tmp_path)
    L_VIA1, L_MET1 = (35, 0), (34, 0)
    _rect(cell, L_VIA1, -0.13, -2.0, 0.13, -1.74)
    _rect(cell, L_MET1, -0.4, -2.2, 0.4, -1.5)           # Metal1 under it
    r, rules = _drc(tmp_path, lib, cell)
    assert not r["clean"] and "MIM.10" in rules, rules


@needs_magic
def test_rules_exactly_at_their_limits_are_not_flagged(tmp_path):
    """The foundry values are minimums: 0.4 / 0.6 / 0.4 um is legal."""
    lib, cell = _cap(tmp_path)
    h, b = _geom(6.0)
    _rect(cell, L_VIA2, b - 0.4 - 0.26, 2.0, b - 0.4, 2.26)      # MIM.2: exactly 0.4
    _rect(cell, L_VIA2, h + 0.40, -2.26, h + 0.66, -2.0)         # MIM.5: exactly 0.4
    r, rules = _drc(tmp_path, lib, cell, "limits")
    assert "MIM." not in rules, rules
    lib, cell = _cap(tmp_path)
    _drop(cell, L_MET2)
    _rect(cell, L_MET2, -h - 0.6, -h - 0.6, h + 0.6, h + 0.6)    # MIM.3: exactly 0.6
    r, rules = _drc(tmp_path, lib, cell, "limits3")
    assert "MIM.3" not in rules, rules


@needs_magic
def test_option_b_rules_are_not_reported_for_the_m2m3_capacitor(tmp_path):
    lib, cell = _cap(tmp_path)
    r, rules = _drc(tmp_path, lib, cell, "clean2")
    assert "MIMTM" not in rules, rules


def test_rules_not_expressible_in_magic_are_documented():
    text = (Path(__file__).resolve().parents[1] / "docs/guides/mim-m2m3.md").read_text()
    for rule in ("MIM.7", "MIM.8b", "MIM.9", "MIM.11"):
        assert rule in text, f"{rule}: say that Magic does not check it"
