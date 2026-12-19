"""Differential pairs (hints ``nets.diff_pairs``): n is the mirror image of p's
route about the axis, with a recorded fallback when the mirror is not legal.

Synthetic DesignContexts: terminals sit on routing-grid nodes (the grid origin
is pinned by two corner pads) so the mirror image is exact."""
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
from mg.router import GridRouter, RouterConfig, grid_params, routing_pitch
from mg.routing_intent import validate_diff_pairs, validate_net_rules

A2 = 80          # axis between grid columns 40 and 40 (column index 40)


def make_ctx():
    gf180.activate()
    ctx = DesignContext(name="t")
    ctx.pdk = gf180
    ctx.rules = get_rules(gf180)
    ctx.device_bboxes["PAD1"] = BoundingBox(-5, -5, -4, -4)
    ctx.device_bboxes["PAD2"] = BoundingBox(95, 95, 96, 96)
    return ctx


def terminal(ctx, inst, term, net, x, y, orientation):
    if net not in ctx.nets:
        ctx.add_net(Net(name=net))
    ctx.nets[net].terminals.append((inst, term))
    if inst not in ctx.devices:
        ctx.add_device(Device(name=inst, model="synthetic", kind="nmos"))
    ctx.devices[inst].terminals[term] = net
    ctx.add_access_point(PinAccessPoint(instance=inst, terminal=term, net=net, layer="met2",
                                        x=x, y=y, orientation=orientation, width=0.5))
    ctx.device_bboxes[inst] = BoundingBox(x - 1, y - 1, x + 1, y + 1)


def build(cfg_kw=None, block=None):
    """p: grid columns 10 -> 30 (rows 20 -> 25); n: its mirror about column 40."""
    ctx = make_ctx()
    cfg = RouterConfig(verbosity=0)
    (ox, oy), pitch = grid_params(ctx, cfg)
    X = lambda i: ox + i * pitch
    Y = lambda j: oy + j * pitch
    terminal(ctx, "P1", "d", "INP", X(10), Y(20), 0)
    terminal(ctx, "P2", "d", "INP", X(30), Y(25), 180)
    terminal(ctx, "N1", "d", "INN", X(A2 - 10), Y(20), 180)
    terminal(ctx, "N2", "d", "INN", X(A2 - 30), Y(25), 0)
    axis_x = ox + A2 / 2 * pitch
    if block:
        for lname in ("met2", "met3", "met4", "met5"):
            ctx.add_obstacle(Obstacle(layer=lname, bbox=block(X, Y), owner="BLK", net="BLK"))
    kw = {"net_rules": {"diff_pairs": [{"p": "INP", "n": "INN", "axis": {"x": axis_x}}]}}
    kw.update(cfg_kw or {})
    r = GridRouter(ctx, RouterConfig(verbosity=0, **kw))
    return ctx, r, axis_x, (X, Y)


def mirrored(ctx, net, axis_x):
    out = set()
    for s in ctx.segments:
        if s.net == net:
            out.add((s.layer, round(2 * axis_x - s.x1, 2), round(s.y1, 2),
                     round(2 * axis_x - s.x2, 2), round(s.y2, 2)))
            out.add((s.layer, round(2 * axis_x - s.x2, 2), round(s.y2, 2),
                     round(2 * axis_x - s.x1, 2), round(s.y1, 2)))
    return out


def test_mirrored_pair_is_symmetric_with_zero_mismatch():
    ctx, r, axis_x, _ = build()
    res = r.run()
    assert {"INP", "INN"} <= set(res["routed"])
    d = ctx.metrics["diff_pairs"][0]
    assert d["symmetric"] and d["mirrored_route"]
    assert d["mismatch_um"] == 0 and d["length_p_um"] == d["length_n_um"] > 0
    assert d["vias_p"] == d["vias_n"]
    assert ctx.metrics["diff_pair_length_mismatch_um"] == 0
    assert not ctx.metrics["diff_pair_warnings"]
    # every wire of INN is the mirror image of a wire of INP, and the pair is clean
    mp = mirrored(ctx, "INP", axis_x)
    for s in ctx.segments:
        if s.net == "INN":
            assert (s.layer, round(s.x1, 2), round(s.y1, 2), round(s.x2, 2), round(s.y2, 2)) in mp
    v = conn.verify(ctx)
    assert v["opens"] == 0 and v["shorts"] == 0 and v["drc"] == 0


def test_pairs_route_before_other_nets():
    ctx, r, _a, _ = build()
    terminal(ctx, "Q1", "d", "OTHER", ctx.device_bboxes["P1"].xmin, 3.0, 0)
    order = r._pairs_first(["OTHER", "INN", "INP"])
    assert order == ["INP", "INN", "OTHER"]


