"""Tsumiki-style layout intent in the placement hints.

New hint keys (orient, symmetry, guard, align, row_pattern), the netlist-bound
guard (HINT_SPEC_OVERRIDE), strict PlacementConfig keys, and the single gate
that decides whether hints take the floorplan over.

Validation tests are static (a parsed netlist, no PDK). The few that draw
geometry run placement only (``spice_to_gds_ctx(place_only=True)``: no
routing, no EDA tool) on ota_5t and, when installed, on sky130A.
"""
import copy
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))
os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
os.environ.setdefault("PDK", "gf180mcuD")
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"],
                                              os.environ["PDK"]))
os.environ.setdefault("MG_KLAYOUT_THREADS", "1")

import fixtures  # noqa: E402
from mg.placement_engine import (  # noqa: E402
    FLOORPLAN_HINT_KEYS, HINT_KEYS, HintError, PlacementConfig, _apply_hint_groups,
    _hints_take_floorplan, _plan_arrays, _plan_with_hints, _validate_hints,
    plan_floorplan)

try:
    import glayout  # noqa: F401
    HAVE_GLAYOUT = True
except Exception:                                   # pragma: no cover
    HAVE_GLAYOUT = False

OTA = fixtures.load("ota_5t")
# the two input devices get two fingers each, so a finger-level pattern exists
OTA_NF2 = (OTA.replace("XM1 out1 inn tail vss nfet_03v3 L=1u W=2u nf=1",
                       "XM1 out1 inn tail vss nfet_03v3 L=1u W=4u nf=2")
           .replace("XM2 out inp tail vss nfet_03v3 L=1u W=2u nf=1",
                    "XM2 out inp tail vss nfet_03v3 L=1u W=4u nf=2"))
# two NMOS on different bulk nets
TWO_BULKS = """.lib "{lib}" typical
.subckt bulks vdd vss inp inm out b2
XM1 out inp tail vss nfet_03v3 L=1u W=2u nf=1
XM2 out inm tail b2 nfet_03v3 L=1u W=2u nf=1
XM3 out out vdd vdd pfet_03v3 L=1u W=4u nf=1
.ends
""".format(lib=fixtures.pdk_lib())
MIRROR = """.lib "{lib}" typical
.subckt mir vdd vss iref iout
XM1 iref iref vss vss nfet_03v3 L=1u W=2u nf=2
XM2 iout iref vss vss nfet_03v3 L=1u W=4u nf=4
XM3 iout iout vdd vdd pfet_03v3 L=1u W=2u nf=1
.ends
""".format(lib=fixtures.pdk_lib())


def _ctx(netlist):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    return build_design_context(parse_netlist_with_pdk(netlist, mode="analog"), None)


def _reject(test, netlist, hints, code, ref=None, contains=None):
    """The hints must be refused with HintError ``code`` (and ``ref``)."""
    ctx = _ctx(netlist)
    cfg = PlacementConfig(verbosity=0, hints=hints)
    with test.assertRaises(HintError) as cm:
        _apply_hint_groups(ctx, cfg)
    e = cm.exception
    test.assertIsInstance(e, ValueError)
    test.assertEqual(e.code, code)
    test.assertTrue(str(e).startswith(code + ":"), str(e))
    if ref is not None:
        test.assertEqual(e.ref, ref)
    if contains:
        test.assertIn(contains, str(e))
    return e


def _place_only(text, hints, pdk="gf180mcuD", **cfg_kw):
    """Run devices + placement only; returns the DesignContext."""
    from mg import pdk_profile
    from mg.pipeline import spice_to_gds_ctx
    cfg = PlacementConfig(verbosity=0, hints=hints, **cfg_kw)
    with pdk_profile.resolve(pdk).env():
        return spice_to_gds_ctx(text, pdk=pdk, placement_config=cfg, verbosity=0,
                                place_only=True)["context"]


def _slots(ctx):
    return {k: (round(p.x, 4), round(p.y, 4), p.orientation, p.row)
            for k, p in ctx.placements.items()}


