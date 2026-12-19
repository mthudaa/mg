"""Proposal diversity and budget semantics of the rc_first placement search.

Synthetic models only: no layout, extraction or simulation is run here.
"""
from copy import deepcopy
import itertools
import json
import os
import random
import subprocess
import sys

import pytest

from mg.placement_opt import planning
from mg.placement_opt.planning import (build_model, block_rect, movable_units_exist,
                                        pack_plan, propose_plan, validate_plan)
from mg.placement_opt.search import SearchConfig, run_search


def _pl(x, y, n):
    return dict(x=x, y=y, orientation='R0', row=0, instance=n)


def ota_model(**kw):
    """5 devices: matched nmos pair, matched pmos pair, tail nmos (3 rigid units)."""
    names = ['M1', 'M2', 'M3', 'M4', 'M5']
    placements = {'M1': _pl(0., 0., 'M1'), 'M2': _pl(9., 0., 'M2'),
                  'M3': _pl(0., 8., 'M3'), 'M4': _pl(9., 8., 'M4'),
                  'M5': _pl(0., 16., 'M5')}
    sizes = {n: (8., 6.) for n in names}
    sizes['M5'] = (10., 6.)
    roles = {'M1': 'nmos', 'M2': 'nmos', 'M3': 'pmos', 'M4': 'pmos', 'M5': 'tail'}
    kw.setdefault('groups', [['M1', 'M2'], ['M3', 'M4']])
    kw.setdefault('roles', roles)
    model = build_model(placements, sizes, objective='rc_first', **kw)
    model['device_clustering'] = True
    return model


def baseline_of(model):
    return {'index': 0, 'plan': deepcopy(model['placements']), 'valid': True,
            'area_um2': 100., 'resistance_ohm': 10., 'capacitance_f': 10.,
            'artifacts': {}, 'gates': {}, 'issues': []}


def never_eligible(plan, index):
    """Valid measurement with unchanged area and RC: explores, never qualifies."""
    return {'index': index, 'plan': deepcopy(plan), 'valid': True, 'area_um2': 100.,
            'resistance_ohm': 10., 'capacitance_f': 10., 'artifacts': {}, 'gates': {}, 'issues': []}


def propose_with(model):
    return lambda current, rng, phase='refine': propose_plan(model, current, rng, phase=phase)


def run_logged(model, seed=0, **cfg):
    seen = []
    def evaluate(plan, index):
        seen.append(deepcopy(plan))
        return never_eligible(plan, index)
    result = run_search(baseline_of(model), propose_with(model), evaluate,
                        SearchConfig(seed=seed, **cfg), movable_units=movable_units_exist(model, model['placements']))
    return result, seen


def plan_key(plan):
    return tuple(sorted((n, round(p['x'], 3), round(p['y'], 3), p['orientation']) for n, p in plan.items()))


def assert_pairs_rigid(model, plan):
    base = model['placements']
    for group in model['groups']:
        if len(group) < 2:
            continue
        a = group[0]
        for b in group[1:]:
            assert plan[b]['x'] - plan[a]['x'] == pytest.approx(base[b]['x'] - base[a]['x'], abs=1e-6)
            assert plan[b]['y'] - plan[a]['y'] == pytest.approx(base[b]['y'] - base[a]['y'], abs=1e-6)


def assert_on_grid_steps(model, plan, base):
    """Each unit's displacement from the baseline is a multiple of the 0.005 grid."""
    for n in plan:
        for axis in ('x', 'y'):
            k = (plan[n][axis] - base[n][axis]) / .005
            assert abs(k - round(k)) < 1e-6


def test_ota_like_search_reaches_evaluation_budget_with_distinct_plans():
    model = ota_model()
    result, seen = run_logged(model, seed=0, max_candidates=40, max_proposals=400)
    assert result['evaluated_proposals'] == 40
    assert result['termination_reason'] == 'evaluation_budget'
    assert len({plan_key(p) for p in seen}) == 40
    for plan in seen:
        validate_plan(model, plan)
        assert_pairs_rigid(model, plan)


