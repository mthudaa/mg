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


# -- a ring contact keeps clear of the metal of other nets --------------------

OWN = ('guardring', 'guardring_drop', 'power_via', 'power_rail', 'macro_pin', 'macro_pin_landing', 'macro_pin_via')


def framed(width, height, macro=None, pdk='sg13g2'):
    """Frame, rails, rings and pins around a plain SG13 core, drawn in the order of the pipeline."""
    from gdsfactory import Component
    from mg.design_context import BoundingBox, DesignContext, Net, PinAccessPoint
    from mg.ihp_context import SG13Technology
    from mg.macro import MacroConfig, plan_macro_bounds, prepare_macro
    from mg.pdk_profile import resolve
    from mg.pdk_rules import get_rules
    from mg.power import add_power_rails
    from mg.router import RouterConfig

    profile = resolve(pdk)
    tech = SG13Technology(profile)
    ctx = DesignContext(name='ring_test', pdk=tech, rules=get_rules(tech))
    ctx.power_nets.add('VDD')
    ctx.ground_nets.add('VSS')
    ctx.top_ports = ['INP', 'INN', 'BIAS', 'OUT', 'VDD', 'VSS']
    ctx.nets = {name: Net(name) for name in ctx.top_ports}
    for name, x, y in (('INP', 0.1, 0.4), ('INN', 0.3, 0.4), ('BIAS', 0.2, 0.1), ('OUT', 0.9, 0.5)):
        ctx.add_access_point(PinAccessPoint('D', name, name, 'met2', x * width, y * height, 0, width=0.5))
    top = Component()
    top.add_polygon([(0, 0), (width, 0), (width, height), (0, height)], layer=tech.get_glayer('met1'))
    ctx.component = top
    core = ctx.device_bboxes['core'] = BoundingBox(0, 0, width, height)
    config = MacroConfig.from_dict(
        {'guardring': 'ordinary', 'supplies': {'power': 'VDD', 'ground': 'VSS'}, **(macro or {})}
    )
    rcfg = RouterConfig.for_profile(profile, verbosity=0)
    plan_macro_bounds(ctx, top, tech, config, rcfg)
    add_power_rails(
        ctx, top, tech, rcfg.supply_rail_layer, rcfg.access_layer, verbosity=0, bbox=core, router_config=rcfg
    )
    prepare_macro(ctx, top, tech, config, rcfg)
    return ctx


def meetings(ctx):
    """Pairs of MG's own shapes of different nets that are closer than metal spacing."""
    own = [o for o in ctx.obstacles if o.kind in OWN]
    return {
        (a.owner, b.owner, a.layer)
        for i, a in enumerate(own)
        for b in own[i + 1 :]
        if a.layer == b.layer
        and a.net != b.net
        and a.bbox.inflate(ctx.rules.min_spacing(a.layer) - 1e-6).overlaps(b.bbox)
    }


def contacts(ctx, role):
    return [(ap.x, ap.y) for net in ('VDD', 'VSS') for ap in ctx.net_to_access[net] if ap.instance == 'GUARD_' + role]


# One routing track is 0.96 um here: a sweep of 1 um meets every phase of the grid.
PHASES = [round(0.08 * i, 2) for i in range(13)]


@pytest.mark.parametrize('pdk', ['sg13g2', 'sg13cmos5l'])
@pytest.mark.parametrize('width', [30.0, 25.9])  # three rail drops: one above the middle of the core
def test_ring_contacts_clear_rail_drops_and_pins_at_every_grid_phase(width, pdk):
    """The supply rails and the pins sit where a ring has the middle of its side."""
    for phase in PHASES:
        assert not meetings(framed(width, 40 + phase, pdk=pdk)), f'core height {40 + phase}'
        assert not meetings(framed(width + phase, 40, pdk=pdk)), f'core width {width + phase}'


def test_a_pin_at_a_requested_position_stays_and_the_contact_steps_aside():
    moved = 0
    for phase in PHASES:
        plain = framed(30, 40 + phase)
        middle = plain.rules.snap(plain.macro_bbox.height / 2)
        pins = {'OUT': {'edge': 'E', 'offset': middle, 'width': 2.0, 'height': 2.0}}
        ctx = framed(30, 40 + phase, {'pins': pins})
        pin = next(p for p in ctx.macro_interface['pins'] if p['name'] == 'OUT')
        assert abs((pin['rect'][1] + pin['rect'][3]) / 2 - ctx.macro_bbox.ymin - middle) < 1e-6
        assert not meetings(ctx), f'core height {40 + phase}'
        moved += set(contacts(ctx, 'outer_power')) != set(contacts(plain, 'outer_power'))
    assert moved


def drawn_contacts(blocks, mode='ordinary'):
    """Contacts of the GF180 rings with foreign metal at ``blocks`` (boxes on met3)."""
    from mg.design_context import BoundingBox, Obstacle
    from mg.macro_guardring import add_macro_guardrings, plan_guardring_bounds

    ctx, top, pdk, cfg, rcfg = fixture(mode)
    ctx.macro_bbox = plan_guardring_bounds(ctx, pdk, cfg).inflate(6)
    for box in blocks:
        ctx.add_obstacle(Obstacle('met3', BoundingBox(*box), owner='X', kind='power_via', net='other'))
    add_macro_guardrings(ctx, top, pdk, cfg, rcfg)
    from mg.router import grid_params

    return {i: [(a.x, a.y) for a in ctx.net_to_access[n] if a.instance == 'GUARD_' + i] for i, n in (
        ('inner_ground', 'vss'), ('outer_power', 'vdd'))}, grid_params(ctx, rcfg)[1], ctx.rules


def test_a_contact_leaves_the_middle_only_when_it_must_and_only_as_far_as_it_must():
    free, pitch, rules = drawn_contacts([])
    north = max(free['inner_ground'], key=lambda p: p[1])
    block = (north[0] - 0.2, north[1] - 0.2, north[0] + 0.2, north[1] + 0.2)
    moved, _, _ = drawn_contacts([block])
    assert moved['outer_power'] == free['outer_power']
    assert [p for p in moved['inner_ground'] if p != max(moved['inner_ground'], key=lambda p: p[1])] == [
        p for p in free['inner_ground'] if p != north
    ]
    x, y = max(moved['inner_ground'], key=lambda p: p[1])
    need = 0.2 + rules.min_spacing('met3') + rules.via_footprint('met2', 'met3') / 2
    tracks = round(abs(x - north[0]) / pitch)
    assert y == north[1] and abs(abs(x - north[0]) - tracks * pitch) < 0.01
    assert tracks * pitch >= need - 0.01 > (tracks - 1) * pitch


def test_a_side_without_room_gets_no_contact_but_a_ring_keeps_one():
    free, _, _ = drawn_contacts([])
    points = free['inner_ground']
    north, south = max(p[1] for p in points), min(p[1] for p in points)
    west, east = min(p[0] for p in points), max(p[0] for p in points)
    walls = [
        (-50, north - 0.2, 60, north + 0.2),
        (-50, south - 0.2, 60, south + 0.2),
        (west - 0.2, -50, west + 0.2, 60),
    ]
    left, _, _ = drawn_contacts(walls[:1])
    assert sorted(left['inner_ground']) == sorted(p for p in points if p[1] != north)
    left, _, _ = drawn_contacts(walls)
    assert left['inner_ground'] == [p for p in points if p[0] == east]
    with pytest.raises(ValueError, match='GUARD_inner_ground'):
        drawn_contacts([*walls, (east - 0.2, -50, east + 0.2, 60)])
