"""Half-circuit symmetry extraction (mg.matching.symmetry).

Pure Python: the reference netlists are parsed, never laid out, so the whole
file runs in well under a second and needs no EDA tool.
"""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tests"))
os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
os.environ.setdefault("PDK", "gf180mcuD")
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"],
                                              os.environ["PDK"]))

import fixtures  # noqa: E402
from mg.matching.symmetry import extract_symmetry, from_context  # noqa: E402


def _ctx(name):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    return build_design_context(parse_netlist_with_pdk(fixtures.load(name), mode="analog"), None)


def _mos(name, d, g, s, b="vss", kind="nmos", w=2.0, l=1.0, nf=1, m=1):
    return SimpleNamespace(name=name, kind=kind, model=f"{kind}_03v3", width=w,
                           length=l, fingers=nf, multipliers=m,
                           terminals={"drain": d, "gate": g, "source": s, "body": b})


def _pairs(plan):
    return {frozenset(p) for p in plan.pairs}


class StrongArm(unittest.TestCase):
    """The case the structural detectors cannot finish on their own."""

    @classmethod
    def setUpClass(cls):
        cls.ctx = _ctx("strongarm")
        cls.plan = from_context(cls.ctx)

    def test_every_half_circuit_device_is_paired(self):
        self.assertEqual(_pairs(self.plan), {
            frozenset(("XM2", "XM3")),      # input pair
            frozenset(("XM4", "XM5")),      # n latch
            frozenset(("XM6", "XM7")),      # p latch
            frozenset(("XM8", "XM9")),      # output precharge
            frozenset(("XM10", "XM11")),    # internal-node precharge
        })

    def test_precharge_switches_are_derived_not_detected(self):
        # They share no tail and no diode. The structural detectors see four
        # identical switches on one clock and group them as a set of four;
        # only the mapping knows which two are images of each other.
        origin = {frozenset(p): p.origin for p in self.plan.pairs}
        self.assertEqual(origin[frozenset(("XM8", "XM9"))], "derived")
        self.assertEqual(origin[frozenset(("XM10", "XM11"))], "derived")
        constrained = {d for sc in self.ctx.symmetry_constraints
                       for d in (sc.device_a, sc.device_b)}
        self.assertFalse({"XM8", "XM9", "XM10", "XM11"} & constrained)

    def test_clocked_tail_sits_on_the_axis(self):
        self.assertEqual(self.plan.on_axis, ["XM1"])

    def test_net_images(self):
        img = self.plan.net_image
        self.assertEqual(img["inn"], "inp")
        self.assertEqual(img["outn"], "outp")
        self.assertEqual(img["d1"], "d2")
        self.assertEqual(img["tail"], "tail")
        self.assertEqual(img["clk"], "clk")

    def test_each_half_keeps_its_own_devices_together(self):
        # d1 is the drain of XM2; every device on d1 or outn belongs to the
        # same half as XM2, and its partner to the other half.
        side = self.plan.side_of
        self.assertEqual(side("XM2"), "L")
        self.assertEqual(side("XM3"), "R")
        for dev in ("XM4", "XM10"):         # both touch d1
            self.assertEqual(side(dev), "L", dev)
        for dev in ("XM5", "XM11"):         # both touch d2
            self.assertEqual(side(dev), "R", dev)
        self.assertEqual(side("XM1"), "C")

    def test_partner_lookup(self):
        self.assertEqual(self.plan.partner("XM8"), "XM9")
        self.assertEqual(self.plan.partner("XM9"), "XM8")
        self.assertIsNone(self.plan.partner("XM1"))


