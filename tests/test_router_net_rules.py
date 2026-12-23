"""Per-net routing rules (hints ``nets`` section): width, via_cuts, layers,
priority, spacing, waypoints, plus the router knobs that came with them
(max_detour_ratio, sensitive_spacing_mult, critical_net_rules).

Synthetic DesignContexts, so every case runs in well under a second. One
success and one failure per rule.
"""
import os

import pytest

os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
os.environ.setdefault("PDK", "gf180mcuD")
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"], "gf180mcuD"))

from glayout import gf180

from mg import connectivity as conn
from mg.design_context import (BoundingBox, DesignContext, Device, Net, Obstacle,
                                PinAccessPoint)
from mg.pdk_rules import get_rules
from mg.placement_engine import HintError
from mg.router import GridRouter, RouterConfig, cut_array
from mg.routing_intent import validate_net_rules, validate_power


def make_ctx(name="t"):
    gf180.activate()
    ctx = DesignContext(name=name)
    ctx.pdk = gf180
    ctx.rules = get_rules(gf180)
    return ctx


def add_terminal(ctx, inst, term, net, x, y, layer="met2", orientation=0.0, width=0.5):
    if net not in ctx.nets:
        ctx.add_net(Net(name=net))
    ctx.nets[net].terminals.append((inst, term))
    if inst not in ctx.devices:
        ctx.add_device(Device(name=inst, model="synthetic", kind="nmos"))
    ctx.devices[inst].terminals[term] = net
    ctx.add_access_point(PinAccessPoint(instance=inst, terminal=term, net=net, layer=layer,
                                        x=x, y=y, orientation=orientation, width=width))
    ctx.device_bboxes[inst] = BoundingBox(x - 1, y - 1, x + 1, y + 1)


def two_pin(net="N1", x1=0.0, x2=16.0, y=0.0, ctx=None, layer="met2"):
    ctx = ctx or make_ctx()
    add_terminal(ctx, f"A{net}", "p", net, x1, y, layer=layer, orientation=0)
    add_terminal(ctx, f"B{net}", "p", net, x2, y, layer=layer, orientation=180)
    return ctx


def route(ctx, **kw):
    r = GridRouter(ctx, RouterConfig(verbosity=0, **kw))
    return r, r.run()


def clean(ctx):
    v = conn.verify(ctx)
    return v["opens"] == 0 and v["shorts"] == 0 and v["drc"] == 0, v


# ── structure validation ──────────────────────────────────────────────

@pytest.mark.parametrize("rule,ref", [
    ({"width": -1}, "nets.N1.width"),
    ({"width": True}, "nets.N1.width"),
    ({"via_cuts": 0}, "nets.N1.via_cuts"),
    ({"via_cuts": 2.5}, "nets.N1.via_cuts"),
    ({"layers": ["met9"]}, "nets.N1.layers[0]"),
    ({"layers": ["met1"]}, "nets.N1.layers[0]"),         # not a routing layer
    ({"priority": "high"}, "nets.N1.priority"),
    ({"spacing": -0.1}, "nets.N1.spacing"),
    ({"waypoints": [[1]]}, "nets.N1.waypoints[0]"),
    ({"waypoints": [[1, 2, "met1"]]}, "nets.N1.waypoints[0]"),
    ({"colour": "red"}, "nets.N1.colour"),
])
def test_invalid_rule_has_code_and_ref(rule, ref):
    with pytest.raises(HintError) as e:
        validate_net_rules({"N1": rule}, ["met2", "met3", "met4", "met5"])
    assert e.value.code == "HINT_NET_RULE_INVALID" and e.value.ref == ref


def test_valid_rule_normalised():
    out = validate_net_rules({"N1": {"width": 1, "via_cuts": 4, "layers": ["m3", "met2"],
                                     "waypoints": [[1, 2], [3, 4, "met3"]]}},
                             ["met2", "met3", "met4"])
    assert out["N1"]["layers"] == ["met2", "met3"]
    assert out["N1"]["waypoints"] == [(1.0, 2.0, None), (3.0, 4.0, "met3")]


