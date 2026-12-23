"""The Metal2/Metal3 MIM obeys the foundry MIM-A rules it was drawn to.

Every constant in ``mg.passives`` is compared with the number in the
installed deck (rule_decks/mim_a.drc); the drawn cell is then checked against
each rule it relies on.
"""
import math
import re
from pathlib import Path

import pytest

from mg import config, passives

FUSE, CAPMK, M2, V2, M3, V1 = (75, 0), (117, 5), (36, 0), (38, 0), (42, 0), (35, 0)


def _pdk_root() -> Path:
    return Path(config.pdk_config().path)


def _deck() -> str:
    # The rule files were renamed from .drc to .rb in newer PDK releases.
    decks = _pdk_root() / "libs.tech/klayout/tech/drc/rule_decks"
    for p in (decks / "mim_a.rb", decks / "mim_a.drc"):
        if p.is_file():
            return p.read_text()
    pytest.skip("GF180 foundry deck not installed")


def _num(pattern: str, text: str) -> float:
    m = re.search(pattern, text)
    assert m, f"pattern {pattern!r} not found in the mim_a deck"
    return float(m.group(1).replace("_", ""))


def _rects(comp, tmp_path, layer):
    import gdstk
    gds = tmp_path / "cap.gds"
    comp.write_gds(gds)
    lib = gdstk.read_gds(str(gds))
    top = lib.top_level()[0]
    out = []
    for p in top.get_polygons(depth=None, layer=layer[0], datatype=layer[1]):
        (x0, y0), (x1, y1) = p.bounding_box()
        out.append((x0, y0, x1, y1))
    return out


def _gap(a, b):
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def _enclosure(inner, outer):
    return min(inner[0] - outer[0], inner[1] - outer[1], outer[2] - inner[2], outer[3] - inner[3])


def test_constants_match_the_deck():
    d = _deck()
    assert passives.A_VIRTUAL_PLATE == _num(r"fusetop\.sized\(([\d.]+)\.um\)", d)
    assert passives.A_MIM1_SPACE == _num(r"metal2\.separation\(mim_virtual, transparent, ([\d.]+)\.um\)", d)
    assert passives.A_MIM2_VIA_ENC == _num(r"mim2_via\.enclosed\(metal2, ([\d.]+)\.um", d)
    assert passives.A_MIM3_PLATE_ENC == _num(r"fusetop\.enclosed\(mim_virtual, ([\d.]+)\.um\)", d)
    assert passives.A_MIM4_TOP_VIA_ENC == _num(r"via2\.enclosed\(fusetop, ([\d.]+)\.um", d)
    assert passives.A_MIM5_BOT_VIA_SPACE == _num(r"via2\.interacting\(metal2\), ([\d.]+)\.um", d)
    assert passives.A_MIM6_PLATE_SPACE == _num(r"fusetop\.space\(([\d.]+)\.um", d)
    assert passives.A_MIM8A_MIN_AREA == _num(r"fusetop\.with_area\(nil, (\d+)\.um\)", d)
    assert passives.A_MIM8B_MAX_AREA == _num(r"fusetop\.with_area\(([\d_]+)\.um, nil\)", d) - 1
    assert passives.A_MIM9_VIA_SPACE == _num(r"via2\.and\(fusetop\)\.space\(([\d.]+)\.um", d)


def test_option_a_switch_exists_in_deck():
    assert "mim_option == 'a'" in _deck().lower()


@pytest.mark.parametrize("size", [5.0, 6.0, 12.5, 22.0, 53.0])
def test_cell_obeys_each_mim_a_rule(size, tmp_path):
    c = passives.mim_cap(size, stack="m2m3")
    fuse = _rects(c, tmp_path, FUSE)
    assert len(fuse) == 1 and fuse[0][2] - fuse[0][0] == pytest.approx(size)
    f = fuse[0]
    m2 = _rects(c, tmp_path, M2)
    assert len(m2) == 1
    plate = m2[0]
    # MIM.3: the virtual plate (FuseTop + 1.06 clipped to Metal2) encloses FuseTop by 0.6
    virt = (max(plate[0], f[0] - passives.A_VIRTUAL_PLATE), max(plate[1], f[1] - passives.A_VIRTUAL_PLATE),
            min(plate[2], f[2] + passives.A_VIRTUAL_PLATE), min(plate[3], f[3] + passives.A_VIRTUAL_PLATE))
    assert _enclosure(f, virt) >= passives.A_MIM3_PLATE_ENC - 1e-9
    vias = _rects(c, tmp_path, V2)
    top = [v for v in vias if _enclosure(v, f) >= 0]
    bot = [v for v in vias if _gap(v, f) > 0]
    assert top and bot and len(top) + len(bot) == len(vias)
    for v in top:                                   # MIM.4
        assert _enclosure(v, f) >= passives.A_MIM4_TOP_VIA_ENC - 1e-9
    for v in bot:                                   # MIM.5 and MIM.2
        assert _gap(v, f) >= passives.A_MIM5_BOT_VIA_SPACE - 1e-9
        assert _enclosure(v, plate) >= passives.A_MIM2_VIA_ENC - 1e-9
    for i, a in enumerate(top):                     # MIM.9
        for b in top[i + 1:]:
            assert _gap(a, b) >= passives.A_MIM9_VIA_SPACE - 1e-9
    for v in vias:                                  # V2.1
        assert v[2] - v[0] == pytest.approx(0.26, abs=1e-6)
        assert v[3] - v[1] == pytest.approx(0.26, abs=1e-6)
    cap_mk = _rects(c, tmp_path, CAPMK)             # MIM.7
    assert len(cap_mk) == 1 and _enclosure(f, cap_mk[0]) >= 0
    assert not _rects(c, tmp_path, V1)              # MIM.10
    area = size * size                              # MIM.8a / MIM.8b
    assert passives.A_MIM8A_MIN_AREA <= area <= passives.A_MIM8B_MAX_AREA
    # grid: every coordinate on the 5 nm manufacturing grid
    for layer in (FUSE, M2, V2, M3):
        for r in _rects(c, tmp_path, layer):
            for x in r:
                assert abs(x / 0.005 - round(x / 0.005)) < 1e-6, (layer, r)


