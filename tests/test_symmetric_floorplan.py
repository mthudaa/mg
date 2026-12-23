"""The symmetric floorplan (mg.placement_engine._plan_symmetric).

Floorplanning is arithmetic on slot sizes, so it is tested without building
a single device: the reference netlists are parsed, every device is given a
slot size, and the resulting coordinates are checked against what a layout
engineer would insist on — mirror symmetry about one axis, matched devices
adjacent, shared devices on the axis, nothing overlapping.
"""
import os
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))
os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
os.environ.setdefault("PDK", "gf180mcuD")
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"],
                                              os.environ["PDK"]))

import fixtures  # noqa: E402
from mg.matching.symmetry import from_context  # noqa: E402
from mg.placement_engine import PlacementConfig, plan_floorplan  # noqa: E402

SYMMETRIC = ("ota_5t", "ota_bb", "strongarm", "cmp_2stage_clk", "vref_bgr_1v2")
PLAIN = ("inverter", "ring_osc_3", "rc_filter", "vref_1v2", "vref_cmos_1v2")


def _ctx(name):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    return build_design_context(parse_netlist_with_pdk(fixtures.load(name), mode="analog"), None)


def _sizes(ctx):
    """A slot per device: same model + geometry -> same size, as in a real run."""
    out = {}
    for name, d in ctx.devices.items():
        w = 4.0 + (d.width or 1.0) * 0.5 + (2.0 if d.kind == "pmos" else 0.0)
        h = 6.0 + (d.length or 1.0)
        out[name] = (round(w, 3), round(h, 3))
    return out


def _plan(name, **cfg_kw):
    ctx = _ctx(name)
    cfg = PlacementConfig(verbosity=0, **cfg_kw)
    sizes = _sizes(ctx)
    sym = from_context(ctx)
    return ctx, cfg, sizes, sym, plan_floorplan(ctx, sizes, cfg, symmetry=sym)


def _box(pl, sizes, d):
    p = pl[d]
    return (p.x, p.y, p.x + sizes[d][0], p.y + sizes[d][1])


class Symmetry(unittest.TestCase):

    def test_every_pair_is_mirrored_about_the_axis(self):
        # One axis for the whole circuit is what row_packing=False promises;
        # test_row_packing.py holds merged rows to an axis per pair.
        for name in SYMMETRIC:
            ctx, cfg, sizes, sym, pl = _plan(name, row_packing=False)
            self.assertEqual(ctx.metrics["floorplan"], "symmetric", name)
            for p in sym.pairs:
                a, b = _box(pl, sizes, p.left), _box(pl, sizes, p.right)
                self.assertAlmostEqual(a[2], -b[0], places=6, msg=f"{name} {p}")
                self.assertAlmostEqual(a[0], -b[2], places=6, msg=f"{name} {p}")
                self.assertAlmostEqual(a[1], b[1], places=6, msg=f"{name} {p}")
                self.assertLess(a[2], b[0] + 1e-9, f"{name} {p}: left is not left")

    def test_critical_pairs_are_adjacent_across_the_axis(self):
        for name in SYMMETRIC:
            ctx, cfg, sizes, sym, pl = _plan(name)
            for p in sym.pairs:
                if p.priority > 2:
                    continue
                a, b = _box(pl, sizes, p.left), _box(pl, sizes, p.right)
                gap = b[0] - a[2]
                wells = ctx.devices[p.left].kind == "pmos"
                want = max(cfg.intra_cluster_gap, cfg.nwell_spacing) if wells \
                    else cfg.intra_cluster_gap
                self.assertAlmostEqual(gap, want, places=6, msg=f"{name} {p}")
                # nothing else stands between a matched pair
                for other in pl:
                    if other in (p.left, p.right):
                        continue
                    o = _box(pl, sizes, other)
                    between = o[0] < b[0] and o[2] > a[2] and o[1] < a[3] and o[3] > a[1]
                    self.assertFalse(between, f"{name}: {other} sits inside {p}")

    def test_shared_devices_sit_on_the_axis(self):
        for name in ("ota_5t", "ota_bb", "strongarm"):
            _ctx_, _cfg, sizes, sym, pl = _plan(name)
            self.assertEqual(len(sym.on_axis), 1)
            a = _box(pl, sizes, sym.on_axis[0])
            self.assertAlmostEqual((a[0] + a[2]) / 2.0, 0.0, places=6, msg=name)

    def test_two_shared_devices_are_centred_together(self):
        _ctx_, _cfg, sizes, sym, pl = _plan("cmp_2stage_clk")
        boxes = [_box(pl, sizes, d) for d in sym.on_axis]
        self.assertEqual(len(boxes), 2)
        self.assertAlmostEqual(min(b[0] for b in boxes), -max(b[2] for b in boxes), places=6)
        self.assertEqual(len({b[1] for b in boxes}), 1)

    def test_tail_is_below_the_pair_it_feeds(self):
        _ctx_, _cfg, sizes, sym, pl = _plan("ota_5t")
        self.assertLess(pl["XM5"].y, pl["XM1"].y)
        self.assertLess(pl["XM1"].y, pl["XM3"].y)       # load above the input pair