def test_unknown_net():
    ctx = two_pin()
    with pytest.raises(HintError) as e:
        GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"NOPE": {"width": 1.0}}))
    assert e.value.code == "HINT_NET_UNKNOWN" and e.value.ref == "nets.NOPE"


def test_router_config_still_rejects_unknown_keys():
    with pytest.raises(ValueError):
        RouterConfig(verbosity=0, bogus=1)


def test_power_validation():
    assert validate_power({"ring": {"sides": 4}})["ring"] == {"sides": 4}
    for bad, ref in [({"ring": {"sides": 3}}, "power.ring.sides"),
                     ({"rail_width": 0}, "power.rail_width"),
                     ({"drop_pitch": "x"}, "power.drop_pitch"),
                     ({"layer": "met9"}, "power.layer"),
                     ({"bogus": 1}, "power.bogus"),
                     ({"ring": {"width": -1}}, "power.ring.width")]:
        with pytest.raises(HintError) as e:
            validate_power(bad)
        assert e.value.code == "HINT_POWER_INVALID" and e.value.ref == ref


# ── width ─────────────────────────────────────────────────────────────

def test_width_applied():
    ctx = two_pin()
    base = ctx.rules.min_width("met3")
    _r, res = route(ctx, net_rules={"N1": {"width": 3 * base}})
    ok, v = clean(ctx)
    wide = [s for s in ctx.segments if s.net == "N1"]
    assert res["failed"] == [] and ok, v
    assert max(s.width for s in wide) >= 3 * base - 1e-9
    assert ctx.metrics["net_rules_applied"]["N1"]["wire_width_um"][1] >= 3 * base - 1e-9


def test_width_below_minimum_is_clamped_with_warning():
    ctx = two_pin()
    r, res = route(ctx, net_rules={"N1": {"width": 0.01}})
    assert res["failed"] == []
    assert min(s.width for s in ctx.segments if s.net == "N1") >= ctx.rules.min_width("met2") - 1e-9
    assert any("nets.N1.width" in w for w in ctx.metrics["net_rule_warnings"])


def test_wide_net_keeps_clear_of_neighbour():
    """A 4x-wide net beside a plain net: foreign spacing stays legal."""
    ctx = two_pin("N1", y=0.0)
    two_pin("N2", y=2.0, ctx=ctx)
    base = ctx.rules.min_width("met3")
    _r, _res = route(ctx, net_rules={"N1": {"width": 4 * base}})
    ok, v = clean(ctx)
    assert ok, v


# ── via_cuts ──────────────────────────────────────────────────────────

def _via_net(**rules):
    # an obstacle wall forces N1 to change layer
    ctx = two_pin("N1", 0.0, 16.0)
    for layer in ("met3",):          # the access layer: the route must hop to met4 and back
        ctx.add_obstacle(Obstacle(layer=layer, bbox=BoundingBox(7.0, -40.0, 9.0, 40.0),
                                  owner="WALL", kind="blockage"))
    return ctx, route(ctx, net_rules={"N1": rules} if rules else None)


@pytest.mark.parametrize("n", [1, 2, 4, 6, 9])
def test_cut_array_geometry(n):
    vi = get_rules(gf180).via_between("met2", "met3")
    cols, rows, pad = cut_array(vi, n)
    assert cols * rows >= n
    enc = max(vi.enclosure_lower, vi.enclosure_upper)
    assert pad >= vi.min_pad() - 1e-9
    assert pad >= cols * vi.cut_width + (cols - 1) * vi.cut_spacing + 2 * enc - 1e-9
    if n == 1:
        assert abs(pad - vi.min_pad()) < 1e-9


def test_via_cuts_applied():
    ctx, (_r, res) = _via_net(via_cuts=4)
    assert res["failed"] == []
    vias = [v for v in ctx.vias if v.net == "N1" and v.cuts > 1]
    assert vias, "a route that changes layer must use n-cut vias"
    vi = ctx.rules.via_between(vias[0].lower, vias[0].upper)
    assert vias[0].size >= cut_array(vi, 4)[2] - 1e-9
    assert ctx.metrics["net_rules_applied"]["N1"]["via_cuts_max"] == 4
    assert clean(ctx)[0]


