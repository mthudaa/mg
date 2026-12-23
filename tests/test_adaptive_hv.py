"""Directional routing, fixed placement and exact spacing regressions."""

from types import SimpleNamespace as NS

import pytest

from mg.adaptive_hv import AdaptiveHVRouter, candidates, check_anchors, fixed_frame, manual_hints
from mg.connectivity import check_spacing
from mg.design_context import Via
from mg.route_cost import Estimate


@pytest.mark.parametrize("axes", [(True, False, True, False), (False, True, False, True)])
@pytest.mark.parametrize("end", [(5, 4, 0), (1, 6, 1), (7, 1, 2), (1, 1, 3)])
def test_all_templates_are_connected_and_on_axis(axes, end):
    start = (1, 1, 0)
    paths = list(candidates(start, end, axes))
    assert paths
    for _, path in paths:
        assert (path[0], path[-1]) == (start, end)
        for (x, y, z), (u, v, w) in zip(path, path[1:]):
            assert abs(x-u) + abs(y-v) + abs(z-w) == 1
            if z == w:
                assert (x != u) == axes[z]


def test_vote_tracks_obstacles_and_layer_cost():
    router = object.__new__(AdaptiveHVRouter)
    router.cfg = NS(max_detour_ratio=None)
    router._horizontal = (True, False)
    router.width_for = lambda _: 0.5
    router._estimate = lambda path, _: Estimate(len(path), len(path), 1, 0)
    start, end = (1, 1, 0), (6, 5, 1)
    for blocked, winner in [(None, "HV"), ((3, 1, 0), "VH")]:
        router._legal = lambda net, path: blocked not in path
        path, status = router._search("out", [start], {end}, [end])
        assert status == "OK" and blocked not in path
        assert router._decision[0] == winner
        assert router._decision[1] > 1


def test_manual_hybrid_keeps_slots_and_routing_intent():
    hints = dict(fixed={"a": dict(x=5, y=10)}, nets={"out": {}}, routing_style="hybrid")
    ctx = NS(placements={"a": NS(x=5, y=10)}, metrics={})
    assert manual_hints(hints) == dict(fixed=hints["fixed"], nets=hints["nets"])
    assert hints["routing_style"] == "hybrid"
    assert manual_hints({"routing_style": "hybrid"}) == {"routing_style": "hybrid"}
    check_anchors(ctx, hints["fixed"])
    assert ctx.metrics["fixed_slots_um"] == {"a": [5, 10]}
    ctx.placements["a"].x += 0.005
    with pytest.raises(ValueError, match="moved"):
        check_anchors(ctx, hints["fixed"])


def test_fixed_frame_preserves_isolation_and_explicit_config():
    profile = NS(name="gf180mcuD")
    hints = {"fixed": {"x1": {"x": 1, "y": 1}}}
    assert fixed_frame(profile, hints, None, None) == ({"enabled": False}, None)
    assert fixed_frame(profile, hints, None, "dnwell") == ({"enabled": False}, "dnwell")
    assert fixed_frame(profile, NS(hints=hints), None, "auto") == ({"enabled": False}, "auto")
    assert fixed_frame(profile, hints, {"enabled": True}, None) == ({"enabled": True}, None)
    assert fixed_frame(profile, {}, None, None) == (None, None)


def test_exact_spacing_on_sky130_via_pads():
    ctx = NS(segments=[], rules=NS(min_spacing=lambda _: 0.4, layers_traversed=lambda *a: a))
    for x, violation in [(15.2, False), (15.195, True)]:
        ctx.vias = [Via(net, pos, 9.5, "met3", "met4", 1.5) for net, pos in [("a", 13.3), ("b", x)]]
        assert bool(check_spacing(ctx)) == violation


@pytest.mark.parametrize("name", ["XRESET", "XCOMP", "XBUF"])
def test_four_pin_device_model_takes_priority_over_arbitrary_x_prefix(name):
    from mg.spice_parser import parse_netlist_with_pdk

    text = f".subckt inv d g s b\n{name} d g s b nfet_03v3 W=1u L=0.5u\n.ends inv"
    parsed = parse_netlist_with_pdk(text, assign_placement=False)
    device, = [d for d in parsed["components"] if d["type"] == "device"]
    assert device["model"] == "nfet_03v3"
    assert device["nodes"] == {"drain": "d", "gate": "g", "source": "s", "body": "b"}


def test_auto_candidates_include_clearance_tracks_without_losing_originals():
    from mg.direct_routes import candidates as links
    from mg.unified_layout import requested

    points = [(2, 0, 0), (2, 12000, 13000)]
    baseline = set(links(points, []))
    extended = set(links(points, [], adaptive=True))
    assert requested({"routing_style": "adaptive_hv"})
    assert baseline < extended
    for candidate in extended:
        assert all((y == v if z == 2 else x == u) for z, x, y, u, v in candidate.wires)


