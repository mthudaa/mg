"""The manifest (non-composition) integration path predicts supply reach too."""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('qualification_manifest', Path(__file__).parents[1]/'scripts/qualify_macro_integration.py')
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)

COLUMN = q.INVERTER_FIXTURE_LEFS['column']
BANDS = q.INVERTER_FIXTURE_LEFS['bands']


def macro(root, lef_text):
    files = {}
    for key, name in (('gds', 'inverter.gds'), ('lef', 'inverter.lef'), ('verilog', 'inverter.v'), ('sch_spice', 'inverter.spice')):
        (root/name).write_text(lef_text if key == 'lef' else f'{key} placeholder\n')
        files[key] = name
    manifest = root/'inverter.views.json'
    manifest.write_text(json.dumps(dict(
        schema='mg.views/2', pdk='gf180mcuD', cell='inverter', files=files,
        hashes={k: hashlib.sha256((root/v).read_bytes()).hexdigest() for k, v in files.items()},
        ports=[dict(name='vdd', direction='power'), dict(name='vss', direction='ground'),
               dict(name='in', direction='input'), dict(name='out', direction='output')],
        interface=dict(pins=[]))))
    return manifest


def prepare(tmp_path, lef_text, orientations=None):
    m = macro(tmp_path, lef_text)
    return q.prepare_case([m], tmp_path/'case', tmp_path, orientations=orientations)


def test_default_placement_of_a_macro_with_bands_is_predicted_unreached_before_the_flow(tmp_path):
    case = prepare(tmp_path, BANDS)
    prediction = case['power_reach']
    assert prediction['status'] == 'PARTIAL' and prediction['unreached']
    unreached = {(f['instance'], f['pin']) for f in prediction['unreached']}
    assert unreached <= {('u_macro_0', 'vdd'), ('u_macro_0', 'vss'), ('u_macro_1', 'vdd'), ('u_macro_1', 'vss')}
    assert all('nearest' in f['reason'] and f['net'] for f in prediction['unreached'])
    assert prediction['nets'] == ['avdd_0', 'vss', 'avdd_1']


def test_column_macro_is_predicted_reached_at_any_default_placement(tmp_path):
    columns = """MACRO inverter
  SIZE 60.27 BY 83.01 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.695 2.345 3.695 81.365 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 56 2.345 58 81.365 ;
    END
  END vss
END inverter
"""
    # Both supplies are tall columns: reached wherever the macro sits.
    reach = prepare(tmp_path, columns)['power_reach']
    assert reach['status'] == 'PASS' and not reach['channels']


def test_main_refuses_to_start_the_flow_for_an_unreachable_supply(tmp_path, monkeypatch):
    m = macro(tmp_path, BANDS)
    out = tmp_path/'run'
    monkeypatch.setattr(q, 'REPO', tmp_path)
    monkeypatch.setattr(q, 'revalidate_manifest', lambda path: {'status': 'PASS'})
    monkeypatch.setattr(q, '_execute', lambda *a, **k: (_ for _ in ()).throw(AssertionError('flow must not start')))
    code = q.main(['--manifest', m.name, '--outdir', str(out)])
    assert code == 1
    report = json.loads((out/'qualification.json').read_text())
    assert report['status'] == 'FAIL' and 'will not reach the top-level PDN' in report['issue']
    assert report['integration']['status'] == 'NOT RUN' and report['power_reach']['unreached']


def test_unknown_site_makes_the_prediction_not_available_not_a_guess(tmp_path):
    m = macro(tmp_path, COLUMN)
    cfg = json.loads(Path(q.prepare_case([m], tmp_path/'c', tmp_path)['config']).read_text())
    cfg['STD_CELL_LIBRARY'] = 'gf180mcu_as_sc_mcu7t3v3'
    from mg.integrate import Module
    modules = [Module('inverter', str(tmp_path), {'lef': 'inverter.lef'}, [dict(name='vdd', direction='power')],
                      instance='u_macro_0')]
    out = q.manifest_power_reach(cfg, modules, {'u_macro_0': {'vdd': 'avdd_0'}})
    assert out['status'] == 'NOT AVAILABLE' and 'unknown' in out['reason']


def test_main_refuses_to_start_the_flow_for_a_predicted_channel_failure(tmp_path, monkeypatch):
    m = macro(tmp_path, COLUMN)
    out = tmp_path/'run'
    real = q.manifest_power_reach

    def channel_record(*args, **kwargs):
        record = real(*args, **kwargs)
        message = 'u_macro_0: Metal4 shape [1, 2, 3, 4] is 4.000 um from the core bottom edge; PDN-0179'
        return dict(record, status='PARTIAL', unreached=[], channels=[dict(instance='u_macro_0', edge='bottom', gap_um=4.0, message=message)])
    monkeypatch.setattr(q, 'manifest_power_reach', channel_record)
    monkeypatch.setattr(q, 'REPO', tmp_path)
    monkeypatch.setattr(q, 'revalidate_manifest', lambda path: {'status': 'PASS'})
    monkeypatch.setattr(q, '_execute', lambda *a, **k: (_ for _ in ()).throw(AssertionError('flow must not start')))
    code = q.main(['--manifest', m.name, '--outdir', str(out)])
    assert code == 1
    report = json.loads((out/'qualification.json').read_text())
    assert report['status'] == 'FAIL' and 'PDN-0179' in report['issue'] and 'bottom edge' in report['issue']
    assert report['integration']['status'] == 'NOT RUN'