def test_each_strategy_returns_legal_rigid_plans_or_none():
    model = ota_model()
    base = model['placements']
    produced = {'translate': 0, 'insert': 0, 'pack': 0}
    for seed in range(30):
        plan = planning._translate_unit(model, base, random.Random(seed))
        if plan is not None:
            produced['translate'] += 1
            validate_plan(model, plan); assert_pairs_rigid(model, plan)
            assert_on_grid_steps(model, plan, base)
        plan = planning._insert_unit(model, base, random.Random(seed))
        if plan is not None:
            produced['insert'] += 1
            validate_plan(model, plan); assert_pairs_rigid(model, plan)
        for anchor in ('sw', 'se', 'nw', 'ne'):
            plan = pack_plan(model, random.Random(seed), aspect=(.5, 1., 2.)[seed % 3],
                             anchor=anchor)
            if plan is not None:
                produced['pack'] += 1
                validate_plan(model, plan); assert_pairs_rigid(model, plan)
    assert produced['translate'] >= 20
    assert produced['insert'] >= 20
    assert produced['pack'] >= 60


def test_translation_moves_units_to_distinct_legal_layouts():
    model = ota_model()
    base = model['placements']
    keys = {plan_key(p) for p in (planning._translate_unit(model, base, random.Random(s))
                                  for s in range(60)) if p is not None}
    assert len(keys) >= 10


def test_clearance_is_kept_by_translation_and_insertion():
    model = ota_model()
    model['clearance'] = 1.5
    for seed in range(30):
        for fn in (planning._translate_unit, planning._insert_unit):
            plan = fn(model, model['placements'], random.Random(seed))
            if plan is None:
                continue
            rects = [block_rect(model, g, plan) for g in model['groups']]
            moved = [i for i, g in enumerate(model['groups'])
                     if any(plan[n] != model['placements'][n] for n in g)]
            assert len(moved) == 1
            i = moved[0]
            for j, r in enumerate(rects):
                if j == i:
                    continue
                gx = max(rects[i][0] - r[2], r[0] - rects[i][2])
                gy = max(rects[i][1] - r[3], r[1] - rects[i][3])
                assert max(gx, gy) >= 1.5 - 1e-8


def test_strict_cluster_mode_keeps_family_boxes_disjoint():
    model = ota_model()
    model['cluster_mode'] = 'strict'
    result, seen = run_logged(model, seed=3, max_candidates=40, max_proposals=400,
                              cluster_mode='strict')
    assert result['evaluated_proposals'] == 40
    for plan in seen:
        validate_plan(model, plan)
        boxes = {}
        for group in model['groups']:
            fam = tuple(sorted({model['roles'][n] for n in group}))
            r = block_rect(model, group, plan)
            q = boxes.get(fam)
            boxes[fam] = r if q is None else (min(q[0], r[0]), min(q[1], r[1]), max(q[2], r[2]), max(q[3], r[3]))
        fams = list(boxes.values())
        for i, a in enumerate(fams):
            for b in fams[i + 1:]:
                assert not (a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1])


def resistor_model():
    names = ['R1', 'R2', 'R3']
    placements = {n: _pl(12. * k, 0., n) for k, n in enumerate(names)}
    sizes = {n: (2., 6.) for n in names}
    model = build_model(placements, sizes, groups=[], roles={n: 'res' for n in names},
                        objective='rc_first')
    model['rotatable_groups'] = [[n] for n in names]
    model['orientation_classes'] = [names]
    model['rotate_resistors'] = True
    return model


def test_orientation_class_members_always_share_one_turn():
    model = resistor_model()
    _, seen = run_logged(model, seed=1, max_candidates=40, max_proposals=400)
    turned = [p for p in seen if any(p[n]['orientation'] != 'R0' for n in p)]
    assert turned, 'the search never rotated a resistor'
    for plan in seen:
        validate_plan(model, plan)
        assert len({plan[n]['orientation'] for n in ('R1', 'R2', 'R3')}) == 1


def test_fixed_device_never_moves():
    model = ota_model(fixed=['M5'])
    _, seen = run_logged(model, seed=2, max_candidates=40, max_proposals=400)
    assert seen
    for plan in seen:
        validate_plan(model, plan)
        assert plan['M5'] == model['placements']['M5']


