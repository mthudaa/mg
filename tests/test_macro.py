"""Macro configuration and interface contracts, independent of EDA executables."""
from copy import deepcopy
import math
import pytest

from mg.macro import MacroConfig, MacroConfigError, resolve_interface, plan_pins
from mg.design_context import BoundingBox, DesignContext, Net, PinAccessPoint


RC = '.subckt rc vin vout vss\nXR1 vin vout vss ppolyf_u r_width=1u r_length=2u\n.ends rc\n'


def test_defaults_and_roundtrip():
    c = MacroConfig.from_dict(None)
    assert c.enabled and c.guardring == 'ordinary'
    assert MacroConfig.from_dict(c.as_dict()) == c


@pytest.mark.parametrize('value', [
    {'enabled': 'false'}, {'guardring': 'none'}, {'unexpected': 2},
    {'supplies': {'power': 'VSS', 'ground': 'vss'}},
    {'outline': [10, math.nan]}, {'outline': [0, 10]},
    {'pins': {'a': {'edge': 'middle'}}},
    {'pins': {'a': {'layer': 'met0'}}},
    {'pins': {'a': {'width': -1}}},
    {'pins': {'a': {'direction': 'guess'}}},
    {'pins': {'a': {'rect': [0, 0, 2, 2]}}},
    {'outline': [10, 10], 'pins': {'a': {'rect': [2, 0, 1, 2]}}},
])
def test_invalid_config_rejected(value):
    with pytest.raises(MacroConfigError):
        MacroConfig.from_dict(value)


def test_wrapper_adds_missing_supply_preserving_dut():
    wrapped, meta = resolve_interface(RC, MacroConfig.from_dict(None))
    assert '.subckt rc vin vout vss vdd' in wrapped
    assert meta['original_netlist'] == RC
    assert meta['dut_ports'] == ['vin', 'vout', 'vss']
    assert meta['added_supply_ports'] == ['vdd']
    assert meta['dut_to_macro_ports'] == {'vin': 'vin', 'vout': 'vout', 'vss': 'vss'}
    assert wrapped.splitlines()[1:] == RC.splitlines()[1:]


def test_supply_aliases_and_case_are_preserved():
    source = '.subckt c A Z VDDA VSSA\n.ends c\n'
    wrapped, meta = resolve_interface(source, MacroConfig.from_dict(None))
    assert wrapped == source
    assert meta['config']['supplies'] == {'power': 'VDDA', 'ground': 'VSSA'}


def test_reject_unknown_pin_and_nested_subcircuits():
    with pytest.raises(MacroConfigError, match='unknown'):
        resolve_interface(RC, MacroConfig.from_dict({'pins': {'absent': {}}}))
    with pytest.raises(MacroConfigError, match='single'):
        resolve_interface(RC + RC.replace('rc', 'other'), MacroConfig.from_dict(None))


def test_continued_subckt_signature():
    source = '.subckt c A Z\n+ VDD VSS\nXM1 Z A VSS VSS nfet_03v3\n.ends c\n'
    wrapped, meta = resolve_interface(source, MacroConfig.from_dict(None))
    assert wrapped == source
    assert meta['macro_ports'] == ['A', 'Z', 'VDD', 'VSS']


class Rules:
    metals = ['met1', 'met2', 'met3', 'met4', 'met5']
    def min_width(self, layer): return .5
    def min_spacing(self, layer): return .5
    def via_footprint(self, lo, hi): return .5
    def min_area(self, layer): return .25
    def has_layer(self, layer): return layer in self.metals
    def routing_width(self, layer, multiplier=1): return .5 * multiplier
    def manufacturing_grid(self): return .005
    def snap(self, x): return round(x / .005) * .005


def context():
    c = DesignContext(name='test')
    c.rules = Rules()
    c.macro_bbox = BoundingBox(-10, -10, 30, 30)
    c.top_ports = ['a', 'z', 'vdd', 'vss']
    c.nets = {p: Net(p) for p in c.top_ports}
    c.net_to_access = {p: [PinAccessPoint('D', p, p, 'met3', 5, 5, 0)] for p in c.top_ports}
    return c


