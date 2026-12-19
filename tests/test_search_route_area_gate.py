"""Post-routing area gate of the rc_first search: oversized dispositions.

Synthetic records only. The evaluator stands in for the routed evaluation: it
returns the ``oversized_proposals`` disposition, with the routed area, when the
routed area is at or above the baseline, and a full record otherwise.
"""
from copy import deepcopy

import pytest

from mg.placement_opt.search import OVERSIZED, SearchConfig, run_search


def baseline(area=100.):
    return {'index': 0, 'plan': {'id': 0}, 'valid': True, 'area_um2': area,
            'resistance_ohm': 10., 'capacitance_f': 10., 'artifacts': {}, 'gates': {}, 'issues': []}


def routed_evaluator(seen):
    def evaluate(plan, index):
        seen.append((index, plan['id']))
        if plan['routed'] >= 100.:
            return {'index': index, 'disposition': OVERSIZED, 'routed_area_um2': plan['routed']}
        return {'index': index, 'plan': deepcopy(plan), 'valid': True, 'area_um2': plan['routed'],
                'resistance_ohm': 9., 'capacitance_f': 9., 'artifacts': {}, 'gates': {}, 'issues': []}
    return evaluate


def plans_from(items):
    it = iter(items)
    return lambda current, rng: next(it, None)


def counters_sum(r):
    return (r['evaluated_proposals'] + r['duplicate_proposals'] + r['illegal_proposals']
            + r['pruned_proposals'] + r['oversized_proposals'])


def test_oversized_does_not_consume_evaluation_budget_and_is_recorded():
    seen = []
    plans = [{'id': 1, 'routed': 120.}, {'id': 2, 'routed': 80.}, {'id': 3, 'routed': 130.},
             {'id': 4, 'routed': 70.}, {'id': 5, 'routed': 95.}]
    r = run_search(baseline(), plans_from(plans), routed_evaluator(seen),
                   SearchConfig(objective='rc_first', max_candidates=2, max_proposals=10,
                                initial_pool_size=5, seed=0))
    # Pool holds 1 and 2 (limited to max_candidates); 1 is oversized and free.
    # Refinement then proposes 3 (oversized, free) and 4 (evaluated: budget used up).
    assert seen == [(1, 1), (2, 2), (3, 3), (4, 4)]
    assert r['evaluations'] == 2 and r['evaluated_proposals'] == 2
    assert r['oversized_proposals'] == 2
    assert r['proposals'] == 4
    assert r['termination_reason'] == 'evaluation_budget'
    assert [o['index'] for o in r['oversized_records']] == [1, 3]
    assert [c['index'] for c in r['candidates']] == [2, 4]
    assert counters_sum(r) == r['proposals']


def test_oversized_record_is_light_and_carries_hash_area_and_reason():
    seen = []
    r = run_search(baseline(), plans_from([{'id': 1, 'routed': 120.}]), routed_evaluator(seen),
                   SearchConfig(objective='rc_first', max_candidates=1, max_proposals=1,
                                initial_pool_size=1))
    (rec,) = r['oversized_records']
    assert set(rec) == {'index', 'disposition', 'plan_sha256', 'routed_area_um2',
                        'baseline_area_um2', 'reason'}
    assert rec['index'] == 1 and rec['disposition'] == OVERSIZED
    assert rec['routed_area_um2'] == 120. and rec['baseline_area_um2'] == 100.
    assert rec['reason'] == 'larger than baseline after routing'
    assert len(rec['plan_sha256']) == 64
    assert 'plan' not in rec


def test_oversized_is_never_listed_as_candidate_nor_selected():
    seen = []
    r = run_search(baseline(), plans_from([{'id': 1, 'routed': 150.}, {'id': 2, 'routed': 160.}]),
                   routed_evaluator(seen),
                   SearchConfig(objective='rc_first', max_candidates=2, max_proposals=2,
                                initial_pool_size=2))
    assert r['candidates'] == []
    assert r['best']['index'] == 0 and r['improved'] is False
    assert r['oversized_proposals'] == 2 and r['evaluations'] == 0
    assert r['termination_reason'] == 'proposal_budget'


