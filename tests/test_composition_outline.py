"""Fixed integration outlines are checked before creating output files."""
import pytest
from test_ams_composition import fixture
from mg.composition import prepare_composition


def test_fixed_outline_rejects_outside_macro_before_output(tmp_path):
    cfg = fixture(tmp_path)
    cfg['children'][0]['placement'] = {'location': [290, 20], 'orientation': 'S'}
    with pytest.raises(ValueError, match='outline'):
        prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'out')
    assert not (tmp_path/'out').exists()
