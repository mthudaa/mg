"""Same-net slits the router leaves beside a cap pad (M4-only routing).

Two mechanisms were found in the native M4-only runs of the M2/M3 designs
(pll_lf: Metal3 spacing; vco_stage_c: Metal2 width), both in
``router._same_net_notch_fills``:

1. A via landing pad sitting a fraction of a micron from device metal of the
   same net is a slit that the pass never looked at: it paired route SEGMENTS
   with a net's other metal, but never a via pad with device metal.
2. When the facing overlap of two same-net shapes is shorter than the layer's
   minimum width, the fill that closes the slit is itself a sliver
   (0.16 x 0.02 um on Metal2 in vco_stage_c) and violates the width rule.
"""
from types import SimpleNamespace as NS

import pytest

from mg.design_context import BoundingBox, Obstacle, Segment, Via
from mg.router import RouterConfig, _same_net_notch_fills


def _ctx(segments=(), obstacles=(), vias=()):
    from glayout import gf180
    from mg.pdk_rules import get_rules
    return NS(rules=get_rules(gf180), segments=list(segments), obstacles=list(obstacles),
              vias=list(vias))


def _boxes(fills):
    out = []
    for pts, layer in fills:
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        out.append((min(xs), min(ys), max(xs), max(ys), layer))
    return out


def _union_gap_free(fills, slot):
    """Is the slot (xmin, ymin, xmax, ymax) covered by the fills?"""
    x0, y0, x1, y1 = slot
    return any(f[0] <= x0 + 1e-9 and f[2] >= x1 - 1e-9 and f[1] <= y0 + 1e-9 and f[3] >= y1 - 1e-9
               for f in _boxes(fills))


def test_via_pad_beside_device_metal_of_the_same_net_is_filled():
    # pll_lf: device pad ends at x=104.98, the router's Metal3->Metal4 via pad starts at
    # 105.11 (gap 0.13 < 0.28); a 0.28 wire crosses the middle of the slit
    pad = Obstacle(layer="met3", bbox=BoundingBox(103.38, 34.48, 104.98, 36.08), owner="XC2", net="vctrl")
    via = Via(net="vctrl", x=105.36, y=35.76, lower="met3", upper="met4", size=0.5)
    wire = Segment(net="vctrl", layer="met3", x1=104.49, y1=35.76, x2=129.72, y2=35.76, width=0.28)
    ctx = _ctx(segments=[wire], obstacles=[pad], vias=[via])
    fills = _same_net_notch_fills(ctx, RouterConfig(verbosity=0))
    assert _union_gap_free(fills, (104.98, 35.51, 105.11, 36.01)), _boxes(fills)


def test_fill_never_bridges_to_another_net():
    pad = Obstacle(layer="met3", bbox=BoundingBox(0, 0, 1.6, 1.6), owner="XC", net="a")
    via = Via(net="a", x=1.98, y=0.8, lower="met3", upper="met4", size=0.5)       # gap 0.13
    other = Obstacle(layer="met3", bbox=BoundingBox(1.7, 0.1, 1.9, 1.5), owner="XD", net="b")
    fills = _same_net_notch_fills(_ctx(obstacles=[pad, other], vias=[via]), RouterConfig(verbosity=0))
    for f in _boxes(fills):
        assert not (f[0] < 1.9 and f[2] > 1.7 and f[1] < 1.5 and f[3] > 0.1)


def test_fill_is_never_thinner_than_the_layer_minimum_width():
    # vco_stage_c: two Metal2 shapes of one net face each other across 0.16 um with only
    # 0.02 um of vertical overlap; a 0.16 x 0.02 fill would violate M2.1 (0.28 um)
    a = Obstacle(layer="met2", bbox=BoundingBox(30.965, 130.705, 34.455, 131.205), owner="XM1", net="vdd")
    seg = Segment(net="vdd", layer="met2", x1=34.895, y1=131.465, x2=35.765, y2=131.465, width=0.56)
    ctx = _ctx(segments=[seg], obstacles=[a])
    # the segment spans x 34.615..36.045, y 131.185..131.745
    fills = _same_net_notch_fills(ctx, RouterConfig(verbosity=0))
    assert fills, "the slit between the two shapes must still be closed"
    w = ctx.rules.min_width("met2")
    for x0, y0, x1, y1, _ in _boxes(fills):
        # the slit is open along y: that is the extent that sets the width of the bridge
        assert y1 - y0 >= w - 1e-9, (x0, y0, x1, y1)
    assert _union_gap_free(fills, (34.455, 131.185, 34.615, 131.205))
    for f in _boxes(fills):          # every vertex on the 5 nm manufacturing grid (an off-grid fill is OFFGRID)
        assert all(abs(v / 0.005 - round(v / 0.005)) < 1e-6 for v in f[:4]), f


def test_wide_overlap_fill_is_unchanged():
    a = Obstacle(layer="met2", bbox=BoundingBox(0, 0, 1, 1), owner="XM1", net="n")
    b = Obstacle(layer="met2", bbox=BoundingBox(1.1, 0, 2, 1), owner="XM2", net="n")
    seg = Segment(net="n", layer="met2", x1=1.5, y1=0.5, x2=1.6, y2=0.5, width=0.28)
    fills = _same_net_notch_fills(_ctx(segments=[seg], obstacles=[a, b]), RouterConfig(verbosity=0))
    assert fills == [] or all(f[3] - f[1] <= 1.0 + 1e-9 for f in _boxes(fills))


