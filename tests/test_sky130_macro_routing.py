"""sky130A: a via pad that grazes same-net metal must not leave a Z-shaped step.

``match_cascode_12mos`` passed every leg in the plain flow and failed as a
macro: the router's last escape leg (0.43 um wide, ending in a Metal2 -> Metal3
via pad) came to rest 0.08 um under the net's own gate/drain bus, whose end
sat 0.06 um inside the pad. The union of the two had a 0.06 x 0.08 um neck --
corner-to-corner 0.10 um against the 0.14 um minimum width (foundry m1.1).

The same-net notch pass only looked at gaps (shapes that do NOT overlap). The
step fill is profile-gated: sky130A turns it on in its routing policy, GF180
has no such key and keeps its geometry byte for byte.
"""
import math
from types import SimpleNamespace

import pytest

from mg import pdk_profile
from mg.design_context import BoundingBox, Obstacle, Segment, Via
from mg.router import RouterConfig, _same_net_notch_fills

SKY = pdk_profile.load("sky130A")
GF = pdk_profile.load("gf180mcuD")

# the real geometry (router frame, um): bus end x=8.585, pad 8.74 +- 0.215
BUS = BoundingBox(-8.585, 47.555, 8.585, 47.885)


def _rules(width=0.14, spacing=0.14):
    return SimpleNamespace(
        min_spacing=lambda layer: spacing, min_width=lambda layer: width,
        layer_tuple=lambda layer: (68, 20), layers_traversed=lambda lo, hi: [lo, hi],
        manufacturing_grid=lambda: 0.005)


def _ctx(extra_obstacles=(), net="O1"):
    return SimpleNamespace(
        rules=_rules(),
        obstacles=[Obstacle("met2", BUS, net=net), *extra_obstacles],
        segments=[Segment(net, "met2", 8.74, 46.59, 8.74, 47.42, 0.43)],
        vias=[Via(net, 8.74, 47.42, "met2", "met3", 0.43)])


def _cfg(on):
    return RouterConfig(verbosity=0, same_net_step_fill=on)


def _boxes(fills):
    return [(min(x for x, _ in p), min(y for _, y in p), max(x for x, _ in p), max(y for _, y in p))
            for p, _ in fills]


def _corner_distance(a, b):
    ox = min(a.xmax, b.xmax) - max(a.xmin, b.xmin)
    oy = min(a.ymax, b.ymax) - max(a.ymin, b.ymin)
    return math.hypot(ox, oy)


def test_the_unfilled_geometry_really_has_a_sub_width_neck():
    pad = Via("O1", 8.74, 47.42, "met2", "met3", 0.43).bbox()
    assert pad.overlaps(BUS)
    assert _corner_distance(pad, BUS) < 0.14       # 0.10 um: the deck's m1.1


def test_step_fill_squares_the_jog_on_the_same_net():
    fills = _boxes(_same_net_notch_fills(_ctx(), _cfg(True)))
    assert fills, "the pad/bus step was not filled"
    x0, y0, x1, y1 = fills[0]
    # the missing corner: bus end -> pad edge, pad top -> bus top
    assert (x0, y0, x1, y1) == pytest.approx((8.585, 47.635, 8.955, 47.885))
    assert x1 - x0 >= 0.14 and y1 - y0 >= 0.14     # the fill is itself legal metal


def test_step_fill_is_off_unless_the_profile_asks_for_it():
    assert not RouterConfig(verbosity=0).same_net_step_fill
    assert not _same_net_notch_fills(_ctx(), RouterConfig(verbosity=0))
    assert not _same_net_notch_fills(_ctx(), _cfg(False))


def _gap(box, ob):
    x0, y0, x1, y1 = box
    b = ob.bbox
    dx = max(x0 - b.xmax, b.xmin - x1, 0.0)
    dy = max(y0 - b.ymax, b.ymin - y1, 0.0)
    return math.hypot(dx, dy)