def _sky130_installed():
    try:
        from mg import pdk_profile
        return pdk_profile.resolve("sky130A").installed()
    except Exception:                               # pragma: no cover
        return False


def _wrap_fixture():
    """A planning fixture with no geometry: one PMOS over four NMOS."""
    from test_placement_hints_wrap import _fixture
    return _fixture()


# ── the gate ────────────────────────────────────────────────────────────

class Gating(unittest.TestCase):

    def test_truth_table(self):
        for h, want in [
            ({}, False), (None, False),
            ({"symmetry": {"pairs": [["A", "B"]]}}, False),
            ({"orient": {"A": "MX"}}, False),
            ({"guard": [{"devices": ["A"], "kind": "nfet"}]}, False),
            ({"nets": {}, "power": {}}, False),
            ({"symmetry": {}, "orient": {}, "guard": [], "nets": {}, "power": {}}, False),
        ] + [({k: {}}, True) for k in FLOORPLAN_HINT_KEYS] + [
            ({"orient": {"A": "MX"}, "rows": {"A": 1}}, True),
            ({"guard": [], "align": []}, True),
        ]:
            self.assertIs(_hints_take_floorplan(h), want, h)

    def test_every_hint_key_is_classified(self):
        intent = {"orient", "symmetry", "guard", "nets", "power", "interactive"}
        self.assertEqual(set(HINT_KEYS), set(FLOORPLAN_HINT_KEYS) | intent)

    def test_intent_hints_keep_automatic_arrays(self):
        ctx = _ctx(MIRROR)
        cfg = PlacementConfig(verbosity=0, hints={"orient": {"XM3": "MY"}})
        self.assertEqual(list(_plan_arrays(ctx, cfg, None)), ["ARRAY_XM1_XM2"])

    def test_floorplan_hints_switch_them_off(self):
        ctx = _ctx(MIRROR)
        for h in ({"rows": {"XM1": 1}}, {"wrap": {"1": 1}},
                  {"align": [{"devices": ["XM3"], "ref": "XM1", "side": "above"}]}):
            cfg = PlacementConfig(verbosity=0, hints=h)
            self.assertEqual(_plan_arrays(ctx, cfg, None), {}, h)


# ── back-compat ─────────────────────────────────────────────────────────

class LegacyHintsUnchanged(unittest.TestCase):
    """Hint files written before the new keys behave as they always did.

    The golden slots below were produced by the planner before the new keys
    existed (same fixture, same hints)."""

    def test_legacy_floorplan_is_unchanged(self):
        ctx, sizes = _wrap_fixture()
        cfg = PlacementConfig(verbosity=0, hints={
            "rows": {"XN1": 1}, "order": {"2": ["XN4", "XN3", "XN2"]}})
        pl = plan_floorplan(ctx, sizes, cfg)
        got = {k: (round(p.x, 3), round(p.y, 3), p.row) for k, p in pl.items()}
        self.assertEqual(got, {"XN4": (-12.0, 0.0, 2), "XN3": (-3.0, 0.0, 2),
                               "XN2": (6.0, 0.0, 2), "XN1": (-3.0, 10.0, 1),
                               "XP": (-3.0, 20.0, 0)})
        self.assertEqual(ctx.metrics["hint_overlaps"], [])

    def test_legacy_fixed_and_array_are_unchanged(self):
        ctx, sizes = _wrap_fixture()
        cfg = PlacementConfig(verbosity=0, hints={
            "fixed": {"XN2": {"x": 3, "y": 1}},
            "array": [{"devices": ["XN3", "XN4"], "cols": 2}]})
        pl = plan_floorplan(ctx, sizes, cfg)
        got = {k: (round(p.x, 3), round(p.y, 3), p.row) for k, p in pl.items()}
        self.assertEqual(got, {"XN1": (-15.5, 0.0, 2), "XN2": (3.0, 1.0, 2),
                               "XN3": (2.5, 0.0, 2), "XN4": (9.5, 0.0, 2),
                               "XP": (-3.0, 10.0, 0)})
        self.assertEqual(ctx.metrics["hint_overlaps"], [["XN2", "XN3"]])

    def test_wrap_gate_unchanged(self):
        ctx, sizes = _wrap_fixture()
        cfg = PlacementConfig(verbosity=0, hints={
            "order": {"2": ["XN1", "XN2", "XN3", "XN4"]}, "wrap": {"2": 2}})
        pl = plan_floorplan(ctx, sizes, cfg)
        self.assertEqual(pl["XN1"].y, pl["XN2"].y)
        self.assertGreater(pl["XN1"].y, pl["XN3"].y)

    @unittest.skipUnless(HAVE_GLAYOUT, "gLayout needed")
    def test_place_with_legacy_keys_keeps_automatic_features_off(self):
        h = {"rows": {"XM5": 1}}
        ctx = _place_only(OTA, copy.deepcopy(h))
        self.assertNotEqual(ctx.metrics.get("floorplan"), "symmetric")
        self.assertEqual(ctx.metrics["matched_arrays"], {})
        self.assertEqual(ctx.islands, {})
        # reserved routing sections are passed through without a trace
        with_reserved = _place_only(OTA, {**h, "nets": {"vb": {}}, "power": {}})
        self.assertEqual(_slots(ctx), _slots(with_reserved))