class Legality(unittest.TestCase):

    def test_no_two_slots_overlap(self):
        for name in SYMMETRIC + PLAIN:
            _ctx_, _cfg, sizes, _sym, pl = _plan(name)
            names = sorted(pl)
            for i, a in enumerate(names):
                for b in names[i + 1:]:
                    x, y = _box(pl, sizes, a), _box(pl, sizes, b)
                    overlap = (x[0] < y[2] - 1e-9 and y[0] < x[2] - 1e-9 and
                               x[1] < y[3] - 1e-9 and y[1] < x[3] - 1e-9)
                    self.assertFalse(overlap, f"{name}: {a} overlaps {b}")

    def test_every_device_is_placed_exactly_once(self):
        for name in SYMMETRIC + PLAIN:
            ctx, _cfg, _sizes_, _sym, pl = _plan(name)
            self.assertEqual(sorted(pl), sorted(ctx.devices), name)

    def test_neighbouring_wells_keep_the_well_spacing(self):
        for name in SYMMETRIC:
            ctx, cfg, sizes, _sym, pl = _plan(name)
            pmos = [d for d in pl if ctx.devices[d].kind == "pmos"]
            for i, a in enumerate(pmos):
                for b in pmos[i + 1:]:
                    x, y = _box(pl, sizes, a), _box(pl, sizes, b)
                    if x[1] < y[3] and y[1] < x[3]:            # same band
                        gap = max(x[0], y[0]) - min(x[2], y[2])
                        self.assertGreaterEqual(gap + 1e-9, cfg.nwell_spacing,
                                                f"{name}: {a}/{b}")

    def test_pmos_stays_above_nmos(self):
        for name in SYMMETRIC:
            ctx, _cfg, _sizes_, _sym, pl = _plan(name)
            p = [pl[d].y for d in pl if ctx.devices[d].kind == "pmos"]
            n = [pl[d].y for d in pl if ctx.devices[d].kind == "nmos"]
            if p and n:
                self.assertGreater(min(p), max(n), name)

    def test_rows_are_numbered_top_down_without_gaps(self):
        _ctx_, _cfg, _sizes_, _sym, pl = _plan("strongarm")
        rows = sorted({p.row for p in pl.values()})
        self.assertEqual(rows, list(range(len(rows))))
        top = max(pl.values(), key=lambda p: p.y)
        self.assertEqual(top.row, 0)


class Fallbacks(unittest.TestCase):

    def test_designs_without_symmetry_are_placed_exactly_as_before(self):
        for name in PLAIN:
            ctx = _ctx(name)
            sizes = _sizes(ctx)
            new = plan_floorplan(ctx, sizes, PlacementConfig(verbosity=0),
                                 symmetry=from_context(ctx))
            # ring_osc_3 has identical stages, which the row floorplan tiles.
            self.assertEqual(ctx.metrics["floorplan"],
                             "rows+stage-tiles" if name == "ring_osc_3" else "rows", name)
            ctx2 = _ctx(name)
            old = plan_floorplan(ctx2, sizes, PlacementConfig(verbosity=0))
            self.assertEqual({d: (p.x, p.y, p.row) for d, p in new.items()},
                             {d: (p.x, p.y, p.row) for d, p in old.items()}, name)

    def test_switching_it_off_gives_the_row_floorplan(self):
        ctx, _cfg, sizes, sym, pl = _plan("strongarm", symmetric_floorplan=False)
        self.assertEqual(ctx.metrics["floorplan"], "rows")
        ctx2 = _ctx("strongarm")
        old = plan_floorplan(ctx2, sizes, PlacementConfig(verbosity=0))
        self.assertEqual({d: (p.x, p.y) for d, p in pl.items()},
                         {d: (p.x, p.y) for d, p in old.items()})

    def test_hints_take_the_floorplan_over(self):
        ctx = _ctx("ota_5t")
        cfg = PlacementConfig(verbosity=0, hints={"rows": {"XM5": 1}})
        plan_floorplan(ctx, _sizes(ctx), cfg, symmetry=from_context(ctx))
        self.assertNotEqual(ctx.metrics.get("floorplan"), "symmetric")

    def test_deterministic(self):
        for name in SYMMETRIC:
            a = _plan(name)[4]
            b = _plan(name)[4]
            self.assertEqual({d: (p.x, p.y, p.row) for d, p in a.items()},
                             {d: (p.x, p.y, p.row) for d, p in b.items()}, name)

    def test_wider_channels_keep_the_symmetry(self):
        # the routability loop widens channels and re-places; the result
        # must still be symmetric, or widening would trade matching for wire
        ctx, cfg, sizes, sym, pl = _plan("strongarm", channel_x=11.0, channel_y=20.0,
                                         row_packing=False)
        for p in sym.pairs:
            a, b = _box(pl, sizes, p.left), _box(pl, sizes, p.right)
            self.assertAlmostEqual(a[2], -b[0], places=6)
            self.assertAlmostEqual(a[1], b[1], places=6)


if __name__ == "__main__":
    unittest.main()
