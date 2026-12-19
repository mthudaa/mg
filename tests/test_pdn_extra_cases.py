"""The extra native regression cases (quarter turns, band bridging, Metal3 pins, Metal5 shapes, other dies/pitches).

Each case's derived placement is prepared with the fixture LEF of its macro and the prediction is checked for the
property the case exists to exercise. The native LibreLane results are recorded in the run notes, not here.
Every case runs for both PDKs (gf180mcuD, sky130A) from the one case table.
"""
import json
from pathlib import Path

import pytest

from mg import composition as comp
from mg import output_paths, pdn_bridge
from test_inverter_integration_regression import PDKS, pdn_layer_names, q, synthetic_macro

EXTRA = sorted(q.INVERTER_EXTRA_CASES)
pytestmark = pytest.mark.parametrize('pdk', PDKS)


def prepared(case, tmp_path, monkeypatch, pdk='gf180mcuD'):
    spec = q.inverter_case_specs(pdk)[case]
    (tmp_path / 'm').mkdir()
    manifest = synthetic_macro(tmp_path / 'm', q.inverter_fixture_lefs(pdk)[spec['macro']], pdk)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent / rel)
    cfg = q.inverter_regression_composition('macro/inverter.views.json', spec['orientations'], macro=spec['macro'],
                                            x_positions=spec['x'], die=spec['die'], pdn=spec['pdn'], pdk=pdk)
    return cfg, comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')


def test_the_case_table_lists_every_new_axis(pdk):
    specs = q.inverter_case_specs(pdk)
    assert set(EXTRA) == {'quarter', 'quarter_f', 'quarter_bridge', 'band_far', 'm3_short', 'm5_obs', 'alt_die', 'alt_pitch'}
    assert set(specs) == set(q.INVERTER_CASES) | set(EXTRA)
    assert {o for c in ('quarter', 'quarter_f') for o in specs[c]['orientations']} == {'W', 'E', 'FW', 'FE'}
    assert specs['alt_die']['die'] == (346.64, 325.36)                       # the TinyTapeout-like 1x2 tile outline
    assert specs['alt_pitch']['pdn']['hpitch'] == 16.0 and specs['alt_pitch']['pdn']['hoffset'] == 5.0


@pytest.mark.parametrize('case', EXTRA)
def test_every_extra_case_prepares_with_a_passing_prediction_and_no_channel_finding(case, pdk, tmp_path, monkeypatch):
    cfg, result = prepared(case, tmp_path, monkeypatch, pdk)
    power = result['power_reach']
    assert power['status'] == 'PASS' and not power['unreachable']
    ll = json.loads(Path(result['config']).read_text())
    assert ll['PDK'] == pdk
    spec = q.inverter_case_specs(pdk)[case]
    assert [ll['MACROS']['inverter']['instances'][f'u{i}']['orientation'] for i in range(2)] == list(spec['orientations'])
    assert ll['DIE_AREA'] == [0, 0, spec['die'][0], spec['die'][1]]


def test_band_far_needs_a_band_bridge_for_one_band_of_each_instance(pdk, tmp_path, monkeypatch):
    cfg, result = prepared('band_far', tmp_path, monkeypatch, pdk)
    power = result['power_reach']
    assert {(i['instance'], i['pin']) for i in power['direct']} | {(i['instance'], i['pin']) for i in power['bridged']} == \
        {('u0', 'vdd'), ('u0', 'vss'), ('u1', 'vdd'), ('u1', 'vss')}
    assert power['bridged'] and power['direct']                           # the spacing fits no domain for both bands at once
    for item in power['bridged']:
        for b in item['bridges']:
            assert b['rect_um'][2] - b['rect_um'][0] == pytest.approx(2.0) and 'rail_um' in b
    assert cfg['macro_power_bridges'] is True


def test_m3_short_is_bridged_through_a_via3_stack_and_never_direct(pdk, tmp_path, monkeypatch):
    cfg, result = prepared('m3_short', tmp_path, monkeypatch, pdk)
    power = result['power_reach']
    assert {(i['instance'], i['pin']) for i in power['bridged']} == {('u0', 'vdd'), ('u1', 'vdd')}
    assert all(b['stack'] == pdn_layer_names(pdk)[2] and len(b['via3_um']) == 4 for i in power['bridged'] for b in i['bridges'])
    assert {(i['instance'], i['pin']) for i in power['direct']} == {('u0', 'vss'), ('u1', 'vss')}


def test_m5_obs_macro_has_metal5_shapes_that_trim_the_straps(pdk, tmp_path, monkeypatch):
    spec = q.inverter_case_specs(pdk)['m5_obs']
    with comp.pdn_context(pdk):       # parsing honours the PDK's polygon rules (sky130A accepts the generator's slit polygons)
        lef = pdn_bridge.parse_lef(q.inverter_fixture_lefs(pdk)[spec['macro']])
    pin_layer, strap_layer, _ = pdn_layer_names(pdk)
    # GF180: a signal pin on the strap layer (Metal5). sky130A cannot draw physical met5: the adapted case puts the pin on the PDN pin layer
    expected = pin_layer if q._inverter_values(pdk)['strap_pin_adapted'] else strap_layer
    assert q._inverter_values(pdk)['strap_pin_adapted'] == (pdk == 'sky130A')
    signal = [r for name, data in lef['pins'].items() if data['use'] not in ('POWER', 'GROUND') for layer, r in data['shapes'] if layer == expected]
    assert signal, 'the macro must carry a signal pin on a PDN layer'
    if pdk == 'gf180mcuD':
        assert any(layer == 'Metal5' for data in lef['pins'].values() for layer, _ in data['shapes'])
    cfg, result = prepared('m5_obs', tmp_path, monkeypatch, pdk)
    assert result['power_reach']['status'] == 'PASS' and not result['power_reach']['unmodelled']


def test_alt_pitch_reaches_the_flow_configuration(pdk, tmp_path, monkeypatch):
    cfg, result = prepared('alt_pitch', tmp_path, monkeypatch, pdk)
    ll = json.loads(Path(result['config']).read_text())
    assert (ll['PDN_HPITCH'], ll['PDN_VOFFSET'], ll['PDN_HWIDTH'], ll['PDN_HORIZONTAL_HALO']) == (16.0, 5.0, 2.0, 1.5)
    assert result['power_reach']['pdn']['hspacing'] == 2.0


def test_quarter_bridge_ties_the_rotated_short_column_and_band_with_stubs(pdk, tmp_path, monkeypatch):
    cfg, result = prepared('quarter_bridge', tmp_path, monkeypatch, pdk)
    power = result['power_reach']
    assert cfg['macro_power_bridges'] is True and [c['placement']['orientation'] for c in cfg['children']] == ['W', 'FE']
    assert power['bridged']                                           # the rotated 8 um VDD column is a short band: it needs a stub
    for item in power['bridged']:
        for b in item['bridges']:
            assert b['rect_um'][2] - b['rect_um'][0] == pytest.approx(2.0) and b['rail_um'][1] - b['rail_um'][0] == pytest.approx(1.6)