# the second way to square the step: a minimum-width block left of the leg
SECOND = (8.385, 47.415, 8.525, 47.555)
UPPER_RIGHT_FOREIGN = Obstacle("met2", BoundingBox(8.9, 47.7, 9.5, 47.8), net="OTHER")
LOWER_LEFT_FOREIGN = Obstacle("met2", BoundingBox(8.2, 47.3, 8.3, 47.5), net="OTHER")


def test_step_fill_never_touches_another_net():
    # the preferred corner would short OTHER: it is not drawn, the other way is
    fills = _boxes(_same_net_notch_fills(_ctx([UPPER_RIGHT_FOREIGN]), _cfg(True)))
    assert fills == [pytest.approx(SECOND)]
    assert _gap(fills[0], UPPER_RIGHT_FOREIGN) > 0


def test_step_fill_keeps_the_layer_spacing_to_another_net():
    near = Obstacle("met2", BoundingBox(9.0, 47.64, 9.5, 47.88), net="OTHER")   # 0.045 from the corner
    fills = _boxes(_same_net_notch_fills(_ctx([near]), _cfg(True)))
    assert fills == [pytest.approx(SECOND)]
    assert all(_gap(f, near) >= 0.14 for f in fills)
    far = Obstacle("met2", BoundingBox(9.2, 47.64, 9.7, 47.88), net="OTHER")    # 0.245 away
    assert _boxes(_same_net_notch_fills(_ctx([far]), _cfg(True)))[0] == pytest.approx((8.585, 47.635, 8.955, 47.885))


def test_step_is_left_alone_and_reported_when_no_legal_fill_exists(capsys):
    ctx = _ctx([UPPER_RIGHT_FOREIGN, LOWER_LEFT_FOREIGN])
    assert not _same_net_notch_fills(ctx, RouterConfig(verbosity=1, same_net_step_fill=True))
    assert "STEP_UNFILLED" in capsys.readouterr().out


def test_step_fill_does_not_open_a_gap_to_the_nets_own_other_metal():
    # same net, 0.05 um from the preferred corner: bridging it would leave a notch
    own = Obstacle("met2", BoundingBox(9.0, 47.64, 9.5, 47.88), net="O1")
    fills = _boxes(_same_net_notch_fills(_ctx([own]), _cfg(True)))
    for f in fills:
        assert not (0 < _gap(f, own) < 0.14)


def test_wide_overlap_or_aligned_edges_need_no_fill():
    # an ordinary overlap (>= min width on both axes) is not a step
    ctx = _ctx()
    ctx.vias = [Via("O1", 8.3, 47.42, "met2", "met3", 0.43)]
    ctx.segments = []
    assert not _same_net_notch_fills(ctx, _cfg(True))
    # staggered, but the overlap is wide enough on both axes (hypot 0.215 >= 0.14)
    ctx.vias = [Via("O1", 8.60, 47.42, "met2", "met3", 0.43)]
    assert not _same_net_notch_fills(ctx, _cfg(True))
    # pad flush with the bus end: no stagger, no step
    ctx.vias = [Via("O1", 8.37, 47.42, "met2", "met3", 0.43)]    # right edge 8.585
    assert not _same_net_notch_fills(ctx, _cfg(True))


def test_sky130_profile_enables_the_step_fill_and_gf180_does_not():
    assert RouterConfig.for_profile(SKY, verbosity=0).same_net_step_fill is True
    assert RouterConfig.for_profile(GF, verbosity=0).same_net_step_fill is False
    assert RouterConfig(verbosity=0).layer_policy() == RouterConfig.for_profile(GF, verbosity=0).layer_policy()
    assert "same_net_step_fill" in RouterConfig.for_profile(SKY, verbosity=0).layer_policy()
    assert "same_net_step_fill" not in RouterConfig.for_profile(GF, verbosity=0).layer_policy()


