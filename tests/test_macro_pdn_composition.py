"""Composition preparation refuses unreachable macro supplies before any output."""
import hashlib
import json
from pathlib import Path

import pytest

from mg import composition as comp
from mg.pdn_bridge import PowerReachError
from test_ams_composition import fixture
from test_macro_pdn_reach import BAND_LEF


def band_fixture(root, placements, *, nets=('avdd_0', 'avdd_1')):
    """Two horizontal-band macros on separate VDD domains in a 400 x 240 die."""
    cfg = fixture(root)
    leaf = root / 'leaf'
    (leaf / 'leaf.lef').write_text(BAND_LEF.replace('MACRO band', 'MACRO leaf'))
    manifest = json.loads((leaf / 'leaf.views.json').read_text())
    manifest['hashes']['lef'] = hashlib.sha256((leaf / 'leaf.lef').read_bytes()).hexdigest()
    (leaf / 'leaf.views.json').write_text(json.dumps(manifest))
    cfg['ports'] = [p for p in cfg['ports'] if p['name'] not in ('avdd', 'dvdd')] + [
        dict(name=n, direction='inout', kind='power') for n in nets]
    cfg['die_area'] = [0, 0, 400, 240]
    cfg['children'] = cfg['children'][:2]
    for i, child in enumerate(cfg['children']):
        child['connections']['vdd'] = nets[i]
        child['placement'] = placements[i]
    return cfg


def test_views2_pdn_constants_match_the_generated_librelane_config(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40]), dict(location=[220, 40])])
    checked = comp.validate_composition(cfg, root=tmp_path)
    path = comp.write_librelane_config('x', checked['modules'], str(tmp_path / 'o'),
                                       supply_map=checked['supply_map'])
    generated = json.loads(Path(path).read_text())
    assert {k: generated[k] for k in comp.VIEWS2_PDN} == comp.VIEWS2_PDN


def test_unreachable_supply_raises_before_any_file_is_written(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 26.4]), dict(location=[220, 26.4], orientation='FS')])
    with pytest.raises(PowerReachError) as exc:
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    message = str(exc.value)
    assert 'u0/vss' in message and 'nearest vss strap' in message and 'u1/' in message
    assert 'nearest reaching location' in message
    assert not (tmp_path / 'out').exists()


def test_unreachable_domain_for_the_orientation_names_the_pin_and_gives_no_false_remedy(tmp_path):
    # An upright macro of this band spacing can reach avdd_0 only; avdd_1 can never be reached upright.
    cfg = band_fixture(tmp_path, [dict(location=[50, 22.275]), dict(location=[220, 22.275], orientation='N')])
    with pytest.raises(PowerReachError, match=r'u1/vdd \(net avdd_1\)') as exc:
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert 'u0/' not in str(exc.value).split('. ')[0]   # u0 is reached; only u1 is reported
    assert 'no y position reaches every supply pin' in str(exc.value)
    assert not (tmp_path / 'out').exists()


def test_hand_aligned_placement_is_accepted_and_recorded_as_a_prediction(tmp_path):
    # vss strap centre 36.98 = y + 2.705; FS instance: band centres mirror about the macro height.
    cfg = band_fixture(tmp_path, [dict(location=[50, 34.275]), dict(location=[220, 31.685], orientation='FS')])
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    prediction = result['power_reach']
    assert prediction['status'] == 'PASS' and 'not a LibreLane result' in prediction['scope']
    assert prediction['nets'] == ['avdd_0', 'vss', 'avdd_1']
    assert {p['pin'] for p in prediction['pins']} == {'vdd', 'vss'}
    assert all(p['reached'] and p['contacts'] >= 1 for p in prediction['pins'])
    assert json.loads((tmp_path / 'out/composition.json').read_text())['power_reach']['status'] == 'PASS'


