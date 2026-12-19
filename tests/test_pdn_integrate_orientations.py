"""integrate._macro_placements / write_librelane_config accept the quarter turns for mg.views/2 macros (10 x 20 um test macro)."""
import json

import pytest

from mg.integrate import _macro_placements, write_librelane_config
from test_macro_exports import module

MAP = {'u_one': {'vdd': 'avdd', 'vss': 'vss'}}


@pytest.mark.parametrize('orientation', ['W', 'E', 'FW', 'FE'])
def test_quarter_turn_is_written_to_the_librelane_config(tmp_path, orientation):
    m = module(tmp_path, 'one')
    path = write_librelane_config('top', [m], str(tmp_path / 'out'), supply_map=MAP,
                                  placements={'u_one': {'location': [30, 40], 'orientation': orientation}})
    inst = json.loads(open(path).read())['MACROS']['one']['instances']['u_one']
    assert inst == {'location': [30.0, 40.0], 'orientation': orientation}


def test_quarter_turn_footprint_is_swapped_for_overlap_and_die(tmp_path):
    a, b = module(tmp_path, 'one'), module(tmp_path, 'two')
    # 10 x 20 macro rotated occupies 20 x 10: x 0..20, y 0..10; the neighbour at (15, 5) overlaps only when swapped
    with pytest.raises(ValueError, match='overlap'):
        _macro_placements([a, b], {'u_one': {'location': [0, 0], 'orientation': 'E'}, 'u_two': {'location': [15, 5]}}, 20)
    resolved, area = _macro_placements([a, b], {'u_one': {'location': [0, 0], 'orientation': 'E'}, 'u_two': {'location': [0, 12]}}, 20)
    assert resolved['u_one']['orientation'] == 'E' and area[0] == 0 and area[2] == 40       # swapped width 20 + margin 20


def test_unknown_orientation_is_still_refused(tmp_path):
    m = module(tmp_path, 'one')
    with pytest.raises(ValueError, match='orientation'):
        write_librelane_config('top', [m], str(tmp_path / 'out'), supply_map=MAP,
                               placements={'u_one': {'location': [0, 0], 'orientation': 'R45'}})
