"""Placement optimization: measured evidence, constraints, and bounded search."""
from copy import deepcopy

import pytest


def test_parasitics_are_separate_and_coupling_counted_once():
    from mg.placement_opt.parasitics import summarize_pex
    text = '.subckt dut a b vss\nR0 a a.t0 2k\nR1 b b.t0 3\nC0 a.t0 vss 2p\nC1 a.t0 b.t0 500f\nXR1 b vss vss ppolyf_u_1k r_width=1u\n.ends dut\n'
    m = summarize_pex(text, '.subckt dut a b vss\nXR1 b vss vss ppolyf_u_1k r_width=1u\n.ends dut\n')
    assert m['resistance_ohm'] == 2003
    assert m['capacitance_f'] == pytest.approx(2.5e-12)
    assert m['coupling_f'] == pytest.approx(0.5e-12)
    assert m['per_node_capacitance_f']['a.t0'] == pytest.approx(2.5e-12)
    assert m['resistor_count'] == 2
    assert m['per_net_resistance_ohm'] == {'a': 2000., 'b': 3.}


@pytest.mark.parametrize('body', ['C0 a 0 1p', 'R0 a b 2', 'R0 a b {r}\nC0 a 0 1p', 'R0 a b nan\nC0 a 0 1p', 'R0 a b -1\nC0 a 0 1p', 'R0 a b 1garbage\nC0 a 0 1p'])
def test_missing_or_ambiguous_rc_is_not_zero(body):
    from mg.placement_opt.parasitics import ParasiticError, summarize_pex
    with pytest.raises(ParasiticError):
        summarize_pex('.subckt dut a b\n' + body + '\n.ends dut\n', '.subckt dut a b\n.ends dut\n')


def test_intentional_primitive_passives_are_not_guessed():
    from mg.placement_opt.parasitics import ParasiticError, summarize_pex
    with pytest.raises(ParasiticError, match='intentional'):
        summarize_pex('.subckt dut a b\nR0 a b 1\nC0 a 0 1p\n.ends dut', '.subckt dut a b\nRload a b 1k\n.ends dut')


def test_continuations_units_and_comments():
    from mg.placement_opt.parasitics import summarize_pex
    m = summarize_pex('.subckt dut a b\nR0 a b\n+ 1meg $ resistor\nC0 a 0 2e-15 ; capacitor\n.ends dut', '.subckt dut a b\n.ends dut')
    assert m['resistance_ohm'] == 1e6
    assert m['capacitance_f'] == 2e-15


def test_split_nodes_are_mapped_only_by_extracted_resistor_connectivity():
    from mg.placement_opt.parasitics import summarize_pex
    m = summarize_pex('.subckt dut out vdd vss\nR0 out opaque1 2\nR1 vdd opaque2 1\nC0 opaque1 opaque2 1p\nC1 opaque1 vss 2p\n.ends dut',
                      '.subckt dut out vdd vss\n.ends dut')
    assert m['per_net_capacitance_f']['out'] == pytest.approx(3e-12)
    assert m['coupling_f'] == 0
    assert m['node_to_net']['opaque1'] == 'out'


def test_conflicting_anchors_and_net_name_prefixes_are_not_guessed():
    from mg.placement_opt.parasitics import summarize_pex
    m = summarize_pex('.subckt dut a b\nR0 a b 1\nC0 a.t0 0 1p\n.ends dut', '.subckt dut a b\n.ends dut')
    assert 'a' not in m['node_to_net']
    assert 'a.t0' not in m['node_to_net']
    assert m['mapping_conflicts']


def test_annealing_never_erases_a_verified_best_on_interrupt():
    from mg.placement_opt.search import SearchConfig, run_search
    base = {'area_um2': 100., 'resistance_ohm': 1., 'capacitance_f': 1e-12, 'valid': True, 'plan': {'x': 0}}
    def evaluate(plan, i):
        if i == 2:
            raise KeyboardInterrupt()
        return {**base, 'plan': plan, 'area_um2': 90.}
    count = iter([{'x': 1}, {'x': 2}])
    r = run_search(base, lambda p, rng: next(count), evaluate, SearchConfig(objective="area_rc", max_candidates=2))
    assert r['interrupted'] and r['status'] == 'PARTIAL'
    assert r['best']['area_um2'] == 90.


