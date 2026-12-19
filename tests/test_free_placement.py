"""Free packing and policy contracts; no EDA tools required."""
from copy import deepcopy
import random
import pytest
from mg.placement_opt.planning import build_model, validate_plan
from mg.placement_opt.search import SearchConfig, run_search


def fixture_model(**kw):
    return build_model({'A': {'x': 0., 'y': 0., 'row': 0},
                        'B': {'x': 2., 'y': 0., 'row': 0},
                        'C': {'x': 20., 'y': 10., 'row': 1}},
                       {'A': [2., 2.], 'B': [2., 2.], 'C': [3., 4.]},
                       groups=[['A','B']], symmetric=['A','B'], objective='area', **kw)


def test_local_axis_can_move_but_pair_cannot_split():
    m = fixture_model()
    p = deepcopy(m['placements'])
    for n in ('A', 'B'): p[n]['x'] += 5
    validate_plan(m, p)
    p['A']['x'] += 1
    with pytest.raises(ValueError, match='rigid'): validate_plan(m, p)


def test_explicit_global_axis_and_fixed_positions_remain_locked():
    m = fixture_model(global_symmetry=True, fixed=['C'])
    p = deepcopy(m['placements']); p['A']['x'] += 5; p['B']['x'] += 5
    with pytest.raises(ValueError, match='symmetry'): validate_plan(m,p)
    p = deepcopy(m['placements']); p['C']['y'] += 1
    with pytest.raises(ValueError, match='fixed'): validate_plan(m,p)


def test_packer_replaces_rows_and_inserts_into_side_pocket():
    from mg.placement_opt.planning import pack_plan
    m = build_model({'tall': {'x':0.,'y':0.}, 'low': {'x':8.,'y':0.}, 'pocket': {'x':0.,'y':20.}},
                    {'tall':[4.,8.], 'low':[4.,3.], 'pocket':[4.,4.]}, objective='area', fixed=['tall','low'])
    p = pack_plan(m, random.Random(0), aspect=1, clearance=0)
    assert p is not None
    validate_plan(m,p)
    assert p['pocket']['x'] == 4 and p['pocket']['y'] <= 4
    assert p['tall'] == m['placements']['tall']
    assert p['low'] == m['placements']['low']


def test_search_proposal_families_are_seeded_legal_and_preserve_rigid_units():
    import random
    from mg.placement_opt.planning import propose_plan
    m = build_model({'A': {'x': 0., 'y': 0.}, 'B': {'x': 3., 'y': 0.},
                     'C': {'x': 12., 'y': 0.}, 'D': {'x': 18., 'y': 0.}},
                    {n: [2., 2.] for n in 'ABCD'}, groups=[['A', 'B']],
                    symmetric=['A', 'B'], fixed=['D'], roles={n: 'nmos' for n in 'ABCD'},
                    objective='rc_first')
    m['clearance'] = 1.5
    rng = random.Random(0)
    plans = [propose_plan(m, m['placements'], rng) for _ in range(24)]
    legal = [p for p in plans if p is not None]
    assert len({str(sorted((n, p[n]['x'], p[n]['y']) for n in p)) for p in legal}) > 7
    for p in legal:
        validate_plan(m, p)
        assert p['D'] == m['placements']['D']
        assert (p['A']['x'] - m['placements']['A']['x'], p['A']['y'] - m['placements']['A']['y']) == pytest.approx(
            (p['B']['x'] - m['placements']['B']['x'], p['B']['y'] - m['placements']['B']['y']))


def test_area_accepts_rc_growth_and_unavailable_summary_but_not_invalid_physics():
    base={'area_um2':100.,'resistance_ohm':1.,'capacitance_f':1.,'valid':True,'plan':{'x':0}}
    trial={**base,'area_um2':80.,'resistance_ohm':2.,'capacitance_f':None,'plan':{'x':1}}
    r=run_search(base,lambda p,r:trial['plan'],lambda p,i:deepcopy(trial),SearchConfig(max_candidates=1,objective='area'))
    assert r['best']['area_um2']==80
    rc=run_search(base,lambda p,r:trial['plan'],lambda p,i:deepcopy(trial),SearchConfig(max_candidates=1,objective='area_rc'))
    assert rc['best']==base
    trial['valid']=False
    assert run_search(base,lambda p,r:trial['plan'],lambda p,i:trial,SearchConfig(max_candidates=1,objective='area'))['best']==base


def test_explicit_balance_limit_rejects_smaller_layout():
    from mg.placement_opt.search import eligible
    base={'area_um2':100.,'valid':True}
    cfg=SearchConfig(balance_limits={'inp:inn':.01})
    assert not eligible({'area_um2':80.,'valid':True,'balance':{'inp:inn':.02}},base,cfg)
    assert not eligible({'area_um2':80.,'valid':True,'balance':{}},base,cfg)


def test_area_ties_prefer_route_length_then_vias():
    from mg.placement_opt.search import _better
    assert _better({'area_um2':80.,'wirelength_um':10.,'vias':20},
                   {'area_um2':80.,'wirelength_um':20.,'vias':1}, 'area')