def test_pin_planning_deterministic_and_in_bounds():
    ctx = context()
    config = MacroConfig.from_dict({'pins': {'a': {'edge': 'W', 'direction': 'input'},
                                            'z': {'edge': 'E', 'direction': 'output'}}})
    pins = plan_pins(ctx, config)
    assert pins == plan_pins(ctx, config)
    assert {p['name'] for p in pins} == set(ctx.top_ports)
    assert {p['direction'] for p in pins if p['name'] in ('vdd', 'vss')} == {'power', 'ground'}
    for p in pins:
        assert ctx.macro_bbox.contains_box(BoundingBox(*p['rect']))


def test_fixed_rectangle_uses_normalized_macro_frame():
    ctx = context()
    config = MacroConfig.from_dict({'outline': [40, 40], 'pins': {'a': {'rect': [0, 0, 3, 3]}}})
    pin = next(p for p in plan_pins(ctx, config) if p['name'] == 'a')
    assert pin['rect'] == [-10, -10, -7, -7]


def test_pin_overlap_and_outside_rectangle_rejected():
    ctx = context()
    with pytest.raises(MacroConfigError, match='overlap|spacing'):
        plan_pins(ctx, MacroConfig.from_dict({'outline': [40, 40], 'pins': {
            'a': {'rect': [0, 0, 3, 3]}, 'z': {'rect': [0, 0, 3, 3]}}}))
    with pytest.raises(MacroConfigError, match='bounds|outline'):
        plan_pins(ctx, MacroConfig.from_dict({'outline': [40, 40], 'pins': {'a': {'rect': [39, 39, 42, 42]}}}))


def test_physical_pin_registration_has_real_conductors_and_single_terminal_route_goal():
    from glayout import gf180
    from gdsfactory import Component
    from mg.macro import add_macro_pins, label_macro_pins
    from mg.pdk_rules import get_rules
    from mg.router import RouterConfig
    gf180.activate()
    ctx = context()
    ctx.pdk = gf180
    ctx.rules = get_rules(gf180)
    ctx.nets['a'].terminals = [('XM1', 'g')]
    top = Component()
    pins = add_macro_pins(ctx, top, gf180, MacroConfig(), RouterConfig(verbosity=0))
    assert ctx.nets['a'].degree == 2
    assert ('PIN_a', 'pin') in ctx.nets['a'].terminals
    assert any(ap.instance == 'PIN_a' for ap in ctx.net_to_access['a'])
    geometry = top.get_polygons(by_spec=True)
    assert all(tuple(p['gds_layer']) in geometry for p in pins)
    assert all(any(o.owner == 'PIN_' + p['name'] and o.net == p['name']
                   for o in ctx.obstacles) for p in pins)
    ctx.macro_interface = {'pins': pins}
    label_macro_pins(ctx, top, gf180)
    assert len(top.labels) == len(ctx.top_ports)


def test_invalid_supplies_and_supply_direction_are_rejected():
    with pytest.raises(MacroConfigError, match='supply'):
        resolve_interface(RC, MacroConfig.from_dict({'pins': {'vss': {'direction': 'input'}}}))
    with pytest.raises(MacroConfigError, match='ambiguous'):
        resolve_interface('.subckt c vdda avdd vss\n.ends c\n', MacroConfig())


def test_fixed_edge_offset_is_not_silently_shifted_to_routing_track():
    ctx = context()
    config = MacroConfig.from_dict({'pins': {'a': {'edge': 'W', 'offset': 11.235,
                                                   'width': 3, 'height': 3}}})
    pin = next(p for p in plan_pins(ctx, config) if p['name'] == 'a')
    assert (pin['rect'][1] + pin['rect'][3]) / 2 == pytest.approx(ctx.macro_bbox.ymin + 11.235)


