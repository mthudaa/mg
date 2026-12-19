"""Contract tests for checked evaluation and agent exposure, without EDA jobs."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _fake_pipeline(tmp_path, monkeypatch, *, fail=None):
    from mg import pipeline
    from mg.placement_opt import runtime
    calls = []
    def generate(text, **kw):
        calls.append(kw)
        out = Path(kw['outdir']); out.mkdir(exist_ok=True)
        gds = out / 'dut.gds'; gds.write_bytes(b'fixture-' + str(len(calls)).encode())
        pex = out / 'dut.pex.spice'
        pex.write_text('.subckt dut a b vss\nR0 a a.t0 1\nC0 a.t0 vss 1p\n.ends dut\n')
        cfg = kw['placement_config']
        model = {'placements': {'A': {'x': 0., 'y': 0., 'row': 0}}, 'sizes': {'A': [2., 2.]},
                 'groups': [['A']], 'symmetric': [], 'fixed': [], 'roles': {'A': 'nmos'}, 'effective_config': {}}
        ctx = SimpleNamespace(metrics={'optimization_model': model}, macro_bbox=None,
                              power_nets={'vdd'}, ground_nets={'vss'})
        return {'all_pass': fail is None, 'gds_path': str(gds), 'pex': {'status': 'PASS', 'pex_path': str(pex), 'mode': 'full-RC'},
                'drc': {'clean': fail != 'magic'}, 'drc_signoff': {'verdict': 'FAIL' if fail == 'drc' else 'PASS'},
                'lvs': {'match': fail != 'lvs'}, 'verification': {'clean': fail != 'internal'},
                'context': ctx, 'component': SimpleNamespace(bbox=[[0., 0.], [10., 10.]]),
                'macro_config': {'enabled': False}}
    monkeypatch.setattr(pipeline, 'spice_to_gds_with_checks', generate)
    monkeypatch.setattr(runtime, 'check_memory', lambda: None)
    monkeypatch.setattr(runtime, 'provenance', lambda profile: {'pdk': profile.name})
    return calls


def test_runtime_uses_full_rc_and_keeps_hash_bound_baseline(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    from mg.placement_opt.search import SearchConfig
    calls = _fake_pipeline(tmp_path, monkeypatch)
    r = optimize('.subckt dut a b vss\n.ends dut', pdk='gf180mcuD', outdir=tmp_path / 'run', config=SearchConfig(max_candidates=1))
    assert calls and all(c['pex_mode'] == 3 for c in calls)
    assert r['status'] == 'PARTIAL' and not r['improved']
    assert r['baseline']['gds_sha256'] and r['baseline']['pex_sha256']
    assert r['baseline']['gates']['electrical_specs'] == 'NOT RUN'
    assert r['baseline']['gates']['macro'] == 'NOT RUN'
    assert Path(r['report_json']).is_file()
    assert r['provenance']['measurement_config'] is None


def test_runtime_forwards_explicit_pdk_path_to_baseline_and_trials(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    from mg.placement_opt.search import SearchConfig
    calls = _fake_pipeline(tmp_path, monkeypatch)
    selected = tmp_path / 'overlay'
    r = optimize('.subckt dut a b vss\n.ends dut', pdk='gf180mcuD',
                 pdk_path=str(selected), outdir=tmp_path / 'run',
                 config=SearchConfig(max_candidates=1, initial_pool_size=1))
    assert r['baseline']['valid']
    assert len(calls) == 2
    assert [call['pdk_path'] for call in calls] == [str(selected), str(selected)]


@pytest.mark.parametrize('gate', ['magic', 'drc', 'lvs', 'internal'])
def test_failed_physical_baseline_never_starts_search(tmp_path, monkeypatch, gate):
    from mg.placement_opt.runtime import optimize
    calls = _fake_pipeline(tmp_path, monkeypatch, fail=gate)
    r = optimize('.subckt dut a b\n.ends dut', pdk='gf180mcuD', outdir=tmp_path / 'run')
    assert r['status'] == 'FAIL' and len(calls) == 1
    assert r['best'] is None


def test_failed_electrical_baseline_is_not_optimized(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    calls = _fake_pipeline(tmp_path, monkeypatch)
    r = optimize('.subckt dut a b\n.ends dut', pdk='gf180mcuD', outdir=tmp_path / 'run',
                 measure=lambda pex, wd: {'status': 'FAIL', 'metrics': {'gain_db': 1}})
    assert r['status'] == 'FAIL' and len(calls) == 1
    assert r['baseline']['gates']['electrical_specs'] == 'FAIL'


def test_unsupported_pdk_is_not_silently_qualified(tmp_path, monkeypatch):
    from mg import pdk_profile
    from mg.placement_opt.runtime import optimize
    monkeypatch.setattr(pdk_profile, 'for_netlist', lambda *a, **k: SimpleNamespace(name='other130'))
    r = optimize('.subckt dut a b\n.ends dut', pdk='other130', outdir=tmp_path / 'run')
    assert r['status'] == 'NOT AVAILABLE' and 'qualified only' in r['reason']


def test_registry_exposes_optimizer_and_opt_in_flow():
    from mg.agent import registry
    tool = registry.get('layout.optimize')
    assert tool.long and tool.mcp is not None
    assert 'max_candidates' in tool.schema['properties']
    assert 'placement_optimization' in registry.get('flow.run').schema['properties']


def test_flow_keeps_no_improvement_partial_and_uses_optimizer(tmp_path, monkeypatch):
    from mg.agent.handlers import flow
    from mg.agent.envelope import Result
    from mg.agent.cli import Ctx
    from mg.agent import registry
    calls = []
    def call(tool, args, ctx, sub):
        calls.append((tool, args))
        if tool == 'netlist.check':
            return Result(tool=tool, status='PASS')
        return Result(tool=tool, status='PARTIAL', summary='baseline retained',
                      metrics={'gates': {k: 'PASS' for k in ('internal','magic','klayout','lvs','macro','pex')}},
                      artifacts={'pex': str(tmp_path/'c.pex.spice')})
    monkeypatch.setattr(flow, '_call', call)
    ctx = Ctx(tool=registry.get('flow.run'), run_dir=tmp_path)
    r = flow.run({'netlist':'c.spice', 'placement_optimization': {'max_candidates': 1, 'objective': 'area_rc'}}, ctx)
    assert r.status == 'PARTIAL'
    assert calls[1][0] == 'layout.optimize'
    assert calls[1][1]['max_candidates'] == 1
    assert calls[1][1]['objective'] == 'area_rc'


def test_fresh_output_directory_cannot_be_a_secret_or_frozen_path(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    with pytest.raises(ValueError):
        optimize('.subckt dut a b\n.ends dut', outdir=tmp_path/'.git'/'x')


def test_optimizer_recipe_args_cannot_replace_extracted_source(tmp_path, monkeypatch):
    from mg.agent.handlers import optimize
    from mg.agent.cli import Ctx
    from mg.agent import registry
    profile=SimpleNamespace(name='gf180mcuD')
    monkeypatch.setattr(optimize, 'read_netlist', lambda args: ('.subckt c a b\n.ends c', tmp_path/'c.spice'))
    monkeypatch.setattr(optimize, 'profile_for', lambda *a: profile)
    monkeypatch.setattr(optimize, 'ensure_pdk', lambda *a: True)
    import mg.netlist_check
    monkeypatch.setattr(mg.netlist_check, 'check_netlist', lambda *a: {'issues': []})
    with pytest.raises(ValueError, match='source-bound'):
        optimize.run({'recipe':'ota','spec': {'gain_db':{'op':'>=', 'target':1}},
                      'recipe_args':{'netlist':'.env'}}, Ctx(tool=registry.get('layout.optimize'),run_dir=tmp_path))


def test_checked_pipeline_stops_before_generation_on_resource_guard(tmp_path):
    from mg.pipeline import _with_checks_ctx
    def stop():
        raise RuntimeError('RAM guard fixture')
    with pytest.raises(RuntimeError, match='RAM guard'):
        _with_checks_ctx('.subckt dut a b\n.ends dut', SimpleNamespace(name='gf180mcuD'),
                         gds_path=None, mode='analog', add_labels=True, verbosity=0,
                         placement_config=None, router_config=None, power_rails=True,
                         rail_layer='met5', write_views=True, outdir=str(tmp_path/'new'),
                         macro_config={'enabled': False}, resource_guard=stop)
    assert not (tmp_path/'new').exists()


def test_optimizer_refuses_secret_source_before_reading(tmp_path):
    from mg.agent.handlers.optimize import run
    from mg.agent.cli import Ctx
    from mg.agent import registry
    with pytest.raises(ValueError, match='secret'):
        run({'netlist':'.env'}, Ctx(tool=registry.get('layout.optimize'),run_dir=tmp_path))


def test_external_extraction_is_not_reused_as_candidate_evidence(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    from mg import pipeline
    _fake_pipeline(tmp_path, monkeypatch)
    generate=pipeline.spice_to_gds_with_checks
    external=tmp_path/'old.pex.spice'
    external.write_text('.subckt dut a b\nR0 a b 1\nC0 a 0 1p\n.ends dut')
    def stale(*a,**kw):
        r=generate(*a,**kw);r['pex']['pex_path']=str(external);return r
    monkeypatch.setattr(pipeline,'spice_to_gds_with_checks',stale)
    r=optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run')
    assert r['status']=='NOT AVAILABLE' and r['best'] is None
    assert any('owned' in issue for issue in r['baseline']['issues'])


def test_missing_drc_engine_is_not_reported_as_design_failure(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    from mg import pipeline
    _fake_pipeline(tmp_path,monkeypatch)
    generate=pipeline.spice_to_gds_with_checks
    def missing(*a,**kw):
        r=generate(*a,**kw);r['drc_signoff']={'verdict':'CONFIGURATION_FAILURE','reason':'deck missing','results':[]};return r
    monkeypatch.setattr(pipeline,'spice_to_gds_with_checks',missing)
    r=optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run')
    assert r['status']=='NOT AVAILABLE'
    assert r['baseline']['availability']=='NOT AVAILABLE'


def test_flow_cannot_silently_ignore_requested_electrical_specs(tmp_path, monkeypatch):
    from mg.agent.handlers import flow
    from mg.agent.cli import Ctx
    from mg.agent import registry
    def unexpected(*a,**kw):
        pytest.fail('invalid optimization options must fail before running stages')
    monkeypatch.setattr(flow,'_call',unexpected)
    with pytest.raises(ValueError,match='recipe'):
        flow.run({'netlist':'c.spice','placement_optimization':{},'spec':{'gain_db':{'op':'>=', 'target':20}}},
                 Ctx(tool=registry.get('flow.run'),run_dir=tmp_path))


def test_flow_optimization_rejects_secret_source_before_any_stage(tmp_path,monkeypatch):
    from mg.agent.handlers import flow
    from mg.agent.cli import Ctx
    from mg.agent import registry
    monkeypatch.setattr(flow,'_call',lambda *a,**kw: pytest.fail('secret source reached a flow stage'))
    with pytest.raises(ValueError,match='secret'):
        flow.run({'netlist':'.env','placement_optimization':{}},Ctx(tool=registry.get('flow.run'),run_dir=tmp_path))


def test_low_memory_aborts_before_tool_discovery(tmp_path,monkeypatch):
    from mg.placement_opt import runtime
    def low_memory():
        raise RuntimeError('less than 2 GiB RAM available')
    monkeypatch.setattr(runtime,'check_memory',low_memory)
    monkeypatch.setattr(runtime,'provenance',lambda *a: pytest.fail('tool discovery happened before RAM guard'))
    r=runtime.optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run')
    assert r['status']=='NOT AVAILABLE' and r['best'] is None


def test_runtime_accepts_the_checked_api_macro_config_object(tmp_path,monkeypatch):
    from mg.placement_opt.runtime import optimize
    from mg.placement_opt.search import SearchConfig
    from mg.macro import MacroConfig
    _fake_pipeline(tmp_path,monkeypatch)
    r=optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run',macro_config=MacroConfig(enabled=False),config=SearchConfig(max_candidates=1))
    assert r['baseline']['valid'] and r['status']=='PARTIAL'


def test_area_reports_unavailable_rc_without_fabricating_zero(tmp_path, monkeypatch):
    from mg.placement_opt import runtime
    from mg.placement_opt.parasitics import ParasiticError
    from mg.placement_opt.search import SearchConfig
    _fake_pipeline(tmp_path,monkeypatch)
    def unavailable(*a,**kw): raise ParasiticError('no separable RC summaries')
    monkeypatch.setattr(runtime,'summarize_pex',unavailable)
    r=runtime.optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run',config=SearchConfig(objective="area", max_candidates=1))
    assert r['baseline']['valid'] and r['baseline']['gates']['pex']=='PASS'
    assert r['baseline']['resistance_ohm'] is None
    assert r['baseline']['rc_summary_status']=='NOT AVAILABLE'
    assert r['change_pct']['resistance_ohm'] is None


def test_fresh_pex_remains_required_in_area_mode(tmp_path,monkeypatch):
    from mg.placement_opt import runtime
    from mg import pipeline
    _fake_pipeline(tmp_path,monkeypatch); generate=pipeline.spice_to_gds_with_checks
    def missing(*a,**kw):
        r=generate(*a,**kw);r['pex']['status']='FAIL';return r
    monkeypatch.setattr(pipeline,'spice_to_gds_with_checks',missing)
    r=runtime.optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run')
    assert not r['baseline']['valid'] and r['best'] is None


def test_explicit_rc_limit_applies_to_fallback_baseline(tmp_path,monkeypatch):
    from mg.placement_opt import runtime
    _fake_pipeline(tmp_path,monkeypatch)
    r=runtime.optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run',config={'resistance_limit_ohm':.5})
    assert r['status']=='FAIL' and r['best'] is None


def test_macro_boundary_cannot_crop_actual_geometry(tmp_path,monkeypatch):
    from mg.placement_opt import runtime
    from mg import pipeline
    from mg.design_context import BoundingBox
    _fake_pipeline(tmp_path,monkeypatch); generate=pipeline.spice_to_gds_with_checks
    def outside(*a,**kw):
        r=generate(*a,**kw);r['context'].macro_bbox=BoundingBox(0,0,9,9);return r
    monkeypatch.setattr(pipeline,'spice_to_gds_with_checks',outside)
    r=runtime.optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run')
    assert r['status']=='FAIL' and r['best'] is None
    assert any('outside' in s for s in r['baseline']['issues'])


def test_free_replay_routes_once_without_repeating_fixed_floorplan_trials(tmp_path,monkeypatch):
    from mg.placement_opt import runtime
    calls=_fake_pipeline(tmp_path,monkeypatch)
    monkeypatch.setattr(runtime,'pack_plan',lambda *a,**kw:{'A':{'x':1.,'y':0.,'row':0}})
    r=runtime.optimize('.subckt dut a b\n.ends dut',outdir=tmp_path/'run',config={'max_candidates':1})
    assert len(calls)==2
    assert calls[0]['placement_config'].trial_route
    assert not calls[1]['placement_config'].trial_route
    assert r['candidates'][0]['gates']['internal']=='PASS'


def test_report_carries_proposal_dispositions_and_stop_reason(tmp_path):
    from mg.placement_opt import runtime
    report = {'status': 'PARTIAL', 'reason': 'x', 'baseline': None, 'candidates': [],
              'best': None, 'config': {'objective': 'rc_first'}, 'evaluations': 40,
              'proposals': 120, 'evaluated_proposals': 40, 'duplicate_proposals': 70,
              'illegal_proposals': 10, 'termination_reason': 'evaluation_budget'}
    runtime._report(tmp_path, report)
    data = json.loads((tmp_path / 'optimization.json').read_text())
    for key, value in (('evaluated_proposals', 40), ('duplicate_proposals', 70),
                       ('illegal_proposals', 10), ('proposals', 120),
                       ('termination_reason', 'evaluation_budget')):
        assert data[key] == value
    md = (tmp_path / 'optimization.md').read_text()
    assert 'Evaluations: 40; proposals: 120.' in md
    assert ('Proposals: 120 (evaluated 40, duplicate 70, illegal 10, pruned 0, oversized 0); '
            'stopped: evaluation_budget.') in md
