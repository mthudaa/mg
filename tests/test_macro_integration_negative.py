"""Integration rejections that must happen before any native EDA or container run (both PDKs)."""
import json
import pytest
from mg import composition as comp
from mg import output_paths
from mg.macro import MacroConfig, MacroConfigError
from test_inverter_integration_regression import PDKS, q, synthetic_macro


@pytest.fixture(params=PDKS)
def pdk(request):
    return request.param


@pytest.fixture
def fake_artifacts(tmp_path, monkeypatch, pdk):
    manifest = synthetic_macro(tmp_path, pdk=pdk)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent/rel)
    return manifest


def test_stale_manifest_hash_is_rejected(tmp_path, fake_artifacts, pdk):
    (tmp_path/'inverter.gds').write_text('edited after the manifest was written\n')
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), pdk=pdk)
    with pytest.raises(ValueError, match='view hash mismatch'):
        comp.validate_composition(cfg, root=tmp_path)


def test_a_manifest_of_the_other_pdk_is_rejected(tmp_path, monkeypatch, pdk):
    """A composition names one PDK; a macro built for the other one never enters it."""
    other = 'sky130A' if pdk == 'gf180mcuD' else 'gf180mcuD'
    manifest = synthetic_macro(tmp_path, pdk=other)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent/rel)
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), pdk=pdk)
    with pytest.raises(ValueError, match='mg.views/2 manifests'):
        comp.validate_composition(cfg, root=tmp_path)
    cfg['pdk'] = 'gf180'
    with pytest.raises(ValueError, match='composition pdk must be one of'):
        comp.validate_composition(cfg, root=tmp_path)
    cfg['pdk'] = pdk
    cfg['std_cell_library'] = 'gf180mcu_fd_sc_mcu7t5v0' if pdk == 'sky130A' else 'sky130_fd_sc_hd'
    with pytest.raises(ValueError, match='standard-cell library'):
        comp.validate_composition(cfg, root=tmp_path)


def test_missing_supply_mapping_for_an_instance_is_rejected(tmp_path, fake_artifacts, pdk):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), pdk=pdk)
    del cfg['children'][1]['connections']['vdd']
    with pytest.raises(ValueError, match='connections must cover exactly every child port'):
        comp.validate_composition(cfg, root=tmp_path)


@pytest.mark.parametrize('pin_grid,fragment', [
    ({'pitch': 0}, 'pin_grid.pitch'),
    ({'pitch': -2.0}, 'pin_grid.pitch'),
    ({'pitch': 2.0, 'spacing': 1}, 'unknown pin_grid options'),
    ({'origin': 0.0}, 'requires a pitch'),
])
def test_invalid_pin_grid_is_rejected_by_macro_config(pin_grid, fragment):
    with pytest.raises(MacroConfigError, match=fragment):
        MacroConfig.from_dict({'schema': 'mg.macro/1', 'pin_grid': pin_grid})


def test_overlapping_instance_placements_are_rejected(tmp_path, fake_artifacts, pdk):
    from mg.composition import prepare_composition
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), pdk=pdk)
    x0, y0 = cfg['children'][0]['placement']['location']
    cfg['children'][1]['placement']['location'] = [x0 + 10, y0 + 30]  # overlaps u0 (x0.., y0..)
    with pytest.raises(ValueError, match='overlap'):
        prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'out')
    assert not (tmp_path/'out').exists()


def test_out_of_bounds_placement_is_rejected(tmp_path, fake_artifacts, pdk):
    from mg.composition import prepare_composition
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), pdk=pdk)
    cfg['children'][1]['placement']['location'] = [395, 70]  # 395 + macro width > 400 die width
    with pytest.raises(ValueError, match='outline'):
        prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'out')
    assert not (tmp_path/'out').exists()


def test_missing_final_reports_are_not_pass(monkeypatch, tmp_path):
    """A run whose reports never appear must not be reported as PASS."""
    result = {'integration': {'status': 'PASS'}, 'dual_drc': {'status': 'PASS'},
              'evidence': {'metrics': {}}, 'source_validation': []}
    assert q.qualification_status(result) != 'PASS'
    assert q.qualification_status({}) != 'PASS'
    monkeypatch.setattr(q, 'inverter_regression_availability',
                        lambda: {'status': 'PASS', 'reason': '', 'image': 'stub'})
    import mg.pipeline as pipeline
    manifest = tmp_path/'inverter.views.json'
    manifest.write_text(json.dumps({}))
    fake = {'all_pass': True, 'macro': {'status': 'PASS'},
            'views': type('V', (), {'files': {'manifest': str(manifest)}})()}
    monkeypatch.setattr(pipeline, 'spice_to_gds_with_checks', lambda *a, **k: fake)
    monkeypatch.setattr(q, 'main', lambda argv: None)  # the native run writes no reports
    out = q.run_inverter_regression(tmp_path/'run', timeout=1)
    assert out['status'] != 'PASS'
    assert all(case['status'] != 'PASS' for case in out['cases'].values())