def test_corner_fill_keeps_spacing_to_other_nets():
    a = Obstacle(layer="met2", bbox=BoundingBox(30.965, 130.705, 34.455, 131.205), owner="XM1", net="vdd")
    seg = Segment(net="vdd", layer="met2", x1=34.895, y1=131.465, x2=35.765, y2=131.465, width=0.56)
    sp = _ctx().rules.min_spacing("met2")
    # another net 0.1 um above where the enlarged block would reach: it must not be crowded
    foe = Obstacle(layer="met2", bbox=BoundingBox(33.0, 131.4, 35.0, 131.9), owner="XM2", net="vss")
    ctx = _ctx(segments=[seg], obstacles=[a, foe])
    for x0, y0, x1, y1, _ in _boxes(_same_net_notch_fills(ctx, RouterConfig(verbosity=0))):
        gap_y = foe.bbox.ymin - y1
        assert not (x0 < foe.bbox.xmax and x1 > foe.bbox.xmin) or gap_y >= sp - 1e-9 or y1 <= foe.bbox.ymin - sp


def _klayout_metal2_rules(tmp_path, rects):
    """Violated Metal2 rules of the foundry deck for a handful of rectangles."""
    import gdstk
    import os
    import re
    import subprocess
    import sys
    from mg import config
    runner = config.pdk_config().path / "libs.tech/klayout/drc/run_drc.py"
    info = config.resolve_klayout()
    if not (runner.is_file() and info.ok):
        pytest.skip("foundry deck / KLayout not available")
    lib = gdstk.Library()
    cell = lib.new_cell("t")
    for r in rects:
        cell.add(gdstk.rectangle((r[0], r[1]), (r[2], r[3]), layer=36, datatype=0))
    d = tmp_path / "deck"
    d.mkdir(parents=True)
    lib.write_gds(str(d / "input.gds"))
    env = dict(os.environ, PATH=os.path.dirname(info.path) + os.pathsep + os.environ["PATH"])
    p = subprocess.run([sys.executable, str(runner), f"--path={d}/input.gds", "--variant=F", "--topcell=t",
                        f"--run_dir={d}", "--mp=1", "--thr=1", "--run_mode=flat", "--table=metal2"],
                       capture_output=True, text=True, env=env, timeout=120)
    text = p.stdout + p.stderr
    m = re.search(r"Violated rules are : (.*)", text)
    assert "run is clean" in text or m, text[-300:]
    return set() if "run is clean" in text else set(re.findall(r"'([^']+)'", m.group(1)))


def test_corner_fill_is_clean_in_the_foundry_deck(tmp_path):
    """The vco_stage_c geometry: without a fill M2.2a, with the old sliver M2.1, with the fix neither."""
    a = Obstacle(layer="met2", bbox=BoundingBox(30.965, 130.705, 34.455, 131.205), owner="XM1", net="vdd")
    seg = Segment(net="vdd", layer="met2", x1=34.895, y1=131.465, x2=35.765, y2=131.465, width=0.56)
    ctx = _ctx(segments=[seg], obstacles=[a])
    b = seg.bbox()
    base = [(a.bbox.xmin, a.bbox.ymin, a.bbox.xmax, a.bbox.ymax), (b.xmin, b.ymin, b.xmax, b.ymax)]
    fills = [(f[0], f[1], f[2], f[3]) for f in _boxes(_same_net_notch_fills(ctx, RouterConfig(verbosity=0)))]
    assert fills
    assert _klayout_metal2_rules(tmp_path / "a", base) == {"M2.2a"}
    assert _klayout_metal2_rules(tmp_path / "b", base + [(34.455, 131.185, 34.615, 131.205)]) == {"M2.1"}
    assert _klayout_metal2_rules(tmp_path / "c", base + fills) == set()


def test_pinhole_between_perpendicular_fills_is_closed():
    """ring3_c (M4/M5, M4-only routing): a via pad beside a strap and a bar leaves two slits that
    meet at a corner; the 0.05 x 0.05 um square between them was a closed hole (M3.2a)."""
    strap = Obstacle(layer="met3", bbox=BoundingBox(76.37, 32.875, 76.93, 48.225), owner="XC", net="n")
    bar = Obstacle(layer="met3", bbox=BoundingBox(76.37, 32.875, 77.8, 33.435), owner="XC", net="n")
    via = Via(net="n", x=77.28, y=33.785, lower="met3", upper="met4", size=0.6)
    fills = _same_net_notch_fills(_ctx(obstacles=[strap, bar], vias=[via]), RouterConfig(verbosity=0))
    assert _union_gap_free(fills, (76.93, 33.485, 76.98, 34.085))         # the vertical slit
    assert _union_gap_free(fills, (76.98, 33.435, 77.58, 33.485))         # the horizontal slit
    assert _union_gap_free(fills, (76.93, 33.435, 76.98, 33.485))         # the pinhole
