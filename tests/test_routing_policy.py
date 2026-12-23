"""Routing policy defaults, validation, configuration and geometry contracts."""
import pytest
from types import SimpleNamespace
from mg.router import RouterConfig


def test_requested_defaults():
    cfg=RouterConfig()
    assert cfg.device_connection_layers==['met1','met2']
    assert cfg.routing_layers==['met2','met3','met4','met5']
    assert cfg.supply_rail_layer=='met5'
    assert cfg.access_layer in cfg.routing_layers


@pytest.mark.parametrize('kw',[
    {'routing_layers':[]},{'routing_layers':['met3','met3']},
    {'routing_layers':['banana']},{'routing_layers':'met3'},
    {'device_connection_layers':[]},{'supply_rail_layer':'metal9'},
    {'routing_layers':['met2','met4']},{'access_layer':'met1','routing_layers':['met3','met4']},
])
def test_invalid_policies_fail_clearly(kw):
    with pytest.raises(ValueError):RouterConfig(**kw)


def test_designpoint_nested_and_flat_policy():
    from mg.flow_runtime import router_config_from_layout
    cfg=router_config_from_layout({'router':{'routing_layers':['met2','met3','met4'],
        'device_connection_layers':['met1'],'supply_rail_layer':'met4'}})
    assert cfg.routing_layers==['met2','met3','met4']
    assert cfg.device_connection_layers==['met1'] and cfg.supply_rail_layer=='met4'
    assert router_config_from_layout({'routing_layers':['met2','met3'],'supply_rail_layer':'met3'}).supply_rail_layer=='met3'


def test_cli_design_config_overlay_and_secret_protection(tmp_path,monkeypatch):
    from mg.agent.handlers import resolve_router_config
    from mg import config
    monkeypatch.setattr(config,'repo_root',lambda:tmp_path)
    (tmp_path/'design.json').write_text('{"router":{"routing_layers":["met2","met3","met4"],"supply_rail_layer":"met4"}}')
    cfg=resolve_router_config({'config':'design.json','router':{'device_connection_layers':['met1']}})
    assert cfg['supply_rail_layer']=='met4' and cfg['device_connection_layers']==['met1']
    for name in ('.env','../private.json',str(tmp_path/'design.json')):
        with pytest.raises(ValueError):resolve_router_config({'config':name})


def test_all_cli_surfaces_expose_config_and_router():
    from mg.agent.registry import get
    for name in ('layout.generate','layout.optimize','flow.run'):
        assert {'config','router'}<=set(get(name).schema['properties'])


def test_upper_native_port_transitions_to_allowed_escape_metal():
    from test_router_synthetic import make_ctx,add_terminal
    from mg.router import GridRouter
    from mg.connectivity import verify
    ctx=make_ctx('policy_native_port')
    add_terminal(ctx,'A','p','N',0,0,layer='met3')
    add_terminal(ctx,'B','p','N',20,0,layer='met3',orientation=180)
    router=GridRouter(ctx,RouterConfig(verbosity=0))
    result=router.run()
    assert not result['failed']
    assert verify(ctx)['clean']
    for name in ('A','B'):
        ch=router._chosen_access[(name,'p')]
        assert router._escape_layer(ch.ap)=='met2'
        assert any(v.lower=='met2' and v.upper=='met3' and abs(v.x-ch.ap.x)<.005 and abs(v.y-ch.ap.y)<.005 for v in ctx.vias)


def test_unavailable_pdk_layers_are_rejected():
    cfg=RouterConfig(routing_layers=['met3','met4','met5','met6'])
    with pytest.raises(ValueError,match='unavailable'):
        cfg.validate_layers(SimpleNamespace(has_layer=lambda layer:layer!='met6'))


def test_workspace_design_policy_is_read(tmp_path,monkeypatch):
    from mg.agent.handlers import resolve_router_config
    from mg.agent import runio
    monkeypatch.setattr(runio,'workspace_path',lambda name:tmp_path)
    (tmp_path/'design.json').write_text('{"router":{"supply_rail_layer":"M4"}}')
    assert resolve_router_config({'design':'sample'})['supply_rail_layer']=='met4'


def test_router_typos_are_not_silently_ignored():
    with pytest.raises(ValueError,match='unknown'):
        RouterConfig(routing_layer=['met3'])


def test_flat_design_layout_policy(tmp_path,monkeypatch):
    from mg.agent.handlers import resolve_router_config
    cfg=resolve_router_config({'config':{'layout':{'routing_layers':['met2','met3','met4'],'supply_rail_layer':'met4'}}})
    assert cfg['supply_rail_layer']=='met4'