def test_via_cuts_drawn_with_pdk_cut_layer():
    from mg.router import _draw_cut_array
    from gdsfactory import Component
    ctx, (_r, _res) = _via_net(via_cuts=4)
    v = next(v for v in ctx.vias if v.cuts > 1)
    comp = Component("cutarr_test")
    _draw_cut_array(comp, ctx.pdk, ctx.rules, v)
    vi = ctx.rules.via_between(v.lower, v.upper) or ctx.rules.via_between(v.upper, v.lower)
    polys = comp.get_polygons(by_spec=ctx.pdk.get_glayer(vi.name))
    assert len(polys) == 4


def test_via_cuts_default_unchanged():
    ctx, (_r, _res) = _via_net()
    assert all(v.cuts == 1 for v in ctx.vias)


# ── layers ────────────────────────────────────────────────────────────

def test_layers_restrict_routing():
    ctx = two_pin("N1", 0.0, 16.0, y=0.0, layer="met3")   # no met2 escape legs
    _r, res = route(ctx, net_rules={"N1": {"layers": ["met3", "met4"]}})
    assert res["failed"] == []
    # (short met2 escape legs at the device pins are allowed: device access)
    long_ = [s for s in ctx.segments if s.net == "N1" and s.length() > 3.0]
    assert long_ and {s.layer for s in long_} <= {"met3", "met4"}


def test_layers_without_a_path_fails():
    ctx = two_pin("N1", 0.0, 16.0)
    ctx.add_obstacle(Obstacle(layer="met3", bbox=BoundingBox(7.0, -30.0, 9.0, 30.0),
                              owner="WALL", kind="blockage"))
    _r, res = route(ctx, net_rules={"N1": {"layers": ["met3"]}})
    assert "N1" in res["failed"]


# ── priority ──────────────────────────────────────────────────────────

def test_priority_changes_order():
    ctx = two_pin("N1", y=0.0)
    two_pin("N2", y=4.0, ctx=ctx)
    plain = GridRouter(ctx, RouterConfig(verbosity=0))
    p1, p2 = plain.net_priority("N1"), plain.net_priority("N2")
    boosted = GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"N2": {"priority": 500}}))
    assert boosted.net_priority("N2")[0] == pytest.approx(p2[0] - 500)
    assert boosted.net_priority("N1") == p1
    assert sorted(["N1", "N2"], key=boosted.net_priority)[0] == "N2"


def test_priority_must_be_number():
    with pytest.raises(HintError):
        validate_net_rules({"N1": {"priority": [1]}})


# ── spacing ───────────────────────────────────────────────────────────

def _spaced(spacing):
    """S runs straight along x=0 on vertical met3. O's pins are far away, so the only
    thing that can make cells beside S unavailable to O is S's keep-out."""
    ctx = make_ctx()
    for net, x in (("S", 0.0), ("O", 12.0)):
        add_terminal(ctx, "A"+net, "p", net, x, 0., layer="met3", orientation=90)
        add_terminal(ctx, "B"+net, "p", net, x, 20., layer="met3", orientation=270)
    rules = {"S": {"spacing": spacing, "layers": ["met3"]}} if spacing else None
    r, res = route(ctx, net_rules=rules)
    return r, ctx, res


def _track_blocked_for_O(r, ctx, dx_cells):
    s = [x for x in ctx.segments if x.net == "S" and x.layer == "met3" and x.length() > 3.0][0]
    ix, iy = r.to_cell(s.x1, (s.y1 + s.y2) / 2.0)
    return r.occ.blocked_for("met3", (ix + dx_cells, iy), "O")