# ── HINT_SPEC_OVERRIDE ──────────────────────────────────────────────────

class SpecOverride(unittest.TestCase):

    def test_nested_override_is_refused_with_its_path(self):
        for hints, ref in [
            ({"array": [{"devices": ["XM1", "XM2"], "w": 4}]}, "array[0].w"),
            ({"row_pattern": [{"row": 1, "pattern": ["XM1", "XM2"], "nf": 2}]},
             "row_pattern[0].nf"),
            ({"guard": [{"devices": ["XM1"], "kind": "nfet", "model": "x"}]}, "guard[0].model"),
            ({"groups": [{"devices": ["XM1", "XM2"], "nets": ["a"]}]}, "groups[0].nets"),
            ({"fixed": {"XM1": {"x": 0, "y": 0, "l": 1}}}, "fixed.XM1.l"),
            ({"symmetry": {"pairs": [["XM1", "XM2"]], "terminals": {}}}, "symmetry.terminals"),
            ({"width_um": 3}, "width_um"),
        ]:
            e = _reject(self, OTA, hints, "HINT_SPEC_OVERRIDE", ref)
            self.assertIn("sizing and connectivity come from the netlist", str(e))
            self.assertIn(f"remove '{ref.split('.')[-1]}' at {ref}", str(e))

    def test_reserved_top_level_sections_are_accepted_untouched(self):
        h = {"nets": {"out": {"width": 2, "net": "x", "w": 1}}, "power": {"vdd": {"m": 2}}}
        before = copy.deepcopy(h)
        self.assertEqual(_validate_hints(h), {})
        self.assertEqual(h, before)

    def test_device_names_are_not_mistaken_for_spec_keys(self):
        # a device called "m" or "l" is a legal key of a device-keyed map
        self.assertEqual(_validate_hints({"rows": {"m": 1, "l": 2}}), {})


# ── PlacementConfig strictness ──────────────────────────────────────────

class ConfigStrictness(unittest.TestCase):

    def test_unknown_key_raises_with_the_allowed_list(self):
        with self.assertRaises(ValueError) as cm:
            PlacementConfig(verbosity=0, channel_xx=3.0)
        msg = str(cm.exception)
        self.assertIn("unknown placement option(s) ['channel_xx']", msg)
        self.assertIn("allowed:", msg)
        self.assertIn("channel_x", msg)

    def test_known_keys_and_hints_still_work(self):
        cfg = PlacementConfig(verbosity=0, channel_x=4.0, hints={"rows": {"A": 1}})
        self.assertEqual(cfg.channel_x, 4.0)
        self.assertEqual(cfg.hints, {"rows": {"A": 1}})

    def test_every_constructor_key_is_allowed(self):
        import inspect
        import re
        src = inspect.getsource(PlacementConfig.__init__)
        for key in set(re.findall(r'kw\.get\("(\w+)"', src)):
            self.assertIn(key, PlacementConfig.ALLOWED_KEYS, key)

    def test_removed_legacy_flag_is_still_accepted(self):
        PlacementConfig(verbosity=0, shared_pfet_nwell=True)