def test_proposals_preserve_existing_half_grid_centers():
    import random
    from mg.placement_opt.planning import propose_plan
    m = _model()
    for p in m['placements'].values():
        p['x'] += .0025
    rng = random.Random(0)
    proposals = [propose_plan(m, m['placements'], rng) for _ in range(20)]
    assert any(proposals)
    assert all(p['A']['x'] == m['placements']['A']['x'] for p in proposals if p)


def test_long_resistor_chains_do_not_overflow_node_mapping():
    from mg.placement_opt.parasitics import summarize_pex
    chain='\n'.join(f'R{i} n{i} n{i+1} 1' for i in range(2000))
    text=f'.subckt dut n0 vss\n{chain}\nC0 n2000 vss 1p\n.ends dut'
    m=summarize_pex(text,'.subckt dut n0 vss\n.ends dut')
    assert m['node_to_net']['n2000']=='n0'


def test_equal_area_lower_rc_still_retains_baseline_when_no_area_improves():
    from mg.placement_opt.search import SearchConfig, run_search
    base={'area_um2':100.,'resistance_ohm':10.,'capacitance_f':1e-12,'valid':True,'plan':{'x':0}}
    r=run_search(base,lambda p,rng:{'x':1},lambda p,i:{**base,'plan':p,'resistance_ohm':9.,'capacitance_f':.9e-12},SearchConfig(objective="area_rc", max_candidates=1))
    assert r['status']=='PARTIAL' and r['best']==base


def _model():
    return {'placements': {'A': {'x': -2., 'y': 6., 'row': 0}, 'B': {'x': 0., 'y': 6., 'row': 0}, 'T': {'x': -1., 'y': 0., 'row': 1}},
            'sizes': {'A': [2., 2.], 'B': [2., 2.], 'T': [2., 2.]},
            'groups': [['A', 'B'], ['T']], 'symmetric': ['A', 'B', 'T'], 'fixed': []}


def test_placement_plan_preserves_rigid_groups_and_fixed_devices():
    from mg.placement_opt.planning import validate_plan
    model = _model()
    plan = deepcopy(model['placements'])
    plan['A']['y'] = plan['B']['y'] = 4.
    validate_plan(model, plan)
    plan['A']['x'] += 1
    with pytest.raises(ValueError, match='rigid|symmetr'):
        validate_plan(model, plan)
    plan = deepcopy(model['placements'])
    model['fixed'] = ['T']
    plan['T']['y'] = 1
    with pytest.raises(ValueError, match='fixed'):
        validate_plan(model, plan)


def test_placement_plan_rejects_overlap_unknown_names_and_nonfinite():
    from mg.placement_opt.planning import validate_plan
    model = _model()
    plan = deepcopy(model['placements'])
    plan['A']['y'] = plan['B']['y'] = 0
    with pytest.raises(ValueError, match='overlap'):
        validate_plan(model, plan)
    plan = deepcopy(model['placements']); plan['unknown'] = plan['A']
    with pytest.raises(ValueError, match='devices'):
        validate_plan(model, plan)
    plan = deepcopy(model['placements']); plan['T']['y'] = float('nan')
    with pytest.raises(ValueError, match='finite'):
        validate_plan(model, plan)


def test_seeded_proposals_are_legal_and_repeatable():
    import random
    from mg.placement_opt.planning import propose_plan, validate_plan
    model = _model()
    a = random.Random(9); b = random.Random(9)
    for _ in range(20):
        p = propose_plan(model, model['placements'], a)
        assert p == propose_plan(model, model['placements'], b)
        if p:
            validate_plan(model, p)