def test_automatic_pin_uses_other_free_slots_around_fixed_pin():
    ctx = context()
    config = MacroConfig.from_dict({'outline': [40, 40], 'pins': {
        'a': {'edge': 'W'}, 'z': {'rect': [0, 11, 6, 16]}}})
    pins = plan_pins(ctx, config)
    a = next(p for p in pins if p['name'] == 'a')
    z = next(p for p in pins if p['name'] == 'z')
    assert z['rect'] == [-10, 1, -4, 6]
    assert not BoundingBox(*a['rect']).inflate(.5).overlaps(BoundingBox(*z['rect']))


@pytest.mark.parametrize('group', [
    {'pins': ['a'], 'edge': 'W'},
    {'pins': ['a', 'a'], 'edge': 'W'},
    {'pins': ['a', 'z'], 'edge': 'middle'},
    {'pins': ['a', 'z'], 'edge': 'W', 'symmetric': 'yes'},
    {'pins': ['a', 'z'], 'edge': 'W', 'ordered': 'no'},
])
def test_invalid_pin_groups_rejected(group):
    with pytest.raises(MacroConfigError):
        MacroConfig.from_dict({'groups': [group]})


def test_unknown_group_member_rejected_by_interface():
    with pytest.raises(MacroConfigError, match='unknown'):
        resolve_interface(RC, MacroConfig.from_dict({'groups': [{'pins': ['vin', 'absent'], 'edge': 'W'}]}))


def test_group_edge_conflicts_rejected():
    with pytest.raises(MacroConfigError, match='edge'):
        MacroConfig.from_dict({'groups': [{'pins': ['a', 'z'], 'edge': 'W'}],
                               'pins': {'a': {'edge': 'E'}}})


def test_grouped_pins_share_edge_and_remain_consecutive():
    ctx = context()
    ctx.top_ports = ['a', 'other', 'z', 'vdd', 'vss']
    ctx.nets['other'] = Net('other')
    config = MacroConfig.from_dict({'groups': [{'pins': ['a', 'z'], 'edge': 'W'}],
                                   'pins': {'other': {'edge': 'W'}}})
    pins = plan_pins(ctx, config)
    west = sorted((p for p in pins if p['edge'] == 'W'), key=lambda p: p['rect'][1])
    assert [p['name'] for p in west][:2] == ['a', 'z']
    assert MacroConfig.from_dict(config.as_dict()) == config


def test_symmetric_pin_group_mirrors_actual_pin_centers():
    ctx = context()
    config = MacroConfig.from_dict({'groups': [{'pins': ['a', 'z'], 'edge': 'W', 'symmetric': True}]})
    pins = plan_pins(ctx, config)
    a, z = (next(p for p in pins if p['name'] == n) for n in ('a', 'z'))
    assert a['edge'] == z['edge'] == 'W'
    ca = (a['rect'][1] + a['rect'][3]) / 2
    cz = (z['rect'][1] + z['rect'][3]) / 2
    assert ca + cz == pytest.approx(ctx.macro_bbox.ymin + ctx.macro_bbox.ymax)
    assert a['rect'][0] == pytest.approx(z['rect'][0])
    assert not BoundingBox(*a['rect']).inflate(.5).overlaps(BoundingBox(*z['rect']))


def test_symmetric_group_rejects_contradictory_fixed_offsets():
    ctx = context()
    config = MacroConfig.from_dict({'groups': [{'pins': ['a', 'z'], 'edge': 'W', 'symmetric': True}],
                                   'pins': {'a': {'offset': 10, 'width': 3, 'height': 3},
                                            'z': {'offset': 20, 'width': 3, 'height': 3}}})
    with pytest.raises(MacroConfigError, match='symmetr'):
        plan_pins(ctx, config)