class FiveTransistorOTA(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.plan = from_context(_ctx("ota_5t"))

    def test_pair_and_mirror_load(self):
        self.assertEqual(_pairs(self.plan), {frozenset(("XM1", "XM2")),
                                             frozenset(("XM3", "XM4"))})

    def test_mirror_is_a_matched_pair_not_a_netlist_symmetry(self):
        # The diode makes the load asymmetric as a netlist; it is still laid
        # out as a pair, and it must not invent a net mapping.
        origin = {frozenset(p): p.origin for p in self.plan.pairs}
        self.assertEqual(origin[frozenset(("XM3", "XM4"))], "current_mirror")
        self.assertEqual(self.plan.net_image["out1"], "out")

    def test_load_sits_over_the_input_device_it_loads(self):
        # XM3's drain is out1, which is XM1's drain.
        self.assertEqual(self.plan.side_of("XM1"), self.plan.side_of("XM3"))
        self.assertEqual(self.plan.side_of("XM2"), self.plan.side_of("XM4"))

    def test_tail_source_on_axis(self):
        self.assertEqual(self.plan.on_axis, ["XM5"])


class OtherReferenceDesigns(unittest.TestCase):

    def test_body_biased_pair_is_still_a_pair(self):
        # ota_bb biases one input device's bulk; the bulk is not a signal.
        plan = from_context(_ctx("ota_bb"))
        self.assertIn(frozenset(("XM1", "XM2")), _pairs(plan))
        self.assertEqual(plan.on_axis, ["XM5"])

    def test_two_stage_comparator(self):
        plan = from_context(_ctx("cmp_2stage_clk"))
        self.assertEqual(_pairs(plan), {
            frozenset(("XM1", "XM2")), frozenset(("XM3", "XM4")),
            frozenset(("XM6", "XM7")), frozenset(("XM8", "XM9")),
            frozenset(("XM10", "XM11"))})
        self.assertEqual(sorted(plan.on_axis), ["XM12", "XM5"])

    def test_designs_without_a_symmetric_seed_have_no_plan(self):
        for name in ("inverter", "ring_osc_3", "rc_filter"):
            self.assertFalse(from_context(_ctx(name)), name)


class Rules(unittest.TestCase):
    """The rules that keep the extraction from guessing."""

    def test_no_seed_no_plan(self):
        devs = {"M1": _mos("M1", "a", "g", "vss"), "M2": _mos("M2", "b", "g", "vss")}
        self.assertFalse(extract_symmetry(devs, [], {"vss"}))

    def test_unanchored_identical_devices_are_not_paired(self):
        devs = {"M1": _mos("M1", "o1", "inp", "tail"), "M2": _mos("M2", "o2", "inn", "tail"),
                # two identical switches on unrelated nets
                "M3": _mos("M3", "x", "en", "vss"), "M4": _mos("M4", "y", "en", "vss")}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair")], {"vss"})
        self.assertEqual(_pairs(plan), {frozenset(("M1", "M2"))})

    def test_ambiguous_image_is_left_unpaired_and_reported(self):
        devs = {"M1": _mos("M1", "o1", "inp", "tail"), "M2": _mos("M2", "o2", "inn", "tail"),
                "M3": _mos("M3", "o1", "en", "vss"),
                # two candidates for M3's image
                "M4": _mos("M4", "o2", "en", "vss"), "M5": _mos("M5", "o2", "en", "vss")}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair")], {"vss"})
        self.assertEqual(_pairs(plan), {frozenset(("M1", "M2"))})
        self.assertTrue(any("possible mirror images" in n for n in plan.notes))

    def test_contradicting_seed_is_rejected_not_forced(self):
        devs = {"M1": _mos("M1", "o1", "inp", "tail"), "M2": _mos("M2", "o2", "inn", "tail"),
                # claims o1 <-> inn, against the first seed's o1 <-> o2
                "M3": _mos("M3", "o1", "c", "t2"), "M4": _mos("M4", "inn", "d", "t2")}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair"), ("M3", "M4", "diff_pair")],
                                {"vss"})
        self.assertEqual(_pairs(plan), {frozenset(("M1", "M2"))})
        self.assertTrue(any("contradicts" in n for n in plan.notes))

    def test_supply_is_never_mapped_to_a_signal(self):
        devs = {"M1": _mos("M1", "o1", "inp", "tail"), "M2": _mos("M2", "o2", "inn", "tail"),
                "M3": _mos("M3", "o1", "b", "vdd", kind="pmos"),
                "M4": _mos("M4", "o2", "b", "x", kind="pmos")}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair")], {"vss", "vdd"})
        self.assertEqual(_pairs(plan), {frozenset(("M1", "M2"))})

    def test_different_geometry_is_never_a_mirror_image(self):
        devs = {"M1": _mos("M1", "o1", "inp", "tail"), "M2": _mos("M2", "o2", "inn", "tail"),
                "M3": _mos("M3", "o1", "en", "vss", w=2.0),
                "M4": _mos("M4", "o2", "en", "vss", w=4.0)}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair")], {"vss"})
        self.assertEqual(_pairs(plan), {frozenset(("M1", "M2"))})

    def test_cascodes_extend_the_mapping_to_new_nets(self):
        devs = {"M1": _mos("M1", "x1", "inp", "tail"), "M2": _mos("M2", "x2", "inn", "tail"),
                "M3": _mos("M3", "o1", "vc", "x1"), "M4": _mos("M4", "o2", "vc", "x2")}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair")], {"vss"})
        self.assertIn(frozenset(("M3", "M4")), _pairs(plan))
        self.assertEqual(plan.net_image["o1"], "o2")
        self.assertEqual(plan.net_image["vc"], "vc")

    def test_bias_chain_is_not_dragged_onto_the_axis(self):
        devs = {"M1": _mos("M1", "o1", "inp", "tail"), "M2": _mos("M2", "o2", "inn", "tail"),
                "M5": _mos("M5", "tail", "vb", "vss"),
                # the bias diode shares only a gate net with the tail device
                "M6": _mos("M6", "vb", "vb", "vss")}
        plan = extract_symmetry(devs, [("M1", "M2", "diff_pair")], {"vss"})
        self.assertEqual(plan.on_axis, ["M5"])

    def test_deterministic(self):
        a = from_context(_ctx("strongarm")).as_dict()
        b = from_context(_ctx("strongarm")).as_dict()
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