def test_blocked_mirror_falls_back_with_asymmetric_warning():
    ctx0, r0, axis_x, _ = build()
    r0.run()
    mid = next(s for s in ctx0.segments if s.net == "INP" and s.length() > 3)
    mx, my = 2 * axis_x - (mid.x1 + mid.x2) / 2, (mid.y1 + mid.y2) / 2

    ctx, r, _a, _ = build(block=lambda X, Y: BoundingBox(mx - 0.2, my - 0.2, mx + 0.2, my + 0.2))
    res = r.run()
    assert "INP" in res["routed"] and "INN" in res["routed"]      # n still routes, independently
    d = ctx.metrics["diff_pairs"][0]
    assert not d["symmetric"] and not d["mirrored_route"]
    w = [w for w in ctx.metrics["diff_pair_warnings"] if w["code"] == "DIFF_PAIR_ASYMMETRIC"]
    assert w and w[0]["ref"] == "nets.diff_pairs[0]" and "mismatch" in w[0]["message"]
    assert d["length_n_um"] > 0


def test_not_mirrored_terminals_warn_and_still_route():
    ctx, r, axis_x, (X, Y) = build({"net_rules": {"diff_pairs": [
        {"p": "INP", "n": "INN", "axis": {"x": 0.0}}]}})
    codes = [w["code"] for w in r.pair_warnings]
    assert "DIFF_PAIR_NOT_MIRRORED" in codes
    res = r.run()
    assert {"INP", "INN"} <= set(res["routed"])
    assert not ctx.metrics["diff_pairs"][0]["symmetric"]


def test_auto_axis_finds_the_mirror_axis():
    ctx, r, axis_x, _ = build({"net_rules": {"diff_pairs": [{"p": "INP", "n": "INN", "axis": "auto"}]}})
    assert not r.pair_warnings
    assert abs(r._pairs[0]["axis_um"] - axis_x) < 1e-6
    r.run()
    assert ctx.metrics["diff_pairs"][0]["symmetric"]


# ── validation ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,ref", [
    ({"p": "A"}, "nets.diff_pairs[0].n"),
    ({"p": "A", "n": "A"}, "nets.diff_pairs[0].n"),
    ({"p": "A", "n": "B", "axis": "left"}, "nets.diff_pairs[0].axis"),
    ({"p": "A", "n": "B", "axis": {"y": 1}}, "nets.diff_pairs[0].axis"),
    ({"p": "A", "n": "B", "tol": 1}, "nets.diff_pairs[0].tol"),
])
def test_invalid_pair_has_code_and_ref(raw, ref):
    with pytest.raises(HintError) as e:
        validate_net_rules({"diff_pairs": [raw]})
    assert e.value.code == "HINT_DIFF_PAIR_INVALID" and e.value.ref == ref


def test_net_in_two_pairs_is_rejected():
    with pytest.raises(HintError) as e:
        validate_diff_pairs([{"p": "A", "n": "B"}, {"p": "C", "n": "A"}])
    assert e.value.code == "HINT_DIFF_PAIR_INVALID" and e.value.ref == "nets.diff_pairs[1].n"


def test_reserved_key_cannot_be_a_net_rule():
    with pytest.raises(HintError) as e:
        validate_net_rules({"diff_pairs": {"width": 1}})
    assert e.value.code == "HINT_DIFF_PAIR_INVALID" and e.value.ref == "nets.diff_pairs"


def test_reserved_keys_are_not_net_rules():
    assert validate_net_rules({"diff_pairs": [{"p": "A", "n": "B"}], "N1": {"width": 1}}) == {"N1": {"width": 1.0}}


def test_unknown_or_supply_net_is_rejected_with_ref():
    with pytest.raises(HintError) as e:
        build({"net_rules": {"diff_pairs": [{"p": "INP", "n": "NOPE"}]}})
    assert e.value.code == "HINT_DIFF_PAIR_INVALID" and e.value.ref == "nets.diff_pairs[0].n"
    ctx = make_ctx()
    terminal(ctx, "A1", "d", "INP", 0, 0, 0)
    terminal(ctx, "A2", "d", "VSS", 3, 0, 0)
    ctx.ground_nets.add("VSS")
    with pytest.raises(HintError) as e:
        GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"diff_pairs": [{"p": "INP", "n": "VSS"}]}))
    assert e.value.ref == "nets.diff_pairs[0].n"


def test_no_pairs_leaves_routing_untouched():
    ctx, r, _a, _ = build({"net_rules": None})
    assert r._pairs == [] and not r.cfg.diff_pairs
    r.run()
    assert "diff_pairs" not in ctx.metrics