def test_the_policy_survives_a_round_trip_through_the_recorded_layer_policy():
    policy = RouterConfig.for_profile(SKY, verbosity=0).layer_policy()
    assert RouterConfig(verbosity=0, **policy).same_net_step_fill is True


# ── a cell owned by two parties belongs to neither ───────────────────
#
# vref_bgr_sky130 failed as a macro with TAIL and VSS merged. Cell
# (met2, ix=37, iy=98) of the router grid is the landing of XMC's drain (TAIL)
# at (2.1, 159.53). It lies inside the inflated body-ring metal of XMC (net VSS)
# AND inside XMC's net-less device-local reserved zone. ``OccupancyDB.block``
# kept only the LAST net-owner it was given, and a net-less block never cleared
# one, so the cell stayed "owned by VSS": the VSS wire was routed straight down
# x=2.1 over the TAIL escape pad (met2 0.43 um) -- one conductor, TAIL == VSS.

from mg.router import OccupancyDB, GridRouter

CELL = (37, 98)


def _occ(exclusive):
    return OccupancyDB(["met2", "met3"], exclusive_hard_owner=exclusive)


def test_net_less_zone_over_a_net_owned_obstacle_blocks_every_net():
    occ = _occ(True)
    occ.block("met2", CELL, "VSS")       # XMC body-ring metal, net VSS
    occ.block("met2", CELL, "")          # device-local reserved zone, no net
    assert occ.blocked_for("met2", CELL, "VSS")
    assert occ.blocked_for("met2", CELL, "TAIL")


def test_net_less_zone_blocks_every_net_whatever_the_load_order():
    occ = _occ(True)
    occ.block("met2", CELL, "")
    occ.block("met2", CELL, "VSS")
    assert occ.blocked_for("met2", CELL, "VSS")
    assert occ.blocked_for("met2", CELL, "TAIL")


def test_two_nets_obstacles_over_one_cell_block_both():
    occ = _occ(True)
    occ.block("met2", CELL, "VSS")
    occ.block("met2", CELL, "TAIL")
    assert occ.blocked_for("met2", CELL, "VSS")
    assert occ.blocked_for("met2", CELL, "TAIL")
    assert occ.blocked_for("met2", CELL, "VDD")


def test_one_nets_own_obstacles_still_let_that_net_through():
    occ = _occ(True)
    occ.block("met2", CELL, "VSS")
    occ.block("met2", CELL, "VSS")
    assert not occ.blocked_for("met2", CELL, "VSS")
    assert occ.blocked_for("met2", CELL, "TAIL")


def test_an_exact_access_landing_still_overrides_a_contested_cell():
    occ = _occ(True)
    occ.block("met2", CELL, "VSS")
    occ.block("met2", CELL, "")
    occ.allow("met2", CELL, "TAIL")      # _reserve_access_cells: exact check passed
    assert not occ.blocked_for("met2", CELL, "TAIL")
    assert occ.blocked_for("met2", CELL, "VSS")


def test_default_occupancy_keeps_the_last_owner_so_gf180_is_unchanged():
    occ = _occ(False)
    occ.block("met2", CELL, "VSS")
    occ.block("met2", CELL, "")
    assert not occ.blocked_for("met2", CELL, "VSS")      # historical behaviour
    assert occ.blocked_for("met2", CELL, "TAIL")
    assert OccupancyDB(["met2"]).exclusive_hard_owner is False


def test_sky130_profile_enables_exclusive_hard_owner_and_gf180_does_not():
    sky = RouterConfig.for_profile(SKY, verbosity=0)
    gf = RouterConfig.for_profile(GF, verbosity=0)
    assert sky.exclusive_hard_owner is True
    assert gf.exclusive_hard_owner is False
    assert "exclusive_hard_owner" in sky.layer_policy()
    assert "exclusive_hard_owner" not in gf.layer_policy()
    assert RouterConfig(verbosity=0, **sky.layer_policy()).exclusive_hard_owner is True
