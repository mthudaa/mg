"""Quarter-turn (W/E/FW/FE) placements through the composition and the supply model."""
import json
from pathlib import Path

import pytest

from mg import composition as comp
from mg.pdn_bridge import PdnGrid, core_area, parse_lef, predict_supply_reach
from test_macro_pdn_composition import band_fixture
from test_macro_pdn_reach import COLUMN_LEF


def test_quarter_turn_footprint_is_swapped_for_overlap(tmp_path):
    # u1 rotated: its 62 x 80 macro occupies x 20..100; u0 starts at x 90, so they overlap only when the footprint is swapped.
    cfg = band_fixture(tmp_path, [dict(location=[90, 40]), dict(location=[20, 40], orientation='W')])
    with pytest.raises(ValueError, match='overlap'):
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')


def test_unknown_orientation_is_refused_with_a_clear_message(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[90, 40]), dict(location=[200, 40], orientation='R45')])
    with pytest.raises(ValueError, match='orientation'):
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')


@pytest.mark.parametrize('orientation', ['W', 'E', 'FW', 'FE'])
def test_quarter_turn_instance_reaches_its_supplies_and_is_written_to_the_config(tmp_path, orientation):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True),
                                  dict(location=[220, 40], orientation=orientation, align_power=True)])
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert result['power_reach']['status'] == 'PASS'
    assert {p['instance'] for p in result['power_reach']['pins'] if p['reached']} == {'u0', 'u1'}
    ll = json.loads(Path(result['config']).read_text())
    inst = ll['MACROS']['leaf']['instances']['u1']
    assert inst['orientation'] == orientation
    assert inst['location'] == result['power_alignment']['u1']['aligned']
    assert ll['MACROS']['leaf']['instances']['u0']['orientation'] == 'N'


def test_quarter_turn_pin_rectangles_use_the_swapped_bbox():
    grid = PdnGrid(core_area([0, 0, 400, 240], (0.56, 3.92)), ['avdd_0'], 'vss', hpitch=12, hoffset=6, vpitch=12, voffset=6)
    lef = parse_lef(COLUMN_LEF)
    inst = dict(name='u0', lef=lef, location=[50, 60], orientation='W', nets={'vdd': 'avdd_0', 'vss': 'vss'})
    pins = {f['pin']: f for f in predict_supply_reach(grid, [inst])}
    vdd = pins['vdd']['pin_rects'][0]
    # column x 1.7..3.7, y 2.3..81.3 on a 62 x 80 macro: W maps (x,y) -> (H-y, x)
    assert vdd == pytest.approx([50 + 80 - 81.3, 60 + 1.7, 50 + 80 - 2.3, 60 + 3.7])