@pytest.mark.parametrize('edge, axis', [('N', 0), ('W', 1)])
def test_only_an_unordered_group_follows_its_placed_terminals(edge, axis):
    """Pins that stand against the order of their devices make the two routes cross."""
    def order(a, z, pins=None, **group):
        ctx = context()
        for name, along in (('a', a), ('z', z)):
            x, y = (along, 5) if axis == 0 else (5, along)
            ctx.net_to_access[name] = [PinAccessPoint('D', name, name, 'met3', x, y, 0)]
        aside = {'vdd': {'edge': 'W'}, 'vss': {'edge': 'E'}} if edge == 'N' else {}  # as differential_pins
        config = {'groups': [{'pins': ['a', 'z'], 'edge': edge, 'symmetric': True, **group}],
                  'pins': {**aside, **(pins or {})}}
        before = deepcopy(config)
        rects = {p['name']: p['rect'] for p in plan_pins(ctx, config)}
        assert config == before
        centers = {name: sum(rects[name][axis::2]) / 2 for name in ('a', 'z')}
        assert sum(centers.values()) == pytest.approx(20)  # mirrored about the middle of the edge
        return sorted(centers, key=centers.get)

    assert order(0, 10, ordered=False) == ['a', 'z']
    assert order(10, 0, ordered=False) == ['z', 'a']
    # The terminals of a common-centroid pair coincide: nothing to follow.
    assert order(5, 5, ordered=False) == order(5.1, 5, ordered=False) == ['a', 'z']
    # A listed order and a requested position are requests.
    assert order(10, 0) == order(10, 0, ordered=True) == ['a', 'z']
    assert order(10, 0, {'a': {'offset': 10}}, ordered=False) == ['a', 'z']


def test_wrapper_adds_only_implicit_poly_substrate_terminals():
    source = ('.subckt rc vin out vss\n'
              'XR1 vin out ppolyf_u W=1u L=4u\n'
              'XR2 out vin ppolyf_u_1k W=1u L=4u\n'
              'XR3 out vin vss ppolyf_u W=1u L=4u\n'
              'XC1 out vss cap_mim_2f0_m4m5_noshield W=5u L=5u\n.ends\n')
    wrapped, meta = resolve_interface(source, MacroConfig())
    assert 'XR1 vin out vss ppolyf_u W=1u L=4u' in wrapped
    assert 'XR2 out vin vss ppolyf_u_1k W=1u L=4u' in wrapped
    assert 'XR3 out vin vss ppolyf_u W=1u L=4u' in wrapped
    assert meta['original_netlist'] == source
    assert {c['instance'] for c in meta['substrate_connections']} == {'XR1', 'XR2'}
    assert meta['added_supply_ports'] == ['vdd']
    assert 'XC1 out vss cap_mim_2f0_m4m5_noshield' in wrapped


def test_physical_pin_landing_covers_adjacent_grid_via_notch():
    from glayout import gf180
    from gdsfactory import Component
    from mg.macro import add_macro_pins
    from mg.pdk_rules import get_rules
    from mg.router import RouterConfig, grid_params
    gf180.activate()
    ctx = context(); ctx.pdk = gf180; ctx.rules = get_rules(gf180)
    top = Component()
    pins = add_macro_pins(ctx, top, gf180, MacroConfig(), RouterConfig(verbosity=0))
    pin = next(p for p in pins if p['name'] == 'a')
    landings = [o for o in ctx.obstacles if o.owner == 'PIN_a' and o.kind == 'macro_pin_landing']
    assert landings, 'a broad pin must not leave a .02um notch to the next grid via'
    _, pitch = grid_params(ctx, RouterConfig(verbosity=0))
    cx, cy = pin['access']
    via_half = ctx.rules.via_footprint('met3', 'met4') / 2
    assert landings[0].bbox.contains_box(BoundingBox(cx+pitch-via_half, cy-via_half,
                                                   cx+pitch+via_half, cy+via_half))


def test_default_supply_pins_are_wide_legal_bands_for_pdn_intersection():
    ctx = context()
    pins = plan_pins(ctx, MacroConfig())
    for name, edge in [('vdd', 'N'), ('vss', 'S')]:
        pin = next(p for p in pins if p['name'] == name)
        bb = BoundingBox(*pin['rect'])
        assert pin['edge'] == edge and pin['layer'] == 'met5'
        assert bb.width > ctx.macro_bbox.width*.75
        assert bb.height >= 2
        assert ctx.macro_bbox.contains_box(bb)


