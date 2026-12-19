"""MIM bottom-plate keepout applies even to same-net routing metal."""
from pathlib import Path


def test_mim_reserves_metal4_around_the_entire_native_cell():
    from glayout import gf180
    from mg.pipeline import parse_netlist_with_pdk
    from mg.spice_parser import build_design_context
    from mg.placement_engine import place, PlacementConfig
    source = (Path(__file__).parent/'netlists/rc_filter.spice').read_text()
    ctx = build_design_context(parse_netlist_with_pdk(source, mode='analog'), gf180)
    place(ctx, gf180, PlacementConfig(verbosity=0))
    cap = next(n for n,d in ctx.devices.items() if d.kind=='cap')
    zones = [z for z in ctx.reserved_zones if z.owner==cap and z.kind=='mim_keepout']
    assert len(zones)==1
    assert zones[0].layers==['met4']
    assert zones[0].net is None
    assert zones[0].bbox.contains_box(ctx.device_bboxes[cap].inflate(1.2))
    assert any(ap.layer=='met3' for aps in ctx.net_to_access.values()
               for ap in aps if ap.instance==cap)


def test_router_rejects_met4_escape_into_mim_keepout_on_real_placement():
    from glayout import gf180
    from mg.pipeline import parse_netlist_with_pdk
    from mg.spice_parser import build_design_context
    from mg.placement_engine import place, PlacementConfig
    from mg.pdk_rules import get_rules
    from mg.design_context import BoundingBox
    from mg.router import GridRouter, RouterConfig
    source = (Path(__file__).parent/'netlists/rc_filter.spice').read_text()
    ctx = build_design_context(parse_netlist_with_pdk(source, mode='analog'), gf180)
    place(ctx, gf180, PlacementConfig(verbosity=0))
    ctx.rules = ctx.rules or get_rules(gf180)
    zone = next(z for z in ctx.reserved_zones if z.kind == 'mim_keepout')
    cx, cy = zone.bbox.center
    z = zone.bbox
    router = GridRouter(ctx, RouterConfig(verbosity=0))
    inside = BoundingBox(cx-1.0, cy-0.14, cx+1.0, cy+0.14)
    touching = BoundingBox(z.xmin-1.5, cy-0.14, z.xmin-0.05, cy+0.14)   # < spacing
    clear = BoundingBox(z.xmin-3.0, cy-0.14, z.xmin-1.5, cy+0.14)
    assert not router._metal_legal(inside, 'any', ['met4'])
    assert not router._metal_legal(touching, 'any', ['met4'])
    assert router._metal_legal(clear, 'any', ['met4'])


def test_native_mim_plate_passes_both_decks_with_its_contact_tab(tmp_path):
    from mg.passives import mim_cap
    from mg.drc import run_dual_drc
    component = mim_cap(5).copy()
    component.name = 'mim_plate_regression'
    path = tmp_path/'mim_plate_regression.gds'
    # Foundry database unit (the deck's DBU rule): the process-wide gdsfactory
    # precision is 5 nm once another test has activated the glayout gf180 PDK.
    from mg.utils import write_gds_foundry
    write_gds_foundry(component, path)
    result = run_dual_drc(str(path), cell_name=component.name,
                          workdir=str(tmp_path), verbosity=0)
    assert result.verdict == 'PASS', result.as_dict()