def test_search_never_selects_smaller_but_worse_rc_and_keeps_baseline():
    from mg.placement_opt.search import SearchConfig, run_search
    baseline = {'area_um2': 100., 'resistance_ohm': 10., 'capacitance_f': 1e-12, 'valid': True, 'plan': {'x': 0}}
    trials = iter([{'x': 1}, {'x': 2}, {'x': 3}])
    def evaluate(plan, index):
        return {**baseline, 'plan': plan, 'area_um2': [100, 70, 60, 80][index],
                'resistance_ohm': [10, 11, 9, 9][index], 'valid': index != 2}
    result = run_search(baseline, lambda _p, _rng: next(trials, None), evaluate, SearchConfig(objective="area_rc", max_candidates=3))
    assert result['best']['area_um2'] == 80
    assert result['status'] == 'PASS'
    assert result['evaluations'] == 3
    assert baseline['plan'] == {'x': 0}


def test_no_improvement_and_missing_evidence_are_explicit():
    from mg.placement_opt.search import SearchConfig, run_search
    base = {'area_um2': 100., 'resistance_ohm': 1., 'capacitance_f': 1e-12, 'valid': True, 'plan': {'x': 0}}
    r = run_search(base, lambda p, rng: p, lambda p, i: base, SearchConfig(objective="area_rc", max_candidates=2, max_proposals=4))
    assert r['status'] == 'PARTIAL' and r['best'] == base
    assert r['proposals'] == 4 and r['evaluations'] == 0
    with pytest.raises(ValueError, match='baseline'):
        run_search({**base, 'resistance_ohm': None}, lambda p, rng: p, lambda p, i: base, SearchConfig(objective="area_rc", ))


def test_missing_or_worsened_matching_evidence_is_not_selected():
    from mg.placement_opt.search import eligible
    base = {'area_um2': 100., 'resistance_ohm': 1., 'capacitance_f': 1e-12, 'valid': True,
            'balance': {'inp:inn': 0.01}}
    assert not eligible({**base, 'area_um2': 90., 'balance': {}}, base)
    assert not eligible({**base, 'area_um2': 90., 'balance': {'inp:inn': 0.02}}, base)


def test_search_configuration_rejects_invalid_budgets():
    from mg.placement_opt.search import SearchConfig
    for opts in ({'max_candidates': -1}, {'max_candidates': True}, {'seed': 1.5}, {'max_candidates': 3, 'max_proposals': 2}):
        with pytest.raises(ValueError):
            SearchConfig(objective="area_rc", **opts)


def test_floorplan_replay_is_separate_from_hints_and_checks_device_geometry():
    from types import SimpleNamespace
    from mg.design_context import Placement
    from mg.placement_engine import PlacementConfig
    from mg.placement_opt.planning import capture_or_apply
    placements = {'A': Placement('A', -2, 6), 'B': Placement('B', 0, 6)}
    ctx = SimpleNamespace(metrics={}, matching_groups={}, devices={n: SimpleNamespace(kind='nmos') for n in placements})
    cfg = PlacementConfig()
    cfg.optimization_capture = True
    capture_or_apply(ctx, placements, {'A': (2, 2), 'B': (2, 2)}, cfg,
                     SimpleNamespace(pairs=[SimpleNamespace(left='A', right='B')], on_axis=[]), {}, {})
    model = ctx.metrics['optimization_model']
    assert model['groups'] == [['A', 'B']]
    plan = deepcopy(model['placements'])
    plan['A']['y'] = plan['B']['y'] = 4
    cfg.optimization_plan = plan; cfg.optimization_model = model
    replay = capture_or_apply(ctx, placements, {'A': (2, 2), 'B': (2, 2)}, cfg, None, {}, {})
    assert replay['A'].y == replay['B'].y == 4
    assert not cfg.hints
    with pytest.raises(ValueError, match='geometry'):
        capture_or_apply(ctx, placements, {'A': (3, 2), 'B': (2, 2)}, cfg, None, {}, {})


def test_checked_pipeline_exposes_pex_mode_without_changing_default():
    import inspect
    from mg.pipeline import spice_to_gds_with_checks, spice_to_gds_with_checks_ctx
    for fn in (spice_to_gds_with_checks, spice_to_gds_with_checks_ctx):
        assert inspect.signature(fn).parameters['pex_mode'].default == 2