def test_oversized_counts_against_proposal_budget_only():
    counter = iter(range(1, 1000))

    def propose(current, rng):
        i = next(counter)
        return {'id': i, 'routed': 150.}

    seen = []
    r = run_search(baseline(), propose, routed_evaluator(seen),
                   SearchConfig(objective='rc_first', max_candidates=5, max_proposals=6,
                                initial_pool_size=3))
    # Routing runs for every oversized plan (it is what measures the area);
    # only verification is skipped, so no evaluation budget is spent.
    assert len(seen) == 6
    assert r['proposals'] == 6 and r['oversized_proposals'] == 6
    assert r['evaluations'] == 0


def test_oversized_plan_is_never_the_refinement_parent():
    parents = []
    counter = iter(range(1, 1000))

    def propose(current, rng):
        parents.append(current.get('id'))
        i = next(counter)
        return {'id': i, 'routed': 150. if i % 2 else 80.}

    seen = []
    r = run_search(baseline(), propose, routed_evaluator(seen),
                   SearchConfig(objective='rc_first', max_candidates=10, max_proposals=40,
                                initial_pool_size=4, seed=2))
    oversized_ids = {i for i in range(1, 1000) if i % 2}
    assert r['oversized_proposals'] > 0
    assert not (set(parents) & oversized_ids)
    assert set(parents) <= {0} | {i for i in range(1, 1000) if i % 2 == 0}


def test_counters_sum_to_proposals_with_mixed_dispositions():
    seen = []
    plans = [{'id': i, 'routed': 120. if i % 3 == 0 else 80.} for i in range(1, 30)]
    r = run_search(baseline(), plans_from(plans), routed_evaluator(seen),
                   SearchConfig(objective='rc_first', max_candidates=6, max_proposals=40,
                                initial_pool_size=4, seed=5))
    assert r['oversized_proposals'] > 0
    assert counters_sum(r) == r['proposals']


def test_gate_off_never_accepts_oversized_disposition():
    marked = lambda plan, index: {'index': index, 'disposition': OVERSIZED, 'routed_area_um2': 150.}
    with pytest.raises(ValueError):
        run_search(baseline(), plans_from([{'id': 1}]), marked,
                   SearchConfig(objective='rc_first', area_prune=False, max_candidates=1,
                                max_proposals=1, initial_pool_size=1))
    with pytest.raises(ValueError):
        run_search(baseline(), plans_from([{'id': 1}]), marked,
                   SearchConfig(objective='area_rc', max_candidates=1, max_proposals=1,
                                initial_pool_size=1))


def test_oversized_threshold_matches_eligibility_tolerance():
    def evaluator_with(area):
        return lambda plan, index: {'index': index, 'disposition': OVERSIZED,
                                    'routed_area_um2': area}
    cfg = SearchConfig(objective='rc_first', max_candidates=1, max_proposals=1, initial_pool_size=1)
    # Exactly the eligibility boundary (baseline - 1e-8) is oversized.
    r = run_search(baseline(), plans_from([{'id': 1}]), evaluator_with(100. - 1e-8), cfg)
    assert r['oversized_proposals'] == 1
    # Anything smaller than the boundary is not allowed to be marked oversized.
    with pytest.raises(ValueError):
        run_search(baseline(), plans_from([{'id': 1}]), evaluator_with(100. - 2e-8), cfg)


def test_area_prune_false_evaluates_every_plan_fully():
    seen = []

    def full(plan, index):
        seen.append(index)
        return {'index': index, 'plan': deepcopy(plan), 'valid': True, 'area_um2': 150.,
                'resistance_ohm': 9., 'capacitance_f': 9., 'artifacts': {}, 'gates': {},
                'issues': []}

    def run():
        seen.clear()
        return run_search(baseline(), plans_from([{'id': i} for i in range(1, 9)]), full,
                          SearchConfig(objective='rc_first', area_prune=False, max_candidates=5,
                                       max_proposals=20, initial_pool_size=3, seed=1))
    r = run()
    assert r['oversized_proposals'] == 0 and r['oversized_records'] == []
    assert r['evaluated_proposals'] == len(seen) == 5
    assert [c['index'] for c in r['candidates']] == [1, 2, 3, 4, 5]
    assert counters_sum(r) == r['proposals']
    again = run()
    assert again['candidates'] == r['candidates'] and again['best'] == r['best']