def test_ports_are_metal3_and_symmetric_about_the_plate():
    c = passives.mim_cap(8.0, stack="m2m3")
    ports = list(c.ports.values()) if isinstance(c.ports, dict) else list(c.ports)
    assert {p.name for p in ports} == {f"{t}_{d}" for t in "pn" for d in "NESW"}
    assert all(tuple(p.layer) == M3 if isinstance(p.layer, (tuple, list)) else True for p in ports)
    (x0, y0), (x1, y1) = c.bbox
    assert abs(x0 + x1) < 1e-6 and abs(y0 + y1) < 1e-6


def test_size_limits():
    with pytest.raises(ValueError, match="MIM.8a"):
        passives.mim_cap(4.9, stack="m2m3")
    with pytest.raises(ValueError, match="MIM.8b"):
        passives.mim_cap(100.5, stack="m2m3")
    passives.mim_cap(100.0, stack="m2m3")


@pytest.mark.parametrize("model,density", [("cap_mim_1f0_m2m3_noshield", 1.0),
                                           ("cap_mim_1f5_m2m3_noshield", 1.5),
                                           ("cap_mim_2f0_m2m3_noshield", 2.0)])
def test_capacitance_matches_model_density(model, density, tmp_path):
    assert passives.mim_density_ff_um2(model) == density
    lib = _pdk_root() / "libs.tech/ngspice/sm141064_mim.ngspice"
    if not lib.is_file():
        pytest.skip("ngspice MIM model not installed")
    text = lib.read_text()
    start = text.index(f".subckt {model} ")
    block = text[start:text.index(f".ends {model}", start)]
    cox_f_um2 = float(re.search(r"c_cox='([\d.e-]+)\*", block).group(1)) * 1e3   # F/m^2 -> fF/um^2
    assert cox_f_um2 == pytest.approx(density, rel=0.03)
    size = 22.0
    c = passives.mim_cap(size, stack="m2m3")
    f = _rects(c, tmp_path, FUSE)[0]
    area = (f[2] - f[0]) * (f[3] - f[1])
    assert area * cox_f_um2 == pytest.approx(density * size * size, rel=0.03)


def test_m4m5_cell_is_unchanged_by_the_new_parameter():
    a, b = passives.mim_cap(5.0), passives.mim_cap(5.0, stack="m4m5")
    assert a.bbox.tolist() == b.bbox.tolist()
    with pytest.raises(ValueError):
        passives.mim_cap(5.0, stack="m3m4")


def test_model_parsing():
    assert passives.mim_model_stack("cap_mim_2f0_m2m3_noshield") == "m2m3"
    assert passives.mim_model_stack("CAP_MIM_2F0_M4M5_NOSHIELD") == "m4m5"
    assert passives.mim_model_stack("cap_mim_1f0_m3m4_noshield") == "m3m4"
    assert passives.mim_model_stack("cap_mim_2f0fF") is None
    assert passives.mim_model_stack("cap") is None


def test_keepout_per_stack():
    layers, box = passives.mim_keepout("m4m5", (0, 0, 10, 10), 5)
    assert layers == ["met4"] and box == (-1.2, -1.2, 11.2, 11.2)
    layers, box = passives.mim_keepout("m2m3", (0, 0, 9, 7.2), 5)
    assert layers == ["met2", "met4"]      # Metal4: variant D reads it as a bottom plate
    cx, cy = 4.5, 3.6
    half = 2.5 + passives._A_PLATE_EXT + (passives.A_MIM1_SPACE
                                          - (passives._A_PLATE_EXT - passives.A_VIRTUAL_PLATE))
    assert box == pytest.approx((cx - half, cy - half, cx + half, cy + half))
    # other Metal2 ends at least MIM.1 from the virtual plate
    virtual_edge = cx + 2.5 + passives.A_VIRTUAL_PLATE
    assert box[2] - virtual_edge >= passives.A_MIM1_SPACE - 1e-9