def test_spacing_reserves_cells_beside_the_net():
    r0, ctx0, res0 = _spaced(None)
    r1, ctx1, res1 = _spaced(3.0)
    assert res0["failed"] == [] and res1["failed"] == []
    cells = int(-(-3.0 // r1.pitch))
    for k in range(1, cells + 1):
        assert not _track_blocked_for_O(r0, ctx0, k)         # no rule: neighbours are free
        assert _track_blocked_for_O(r1, ctx1, k)             # rule: kept clear
    assert not _track_blocked_for_O(r1, ctx1, cells + 3)     # ...and no further than asked


def test_spacing_unroutable_squeeze_reports_failure_not_violation():
    ctx = two_pin("S", 0.0, 20.0, y=0.0)
    two_pin("O", 0.0, 20.0, y=2.4, ctx=ctx)
    _r, res = route(ctx, net_rules={"S": {"spacing": 40.0}}, ripup_iterations=2)
    ok, v = clean(ctx)
    assert ok or res["failed"], "a keep-out may fail a net but never short or open silently"


def test_sensitive_spacing_default_off_and_wired():
    assert RouterConfig(verbosity=0).sensitive_spacing_mult is None
    ctx = two_pin("S", 0.0, 20.0, y=0.0)
    two_pin("O", 0.0, 20.0, y=2.4, ctx=ctx)
    ctx.sensitive_nets.add("S")
    off = GridRouter(ctx, RouterConfig(verbosity=0))
    assert not off._halos
    on = GridRouter(ctx, RouterConfig(verbosity=0, sensitive_spacing_mult=4.0))
    assert "S" in on._halos and "O" not in on._halos
    with pytest.raises(ValueError):
        RouterConfig(verbosity=0, sensitive_spacing_mult=0.5)


# ── waypoints ─────────────────────────────────────────────────────────

def test_waypoint_is_passed_through():
    ctx = two_pin("N1", 0.0, 16.0, y=0.0)
    wx, wy = 8.0, 5.0
    r, res = route(ctx, net_rules={"N1": {"waypoints": [[wx, wy, "met3"]]}})
    assert res["failed"] == []
    rep = ctx.metrics["net_rules_applied"]["N1"]
    assert rep["waypoints_reached"] == [True]
    assert max(abs(s.y1) for s in ctx.segments if s.net == "N1") >= wy - r.pitch
    assert clean(ctx)[0]


def test_waypoints_in_order():
    ctx = two_pin("N1", 0.0, 24.0, y=0.0)
    r, res = route(ctx, net_rules={"N1": {"waypoints": [[6.0, 5.0], [18.0, -5.0]]}})
    assert res["failed"] == []
    assert ctx.metrics["net_rules_applied"]["N1"]["waypoints_reached"] == [True, True]


def test_waypoint_inside_obstacle_is_rejected_with_ref():
    ctx = two_pin("N1", 0.0, 16.0)
    ctx.add_obstacle(Obstacle(layer="met3", bbox=BoundingBox(6.0, 2.0, 10.0, 6.0),
                              owner="BLK", kind="blockage"))
    with pytest.raises(HintError) as e:
        GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"N1": {"waypoints": [[8.0, 4.0, "met3"]]}}))
    assert e.value.code == "HINT_NET_RULE_INVALID" and e.value.ref == "nets.N1.waypoints[0]"


def test_waypoint_outside_design_area_is_rejected():
    ctx = two_pin("N1", 0.0, 16.0)
    with pytest.raises(HintError) as e:
        GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"N1": {"waypoints": [[500.0, 0.0]]}}))
    assert e.value.ref == "nets.N1.waypoints[0]"


def test_unreachable_waypoint_is_a_routing_failure_with_ref():
    ctx = two_pin("N1", 0.0, 16.0)
    # the waypoint cell is free but walled in on every layer
    for layer in ("met2", "met3", "met4", "met5"):
        for bb in (BoundingBox(5.0, 2.0, 11.0, 2.6), BoundingBox(5.0, 5.4, 11.0, 6.0),
                   BoundingBox(5.0, 2.0, 5.6, 6.0), BoundingBox(10.4, 2.0, 11.0, 6.0)):
            ctx.add_obstacle(Obstacle(layer=layer, bbox=bb, owner="WALL", kind="blockage"))
    r = GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"N1": {"waypoints": [[8.0, 4.0, "met3"]]}}))
    res = r.run()
    fails = [f for f in ctx.failures if f.cause == "ROUTE_WAYPOINT"]
    assert "N1" in res["failed"] and fails and fails[0].ref == "nets.N1.waypoints[0]"


# ── detour limit and critical nets ────────────────────────────────────

