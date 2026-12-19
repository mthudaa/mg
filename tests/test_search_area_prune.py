"""Pre-evaluation area gate of the rc_first search. Synthetic records only."""
from copy import deepcopy
import itertools

import pytest

from mg.placement_opt import planning
from mg.placement_opt.runtime import area_gate
from mg.placement_opt.search import SearchConfig, run_search


def baseline(area=100.):
    return {'index': 0, 'plan': {'id': 0}, 'valid': True, 'area_um2': area,
            'resistance_ohm': 10., 'capacitance_f': 10., 'artifacts': {}, 'gates': {}, 'issues': []}


def evaluate_recording(seen):
    def evaluate(plan, index):
        seen.append(plan['id'])
        return {'index': index, 'plan': deepcopy(plan), 'valid': True, 'area_um2': plan['area'],
                'resistance_ohm': 9., 'capacitance_f': 9., 'artifacts': {}, 'gates': {}, 'issues': []}
    return evaluate


def plans_from(items):
    it = iter(items)
    return lambda current, rng: next(it, None)


def bound_of(plan):
    return plan['bound']


def test_bound_at_or_above_baseline_is_pruned_and_not_evaluated():
    seen = []
    r = run_search(baseline(), plans_from([{'id': 1, 'bound': 120., 'area': 80.},
                                           {'id': 2, 'bound': 80., 'area': 80.}]),
                   evaluate_recording(seen), SearchConfig(objective='rc_first', max_candidates=1,
                                                          max_proposals=5, initial_pool_size=1),
                   area_bound=bound_of)
    assert seen == [2]
    assert r['pruned_proposals'] == 1
    assert r['evaluated_proposals'] == 1


def test_bound_equal_to_baseline_is_pruned():
    seen = []
    r = run_search(baseline(100.), plans_from([{'id': 1, 'bound': 100., 'area': 80.},
                                               {'id': 2, 'bound': 99., 'area': 80.}]),
                   evaluate_recording(seen), SearchConfig(objective='rc_first', max_candidates=1,
                                                          max_proposals=5, initial_pool_size=1),
                   area_bound=bound_of)
    assert seen == [2]
    assert r['pruned_proposals'] == 1


def test_area_prune_false_evaluates_both():
    seen = []
    r = run_search(baseline(), plans_from([{'id': 1, 'bound': 120., 'area': 80.},
                                           {'id': 2, 'bound': 80., 'area': 80.}]),
                   evaluate_recording(seen), SearchConfig(objective='rc_first', max_candidates=2,
                                                          max_proposals=5, initial_pool_size=1,
                                                          area_prune=False),
                   area_bound=bound_of)
    assert seen == [1, 2]
    assert r['pruned_proposals'] == 0


def test_counters_sum_to_proposals():
    seen = []
    first = {'id': 1, 'bound': 120., 'area': 80.}
    items = [first, None, deepcopy(first), {'id': 2, 'bound': 90., 'area': 80.}]
    r = run_search(baseline(), plans_from(items), evaluate_recording(seen),
                   SearchConfig(objective='rc_first', max_candidates=1, max_proposals=10,
                                initial_pool_size=1), area_bound=bound_of)
    assert r['pruned_proposals'] == 1
    assert r['duplicate_proposals'] == 1
    assert r['illegal_proposals'] == 1
    assert (r['evaluated_proposals'] + r['duplicate_proposals']
            + r['illegal_proposals'] + r['pruned_proposals'] + r['oversized_proposals']) == r['proposals']


def test_disabled_gate_is_bit_identical_to_no_bound_for_fixed_seed():
    def run(**kw):
        seen = []
        rng_plans = lambda current, rng: {'id': rng.randrange(1000), 'bound': 90. + 30. * rng.random(),
                                          'area': 80. + 40. * rng.random()}
        r = run_search(baseline(), rng_plans, evaluate_recording(seen),
                       SearchConfig(objective='rc_first', max_candidates=6, max_proposals=60, seed=3,
                                    area_prune=False), **kw)
        return seen, r['candidates'], r['termination_reason']
    without = run()
    with_bound_disabled = run(area_bound=bound_of)
    assert without == with_bound_disabled


@pytest.mark.parametrize('objective', ['area', 'area_rc'])
def test_gate_not_applied_without_strict_area_requirement(objective):
    seen = []
    r = run_search(baseline(), plans_from([{'id': 1, 'bound': 500., 'area': 80.}]),
                   evaluate_recording(seen), SearchConfig(objective=objective, max_candidates=1,
                                                          max_proposals=5, initial_pool_size=1),
                   area_bound=bound_of)
    assert seen == [1]
    assert r['pruned_proposals'] == 0


def test_body_bound_is_bbox_of_inset_rectangles_with_orientation():
    model = {'placements': {'A': {'x': 0., 'y': 0., 'orientation': 'R0'},
                            'B': {'x': 12., 'y': 0., 'orientation': 'R90'}},
             'sizes': {'A': [10., 6.], 'B': [4., 8.]}, 'pads': {'A': 1., 'B': 0.},
             'slot_model_exact': True}
    plan = {'A': {'x': 0., 'y': 0., 'orientation': 'R0'}, 'B': {'x': 12., 'y': 0., 'orientation': 'R90'}}
    # A body (1,1)-(9,5); B slot rotated to 8x4, pad 0: body (12,0)-(20,4). Bbox 19 x 5.
    assert planning.body_area_bound(model, plan) == pytest.approx(95.)


def test_body_bound_unknown_without_pad_or_for_arrays():
    model = {'placements': {'A': {'x': 0., 'y': 0., 'orientation': 'R0'}},
             'sizes': {'A': [10., 6.]}, 'pads': {}, 'slot_model_exact': True}
    assert planning.body_area_bound(model, model['placements']) is None
    model['pads'] = {'A': 1.}
    model['slot_model_exact'] = False
    assert planning.body_area_bound(model, model['placements']) is None
    assert 'arrays' in planning.area_gate_reason(model)


def _model(**kw):
    model = {'placements': {'A': {'x': 0., 'y': 0., 'orientation': 'R0'}},
             'sizes': {'A': [10., 6.]}, 'pads': {'A': 1.}, 'slot_model_exact': True}
    model.update(kw)
    return model


def test_runtime_gate_enabled_only_for_rc_first_with_sound_bound():
    fn, status = area_gate(_model(), 100., SearchConfig(objective='rc_first'))
    assert status == 'enabled' and fn is not None
    # Body of the 10x6 slot inset by pad 1: 8x4.
    assert fn({'A': {'x': 0., 'y': 0., 'orientation': 'R0'}}) == pytest.approx(32.)


def test_runtime_gate_guards_disable_with_reason():
    cfg = SearchConfig(objective='rc_first')
    fn, status = area_gate(_model(), 30., cfg)  # bound 32 exceeds baseline area 30
    assert fn is None and status == 'disabled: bound exceeds baseline area'
    fn, status = area_gate(_model(pads={}), 100., cfg)
    assert fn is None and 'no pad recorded' in status
    fn, status = area_gate(_model(slot_model_exact=False), 100., cfg)
    assert fn is None and status.startswith('disabled: arrays')
    fn, status = area_gate(None, 100., cfg)
    assert fn is None and status.startswith('disabled')


def test_runtime_gate_off_or_not_applicable_is_reported():
    fn, status = area_gate(_model(), 100., SearchConfig(objective='rc_first', area_prune=False))
    assert fn is None and status == 'off'
    fn, status = area_gate(_model(), 100., SearchConfig(objective='area_rc'))
    assert fn is None and status.startswith('not applicable')
