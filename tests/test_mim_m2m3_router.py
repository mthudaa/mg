"""The router honours the M2/M3 MIM keep-out (MIM.1) on a real placement."""
from pathlib import Path

import pytest

ROOT = Path(__file__).parent


def _placed(name):
    from glayout import gf180
    from mg.pipeline import parse_netlist_with_pdk
    from mg.spice_parser import build_design_context
    from mg.placement_engine import place, PlacementConfig
    from mg.pdk_rules import get_rules
    path = ROOT / ("netlists_extra" if "m2m3" in name else "netlists") / f"{name}.spice"
    ctx = build_design_context(parse_netlist_with_pdk(path.read_text(), mode="analog"), gf180)
    place(ctx, gf180, PlacementConfig(verbosity=0))
    ctx.rules = ctx.rules or get_rules(gf180)
    return ctx


def _cap(ctx):
    return next(n for n, d in ctx.devices.items() if d.kind == "cap")


def test_m2m3_keepout_is_metal2_around_the_plate_and_blocks_every_net():
    from mg.passives import mim_keepout, A_MIM1_SPACE, A_VIRTUAL_PLATE, _A_PLATE_EXT
    ctx = _placed("rc_filter_m2m3")
    cap = _cap(ctx)
    zones = [z for z in ctx.reserved_zones if z.owner == cap and z.kind == "mim_keepout"]
    assert len(zones) == 1 and zones[0].layers == ["met2", "met4"] and zones[0].net is None
    bb = ctx.device_bboxes[cap]
    cx, cy = bb.center
    half = 2.5 + _A_PLATE_EXT
    z = zones[0].bbox
    # every point of Metal2 farther than the zone is >= MIM.1 from the virtual plate
    assert z.xmax - (cx + 2.5 + A_VIRTUAL_PLATE) >= A_MIM1_SPACE - 1e-9
    assert z.contains_box(type(bb)(cx - half, cy - half, cx + half, cy + half))


def test_router_rejects_metal2_near_the_plate_and_accepts_far_metal2():
    from mg.design_context import BoundingBox
    from mg.router import GridRouter, RouterConfig
    ctx = _placed("rc_filter_m2m3")
    zone = next(z for z in ctx.reserved_zones if z.kind == "mim_keepout")
    z, (cx, cy) = zone.bbox, zone.bbox.center
    router = GridRouter(ctx, RouterConfig(verbosity=0))
    inside = BoundingBox(cx - 1.0, cy - 0.14, cx + 1.0, cy + 0.14)
    touching = BoundingBox(z.xmax + 0.05, cy - 0.14, z.xmax + 1.5, cy + 0.14)
    clear = BoundingBox(z.xmax + 1.5, cy - 0.14, z.xmax + 3.0, cy + 0.14)
    assert not router._metal_legal(inside, "any", ["met2"])
    assert not router._metal_legal(touching, "any", ["met2"])
    assert router._metal_legal(clear, "any", ["met2"])
    # nothing beyond the zone is blocked
    assert router._metal_legal(BoundingBox(z.xmax + 1.5, cy + 5, z.xmax + 3.0, cy + 5.28), "any", ["met4"])


def test_metal4_and_via3_stay_off_the_fusetop_footprint():
    """Variant D (option B) reads any Metal4 touching FuseTop as a bottom plate: MIMTM.1 and
    MIMTM.10 on top of the expected MIMTM.3. The router keeps Metal4 and Via3 landings away."""
    from mg.design_context import BoundingBox
    from mg.router import GridRouter, RouterConfig
    ctx = _placed("rc_filter_m2m3")
    zone = next(z for z in ctx.reserved_zones if z.kind == "mim_keepout")
    assert "met4" in zone.layers
    cx, cy = zone.bbox.center
    router = GridRouter(ctx, RouterConfig(verbosity=0))
    wire = BoundingBox(cx - 1.0, cy - 0.14, cx + 1.0, cy + 0.14)           # over the plate
    pad = BoundingBox(cx - 0.3, cy - 0.3, cx + 0.3, cy + 0.3)              # a Via3 landing on it
    assert not router._metal_legal(wire, "any", ["met4"])
    assert not router._metal_legal(pad, "vctrl", ["met3", "met4"])         # Via3: Metal3 -> Metal4
    # also the owner's own net: the zone blocks every net
    cap = _cap(ctx)
    own = next(ap.net for aps in ctx.net_to_access.values() for ap in aps if ap.instance == cap)
    assert not router._metal_legal(pad, own, ["met3", "met4"])


def test_m4m5_keepout_is_unchanged_by_the_metal4_rule():
    from mg.passives import mim_keepout
    layers, box = mim_keepout("m4m5", (0, 0, 10, 10), 5.0)
    assert layers == ["met4"] and box == (-1.2, -1.2, 11.2, 11.2)


def test_terminals_inside_the_keepout_escape_on_metal3_not_metal2():
    from mg.router import GridRouter, RouterConfig
    ctx = _placed("rc_filter_m2m3")
    cap = _cap(ctx)
    router = GridRouter(ctx, RouterConfig(verbosity=0))
    aps = [ap for aps in ctx.net_to_access.values() for ap in aps if ap.instance == cap]
    assert aps and all(ap.layer == "met3" for ap in aps)
    assert {router._escape_layer(ap) for ap in aps} == {"met3"}


def test_m4m5_capacitor_keeps_its_metal4_keepout_and_metal2_escape():
    from mg.router import GridRouter, RouterConfig
    ctx = _placed("rc_filter")
    cap = _cap(ctx)
    zone = next(z for z in ctx.reserved_zones if z.owner == cap and z.kind == "mim_keepout")
    assert zone.layers == ["met4"]
    assert zone.bbox.contains_box(ctx.device_bboxes[cap].inflate(1.2))
    router = GridRouter(ctx, RouterConfig(verbosity=0))
    aps = [ap for aps in ctx.net_to_access.values() for ap in aps if ap.instance == cap]
    assert {router._escape_layer(ap) for ap in aps} == {"met2"}


def test_m2m3_is_refused_where_the_profile_has_no_layout_for_it():
    from types import SimpleNamespace as NS
    from mg.placement_engine import _cap_stack, UnsupportedDeviceError
    dev = NS(name="XC1", model="cap_mim_2f0_m2m3_noshield")
    no_layout = NS(profile=NS(device=lambda m: NS(layout=False)))
    with pytest.raises(UnsupportedDeviceError, match="m2m3"):
        _cap_stack(dev, no_layout)
    assert _cap_stack(dev, NS(profile=NS(device=lambda m: NS(layout=True)))) == "m2m3"
    assert _cap_stack(NS(name="XC1", model="cap_mim_2f0_m4m5_noshield"), no_layout) == "m4m5"
