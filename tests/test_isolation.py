"""Shared isolation islands for matched devices (mg.isolation).

The frame is only trustworthy if it is the *same* frame gLayout draws around
one isolated device, so that is what is tested: build gLayout's isolated NMOS,
build the frame around the equivalent plain NMOS, and compare the wells, the
ring and the ports number for number. No EDA tool runs here; the DRC, LVS and
extraction evidence for islands lives in the layout regression.
"""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
os.environ.setdefault("PDK", "gf180mcuD")
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"],
                                              os.environ["PDK"]))

try:
    import numpy as np
    import glayout
    from glayout import nmos
    HAVE_GLAYOUT = True
except Exception:                                   # pragma: no cover
    HAVE_GLAYOUT = False

from mg.isolation import can_share_island  # noqa: E402


def _dev(name, body="vss", kind="nmos"):
    return SimpleNamespace(name=name, kind=kind,
                           terminals={"drain": "d", "gate": "g", "source": "s", "body": body})


class Eligibility(unittest.TestCase):

    def test_same_bulk_nmos_can_share(self):
        self.assertIsNone(can_share_island([_dev("M1"), _dev("M2")]))

    def test_different_bulk_nets_cannot(self):
        # one p-well is one node: sharing would short vbb to vss
        why = can_share_island([_dev("M1", body="vbb"), _dev("M2", body="vss")])
        self.assertIn("different bulk nets", why)

    def test_pmos_is_not_dnw_isolated(self):
        self.assertIsNotNone(can_share_island([_dev("M1", kind="pmos"),
                                               _dev("M2", kind="pmos")]))

    def test_one_device_is_not_an_island(self):
        self.assertIsNotNone(can_share_island([_dev("M1")]))

    def test_missing_bulk_is_refused(self):
        a, b = _dev("M1"), _dev("M2")
        del a.terminals["body"], b.terminals["body"]
        self.assertIsNotNone(can_share_island([a, b]))


@unittest.skipUnless(HAVE_GLAYOUT, "glayout is not importable")
class FrameMatchesGLayout(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from mg.isolation import frame_inner_size, island_frame
        cls.pdk = glayout.gf180
        cls.pdk.activate()
        kw = dict(width=2, length=1, fingers=1, multipliers=1, with_tie=True, with_dummy=False)
        cls.plain = nmos(cls.pdk, with_substrate_tap=False, with_dnwell=False, **kw)
        cls.isolated = nmos(cls.pdk, with_substrate_tap=True, with_dnwell=True, **kw)
        bb = cls.plain.bbox
        cls.size = (float(bb[1][0] - bb[0][0]), float(bb[1][1] - bb[0][1]))
        cls.frame = island_frame(cls.pdk, frame_inner_size(cls.pdk, [cls.size], 1.0))
        cls.frame_inner_size = staticmethod(frame_inner_size)
        cls.island_frame = staticmethod(island_frame)

    def _extent(self, comp, glayer):
        polys = comp.get_polygons(by_spec=True).get(tuple(self.pdk.get_glayer(glayer)), [])
        self.assertTrue(polys, f"no {glayer} geometry")
        pts = np.concatenate(polys)
        return [round(float(v), 4) for v in (*pts.min(0), *pts.max(0))]

    def test_wells_are_identical_to_glayouts_isolated_device(self):
        for layer in ("pwell", "dnwell"):
            self.assertEqual(self._extent(self.frame, layer),
                             self._extent(self.isolated, layer), layer)

    def test_substrate_ring_is_identical(self):
        for layer in ("active_tap", "p+s/d", "met1", "met2"):
            self.assertEqual(self._extent(self.frame, layer),
                             self._extent(self.isolated, layer), layer)

    def test_overall_footprint_is_identical(self):
        self.assertTrue(np.allclose(self.frame.bbox, self.isolated.bbox, atol=1e-6))

    def test_guard_ring_ports_are_identical(self):
        for side in "NESW":
            name = f"guardring_{side}_top_met_{side}"
            self.assertIn(name, self.frame.ports)
            a, b = self.frame.ports[name], self.isolated.ports[name]
            self.assertTrue(np.allclose(a.center, b.center, atol=1e-6), name)
            self.assertEqual(tuple(a.layer), tuple(b.layer), name)
            self.assertAlmostEqual(float(a.width), float(b.width), places=6)

    def test_deep_nwell_encloses_pwell_by_the_rule(self):
        enc = float(self.pdk.get_grule("pwell", "dnwell")["min_enclosure"])
        pw, dn = self._extent(self.frame, "pwell"), self._extent(self.frame, "dnwell")
        for i in (0, 1):
            self.assertAlmostEqual(pw[i] - dn[i], enc, places=4)
            self.assertAlmostEqual(dn[i + 2] - pw[i + 2], enc, places=4)

    def test_pair_island_is_one_well_and_smaller_than_two(self):
        inner = self.frame_inner_size(self.pdk, [self.size, self.size], 1.0)
        pair = self.island_frame(self.pdk, inner)
        for layer in ("pwell", "dnwell"):
            polys = pair.get_polygons(by_spec=True)[tuple(self.pdk.get_glayer(layer))]
            self.assertEqual(len(polys), 1, layer)
        pair_w = float(pair.bbox[1][0] - pair.bbox[0][0])
        single_w = float(self.isolated.bbox[1][0] - self.isolated.bbox[0][0])
        self.assertLess(pair_w, 2 * single_w)
        # the inner rectangle holds both devices and the gap between them
        self.assertGreaterEqual(inner[0], 2 * self.size[0] + 1.0 - 1e-9)

    def test_inner_size_stays_on_the_centred_grid(self):
        grid2 = 2 * float(self.pdk.grid_size)
        for sizes, gap in (([(4.865, 7.095)], 1.0), ([(4.86, 7.09), (4.86, 7.09)], 1.005)):
            w, h = self.frame_inner_size(self.pdk, sizes, gap)
            for v in (w, h):
                self.assertAlmostEqual(round(v / grid2) * grid2, v, places=6)
            self.assertGreaterEqual(w + 1e-9, sum(s[0] for s in sizes) + gap * (len(sizes) - 1))


if __name__ == "__main__":
    unittest.main()