def test_explicit_supply_pin_size_and_fixed_rectangle_remain_exact():
    ctx = context()
    config = MacroConfig.from_dict({'outline': [40, 40], 'pins': {
        'vdd': {'width': 3, 'height': 2}, 'vss': {'rect': [10, 0, 15, 3]}}})
    pins = plan_pins(ctx, config)
    power = next(p for p in pins if p['name'] == 'vdd')
    assert power['rect'][2]-power['rect'][0] == pytest.approx(3)
    assert power['rect'][3]-power['rect'][1] == pytest.approx(2)
    assert next(p for p in pins if p['name'] == 'vss')['rect'] == [0, -10, 5, -7]


# ---- pin_grid: pad-pitch snapping of signal pins along their edge ----

def _centre_along(pin, bb):
    r = pin['rect']
    return ((r[1] + r[3]) / 2 - bb.ymin if pin['edge'] in ('W', 'E')
            else (r[0] + r[2]) / 2 - bb.xmin)


def test_pin_grid_roundtrip_and_default_absent():
    c = MacroConfig.from_dict({'pin_grid': {'pitch': 5}})
    assert c.pin_grid == {'pitch': 5.0, 'origin': 0.0}
    assert MacroConfig.from_dict(c.as_dict()) == c
    assert 'pin_grid' not in MacroConfig.from_dict(None).as_dict()


@pytest.mark.parametrize('value', [
    3, 'x', {}, {'pitch': 0}, {'pitch': -2}, {'pitch': 'a'}, {'pitch': True},
    {'pitch': math.nan}, {'pitch': 5, 'origin': math.inf},
    {'pitch': 5, 'phase': 1}, {'origin': 1},
])
def test_invalid_pin_grid_rejected(value):
    with pytest.raises(MacroConfigError, match='pin_grid|pitch|origin'):
        MacroConfig.from_dict({'pin_grid': value})


def test_pin_grid_off_manufacturing_grid_pitch_rejected_by_planner():
    with pytest.raises(MacroConfigError, match='manufacturing grid'):
        plan_pins(context(), MacroConfig.from_dict(
            {'pin_grid': {'pitch': 5.0123}, 'pins': {'a': {'edge': 'W'}}}))


def test_pin_grid_snaps_automatic_and_explicit_signal_pins_to_pitch_multiples():
    ctx = context()
    pins = plan_pins(ctx, MacroConfig.from_dict({
        'pin_grid': {'pitch': 5, 'origin': 1},
        'pins': {'a': {'edge': 'W', 'direction': 'input'},
                 'z': {'edge': 'E', 'direction': 'output', 'offset': 11.2,
                       'width': 3, 'height': 3}}}))
    by = {p['name']: p for p in pins}
    for name in ('a', 'z'):
        k = (_centre_along(by[name], ctx.macro_bbox) - 1) / 5
        assert k == pytest.approx(round(k), abs=1e-6), name
    assert _centre_along(by['z'], ctx.macro_bbox) == pytest.approx(11.0)   # 1 + 2*5
    assert by['z']['pin_grid'] == {'requested': 11.2, 'snapped': 11.0}
    for p in pins:
        assert ctx.macro_bbox.contains_box(BoundingBox(*p['rect']))


def test_pin_grid_leaves_supply_bands_and_fixed_rects_alone():
    ctx = context()
    plain = {p['name']: p for p in plan_pins(ctx, MacroConfig.from_dict(
        {'outline': [40, 40], 'pins': {'a': {'rect': [0, 11.3, 6, 16.3]}}}))}
    gridded = {p['name']: p for p in plan_pins(ctx, MacroConfig.from_dict(
        {'outline': [40, 40], 'pin_grid': {'pitch': 5},
         'pins': {'a': {'rect': [0, 11.3, 6, 16.3]}}}))}
    for name in ('a', 'vdd', 'vss'):
        assert gridded[name]['rect'] == plain[name]['rect']
        assert 'pin_grid' not in gridded[name]