# ── orient ──────────────────────────────────────────────────────────────

class Orient(unittest.TestCase):

    def test_unknown_orientation_is_refused(self):
        _reject(self, OTA, {"orient": {"XM1": "R90"}}, "HINT_INVALID", "orient.XM1",
                contains="R90")

    def test_unknown_device_is_refused(self):
        _reject(self, OTA, {"orient": {"XM9": "MX"}}, "HINT_INVALID", "orient.XM9")

    @unittest.skipUnless(HAVE_GLAYOUT, "gLayout needed")
    def test_a_member_of_a_shared_island_cannot_be_turned_alone(self):
        # Explicit deep n-well isolation puts XM1/XM2 in one shared island
        with self.assertRaises(HintError) as cm:
            _place_only(OTA, {"orient": {"XM2": "MX"}}, with_dnwell=True)
        self.assertEqual(cm.exception.code, "HINT_ORIENT_UNSUPPORTED")
        self.assertEqual(cm.exception.ref, "orient.XM2")

    @unittest.skipUnless(HAVE_GLAYOUT, "gLayout needed")
    def test_orientation_reaches_geometry_and_access_points(self):
        base = _place_only(OTA, {})
        ctx = _place_only(OTA, {"orient": {"XM4": "MY", "XM5": "MX", "XM3": "R180"}})
        self.assertEqual(ctx.placements["XM4"].orientation, "MY")
        self.assertEqual(ctx.placements["XM5"].orientation, "MX")
        self.assertEqual(ctx.placements["XM3"].orientation, "R180")
        self.assertEqual(ctx.placements["XM1"].orientation, "R0")

        def rel(c, dev, term, axis):
            bb = c.device_bboxes[dev]
            aps = [a for aps in c.net_to_access.values() for a in aps
                   if a.instance == dev and a.terminal == term]
            self.assertTrue(aps, (dev, term))
            mid = (bb.xmin + bb.xmax) / 2 if axis == 0 else (bb.ymin + bb.ymax) / 2
            return sum((a.x if axis == 0 else a.y) - mid for a in aps) / len(aps)

        # a left/right mirror swaps source and drain sides of the diffusion
        for term in ("source", "drain"):
            b, o = rel(base, "XM4", term, 0), rel(ctx, "XM4", term, 0)
            if abs(b) > 0.05:
                self.assertLess(b * o, 0, f"XM4 {term} did not mirror: {b} -> {o}")
        # a top/bottom mirror moves the gate contact to the other side
        b, o = rel(base, "XM5", "gate", 1), rel(ctx, "XM5", "gate", 1)
        self.assertLess(b * o, 0, f"XM5 gate did not flip: {b} -> {o}")
        # size is unchanged: the instance is turned, not redrawn
        for dev in ("XM3", "XM4", "XM5"):
            self.assertAlmostEqual(base.device_bboxes[dev].width,
                                   ctx.device_bboxes[dev].width, places=2)
            self.assertAlmostEqual(base.device_bboxes[dev].height,
                                   ctx.device_bboxes[dev].height, places=2)


# ── symmetry ────────────────────────────────────────────────────────────