def test_lower_landing_owned_even_before_first_wire(monkeypatch):
    from mg.router import GridRouter, OccupancyDB

    monkeypatch.setattr(GridRouter, "_reserve_access_cells", lambda self: None)
    router = object.__new__(AdaptiveHVRouter)
    router.li = {"met2": 0, "met3": 1}
    router.occ = OccupancyDB(list(router.li))
    router.cfg = NS(access_layer="met3")
    router.rules = NS(layers_traversed=lambda lo, hi: [lo, hi])
    router._escape_layer = lambda ap: "met2"
    router.escape_cell = lambda ch: (5, 8)
    router._chosen_access = {1: NS(net="b", legal=True, ap=object())}
    for _ in range(2):
        router.occ.release_all()
        router._reserve_access_cells()
        assert router.occ.blocked_for("met2", (5, 8), "a")
        assert not router.occ.blocked_for("met2", (5, 8), "b")


def test_explicit_pad_copy_respects_area_and_does_not_modify_pcell():
    from glayout import sky130
    from mg.pdk_rules import get_rules

    original = get_rules(sky130)
    width = original.via_footprint("met3", "met4")
    rules = original.with_deck_pads()
    assert rules.explicit_stack("met3", "met4")
    assert not original.explicit_stack("met3", "met4")
    assert original.via_footprint("met3", "met4") == width
    pad = rules.via_footprint("met3", "met4")
    assert pad < width and pad**2 >= rules.min_area("met4")
    assert rules.via_between("met3", "met4").cut_width == 0.20


@pytest.mark.parametrize("value", [-1, 0, 4, 1.5, True])
def test_retry_budget_is_bounded(value):
    from mg.router import RouterConfig

    with pytest.raises(ValueError, match="adaptive_trials"):
        RouterConfig(adaptive_trials=value)


