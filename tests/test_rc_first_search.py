from copy import deepcopy
from mg.placement_opt.search import SearchConfig, run_search, eligible


def record(i, area=100, r=10, c=10):
    return dict(index=i, plan={'x': i}, valid=True, area_um2=area,
                resistance_ohm=r, capacitance_f=c)


def test_default_and_rc_selection():
    assert SearchConfig().objective == 'rc_first'
    calls = []
    base = record(0)
    trials = [record(1, 50, 9, 9), record(2, 80, 5, 6), record(3, 40, 11, 1)]
    result = run_search(base, lambda current, rng: trials[len(calls)]['plan'],
                        lambda plan, index: calls.append(index) or deepcopy(trials[index-1]),
                        SearchConfig(max_candidates=3, initial_pool_size=1))
    assert result['best']['index'] == 2


def test_rc_rejects_equal_area_and_unchanged_score():
    cfg = SearchConfig(objective='rc_first')
    assert not eligible(record(1, 100, 5, 5), record(0), cfg)
    assert not eligible(record(1, 90, 10, 10), record(0), cfg)
    assert not eligible(record(1, 90, 11, 5), record(0), cfg)


def test_pool_is_generated_before_first_evaluation_and_feedback_continues():
    produced = []
    captured = []
    evaluated = []
    def propose(current, rng):
        p = {'x': len(produced)+1}
        produced.append(p)
        return p
    def evaluate(plan, index):
        if index == 1:
            assert len(produced) == 3
            assert len(captured[0]) == 3
        evaluated.append(plan)
        return record(index, 90-index, 10-index, 10-index)
    cfg = SearchConfig(max_candidates=5, initial_pool_size=3)
    r = run_search(record(0), propose, evaluate, cfg, on_pool=captured.append)
    assert [c['phase'] for c in r['candidates']] == ['initial_pool']*3+['feedback']*2
    assert len(evaluated) == r['evaluations'] == 5
    assert r['best']['index'] == 5


def test_duplicate_pool_respects_proposal_budget_and_retains_baseline():
    cfg = SearchConfig(max_candidates=2, max_proposals=4)
    evaluated = []
    r = run_search(record(0), lambda p,rng: {'x': 1},
                   lambda p,i: evaluated.append(i) or record(i, 90, 11, 5), cfg)
    assert r['proposals'] == 4 and len(evaluated) == 1
    assert not r['improved'] and r['best']['index'] == 0


def test_rc_interruption_keeps_verified_best():
    def evaluate(plan, index):
        if index == 2:
            raise KeyboardInterrupt()
        return record(index, 90, 8, 8)
    plans = iter([{'x': 1}, {'x': 2}])
    r = run_search(record(0), lambda p,rng: next(plans), evaluate,
                   SearchConfig(max_candidates=2, initial_pool_size=2))
    assert r['interrupted'] and r['best']['index'] == 1


def test_rc_rejects_missing_evidence():
    import pytest
    with pytest.raises(ValueError, match='full RC'):
        run_search({**record(0), 'resistance_ohm': None}, lambda p,rng:p, lambda p,i:p)


def test_zero_rc_and_numerical_tolerance():
    cfg = SearchConfig()
    assert not eligible(record(1, 90, 0, 5), record(0), cfg)
    assert not eligible(record(1, 90, 5, 0), record(0), cfg)
    assert eligible(record(1, 90, 10.000005, 5), record(0), cfg)
    assert not eligible(record(1, 90, 10.00002, 5), record(0), cfg)


def test_search_reports_proposal_dispositions_and_budget_termination():
    attempts = iter([{'x': 1}, {'x': 1}, None, {'x': 2}])
    r = run_search(record(0), lambda p, rng: next(attempts),
                   lambda p, i: record(i, 100, 10, 10),
                   SearchConfig(max_candidates=1, max_proposals=4, initial_pool_size=1))
    assert r['evaluations'] == 1
    assert r['proposals'] == 1
    assert r['duplicate_proposals'] == 0
    assert r['illegal_proposals'] == 0
    assert r['termination_reason'] == 'evaluation_budget'


def test_exhausted_duplicate_pool_reports_each_disposition():
    r = run_search(record(0), lambda p, rng: {'x': 1},
                   lambda p, i: record(i),
                   SearchConfig(max_candidates=3, max_proposals=5, initial_pool_size=3))
    assert r['proposals'] == 5
    assert r['duplicate_proposals'] == 4
    assert r['illegal_proposals'] == 0
    assert r['evaluations'] == 1
    assert r['termination_reason'] == 'proposal_budget'