class Symmetry(unittest.TestCase):

    def _plan(self, pairs, selfs=()):
        from mg.matching.symmetry import from_context, merge_declared
        ctx = _ctx(OTA)
        ex = from_context(ctx)
        return ex, merge_declared(ex, ctx.devices, pairs, list(selfs),
                                  set(ctx.power_nets) | set(ctx.ground_nets))

    def test_declared_pair_replaces_extracted_and_untouched_pairs_are_kept(self):
        ex, merged = self._plan([("XM1", "XM5")])
        extracted = {frozenset(p) for p in ex.pairs}
        self.assertIn(frozenset(("XM1", "XM2")), extracted)
        pairs = {frozenset(p): p.origin for p in merged.pairs}
        self.assertEqual(pairs[frozenset(("XM1", "XM5"))], "declared")
        self.assertNotIn(frozenset(("XM1", "XM2")), pairs)        # conflict: declared wins
        self.assertIn(frozenset(("XM3", "XM4")), pairs)           # not mentioned: kept
        self.assertTrue(any("XM1/XM2" in n for n in merged.notes))
        self.assertNotIn("XM5", merged.on_axis)

    def test_self_device_leaves_the_pairs_and_joins_the_axis(self):
        _, merged = self._plan([], ["XM3"])
        self.assertIn("XM3", merged.on_axis)
        self.assertNotIn("XM3", merged.paired_devices())
        self.assertNotIn("XM4", merged.paired_devices())          # its pair went with it
        self.assertIn(frozenset(("XM1", "XM2")), {frozenset(p) for p in merged.pairs})

    def test_declared_symmetry_priority_is_matching_critical(self):
        _, merged = self._plan([("XM1", "XM5")])
        p = next(p for p in merged.pairs if p.origin == "declared")
        self.assertLessEqual(p.priority, 2)

    def test_failures(self):
        _reject(self, OTA, {"symmetry": {"pairs": [["XM1", "XM2"], ["XM2", "XM5"]]}},
                "HINT_SYMMETRY_INVALID", "symmetry.pairs[1]", contains="two symmetry entries")
        _reject(self, OTA, {"symmetry": {"pairs": [["XM1", "XM3"]]}},
                "HINT_SYMMETRY_INVALID", "symmetry.pairs[0]", contains="not the same kind")
        _reject(self, OTA, {"symmetry": {"pairs": [["XM1", "XM9"]]}},
                "HINT_SYMMETRY_INVALID", "symmetry.pairs[0]")
        _reject(self, OTA, {"symmetry": {"pairs": [["XM1", "XM2"]], "self": ["XM1"]}},
                "HINT_SYMMETRY_INVALID", "symmetry.self[0]")
        _reject(self, OTA, {"symmetry": {"axis": "x", "pairs": [["XM1", "XM2"]]}},
                "HINT_SYMMETRY_INVALID", "symmetry.axis", contains="not implemented")
        _reject(self, OTA, {"symmetry": {"axis": "z"}}, "HINT_SYMMETRY_INVALID",
                "symmetry.axis")
        _reject(self, OTA, {"symmetry": {"pairs": [["XM1"]]}}, "HINT_SYMMETRY_INVALID",
                "symmetry.pairs[0]")


# ── guard ───────────────────────────────────────────────────────────────

