"""Resistor quarter-turns under the area and area_rc objectives."""
from copy import deepcopy
import random

import pytest

from mg.placement_opt.planning import (build_model, pack_plan, propose_plan, validate_plan,
                                        rotate_group, _legacy_propose_plan)


def model(objective, rotatable=True, classes=()):
    names = ['RA', 'RB', 'M1']
    p = {n: dict(x=float(12 * i), y=0., orientation='R0', row=0, instance=n) for i, n in enumerate(names)}
    m = build_model(p, {'RA': (2., 9.), 'RB': (2., 9.), 'M1': (4., 4.)},
                    roles={'RA': 'res', 'RB': 'res', 'M1': 'nmos'}, objective=objective)
    m['rotate_resistors'] = rotatable
    m['rotatable_groups'] = [['RA'], ['RB']] if rotatable else []
    m['orientation_classes'] = [list(c) for c in classes]
    return m


def test_area_packing_rotates_resistors_and_plans_validate():
    m = model('area')
    seen = set()
    for seed in range(16):
        plan = pack_plan(m, random.Random(seed))
        assert plan is not None
        validate_plan(m, plan)
        assert plan['M1']['orientation'] == 'R0'
        seen |= {plan[n]['orientation'] for n in ('RA', 'RB')}
    assert len(seen) > 1


def test_area_without_rotation_never_turns():
    m = model('area', rotatable=False)
    for seed in range(8):
        plan = pack_plan(m, random.Random(seed))
        assert all(v['orientation'] == 'R0' for v in plan.values())


def test_area_rc_proposer_rotates_and_keeps_ratio_classes_parallel():
    m = model('area_rc', classes=[('RA', 'RB')])
    rotated = 0
    for seed in range(200):
        plan = propose_plan(m, deepcopy(m['placements']), random.Random(seed))
        if plan is None:
            continue
        validate_plan(m, plan)
        turns = {plan['RA']['orientation'], plan['RB']['orientation']}
        assert len(turns) == 1 and plan['M1']['orientation'] == 'R0'
        rotated += turns != {'R0'}
    assert rotated > 0


def test_area_rc_proposer_stream_unchanged_without_rotatable_units():
    m = model('area_rc', rotatable=False)
    for seed in range(50):
        plan = _legacy_propose_plan(m, deepcopy(m['placements']), random.Random(seed))
        assert plan is None or all(v['orientation'] == 'R0' for v in plan.values())


@pytest.mark.parametrize('objective', ['area', 'area_rc'])
def test_mos_and_ineligible_rotation_still_rejected(objective):
    m = model(objective)
    bad = deepcopy(m['placements']); bad['M1']['orientation'] = 'R90'
    with pytest.raises(ValueError):
        validate_plan(m, bad)
    m['rotatable_groups'] = []
    bad = deepcopy(m['placements']); rotate_group(m, bad, ['RA'], 90)
    with pytest.raises(ValueError, match='eligible resistor'):
        validate_plan(m, bad)


def test_area_rc_quarter_turn_uses_a_free_corner():
    """A tall resistor whose lower-left quarter-turn hits a neighbour still turns
    by anchoring the new frame to another corner of its old footprint."""
    p = {'RA': dict(x=10., y=0., orientation='R0', row=0, instance='RA'),
         'M1': dict(x=14., y=0., orientation='R0', row=0, instance='M1')}
    m = build_model(p, {'RA': (2., 9.), 'M1': (4., 4.)}, roles={'RA': 'res', 'M1': 'nmos'},
                    objective='area_rc')
    m['rotate_resistors'] = True; m['rotatable_groups'] = [['RA']]; m['orientation_classes'] = []
    quarter = 0
    for seed in range(300):
        plan = _legacy_propose_plan(m, deepcopy(m['placements']), random.Random(seed))
        if plan and plan['RA']['orientation'] in ('R90', 'R270'):
            validate_plan(m, plan)
            quarter += 1
    assert quarter > 0


def test_area_rc_turn_without_free_pocket_falls_back_to_repack():
    """Tightly packed: no corner of the old footprint holds the turned resistor,
    so the move repacks; every returned plan still validates."""
    p = {'RA': dict(x=0., y=0., orientation='R0', row=0, instance='RA'),
         'M1': dict(x=2.5, y=0., orientation='R0', row=0, instance='M1')}
    m = build_model(p, {'RA': (2., 9.), 'M1': (9., 9.)}, roles={'RA': 'res', 'M1': 'nmos'},
                    objective='area_rc')
    m['rotate_resistors'] = True; m['rotatable_groups'] = [['RA']]; m['orientation_classes'] = []
    quarter = 0
    for seed in range(300):
        plan = _legacy_propose_plan(m, deepcopy(m['placements']), random.Random(seed))
        if plan:
            validate_plan(m, plan)
            quarter += plan['RA']['orientation'] in ('R90', 'R270')
    assert quarter > 0