def test_align_power_derives_locations_for_both_domains_and_orientations(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True),
                                  dict(location=[220, 40], orientation='FS', align_power=True)])
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert result['power_reach']['status'] == 'PASS'
    moved = result['power_alignment']
    assert moved['u0']['requested'] == [50, 40] and moved['u0']['aligned'][0] == 50
    assert moved['u1']['aligned'][0] == 220
    ll = json.loads(Path(result['config']).read_text())
    placed = ll['MACROS']['leaf']['instances']
    assert placed['u0']['location'] == moved['u0']['aligned']
    assert placed['u1']['location'] == moved['u1']['aligned'] and placed['u1']['orientation'] == 'FS'
    # the derived y is independent of the requested y modulo the PDN pitch
    other = tmp_path / 'again'
    other.mkdir()
    again = band_fixture(other, [dict(location=[50, 40 + 12], align_power=True),
                                 dict(location=[220, 40 + 12], orientation='FS', align_power=True)])
    shifted = comp.prepare_composition(again, root=other, outdir=other / 'out2')['power_alignment']
    assert shifted['u0']['aligned'][1] == pytest.approx(moved['u0']['aligned'][1] + 12)


def test_align_power_is_refused_when_no_position_can_reach_the_pins(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True),
                                  dict(location=[220, 40], orientation='N', align_power=True)])
    with pytest.raises(PowerReachError, match='u1'):
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_two_vdd_domains_stay_separate_in_the_generated_pdn_nets(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True),
                                  dict(location=[220, 40], orientation='FS', align_power=True)])
    ll = json.loads(Path(comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')['config']).read_text())
    assert ll['VDD_NETS'] == ['avdd_0', 'avdd_1'] and set(ll['GND_NETS']) == {'vss'}
    hooks = ll['PDN_MACRO_CONNECTIONS']
    assert hooks == ['u0 avdd_0 vss vdd vss', 'u1 avdd_1 vss vdd vss']


def test_bridge_cannot_help_a_band_macro_so_the_unreachable_pin_raises_before_the_flow(tmp_path):
    # Horizontal bands are no tall edge columns: with bridges enabled a pin without direct
    # contact is `unreachable` and the prediction is now enforcing, not advisory.
    cfg = band_fixture(tmp_path, [dict(location=[50, 38.4]), dict(location=[220, 38.4], orientation='FS')])
    cfg['macro_power_bridges'] = True
    with pytest.raises(PowerReachError, match=r'cannot be bridged') as exc:
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert not (tmp_path / 'out').exists()
    assert exc.value.findings


def test_bridged_composition_with_directly_reaching_pins_records_the_groups(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 34.275]), dict(location=[220, 31.685], orientation='FS')])
    cfg['macro_power_bridges'] = True
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    reach = result['power_reach']
    assert reach['status'] == 'PASS' and reach['bridged'] == [] and reach['unreachable'] == []
    assert {(p['instance'], p['pin']) for p in reach['direct']} == {('u0', 'vdd'), ('u0', 'vss'), ('u1', 'vdd'), ('u1', 'vss')}
    assert json.loads((tmp_path / 'out/composition.json').read_text())['power_reach']['direct'] == reach['direct']


def test_explicit_core_area_overrides_the_derived_one(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True),
                                  dict(location=[220, 40], orientation='FS', align_power=True)])
    default = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'a')['power_reach']['core_area']
    assert default == pytest.approx([6.72, 15.68, 393.12, 223.44])
    cfg['core_area'] = [6.72, 19.6, 393.12, 223.44]
    shifted = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'b')
    assert shifted['power_reach']['core_area'] == [6.72, 19.6, 393.12, 223.44]
    assert json.loads(Path(shifted['config']).read_text())['CORE_AREA'] == [6.72, 19.6, 393.12, 223.44]
    for bad in ([1, 2, 3], [0, 0, 0, 5], [0, 0, 'x', 5]):
        cfg['core_area'] = bad
        with pytest.raises(ValueError, match='core_area'):
            comp.validate_composition(cfg, root=tmp_path)


def test_placement_accepts_only_known_keys(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power='yes'), dict(location=[220, 40])])
    with pytest.raises(ValueError, match='align_power'):
        comp.validate_composition(cfg, root=tmp_path)
    cfg['children'][0]['placement'] = dict(location=[50, 40], rotate=90)
    with pytest.raises(ValueError, match='placement accepts only'):
        comp.validate_composition(cfg, root=tmp_path)