def test_registry_objective_is_shared_by_cli_and_mcp():
    from mg.agent.registry import get
    assert get('layout.optimize').schema['properties']['objective']['enum']==['rc_first','area','area_rc']


def test_footprint_uses_union_areas_and_reports_pockets():
    from mg.placement_opt.evidence import footprint
    m={'groups':[['A','B'],['C']], 'sizes':{'A':[3,2],'B':[3,2],'C':[1,1]},
       'placements':{'A':{'x':0,'y':0},'B':{'x':1,'y':0},'C':{'x':6,'y':0}}}
    boxes={'A':[0,0,3,2],'B':[1,0,4,2],'C':[6,0,7,1]}
    r=footprint([0,0,10,10],boxes,m)
    assert r['physical_block_area_um2']==9
    assert r['core_area_um2']==14
    assert r['perimeter_overhead_um2']==86
    assert r['remaining_legal_pockets']


def test_local_axis_report_does_not_use_original_global_axis():
    from types import SimpleNamespace
    from mg.design_context import BoundingBox
    from mg.placement_engine import _report_symmetry
    ctx=SimpleNamespace(metrics={'optimization_local_axes':{'A/B':5.}},
                        device_bboxes={'A':BoundingBox(3,0,5,2),'B':BoundingBox(5,0,7,2)})
    plan=SimpleNamespace(pairs=[SimpleNamespace(left='A',right='B',priority=3,origin='structural')],on_axis=[],as_dict=lambda:{})
    _report_symmetry(ctx,plan,SimpleNamespace(log=lambda *a:None))
    assert ctx.metrics['symmetry_axis_offset_max_um']==0


def test_structural_flanks_become_adjacent_units_without_splitting_arrays():
    from types import SimpleNamespace
    from mg.design_context import Placement
    from mg.placement_engine import PlacementConfig
    from mg.placement_opt.planning import capture_or_apply, pack_plan
    pos={n:Placement(n,x,0) for n,x in [('A',-10),('B',8),('C',-15),('D',13)]}
    ctx=SimpleNamespace(metrics={},nets={},matching_groups={'g':SimpleNamespace(kind='generic',devices=list(pos))},
                        devices={n:SimpleNamespace(kind='pmos') for n in pos})
    cfg=PlacementConfig();cfg.optimization_capture=True;cfg.optimization_objective='area'
    symmetry=SimpleNamespace(pairs=[SimpleNamespace(left='A',right='B',priority=3),SimpleNamespace(left='C',right='D',priority=3)],on_axis=[])
    capture_or_apply(ctx,pos,{n:[2,2] for n in pos},cfg,symmetry,{}, {})
    model=ctx.metrics['optimization_model']
    assert sorted(map(sorted,model['groups']))==[['A','B'],['C','D']]
    packed=pack_plan(model,random.Random(0),clearance=1.5)
    assert packed is not None
    assert packed['B']['x']-packed['A']['x']==pytest.approx(3.5)
    validate_plan(model,packed)


def test_explicit_rows_order_and_indivisible_islands():
    m=fixture_model(hints={'rows':{'C':1},'order':{'0':['A','B']}})
    p=deepcopy(m['placements']);p['C']['y']+=1
    with pytest.raises(ValueError,match='row'):validate_plan(m,p)
    m=build_model({'A':{'x':0,'y':0},'B':{'x':2,'y':0},'C':{'x':4,'y':0}},
                  {n:[2,2] for n in 'ABC'},groups=[['A','B'],['B','C']],objective='area')
    assert m['groups']==[['A','B','C']]
    p=deepcopy(m['placements']);p['C']['y']=3
    with pytest.raises(ValueError,match='rigid'):validate_plan(m,p)


def test_explicit_order_does_not_allow_same_row_reversal():
    m=build_model({'A':{'x':0,'y':0},'B':{'x':4,'y':0}}, {'A':[2,2],'B':[2,2]},
                  objective='area',hints={'order':{'0':['A','B']}})
    p=deepcopy(m['placements']);p['A']['x']=4;p['B']['x']=0
    with pytest.raises(ValueError,match='ordering'):validate_plan(m,p)


def test_shared_island_frame_is_counted_once_in_physical_footprint():
    from mg.placement_opt.evidence import footprint
    m={'groups':[['A','B']], 'sizes':{'A':[5,8],'B':[5,8]},
       'placements':{'A':{'x':0,'y':0},'B':{'x':5,'y':0}}}
    r=footprint([0,0,20,20],{'A':[2,2,4,4],'B':[6,2,8,4]},m,
                physical_boxes={'A':[1,1,9,7],'B':[1,1,9,7]})
    assert r['physical_block_area_um2']==48
    assert r['core_area_um2']==48