def test_max_detour_ratio_prunes_long_detours():
    def build():
        ctx = two_pin("N1", 0.0, 16.0)
        for layer in ("met2", "met3", "met4", "met5"):
            ctx.add_obstacle(Obstacle(layer=layer, bbox=BoundingBox(7.0, -40.0, 9.0, 3.0),
                                      owner="WALL", kind="blockage"))
        return ctx
    ctx = build()
    _r, res = route(ctx)                                  # default: goes around the wall
    assert res["failed"] == []
    ctx = build()
    _r, res = route(ctx, max_detour_ratio=1.2)
    assert "N1" in res["failed"]
    assert any(f.cause == "DETOUR_LIMIT" for f in ctx.failures)
    with pytest.raises(ValueError):
        RouterConfig(verbosity=0, max_detour_ratio=0.5)


def test_critical_net_rules_apply_only_to_critical_nets():
    ctx = two_pin("N1", y=0.0)
    two_pin("N2", y=6.0, ctx=ctx)
    ctx.critical_nets.add("N1")
    base = ctx.rules.min_width("met3")
    r, res = route(ctx, critical_net_rules={"width": 3 * base})
    assert r._nr.keys() == {"N1"}
    assert max(s.width for s in ctx.segments if s.net == "N1") >= 3 * base - 1e-9
    assert max(s.width for s in ctx.segments if s.net == "N2") < 3 * base


def test_no_rules_no_behaviour_change():
    a, b = two_pin(), two_pin()
    route(a)
    route(b, net_rules=None, power=None)
    key = lambda c: [(s.net, s.layer, s.x1, s.y1, s.x2, s.y2, s.width) for s in c.segments]
    assert key(a) == key(b)


# ── flow_runtime: the PEX tuner's critical_net_width reaches the router ─

def test_critical_net_width_reaches_the_router_config():
    from mg.flow_runtime import router_config_from_layout
    cfg = router_config_from_layout({"critical_net_width": 0.56})
    assert cfg.critical_net_rules == {"width": 0.56}
    assert cfg.sensitive_spacing_mult is None
    cfg = router_config_from_layout({"critical_net_width": 0.5, "parasitic_sensitive": ["gain_db"]})
    assert cfg.sensitive_spacing_mult == 2.0
    # a layout without the keys is exactly the old config
    plain = router_config_from_layout({})
    assert plain.critical_net_rules is None and plain.net_rules is None and plain.power is None
    # explicit router options win, per-net rules and power are forwarded
    cfg = router_config_from_layout({"net_rules": {"OUT": {"width": 1.0}}, "power": {"ring": {"sides": 4}},
                                     "router": {"sensitive_spacing_mult": 3.0}})
    assert cfg.net_rules["OUT"]["width"] == 1.0 and cfg.power["ring"]["sides"] == 4
    assert cfg.sensitive_spacing_mult == 3.0


def test_strict_vh_changes_layer_at_turn_and_audits_committed_tracks():
    ctx = make_ctx()
    add_terminal(ctx, 'A', 'p', 'N', 0., 0.)
    add_terminal(ctx, 'B', 'p', 'N', 19., 13.)
    _, result = route(ctx, routing_layers=['met2', 'met3', 'met4'], wrong_direction_cost=0.)
    assert not result['failed']
    assert clean(ctx)[0]
    report = ctx.metrics['routing_directions']
    assert report['mode'] == 'strict'
    assert report['off_axis_segments'] == 0
    assert report['pin_escape_segments'] > 0
    grid = [s for s in ctx.segments if not s.pin_escape]
    assert len(grid) == report['grid_segments']
    assert {s.layer for s in grid} >= {'met3'}
    assert any(s.layer in ('met2', 'met4') for s in grid)
    for s in grid:
        assert (s.x1 == s.x2) if s.layer == 'met3' else (s.y1 == s.y2)


def test_strict_forbidden_cross_track_and_preferred_override():
    for mode in ('strict', 'preferred'):
        ctx = two_pin(layer='met3')
        _, result = route(ctx, direction_mode=mode, routing_layers=['met3'], ripup_iterations=1)
        if mode == 'strict':
            assert result['failed'] == ['N1']
            assert ctx.metrics['routing_directions']['off_axis_segments'] == 0
        else:
            assert not result['failed']
            assert ctx.metrics['routing_directions']['off_axis_segments'] >= 1
    with pytest.raises(ValueError, match='direction_mode'):
        RouterConfig(direction_mode='horizontal')


