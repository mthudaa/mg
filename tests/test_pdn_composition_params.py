"""Composition-level PDN parameters (`pdn`): strap pitch/offset/width/spacing/halo reach the flow and the model."""
import json
from pathlib import Path

import pytest

from mg import composition as comp
from test_macro_pdn_composition import band_fixture


def cfg_with(tmp_path, pdn, **kw):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True), dict(location=[220, 40], orientation='FS', align_power=True)])
    cfg['pdn'] = pdn
    cfg.update(kw)
    return cfg


def test_pdn_parameters_are_written_to_the_librelane_config_and_the_model(tmp_path):
    pdn = dict(hpitch=16.0, vpitch=16.0, hoffset=5.0, voffset=5.0)
    # the 70 um band spacing fits no 16 um strap phase directly: the band bridge makes it reachable
    cfg = cfg_with(tmp_path, pdn, macro_power_bridges=True, power_bridge=dict(min_column_um=6, edge_um=25))
    checked = comp.validate_composition(cfg, root=tmp_path)
    grid = comp.pdn_grid_for(checked['config'], checked['nets'])
    assert (grid.hpitch, grid.vpitch, grid.hoffset, grid.voffset) == (16.0, 16.0, 5.0, 5.0)
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    ll = json.loads(Path(result['config']).read_text())
    assert (ll['PDN_HPITCH'], ll['PDN_VPITCH'], ll['PDN_HOFFSET'], ll['PDN_VOFFSET']) == (16.0, 16.0, 5.0, 5.0)
    assert result['power_reach']['status'] == 'PASS'
    assert result['power_reach']['pdn'] == dict(pdn)


def test_width_spacing_and_halo_reach_both_halos_and_the_grid(tmp_path):
    cfg = cfg_with(tmp_path, dict(hwidth=2.0, vwidth=2.0, hspacing=2.0, vspacing=2.0, halo=2.0))
    checked = comp.validate_composition(cfg, root=tmp_path)
    grid = comp.pdn_grid_for(checked['config'], checked['nets'])
    assert (grid.hwidth, grid.hspacing, grid.vwidth, grid.vspacing, grid.halo) == (2.0, 2.0, 2.0, 2.0, 2.0)
    ll = json.loads(Path(comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')['config']).read_text())
    assert ll['PDN_HORIZONTAL_HALO'] == ll['PDN_VERTICAL_HALO'] == 2.0 and ll['PDN_HWIDTH'] == 2.0 and ll['PDN_VSPACING'] == 2.0


@pytest.mark.parametrize('pdn', [dict(pitch=12), dict(hpitch=-1), dict(hpitch=float('nan')), dict(hpitch=True), dict(halo=0),
                                 'x'])
def test_invalid_pdn_parameters_are_rejected(tmp_path, pdn):
    cfg = cfg_with(tmp_path, pdn)
    with pytest.raises(ValueError, match='pdn'):
        comp.validate_composition(cfg, root=tmp_path)