def test_order_hint_keeps_members_in_declared_row():
    m=build_model({'A':{'x':0,'y':0},'B':{'x':4,'y':0}}, {'A':[2,2],'B':[2,2]},
                  objective='area',hints={'order':{'0':['A','B']}})
    p=deepcopy(m['placements']);p['B']['y']=4
    with pytest.raises(ValueError,match='row'):validate_plan(m,p)


def test_equal_area_routing_improvement_survives_final_selection():
    base={'area_um2':100.,'valid':True,'plan':{'x':0},'wirelength_um':20.,'vias':10}
    trial={**base,'plan':{'x':1},'wirelength_um':10.,'vias':20}
    r=run_search(base,lambda p,rng:trial['plan'],lambda p,i:trial,SearchConfig(max_candidates=1,objective='area'))
    assert r['best']['wirelength_um']==10
    assert not r['improved']


def test_global_symmetry_is_captured_even_with_fixed_hints(monkeypatch):
    from types import SimpleNamespace
    from mg.design_context import Placement
    from mg.placement_engine import PlacementConfig
    from mg.placement_opt.planning import capture_or_apply
    from mg.matching import symmetry
    pair=SimpleNamespace(pairs=[SimpleNamespace(left='A',right='B',priority=1)],on_axis=[])
    monkeypatch.setattr(symmetry,'from_context',lambda ctx:pair)
    pos={n:Placement(n,x,0) for n,x in [('A',-2),('B',0),('C',10)]}
    ctx=SimpleNamespace(metrics={},nets={},matching_groups={},devices={n:SimpleNamespace(kind='nmos') for n in pos})
    cfg=PlacementConfig(hints={'fixed':{'C':{'x':10,'y':0}}})
    cfg.optimization_capture=True;cfg.optimization_objective='area';cfg.optimization_global_symmetry=True
    capture_or_apply(ctx,pos,{n:[2,2] for n in pos},cfg,None,{}, {})
    model=ctx.metrics['optimization_model']
    moved=deepcopy(model['placements']);moved['A']['x']-=2;moved['B']['x']-=2
    with pytest.raises(ValueError,match='symmetry'):validate_plan(model,moved)


def test_failed_net_expands_only_its_physical_units():
    from mg.placement_opt.planning import expand_clearance
    m=fixture_model()
    expand_clearance(m, ['A'])
    assert m['extra_clearance_um']=={'A':.5,'B':.5}
    assert 'C' not in m['extra_clearance_um']


def test_area_primary_score_does_not_treat_larger_area_as_a_routing_tie():
    from mg.placement_opt.search import _better
    best={'area_um2':100.,'wirelength_um':20.,'vias':10}
    assert not _better({**best,'area_um2':100.00001,'wirelength_um':1},best,'area')
    assert _better({**best,'area_um2':99.99999,'wirelength_um':50},best,'area')


def test_replayed_free_plan_does_not_claim_original_row_floorplan():
    from types import SimpleNamespace
    from mg.design_context import Placement
    from mg.placement_engine import PlacementConfig
    from mg.placement_opt.planning import capture_or_apply
    m=fixture_model();cfg=PlacementConfig()
    cfg.optimization_model=m;cfg.optimization_plan=deepcopy(m['placements'])
    ctx=SimpleNamespace(metrics={'floorplan':'symmetric','floorplan_bands':['old row']})
    pos={n:Placement(n,p['x'],p['y'],row=p['row']) for n,p in m['placements'].items()}
    capture_or_apply(ctx,pos,m['sizes'],cfg,None,{}, {})
    assert ctx.metrics['floorplan']=='free-packed'
    assert 'floorplan_bands' not in ctx.metrics


def test_incompatible_explicit_global_symmetry_and_hints_fail(monkeypatch):
    from types import SimpleNamespace
    from mg.design_context import Placement
    from mg.placement_engine import PlacementConfig
    from mg.placement_opt.planning import capture_or_apply
    from mg.matching import symmetry
    monkeypatch.setattr(symmetry,'from_context',lambda ctx:SimpleNamespace(
        pairs=[SimpleNamespace(left='A',right='B',priority=1)],on_axis=[]))
    cfg=PlacementConfig(hints={'rows':{'A':0}})
    cfg.optimization_capture=True;cfg.optimization_objective='area';cfg.optimization_global_symmetry=True
    ctx=SimpleNamespace(metrics={})
    with pytest.raises(ValueError,match='global symmetry conflicts'):
        capture_or_apply(ctx,{'A':Placement('A',0,0),'B':Placement('B',4,0)},
                         {'A':[2,2],'B':[2,2]},cfg,None,{}, {})


def test_reported_pockets_exclude_required_clearance():
    from mg.placement_opt.evidence import footprint
    m={'groups':[['A'],['B']], 'sizes':{'A':[2,2],'B':[2,2]}, 'clearance':1.,
       'placements':{'A':{'x':0,'y':0},'B':{'x':6,'y':0}}}
    r=footprint([0,0,8,2],{'A':[0,0,2,2],'B':[6,0,8,2]},m)
    assert r['remaining_legal_pockets']==[(3.,0,5.,2)]