@pytest.mark.parametrize('optimized',[False,True])
def test_flow_forwards_effective_policy(tmp_path,monkeypatch,optimized):
    from mg.agent.handlers import flow
    from mg.agent.envelope import Result
    from mg.agent.cli import Ctx
    from mg.agent.registry import get
    from mg.agent import runio
    from mg.agent.handlers import resolve_router_config
    import json
    monkeypatch.setattr(runio,'workspace_path',lambda name:tmp_path)
    (tmp_path/'design.json').write_text(json.dumps({'router':{'width_multiplier':2}}))
    calls=[]
    def call(tool,args,ctx,sub):
        calls.append((tool,args));return Result(tool=tool,status='PASS')
    monkeypatch.setattr(flow,'_call',call)
    args={'netlist':'input.spice','design':'sample','config':{'router':{'supply_rail_layer':'met4','routing_layers':['met2','met3','met4']}}}
    if optimized:args['placement_optimization']={'max_candidates':1}
    flow.run(args,Ctx(tool=get('flow.run'),run_dir=tmp_path))
    tool,params=calls[1]
    assert tool==('layout.optimize' if optimized else 'layout.generate')
    assert params['router']['supply_rail_layer']=='met4'

    assert RouterConfig(**resolve_router_config(params)).width_multiplier==1.0


def test_macro_supply_pin_defaults_follow_rail_policy():
    from test_macro import context
    from mg.macro import MacroConfig,plan_pins
    pins=plan_pins(context(),MacroConfig.from_dict({}),RouterConfig(supply_rail_layer='met4'))
    assert {p['layer'] for p in pins if p['direction'] in ('power','ground')}=={'met4'}


def test_source_and_landing_via_cuts_cannot_partially_overlap():
    from test_router_synthetic import make_ctx,add_terminal
    from mg.router import GridRouter
    ctx=make_ctx('policy_via_spacing');add_terminal(ctx,'A','p','N',0,0,layer='met3')
    r=GridRouter(ctx,RouterConfig(verbosity=0));ap=ctx.net_to_access['N'][0]
    assert not r._transition_cuts_legal(ap,.14,.14,[])
    assert r._transition_cuts_legal(ap,0,0,[])
    assert r._transition_cuts_legal(ap,2,0,[])


def test_general_via_clears_off_grid_source_cuts_even_on_same_net():
    from test_router_synthetic import make_ctx,add_terminal
    from mg.router import GridRouter,AccessChoice
    ctx=make_ctx('policy_grid_via');add_terminal(ctx,'A','p','N',0,0,layer='met3')
    r=GridRouter(ctx,RouterConfig(verbosity=0));ap=ctx.net_to_access['N'][0]
    r._chosen_access={('A','p'):AccessChoice(ap,2,0)}
    assert not r._via_is_legal('N',*r.to_cell(0,0),'met2','met3')


def test_design_init_writes_editable_routing_config(tmp_path,monkeypatch):
    import json
    from mg.agent.handlers.design import init
    from mg.agent import runio
    from mg.agent.cli import Ctx
    from mg.agent.registry import get
    monkeypatch.setattr(runio,'workspace_path',lambda name:tmp_path/name)
    monkeypatch.setattr(runio,'out_root',lambda:tmp_path)
    r=init({'name':'policy-demo','config':{'router':{'supply_rail_layer':'met4'}}},
           Ctx(tool=get('design.init'),run_dir=tmp_path))
    d=json.loads((tmp_path/'policy-demo/design.json').read_text())
    assert r.status=='PASS' and d['router']['supply_rail_layer']=='met4'
    assert d['router']['device_connection_layers']==['met1','met2']


def test_secret_named_config_alias_is_rejected_before_read(tmp_path,monkeypatch):
    from mg.agent.handlers import resolve_router_config
    from mg import config
    monkeypatch.setattr(config,'repo_root',lambda:tmp_path)
    (tmp_path/'safe.json').write_text('{"router":{}}')
    (tmp_path/'.env-alias.json').symlink_to(tmp_path/'safe.json')
    with pytest.raises(ValueError):resolve_router_config({'config':'.env-alias.json'})


def test_same_net_via_pad_notch_is_filled_without_bridging_foreign_metal():
    from mg.router import _same_net_notch_fills
    from mg.design_context import Segment,Via
    rules=SimpleNamespace(manufacturing_grid=lambda:.005,min_spacing=lambda layer:.28,min_width=lambda layer:.28,layer_tuple=lambda layer:(42 if layer=='met3' else 46,0),
                          layers_traversed=lambda lo,hi:[lo,hi])
    ctx=SimpleNamespace(rules=rules,obstacles=[],segments=[
        Segment('vdd','met3',33.815,31.245,34.795,31.245,.28),
        Segment('vdd','met3',34.795,31.245,34.795,31.745,.28)],
        vias=[Via('vdd',34.795,31.745,'met3','met4',.5)])
    fill=_same_net_notch_fills(ctx,RouterConfig(verbosity=0))
    assert any(min(x for x,y in points)<=34.6<=max(x for x,y in points)
               and min(y for x,y in points)<=31.44<=max(y for x,y in points) for points,layer in fill)
    ctx.vias.append(Via('out',34.6,31.44,'met3','met4',.05))
    assert not _same_net_notch_fills(ctx,RouterConfig(verbosity=0))