def test_all_fixed_model_reports_no_movable_units():
    model = ota_model(fixed=['M1', 'M2', 'M3', 'M4', 'M5'])
    assert movable_units_exist(model, model['placements']) is False
    result, seen = run_logged(model, seed=0)
    assert result['termination_reason'] == 'no_movable_units'
    assert result['evaluations'] == 0 and result['evaluated_proposals'] == 0
    assert result['proposals'] == 0 and seen == []


def test_same_seed_same_sequence_and_different_seed_differs():
    model = ota_model()
    runs = [[plan_key(p) for p in run_logged(model, seed=s, max_candidates=25, max_proposals=300)[1]]
            for s in (5, 5, 6)]
    assert runs[0] == runs[1]
    assert runs[0] != runs[2]


def test_sequence_is_independent_of_hash_seed():
    script = (
        "import json,random\n"
        "from mg.placement_opt.planning import build_model, propose_plan\n"
        "names=['M1','M2','M3','M4','M5']\n"
        "pl={n:dict(x=x,y=y,orientation='R0',row=0,instance=n) for n,x,y in "
        "[('M1',0.,0.),('M2',9.,0.),('M3',0.,8.),('M4',9.,8.),('M5',0.,16.)]}\n"
        "sz={n:(8.,6.) for n in names}; sz['M5']=(10.,6.)\n"
        "m=build_model(pl,sz,groups=[['M1','M2'],['M3','M4']],"
        "roles={'M1':'nmos','M2':'nmos','M3':'pmos','M4':'pmos','M5':'tail'},objective='rc_first')\n"
        "m['device_clustering']=True\n"
        "rng=random.Random(9); out=[]\n"
        "for _ in range(30):\n"
        "    p=propose_plan(m,m['placements'],rng)\n"
        "    out.append(None if p is None else sorted((n,v['x'],v['y']) for n,v in p.items()))\n"
        "print(json.dumps(out,sort_keys=True))\n")
    outputs = []
    for hash_seed in ('1', '2'):
        env = dict(os.environ, PYTHONHASHSEED=hash_seed)
        done = subprocess.run([sys.executable, '-c', script], env=env, capture_output=True,
                              text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-400:]
        outputs.append(done.stdout)
    assert outputs[0] == outputs[1]


def test_budget_exhausted_by_few_distinct_plans_keeps_baseline():
    model = ota_model()
    base = model['placements']
    rng = random.Random(1)
    legit = []
    while len(legit) < 2:
        plan = propose_plan(model, base, rng)
        if plan is not None and plan != base and plan not in legit:
            legit.append(plan)
    cycle = itertools.cycle(legit)
    result = run_search(baseline_of(model), lambda current, rng, phase='refine': deepcopy(next(cycle)),
                        never_eligible,
                        SearchConfig(max_candidates=10, max_proposals=30, initial_pool_size=10))
    assert result['evaluated_proposals'] == 2
    assert result['duplicate_proposals'] > 0
    assert result['termination_reason'] == 'proposal_budget'
    assert result['best']['plan'] == base
    assert result['improved'] is False


def test_all_illegal_proposals_report_no_legal_proposals():
    result = run_search(baseline_of(ota_model()), lambda current, rng: None, never_eligible,
                        SearchConfig(max_candidates=5, max_proposals=5, initial_pool_size=2))
    assert result['illegal_proposals'] == 5
    assert result['evaluated_proposals'] == 0
    assert result['termination_reason'] == 'no_legal_proposals'


def test_initial_pool_is_generated_by_packing_restarts_only(monkeypatch):
    model = ota_model()
    def forbidden(*args, **kwargs):
        raise AssertionError('pool phase must not use local moves')
    monkeypatch.setattr(planning, '_translate_unit', forbidden)
    monkeypatch.setattr(planning, '_insert_unit', forbidden)
    rng = random.Random(0)
    pool = [propose_plan(model, model['placements'], rng, phase='pool') for _ in range(20)]
    legal = [p for p in pool if p is not None]
    assert legal
    # Packing restarts saturate early on a 3-unit model (about 7-12 distinct layouts).
    assert len({plan_key(p) for p in legal}) >= 5
    for plan in legal:
        validate_plan(model, plan)