@pytest.mark.parametrize("total,length", [(320, 0.15), (40, 2), (240, 0.25), (48, 0.15), (37, 0.2)])
def test_sg13_fold_preserves_all_fingers(total, length):
    from mg.ihp_context import SG13Technology

    columns = SG13Technology.fold_columns(total, length)
    assert total % columns == 0
    assert columns * (total // columns) == total


def test_third_trial_tries_a_different_side_of_only_the_failed_group():
    router = object.__new__(AdaptiveHVRouter)
    router.trial = 2
    router.avoid = {("x1", "gate@a"): {(1, 1)}}
    router.to_cell = lambda x, y: (x, y)
    ports = [NS(x=1, y=1), NS(x=7, y=1)]
    assert router._rank_ports(("x1", "gate@a"), ports, 0, 0) == ports[::-1]
    assert router._rank_ports(("x1", "gate@b"), ports, 0, 0) == ports
    assert ports[0].x == 1


@pytest.mark.parametrize("shorts,expected", [(0, 1), (1, 0)])
def test_access_retry_keeps_only_the_winning_geometry(monkeypatch, shorts, expected):
    import mg.adaptive_hv as hv
    from mg.design_context import DesignContext

    ctx = NS(metrics={}, routing_congestion={}, placements={"a": (4, 8)})
    for name in hv._ROUTING_STATE:
        setattr(ctx, name, [])
    NSContext = type("NSContext", (NS,), {"clear_routing": DesignContext.clear_routing})
    ctx = NSContext(**vars(ctx))

    def init(self, ctx, config, trial=0, avoid=None):
        self.ctx, self.cfg, self.trial = ctx, config, trial
        self._chosen_access = {}

    def run(self):
        assert not self.ctx.segments
        self.ctx.segments.append(self.trial)
        self.ctx.metrics["index"] = self.trial
        return dict(failed=[] if self.trial else ["A"], routed=[])

    monkeypatch.setattr(AdaptiveHVRouter, "__init__", init)
    monkeypatch.setattr(AdaptiveHVRouter, "_run_once", run)
    monkeypatch.setattr(hv, "_score", lambda c, r: (shorts * c.segments[0], len(r["failed"])))
    result = AdaptiveHVRouter(ctx, NS(adaptive_trials=2)).run()
    assert ctx.metrics["index"] == ctx.metrics["access_trials"]["selected"] == expected
    assert ctx.segments == [expected]
    assert ctx.placements == {"a": (4, 8)}
    assert bool(result["failed"]) == (expected == 0)


def test_contacted_gf180_strip_preserves_metal_and_detects_wrong_length():
    from gdsfactory import Component
    from mg.placement_engine import _gf180_contacted_channel, UnsupportedDeviceError

    masks = {"active_diff": (22, 0), "poly": (30, 0)}
    pdk = NS(get_glayer=masks.__getitem__)
    master = Component()
    for layer, x, y in [(22, 0.9, 0.25), (30, 0.14, 0.6), (34, 0.8, 0.25)]:
        master.add_polygon([(-x, -y), (x, -y), (x, y), (-x, y)], layer=(layer, 0))
    part = _gf180_contacted_channel(pdk, master, 0.42, 0.28, 1)
    result = part.get_polygons(by_spec=True)
    assert max(result[(22, 0)][0][:, 1]) == pytest.approx(0.21)
    assert max(result[(34, 0)][0][:, 1]) == pytest.approx(0.25)
    with pytest.raises(UnsupportedDeviceError, match="dimensions"):
        _gf180_contacted_channel(pdk, master, 0.42, 0.30, 1)


@pytest.mark.parametrize("rails", [(2, 1), (1, 2), (0, 3)])
def test_multiple_supply_rails_are_in_bounds_on_the_original_grid(rails):
    from mg.power import edge_rail_margin, edge_rail_offset

    ctx = NS(power_nets=range(rails[0]), ground_nets=range(rails[1]))
    pitch = 0.96
    margin = edge_rail_margin(ctx, {}, pitch, 6.0)
    assert (margin - 6.0) / pitch == pytest.approx(round((margin - 6.0) / pitch))
    offsets = [edge_rail_offset(i) for i in range(max(rails))]
    assert len(set(offsets)) == len(offsets)
    assert max(offsets) + 1.0 < margin


def test_fixed_mim_via_relief_preserves_plates_and_port_positions():
    from mg.passives import VIA4, mim_cap
    from mg.placement_engine import PlacementConfig

    full = mim_cap(15, length=11)
    lighter = mim_cap(15, length=11, antenna_relief=True, via_pitch=1.28)
    a, b = full.get_polygons(by_spec=True), lighter.get_polygons(by_spec=True)
    assert 1 < len(b[VIA4]) < len(a[VIA4])
    assert set(a) == set(b)
    for layer in set(a) - {VIA4}:
        assert [p.tolist() for p in a[layer]] == [p.tolist() for p in b[layer]]
    assert {k: tuple(v.center) for k, v in full.ports.items()} == {
        k: tuple(v.center) for k, v in lighter.ports.items()
    }
    with pytest.raises(ValueError, match="requires"):
        PlacementConfig(mim_via_pitch=1.28)
    for pitch in [True, 0.74, 0.777, float("nan")]:
        with pytest.raises(ValueError, match="pitch"):
            mim_cap(15, antenna_relief=True, via_pitch=pitch)


def test_tight_plate_gap_prefers_private_columns():
    from mg.router import RouterConfig

    router = object.__new__(AdaptiveHVRouter)
    router.trial, router.pitch, router.avoid = 0, 0.96, {}
    router.ctx = NS(
        profile=NS(name="ihp-sg13g2"), devices={"c": NS(kind="cap")},
        device_bboxes={"c": NS(xmin=0, xmax=136.35, ymin=190.74, ymax=226.44)},
    )
    router.to_xy = lambda i, j: (i * router.pitch, j * router.pitch)
    ap = NS(instance="c", terminal="n", x=136.25, y=208.59)
    choices = [(0, 0, 0, (x, 217)) for x in (144, 143)]
    router.cfg = RouterConfig(passive_escape_um=0.5)
    router._rank_landings(ap, choices)
    assert [choice[-1][0] for choice in choices] == [143, 144]
    for value in (-1.0, float("inf"), "auto", True):
        with pytest.raises(ValueError, match="passive_escape_um"):
            RouterConfig(passive_escape_um=value)


@pytest.mark.parametrize("horizontal", [False, True])
def test_cap_tracks_are_clipped_only_on_the_perpendicular_axis(horizontal):
    from mg.design_context import BoundingBox
    from mg.router import RouterConfig

    router = object.__new__(AdaptiveHVRouter)
    router.cfg = RouterConfig(passive_escape_um=0.5)
    router.ctx = NS(devices={"cap1": NS(kind="cap")})
    router.li, router._horizontal = {"met3": 0}, [horizontal]
    router.to_cell = lambda x, y: (round(x), round(y))
    router.to_xy = lambda i, j: (i, j)
    router._cell_half_extent = lambda layer: 0.32
    ob = NS(kind="device_geometry", owner="cap1", layer="met3", bbox=BoundingBox(1.8, 1.8, 2.2, 2.2))
    inflated = ob.bbox.inflate(0.31)
    lo, hi = router._obstacle_cells(ob, inflated, 0.21)
    assert (lo, hi) == (((1, 2), (3, 2)) if horizontal else ((2, 1), (2, 3)))
    router._cell_half_extent = lambda layer: 0.61
    assert router._obstacle_cells(ob, inflated, 0.21) == ((1, 1), (3, 3))