class Guard(unittest.TestCase):

    def test_failures(self):
        e = _reject(self, TWO_BULKS, {"guard": [{"devices": ["XM1", "XM2"], "kind": "nfet"}]},
                    "HINT_GUARD_BULK", "guard[0].devices")
        self.assertIn("vss", str(e))
        self.assertIn("b2", str(e))
        _reject(self, OTA, {"guard": [{"devices": ["XM3", "XM4"], "kind": "nfet"}]},
                "HINT_GUARD_KIND", "guard[0].kind")
        _reject(self, OTA, {"guard": [{"devices": ["XM3"], "kind": "fet"}]},
                "HINT_INVALID", "guard[0].kind")
        _reject(self, OTA, {"guard": [{"devices": ["XM3"], "kind": "pfet", "margin": -1}]},
                "HINT_INVALID", "guard[0].margin")
        _reject(self, OTA, {"guard": [{"devices": ["XM3"], "kind": "pfet"},
                                      {"devices": ["XM3", "XM4"], "kind": "pfet"}]},
                "HINT_INVALID", "guard[1].devices", contains="already in guard[0]")

    @unittest.skipUnless(HAVE_GLAYOUT, "gLayout needed")
    def test_one_ring_around_the_group_tied_to_the_bulk_net(self):
        ctx = _place_only(OTA, {"guard": [{"devices": ["XM3", "XM4"], "kind": "pfet"}],
                                "symmetry": {"pairs": [["XM3", "XM4"]]},
                                "orient": {"XM4": "MY"}})
        ring = ctx.guard_rings["HGUARD_1"]
        self.assertEqual(ring["net"], "vdd")
        for d in ("XM3", "XM4"):
            self.assertTrue(ring["bbox"].contains_box(ctx.device_bboxes[d]), d)
        for d in ("XM1", "XM2", "XM5"):
            self.assertFalse(ring["bbox"].overlaps(ctx.device_bboxes[d]), d)
        aps = ctx.access_points("HGUARD_1", "body")
        self.assertGreaterEqual(len(aps), 1)
        self.assertTrue(all(a.net == "vdd" for a in aps))
        info = ctx.metrics["guard_rings"][0]
        self.assertGreater(info["margin_um"], 0)
        self.assertEqual(ctx.metrics["placement_hints"], ["guard", "orient", "symmetry"])
        # intent hints leave the automatic symmetric floorplan on, declared pair included
        self.assertEqual(ctx.metrics["floorplan"], "symmetric")
        self.assertIn(["XM3", "XM4", "declared"], ctx.metrics["symmetry_plan"]["pairs"])
        # the ring is part of the design extent
        self.assertTrue(ctx.design_bbox().contains_box(ring["bbox"]))

    @unittest.skipUnless(HAVE_GLAYOUT and _sky130_installed(), "sky130A needed")
    def test_sky130_margin_is_clamped_to_the_pdk_and_orient_works(self):
        text = (REPO / "tests/netlists/sky130/inverter.spice").read_text()
        ctx = _place_only(text, {"orient": {"XM1n": "MX", "XM1p": "MY"},
                                 "guard": [{"devices": ["XM1p"], "kind": "pfet",
                                            "margin": 0.01, "width": 0.01}]},
                          pdk="sky130A")
        info = ctx.metrics["guard_rings"][0]
        self.assertGreater(info["margin_um"], 0.1)          # 0.01 um was clamped up
        self.assertEqual(ctx.placements["XM1n"].orientation, "MX")
        self.assertEqual(ctx.placements["XM1p"].orientation, "MY")
        self.assertEqual(ctx.guard_rings["HGUARD_1"]["net"], "VDD")


# ── align ───────────────────────────────────────────────────────────────