def test_pin_grid_collision_between_snapped_pins_is_rejected():
    ctx = context()
    with pytest.raises(MacroConfigError, match='overlap|spacing|slot'):
        plan_pins(ctx, MacroConfig.from_dict({
            'pin_grid': {'pitch': 5},
            'pins': {'a': {'edge': 'W', 'offset': 10.4, 'width': 3, 'height': 3},
                     'z': {'edge': 'W', 'offset': 11.1, 'width': 3, 'height': 3}}}))


def test_automatic_pins_share_the_pad_grid_without_collision():
    ctx = context()
    ctx.top_ports = ['a', 'b', 'c', 'vdd', 'vss']
    ctx.nets = {p: Net(p) for p in ctx.top_ports}
    ctx.net_to_access = {p: [PinAccessPoint('D', p, p, 'met3', 5, 5, 0)] for p in ctx.top_ports}
    pins = plan_pins(ctx, MacroConfig.from_dict({
        'pin_grid': {'pitch': 4},
        'pins': {n: {'edge': 'W'} for n in 'abc'}}))
    centres = sorted(_centre_along(p, ctx.macro_bbox) for p in pins if p['name'] in 'abc')
    assert len(set(centres)) == 3
    for c in centres:
        assert c / 4 == pytest.approx(round(c / 4), abs=1e-6)


def test_config_without_pin_grid_gives_unchanged_plan():
    ctx = context()
    pins = plan_pins(ctx, MacroConfig.from_dict({'pins': {
        'a': {'edge': 'W', 'direction': 'input'},
        'z': {'edge': 'E', 'direction': 'output', 'offset': 11.2, 'width': 3, 'height': 3}}}))
    by = {p['name']: p for p in pins}
    assert by['a']['rect'] == pytest.approx([-7.72, 8.835, -6.22, 10.335])
    assert by['a']['access'] == pytest.approx([-6.97, 9.585])
    assert by['z']['rect'] == pytest.approx([24.64, -0.3, 27.64, 2.7])
    assert by['z']['access'] == pytest.approx([26.14, 0.555])
    assert all('pin_grid' not in p for p in pins)


@pytest.mark.parametrize('width', [40 + 0.65 * k for k in range(24)])
def test_pin_footprints_of_different_nets_never_touch_on_any_layer(width):
    """A met5 supply band reaches the router through a met3/met4 via stack.

    Planning compared pin rectangles on the pin's own layer only, so a met3
    signal pin could land on the band's met3 via pad: d shorted to vdd.
    """
    from glayout import gf180
    from gdsfactory import Component
    from mg.macro import add_macro_pins
    from mg.pdk_rules import get_rules
    from mg.router import RouterConfig
    gf180.activate()
    ctx = context(); ctx.pdk = gf180; ctx.rules = get_rules(gf180)
    ctx.top_ports = ['vdd', 'vss', 'd', 'g', 'b']
    ctx.nets = {p: Net(p) for p in ctx.top_ports}
    ctx.net_to_access = {p: [PinAccessPoint('D', p, p, 'met3', 5, 5, 0)] for p in ctx.top_ports}
    ctx.macro_bbox = BoundingBox(0, 0, width, 40)
    config = MacroConfig.from_dict({'pins': {n: {'edge': 'N'} for n in ('d', 'b')}})
    add_macro_pins(ctx, Component(), gf180, config, RouterConfig(verbosity=0))
    shapes = [o for o in ctx.obstacles if o.owner.startswith('PIN_')]
    for i, a in enumerate(shapes):
        for b in shapes[i + 1:]:
            if a.net != b.net and a.layer == b.layer:
                gap = ctx.rules.min_spacing(a.layer)
                assert not a.bbox.inflate(gap - 1e-6).overlaps(b.bbox), (a.owner, b.owner, a.layer)
