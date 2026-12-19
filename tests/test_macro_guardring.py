"""Real guard-ring geometry and electrical registration regressions (GF180)."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


def fixture(mode='ordinary', isolated=False):
    from gdsfactory import Component
    from glayout import gf180, nmos
    from mg.design_context import BoundingBox, DesignContext, Device, Net
    from mg.pdk_rules import get_rules
    from mg.router import RouterConfig
    gf180.activate()
    ctx = DesignContext(name='ring_test', pdk=gf180, rules=get_rules(gf180))
    ctx.power_nets.add('vdd'); ctx.ground_nets.add('vss')
    ctx.nets = {name: Net(name) for name in ['vdd', 'vss', 'vb']}
    top = Component()
    if isolated:
        dev = Device('XM1', 'nfet_03v3', 'nmos', terminals={'body':'vb'}, needs_dnwell=True)
        ref = top << nmos(gf180, width=2, length=1, with_dnwell=True,
                          with_substrate_tap=True, with_dummy=False)
        ctx.references['XM1'] = ref; ctx.devices['XM1'] = dev
        ctx.device_bboxes['XM1'] = BoundingBox.from_gf(ref.bbox)
    else:
        top.add_polygon([(0,0),(10,0),(10,10),(0,10)], layer=gf180.get_glayer('met3'))
        ctx.device_bboxes['core'] = BoundingBox(0,0,10,10)
    ctx.component = top
    cfg = SimpleNamespace(guardring=mode, supplies={'power':'vdd','ground':'vss'}, enabled=True, outline=None)
    return ctx, top, gf180, cfg, RouterConfig(verbosity=0)


def test_ordinary_rings_have_true_nwell_and_separate_connected_nets():
    from mg.macro_guardring import add_macro_guardrings, plan_guardring_bounds
    ctx,top,pdk,cfg,rcfg = fixture()
    bounds = plan_guardring_bounds(ctx,pdk,cfg)
    ctx.macro_bbox = bounds.inflate(6)
    data = add_macro_guardrings(ctx,top,pdk,cfg,rcfg)
    assert [(r['role'],r['net']) for r in data['rings']] == [('inner_ground','vss'),('outer_power','vdd')]
    assert all(r['closed'] for r in data['rings'])
    polys = top.get_polygons(by_spec=True)
    assert polys[pdk.get_glayer('nwell')]
    assert polys[pdk.get_glayer('n+s/d')]
    assert all(ctx.nets[n].terminals for n in ['vdd','vss'])
    assert all(ctx.net_to_access[n] for n in ['vdd','vss'])
    assert all(ob.net in ('vdd','vss') for ob in ctx.obstacles)
    # Hollow rings may not claim the core as one filled routing obstacle.
    assert not any(ob.bbox.contains_point(5,5) for ob in ctx.obstacles)


def test_dnwell_preserves_bodybias_and_contacts_device_island_to_vdd():
    from mg.macro_guardring import add_macro_guardrings, plan_guardring_bounds
    ctx,top,pdk,cfg,rcfg = fixture('dnwell',isolated=True)
    ctx.macro_bbox = plan_guardring_bounds(ctx,pdk,cfg).inflate(6)
    before = list(top.get_polygons(by_spec=True)[pdk.get_glayer('dnwell')])
    data = add_macro_guardrings(ctx,top,pdk,cfg,rcfg)
    assert len(data['rings']) == 3
    assert data['rings'][-1]['role'] == 'substrate_ground'
    assert data['rings'][-1]['net'] == 'vss'
    region = next(r for r in data['isolation_regions'] if r['device']=='XM1')
    assert region['body_net']=='vb'
    assert region['bias_net']=='vdd'
    assert region['substrate_net']=='vss'
    # Enforce foundry minimum areas on the actual isolated tap polygons,
    # including the explicit extensions beyond via_stack's contact island.
    from shapely.geometry import Polygon, box
    from shapely.ops import unary_union
    tap_window=box(*region['tap'])
    drawn=top.get_polygons(by_spec=True)
    comp=unary_union([Polygon(p) for p in drawn[pdk.get_glayer('active_tap')]])
    implant=unary_union([Polygon(p) for p in drawn[pdk.get_glayer('n+s/d')]])
    assert comp.intersection(tap_window).area >= 0.35
    assert implant.intersection(tap_window).area >= 0.35
    assert ctx.devices['XM1'].terminals['body']=='vb'
    assert any(t[0].startswith('DNW_BIAS_') for t in ctx.nets['vdd'].terminals)
    assert any(t[0].startswith('DNW_SUBSTRATE_') for t in ctx.nets['vss'].terminals)
    # The device's isolation remains unchanged; no blanket DNW covers the core.
    assert len(top.get_polygons(by_spec=True)[pdk.get_glayer('dnwell')])==len(before)


def test_bjt_remains_explicitly_outside_device_isolation():
    from mg.macro_guardring import add_macro_guardrings, plan_guardring_bounds
    from mg.design_context import Device
    ctx,top,pdk,cfg,rcfg=fixture('dnwell')
    ctx.devices['XQ1']=Device('XQ1','pnp_05p00x05p00','bjt',terminals={'c':'vss','b':'vb','e':'vdd'})
    ctx.macro_bbox=plan_guardring_bounds(ctx,pdk,cfg).inflate(6)
    data=add_macro_guardrings(ctx,top,pdk,cfg,rcfg)
    q=next(r for r in data['isolation_regions'] if r['device']=='XQ1')
    assert q['isolated'] is False
    assert q['substrate_net']=='vss'
    assert 'substrate' in q['reason']


def test_wrong_pdk_or_floating_supplies_fail_without_geometry():
    from mg.macro_guardring import add_macro_guardrings
    ctx,top,pdk,cfg,rcfg=fixture()
    cfg.supplies['power']='missing'
    before=len(top.polygons)
    with pytest.raises(ValueError,match='supply'):
        add_macro_guardrings(ctx,top,pdk,cfg,rcfg)
    assert len(top.polygons)==before


def test_odd_grid_core_keeps_guardring_contacts_on_manufacturing_grid():
    import numpy as np
    from mg.macro_guardring import _plan
    ctx, top, pdk, cfg, _ = fixture()
    # Legal core edges can put its symmetry center on half a grid step.
    top.add_polygon([(10, 0), (10.005, 0), (10.005, 10), (10, 10)], layer=pdk.get_glayer('met3'))
    grid = ctx.rules.manufacturing_grid()
    plan = _plan(ctx, pdk, cfg)
    for ring in plan['rings']:
        cx, cy = ring['center']
        for polygons in ring['component'].get_polygons(by_spec=True).values():
            for polygon in polygons:
                coordinates = (polygon + np.array([cx, cy])) / grid
                assert np.allclose(coordinates, np.round(coordinates), rtol=0, atol=1e-6)


@pytest.mark.parametrize("mode", ["ordinary", "dnwell"])
def test_compact_keeps_core_clearance_and_all_ring_roles(mode):
    from mg.macro_guardring import plan_guardring_bounds
    ctx, top, pdk, cfg, rcfg = fixture(mode)
    original = plan_guardring_bounds(ctx, pdk, cfg)
    base = ctx._macro_guardring_plan[1]
    cfg.compact_rings = True
    compact = plan_guardring_bounds(ctx, pdk, cfg)
    new = ctx._macro_guardring_plan[1]
    assert compact.width < original.width and compact.height < original.height
    assert base["core_gap"] == new["core_gap"] > new["gap"]
    assert base["rings"][0]["bounds"] == new["rings"][0]["bounds"]
    assert [(r["role"], r["net"]) for r in new["rings"]] == [
        (r["role"], r["net"]) for r in base["rings"]]