class Align(unittest.TestCase):

    ORDER = {"2": ["XN1", "XN2", "XN3", "XN4"]}

    def _plan(self, align):
        ctx, sizes = _wrap_fixture()
        cfg = PlacementConfig(verbosity=0, hints={"order": self.ORDER, "align": align})
        return _plan_with_hints(ctx, sizes, cfg), sizes, ctx

    def test_block_moves_rigidly_below_the_reference(self):
        pl, sizes, _ = self._plan([{"devices": ["XN3", "XN4"], "ref": "XP",
                                    "side": "below", "gap": 2.0, "align": "center"}])
        w, h = sizes["XP"]
        top = max(pl[d].y + sizes[d][1] for d in ("XN3", "XN4"))
        self.assertAlmostEqual(top, pl["XP"].y - 2.0)
        mid = (min(pl[d].x for d in ("XN3", "XN4"))
               + max(pl[d].x + sizes[d][0] for d in ("XN3", "XN4"))) / 2
        self.assertAlmostEqual(mid, pl["XP"].x + w / 2)
        self.assertEqual(pl["XN3"].y, pl["XN4"].y)          # rigid: same row offset
        self.assertAlmostEqual(pl["XN4"].x - pl["XN3"].x,
                               sizes["XN3"][0] + 3.0)       # and the same spacing (channel_x)

    def test_edges_and_sides(self):
        pl, sizes, _ = self._plan([{"devices": ["XN1"], "ref": "XN4", "side": "right",
                                    "gap": 3.0, "align": "max"}])
        self.assertAlmostEqual(pl["XN1"].x, pl["XN4"].x + sizes["XN4"][0] + 3.0)
        self.assertAlmostEqual(pl["XN1"].y + sizes["XN1"][1], pl["XN4"].y + sizes["XN4"][1])
        pl, sizes, _ = self._plan([{"devices": ["XN2"], "ref": "XP", "side": "above"}])
        self.assertAlmostEqual(pl["XN2"].y, pl["XP"].y + sizes["XP"][1] + 6.0)  # channel_y
        self.assertAlmostEqual(pl["XN2"].x, pl["XP"].x)                          # min edge

    def test_a_group_can_be_the_block_or_the_reference(self):
        ctx, sizes = _wrap_fixture()
        cfg = PlacementConfig(verbosity=0, hints={
            "order": self.ORDER,
            "groups": [{"name": "pair", "kind": "generic", "devices": ["XN1", "XN2"]}],
            "align": [{"group": "pair", "ref": "XP", "side": "left", "gap": 1.0}]})
        pl = _plan_with_hints(ctx, sizes, cfg)
        right = max(pl[d].x + sizes[d][0] for d in ("XN1", "XN2"))
        self.assertAlmostEqual(right, pl["XP"].x - 1.0)

    def test_overlaps_are_reported_like_fixed_ones(self):
        pl, sizes, ctx = self._plan([{"devices": ["XN4"], "ref": "XN3", "side": "left",
                                      "gap": 0.0}])
        self.assertTrue(ctx.metrics["hint_overlaps"])
        self.assertIn(["XN2", "XN4"], [sorted(p) for p in ctx.metrics["hint_overlaps"]])

    def test_failures(self):
        _reject(self, OTA, {"align": [
            {"devices": ["XM1"], "ref": "XM2", "side": "left"},
            {"devices": ["XM2"], "ref": "XM1", "side": "right"}]},
                "HINT_ALIGN_CONFLICT", "align[0].ref", contains="cycle")
        _reject(self, OTA, {"align": [{"devices": ["XM1"], "ref": "XM1", "side": "left"}]},
                "HINT_ALIGN_CONFLICT", "align[0].ref", contains="itself")
        _reject(self, OTA, {"align": [
            {"devices": ["XM1"], "ref": "XM2", "side": "left"},
            {"devices": ["XM1", "XM3"], "ref": "XM4", "side": "left"}]},
                "HINT_ALIGN_CONFLICT", "align[1]", contains="moved by both")
        _reject(self, OTA, {"align": [{"devices": ["XM1"], "ref": "XM2", "side": "diagonal"}]},
                "HINT_INVALID", "align[0].side")
        _reject(self, OTA, {"align": [{"group": "nope", "ref": "XM2", "side": "left"}]},
                "HINT_INVALID", "align[0].group")
        _reject(self, OTA, {"align": [{"devices": ["XM1"], "ref": "XM9", "side": "left"}]},
                "HINT_INVALID", "align[0].ref")
        _reject(self, OTA, {"align": [{"devices": ["XM1"], "group": "g", "ref": "XM2",
                                       "side": "left"}]}, "HINT_INVALID", "align[0]")


# ── row_pattern ─────────────────────────────────────────────────────────

