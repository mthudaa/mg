"""Parallel initial pool: same result as sequential, no EDA required."""
from copy import deepcopy
import os
import signal
import threading
import time

import pytest

from mg.placement_opt.search import SearchConfig, run_search


def record(i, area=100, r=10, c=10):
    return dict(index=i, plan={'x': i}, valid=True, area_um2=area,
                resistance_ohm=r, capacitance_f=c)


BASE = record(0)


def propose(current, rng):
    return {'x': rng.randint(0, 10 ** 6)}


def make_evaluate(calls=None):
    def evaluate(plan, index):
        if calls is not None:
            calls.append(index)
        x = plan['x']
        return dict(index=index, plan=deepcopy(plan), valid=True, issues=[], artifacts={}, gates={},
                    area_um2=90. - (x % 7), resistance_ohm=8. + (x % 5), capacitance_f=8. + (x % 3))
    return evaluate


def run(workers, batch=None, calls=None, **kw):
    seen, pools, batches = [], [], []
    evaluate = make_evaluate(calls)

    def evaluate_batch(items):
        batches.append([i for _, i in items])
        return [evaluate(p, i) for p, i in items] if batch is None else batch(items, evaluate)
    cfg = SearchConfig(max_candidates=9, initial_pool_size=4, max_proposals=200, seed=3,
                       workers=workers, **kw)
    result = run_search(deepcopy(BASE), propose, evaluate, cfg,
                        on_record=lambda t, b: seen.append((t['index'], t['plan'], b['index'])),
                        on_pool=pools.append, evaluate_batch=evaluate_batch)
    return result, seen, pools, batches


def test_workers_do_not_change_selection_order_or_records():
    seq, seq_seen, seq_pool, seq_batches = run(1)
    calls = []
    par, par_seen, par_pool, par_batches = run(3, calls=calls)
    assert seq_batches == [] and par_batches == [[1, 2, 3, 4]]
    assert par['best'] == seq['best']
    assert par['candidates'] == seq['candidates']
    assert [c['index'] for c in par['candidates']] == list(range(1, 10))
    assert par_seen == seq_seen and par_pool == seq_pool
    assert (par['evaluations'], par['proposals']) == (seq['evaluations'], seq['proposals'])


def test_evaluate_is_not_called_again_for_cached_indices():
    calls = []
    run(3, calls=calls)
    # indices 1-4 were computed inside the batch; the loop then reuses them
    assert calls.count(1) == 1 and calls.count(4) == 1
    assert calls[:4] == [1, 2, 3, 4] and calls[4:] == [5, 6, 7, 8, 9]


def test_batch_not_used_when_single_worker_or_no_batch_callable():
    _, _, _, batches = run(1)
    assert batches == []
    cfg = SearchConfig(max_candidates=3, initial_pool_size=2, workers=4)
    res = run_search(deepcopy(BASE), propose, make_evaluate(), cfg)
    assert res['evaluations'] == 3


def test_budget_smaller_than_pool_drops_unused_results():
    calls = []
    cfg = SearchConfig(max_candidates=2, initial_pool_size=16, max_proposals=100, seed=1, workers=3)
    got = []
    res = run_search(deepcopy(BASE), propose, make_evaluate(calls), cfg,
                     evaluate_batch=lambda items: got.append(len(items)) or [make_evaluate()(p, i) for p, i in items])
    assert got == [2] and res['evaluations'] == 2


def test_workers_and_cluster_mode_validation():
    assert SearchConfig().workers == 1 and SearchConfig().cluster_mode == 'soft'
    for ok in (1, 2, 16):
        SearchConfig(workers=ok)
    for bad in (0, -1, 17, True, 2.5, '2'):
        with pytest.raises(ValueError):
            SearchConfig(workers=bad)
    SearchConfig(cluster_mode='strict')
    for bad in ('hard', '', None, 1):
        with pytest.raises(ValueError):
            SearchConfig(cluster_mode=bad)


def test_failed_batch_item_is_an_invalid_trial_and_search_continues():
    def batch(items, evaluate):
        return [RuntimeError('worker died') if i == 2 else evaluate(p, i) for p, i in items]
    result, seen, _, _ = run(3, batch=batch)
    failed = result['candidates'][1]
    assert failed['index'] == 2 and failed['valid'] is False and failed['eligible'] is False
    assert 'RuntimeError: worker died' in failed['issues'][0]
    assert failed['plan'] == result['candidates'][1]['plan'] and failed['phase'] == 'initial_pool'
    assert [c['index'] for c in result['candidates']] == list(range(1, 10))
    assert result['candidates'][0]['valid'] and result['candidates'][4]['valid']
    assert len(seen) == 9


def test_whole_batch_failure_marks_pool_failed_but_feedback_still_runs():
    def batch(items, evaluate):
        raise OSError('cannot fork')
    result, _, _, _ = run(2, batch=batch)
    assert [c['valid'] for c in result['candidates'][:4]] == [False] * 4
    assert all(c['valid'] for c in result['candidates'][4:])