def test_vh_index_uses_physical_layer_and_respects_explicit_axes():
    from mg.pdk_rules import PDKRules
    rules = PDKRules(gf180, metals=['met2', 'met3', 'met4'], vias=['via2','via3'])
    assert [rules.preferred_direction(m) for m in rules.metals] == ['H','V','H']
    custom = PDKRules(gf180, directions={'met2':'V'})
    assert [custom.preferred_direction(m) for m in custom.metals] == ['V','V','V','H','V']
    with pytest.raises(ValueError, match='directions'):
        PDKRules(gf180, directions={'met1':'x'})


def test_direction_audit_excludes_only_tagged_local_escapes():
    from mg.design_context import Segment
    from mg.router import direction_report
    segments = [
        Segment("S", "met3", 0, 0, 1, 0, .28),
        Segment("S", "met3", 0, 0, 0, 4, .28),
        Segment("S", "met2", 0, 0, 0, .5, .28, pin_escape=True),
    ]
    rep = direction_report(segments, get_rules(gf180), ["met2", "met3"], "strict")
    assert rep["grid_segments"] == 2 and rep["off_axis_segments"] == 1
    assert rep["pin_escape_um"] == .5
    assert rep["layers"]["met3"]["vertical_um"] == 4.
    assert rep["layers"]["met3"]["horizontal_um"] == 1.


def test_strict_split_track_preserves_manhattan_length_and_axes():
    ctx = two_pin()
    router = GridRouter(ctx, RouterConfig(verbosity=0))
    z = router.li["met3"]
    path = router._split_track("N1", (5, 4, z), (14, 9, z))
    assert path and len(path) == len(set(path))
    assert sum(a[2] == b[2] for a, b in zip(path, path[1:])) == 14
    for a, b in zip(path, path[1:]):
        if a[2] != b[2]:
            assert a[:2] == b[:2]
        elif ctx.rules.preferred_direction(router.layers[a[2]]) == "H":
            assert a[1] == b[1]
        else:
            assert a[0] == b[0]


def test_direction_mode_reaches_flow_and_profile_config():
    from mg.flow_runtime import router_config_from_layout
    from mg.pdk_profile import load
    assert RouterConfig().layer_policy()["direction_mode"] == "strict"
    assert router_config_from_layout({"direction_mode": "preferred"}).direction_mode == "preferred"
    sky = load("sky130A")
    assert RouterConfig.for_profile(sky).direction_mode == "preferred"
    assert RouterConfig.for_profile(sky, direction_mode="strict").direction_mode == "strict"


@pytest.mark.parametrize("points", [
    [[4, 5, "met2"], [12, 5, "met2"]],
    [[4, 5, "met2"], [12, 5, "met2"], [12, 5, "met3"], [12, 1, "met3"]],
])
def test_locked_segments(points):
    ctx = two_pin("N1", 0.0, 16.0, y=0.0)
    _, res = route(ctx, net_rules={"N1": {"lock_path": True, "waypoints": points}})
    assert not res["failed"]
    report = ctx.metrics["net_rules_applied"]["N1"]
    assert all(report["waypoints_reached"])
    assert report["locked_legs"] == [True] * (len(points) - 1)
    assert clean(ctx)[0]


def test_locked_segment_cannot_detour_round_obstacle():
    ctx = two_pin("N1", 0.0, 16.0, y=0.0)
    ctx.add_obstacle(Obstacle(layer="met2", bbox=BoundingBox(6.0, 2.0, 10.0, 6.0), owner="BLK", kind="blockage"))
    _, res = route(ctx, net_rules={"N1": {"lock_path": True,
                                         "waypoints": [[3, 4, "met2"], [13, 4, "met2"]]}})
    assert res["failed"]


@pytest.mark.parametrize("points", [[], [[4, 5, "met2"]], [[4, 5], [5, 5]],
                                    [[4, 5, "met2"], [7, 9, "met2"]]])
def test_locked_path_needs_explicit_orthogonal_vertices(points):
    with pytest.raises(HintError):
        validate_net_rules({"N1": {"lock_path": True, "waypoints": points}}, ["met2", "met3"])