class RowPattern(unittest.TestCase):

    GOOD = {"row_pattern": [{"row": 1, "pattern": ["XM1", "XM2", "XM2", "XM1"],
                             "dummies": True}]}

    def test_valid_pattern_passes_validation(self):
        ctx = _ctx(OTA_NF2)
        _apply_hint_groups(ctx, PlacementConfig(verbosity=0, hints=copy.deepcopy(self.GOOD)))
        self.assertIn(["XM1", "XM2"], [sorted(g.devices) for g in ctx.matching_groups.values()])

    def test_failures(self):
        e = _reject(self, OTA_NF2,
                    {"row_pattern": [{"row": 1, "pattern": ["XM1", "XM2"]}]},
                    "HINT_PATTERN_INVALID", "row_pattern[0].pattern")
        self.assertIn("XM1 has 2 fingers in the netlist but appears 1 times in the pattern",
                      str(e))
        _reject(self, OTA_NF2, {"row_pattern": [{"row": 1, "pattern": ["XM1", "XM2", "XM2"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].pattern",
                contains="XM1 has 2 fingers in the netlist but appears 1 times")
        _reject(self, OTA_NF2, {"row_pattern": [
            {"row": 1, "pattern": ["XM1", "XM2", "XM2", "XM5", "XM1", "XM5"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].pattern", contains="exactly two")
        _reject(self, OTA_NF2, {"row_pattern": [
            {"row": 1, "pattern": ["XM1", "XM3", "XM3", "XM1"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].pattern", contains="cannot share")
        _reject(self, OTA_NF2, {"row_pattern": [
            {"row": 1, "pattern": ["XM1", "XM9", "XM9", "XM1"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].pattern")
        _reject(self, OTA_NF2, {"rows": {"XM1": 2}, "row_pattern": [
            {"row": 1, "pattern": ["XM1", "XM2", "XM2", "XM1"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].row")
        _reject(self, OTA_NF2, {"fixed": {"XM1": {"x": 0, "y": 0}}, "row_pattern": [
            {"row": 1, "pattern": ["XM1", "XM2", "XM2", "XM1"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].pattern", contains="fixed")
        _reject(self, OTA_NF2, {"row_pattern": [{"row": "1", "pattern": ["XM1", "XM2"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].row")

    def test_multiplier_counts_as_fingers(self):
        text = OTA.replace("XM1 out1 inn tail vss nfet_03v3 L=1u W=2u nf=1",
                           "XM1 out1 inn tail vss nfet_03v3 L=1u W=4u nf=2 m=2") \
                  .replace("XM2 out inp tail vss nfet_03v3 L=1u W=2u nf=1",
                           "XM2 out inp tail vss nfet_03v3 L=1u W=4u nf=2 m=2")
        _reject(self, text, {"row_pattern": [
            {"row": 1, "pattern": ["XM1", "XM2", "XM2", "XM1"]}]},
                "HINT_PATTERN_INVALID", "row_pattern[0].pattern",
                contains="XM1 has 4 fingers in the netlist but appears 2 times")

    @unittest.skipUnless(HAVE_GLAYOUT, "gLayout needed")
    def test_exact_sequence_is_drawn_as_one_array_in_its_row(self):
        ctx = _place_only(OTA_NF2, copy.deepcopy(self.GOOD))
        arr = ctx.metrics["matched_arrays"]["ARRAY_XM1_XM2"]
        self.assertEqual(arr["grid"], ["A B B A"])         # the agent's sequence, not a ranked one
        self.assertEqual(arr["labels"], {"XM1": "A", "XM2": "B"})
        self.assertEqual(arr["units"], {"XM1": 2, "XM2": 2})
        self.assertEqual(arr["dummy_gates"], 2)
        self.assertEqual(arr["origin"], "row_pattern")
        self.assertIs(ctx.references["XM1"], ctx.references["XM2"])
        self.assertEqual(ctx.placements["XM1"].row, 1)
        self.assertEqual(ctx.placements["XM2"].row, 1)
        for d in ("XM1", "XM2"):
            self.assertTrue(ctx.access_points(d, "gate"), d)
        # floorplan hints are in force: no automatic symmetric floorplan
        self.assertNotEqual(ctx.metrics.get("floorplan"), "symmetric")


if __name__ == "__main__":
    unittest.main()