def test_interrupt_inside_batch_returns_partial():
    def batch(items, evaluate):
        raise KeyboardInterrupt
    result, seen, _, _ = run(2, batch=batch)
    assert result['interrupted'] and result['status'] == 'PARTIAL' and seen == []


# --------------------------------------------------------- real fork pool
from mg.placement_opt.runtime import fork_batch


def test_fork_batch_returns_results_in_order_and_isolates_failures():
    parent_state = []

    def fn(plan, index):
        parent_state.append(index)  # runs in the child; must not reach the parent
        if index == 3:
            raise ValueError('boom')
        if index == 1:
            time.sleep(.3)  # finishes last, still reported first
        return {'index': index, 'pid': os.getpid(), 'plan': plan}
    items = [({'x': k}, k) for k in range(1, 6)]
    out = fork_batch(fn, items, 3)
    assert len(out) == 5
    assert [o['index'] for i, o in enumerate(out) if i != 2] == [1, 2, 4, 5]
    assert isinstance(out[2], Exception) and 'ValueError: boom' in str(out[2])
    assert all(o['pid'] != os.getpid() for i, o in enumerate(out) if i != 2)
    assert parent_state == []


def test_fork_batch_children_see_parent_snapshot_and_workers_are_bounded():
    snapshot = {'model': 'base'}
    out = fork_batch(lambda plan, i: (snapshot['model'], os.getpid()), [({}, k) for k in range(6)], 2)
    assert {o[0] for o in out} == {'base'}
    assert len({o[1] for o in out}) <= 2


def test_fork_batch_interrupt_terminates_children_and_reraises(tmp_path):
    pids = tmp_path / 'pids'

    def fn(plan, index):
        with open(pids, 'a') as f:
            f.write(f'{os.getpid()}\n')
        time.sleep(60)
    timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            fork_batch(fn, [({}, k) for k in range(2)], 2)
    finally:
        timer.cancel()
    started = [int(s) for s in pids.read_text().split()]
    assert started
    deadline = time.time() + 5
    for pid in started:
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(.05)
        else:
            pytest.fail(f'worker {pid} survived the interrupt')


def make_gated_evaluate(calls):
    """Plans with x % 3 == 0 are oversized after routing (no verification)."""
    from mg.placement_opt.search import OVERSIZED
    base = make_evaluate()

    def evaluate(plan, index):
        calls.append(index)
        if plan['x'] % 3 == 0:
            return {'index': index, 'disposition': OVERSIZED, 'routed_area_um2': 120.}
        return base(plan, index)
    return evaluate


def run_gated(workers, **kw):
    seen, pools, batches, calls = [], [], [], []
    evaluate = make_gated_evaluate(calls)

    def evaluate_batch(items):
        batches.append([i for _, i in items])
        return [evaluate(p, i) for p, i in items]
    cfg = SearchConfig(max_candidates=9, initial_pool_size=4, max_proposals=200, seed=3,
                       workers=workers, **kw)
    result = run_search(deepcopy(BASE), propose, evaluate, cfg,
                        on_record=lambda t, b: seen.append((t['index'], t['plan'], b['index'])),
                        on_pool=pools.append, evaluate_batch=evaluate_batch)
    return result, seen, pools, batches


def test_routed_gate_same_dispositions_and_selection_for_any_worker_count():
    seq, seq_seen, seq_pool, seq_batches = run_gated(1)
    par, par_seen, par_pool, par_batches = run_gated(3)
    assert seq_batches == [] and par_batches
    assert seq['oversized_proposals'] > 0
    for key in ('best', 'candidates', 'oversized_records', 'evaluations', 'evaluated_proposals',
                'proposals', 'oversized_proposals', 'duplicate_proposals', 'illegal_proposals',
                'pruned_proposals', 'termination_reason'):
        assert par[key] == seq[key], key
    assert par_seen == seq_seen and par_pool == seq_pool
    # Oversized pool members free their slot, but the pool is not topped up.
    oversized_in_pool = [o for o in seq['oversized_records'] if o['index'] <= 4]
    evaluated_in_pool = [c for c in seq['candidates'] if c['index'] <= 4]
    assert len(evaluated_in_pool) == 4 - len(oversized_in_pool)
    assert len(seq_pool) == 1 and len(seq_pool[0]) == 4
    assert seq['best'] is not None and seq['best']['area_um2'] < BASE['area_um2']


def test_routed_gate_indices_are_unique_and_worker_independent():
    seq, _, _, _ = run_gated(1)
    par, _, _, _ = run_gated(3)
    indices = [c['index'] for c in seq['candidates']] + [o['index'] for o in seq['oversized_records']]
    assert len(indices) == len(set(indices))
    assert [c['index'] for c in par['candidates']] == [c['index'] for c in seq['candidates']]
