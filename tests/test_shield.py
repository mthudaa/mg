"""Shields (hints ``nets.shield``): grounded parallel wires beside straight
runs of a net, stitched to the ``with`` net or discarded.

Synthetic DesignContexts with terminals on routing-grid nodes."""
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
from mg.router import GridRouter, RouterConfig, grid_params
from mg.routing_intent import validate_net_rules, validate_shields


def make_ctx():
    gf180.activate()
    ctx = DesignContext(name="t")
    ctx.pdk = gf180
    ctx.rules = get_rules(gf180)
    ctx.device_bboxes["PAD1"] = BoundingBox(-5, -5, -4, -4)
    ctx.device_bboxes["PAD2"] = BoundingBox(60, 60, 61, 61)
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


def build(shield=None, block=False):
    ctx = make_ctx()
    cfg = RouterConfig(verbosity=0)
    (ox, oy), pitch = grid_params(ctx, cfg)
    X = lambda i: ox + i * pitch
    Y = lambda j: oy + j * pitch
    terminal(ctx, "S1", "d", "SIG", X(14), Y(20), 0)
    terminal(ctx, "S2", "d", "SIG", X(40), Y(20), 180)
    terminal(ctx, "G1", "d", "GND", X(10), Y(14), 0)
    terminal(ctx, "G2", "d", "GND", X(10), Y(26), 0)
    ctx.nets["GND"].is_ground = True
    ctx.ground_nets.add("GND")
    if block:
        # thin keep-outs on the two tracks beside the straight run: the router
        # never wanted them, a shield piece cannot sit there
        y0, xa, xb = block
        for lname in ("met2", "met3", "met4", "met5"):
            for sgn in (1, -1):
                ctx.add_obstacle(Obstacle(layer=lname, owner="BLK", net="BLK",
                                          bbox=BoundingBox(xa, y0 + sgn * pitch - 0.02, xb, y0 + sgn * pitch + 0.02)))
    nets = {"shield": shield if shield is not None else [{"net": "SIG", "with": "GND"}]}
    return ctx, GridRouter(ctx, RouterConfig(verbosity=0, net_rules=nets))


def test_shield_pieces_added_stitched_and_reported():
    ctx, r = build()
    res = r.run()
    assert {"SIG", "GND"} <= set(res["routed"])
    rep = ctx.metrics["shields"]["SIG"]
    assert rep["with"] == "GND" and rep["pieces"] >= 1 and rep["coverage_pct"] > 0
    assert rep["straight_um"] > 0
    # shield wires are GND metal registered on the context, parallel to SIG
    sig = [s for s in ctx.segments if s.net == "SIG" and s.length() >= 4 * r.pitch]
    sh = [s for s in ctx.segments if s.net == "GND" and s.layer in {x.layer for x in sig}
          and any(abs(s.y1 - x.y1) > 0.5 and abs(s.y1 - s.y2) < 1e-9 and abs(x.y1 - x.y2) < 1e-9
                  for x in sig)]
    assert sh
    # no floating metal and no new shorts/opens/DRC
    v = conn.verify(ctx)
    assert v["opens"] == 0 and v["shorts"] == 0 and v["drc"] == 0, v
    assert ctx.routed_nets["GND"].complete


def test_no_room_gives_zero_coverage_and_no_metal():
    ctx0, r0 = build(shield=[])
    r0.run()
    run = max((s for s in ctx0.segments if s.net == "SIG" and abs(s.y1 - s.y2) < 1e-9),
              key=lambda s: s.length())
    block = (run.y1, min(run.x1, run.x2) + 2.5 * r0.pitch, max(run.x1, run.x2) - 2.5 * r0.pitch)
    ctx0, r0 = build(shield=[], block=block)
    r0.run()
    n0 = len(ctx0.segments)
    ctx, r = build(block=block)
    r.run()
    rep = ctx.metrics["shields"]["SIG"]
    assert rep["straight_um"] > 0
    assert rep["coverage_pct"] == 0 and rep["pieces"] == 0
    w = [w for w in ctx.metrics["shield_warnings"] if w["code"] == "SHIELD_PARTIAL"]
    assert w and w[0]["ref"] == "nets.shield[0]"
    assert len(ctx.segments) == n0                       # nothing added, nothing floating
    assert all(s.net != "GND" or s.layer in ("met2", "met3", "met4", "met5") for s in ctx.segments)
    v = conn.verify(ctx)
    assert v["opens"] == 0 and v["shorts"] == 0


def test_width_and_gap_are_clamped_to_the_pdk_minimum():
    ctx, r = build(shield=[{"net": "SIG", "with": "GND", "width": 0.01, "gap": 0.01}])
    r.run()
    rep = ctx.metrics["shields"]["SIG"]
    assert rep["width_um"] is None or rep["width_um"] >= r.rules.min_width("met2") - 1e-9
    assert rep["offset_um"] is None or rep["offset_um"] >= r.pitch - 1e-9


# ── validation ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,ref", [
    ({"net": "A"}, "nets.shield[0].with"),
    ({"net": "A", "with": "A"}, "nets.shield[0].with"),
    ({"net": "A", "with": "B", "width": -1}, "nets.shield[0].width"),
    ({"net": "A", "with": "B", "gap": "x"}, "nets.shield[0].gap"),
    ({"net": "A", "with": "B", "layers": ["met9"]}, "nets.shield[0].layers[0]"),
    ({"net": "A", "with": "B", "colour": 1}, "nets.shield[0].colour"),
])
def test_invalid_shield_has_code_and_ref(raw, ref):
    with pytest.raises(HintError) as e:
        validate_net_rules({"shield": [raw]})
    assert e.value.code == "HINT_SHIELD_INVALID" and e.value.ref == ref


def test_with_must_be_a_supply_net_and_nets_must_exist():
    with pytest.raises(HintError) as e:
        build(shield=[{"net": "SIG", "with": "NOPE"}])
    assert e.value.code == "HINT_SHIELD_INVALID" and e.value.ref == "nets.shield[0].with"
    ctx = make_ctx()
    terminal(ctx, "A1", "d", "SIG", 0, 0, 0)
    terminal(ctx, "A2", "d", "OTHER", 3, 0, 0)
    with pytest.raises(HintError) as e:
        GridRouter(ctx, RouterConfig(verbosity=0, net_rules={"shield": [{"net": "SIG", "with": "OTHER"}]}))
    assert e.value.code == "HINT_SHIELD_INVALID" and "ground or power" in str(e.value)


def test_duplicate_shield_net_rejected():
    with pytest.raises(HintError) as e:
        validate_shields([{"net": "A", "with": "B"}, {"net": "A", "with": "C"}])
    assert e.value.ref == "nets.shield[1].net"
