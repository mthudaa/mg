"""Matched unit arrays: eligibility, the drawn row, and the report.

Geometry is built with gLayout and inspected directly — ports, unit counts,
straps — without running an EDA tool. The DRC / LVS evidence for arrays is
the matrix in ``TestMatrix`` (opt-in, it lays out real designs) and the
phase report.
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
os.environ.setdefault("PDKPATH", os.path.join(os.environ["PDK_ROOT"], os.environ["PDK"]))

import fixtures  # noqa: E402
from mg.design_context import Device  # noqa: E402
from mg.placement_engine import (  # noqa: E402
    PlacementConfig,
    _best_row,
    _plan_arrays,
    array_ineligible,
)
from mg.matching.layout import array_terminal_ports, labels_of  # noqa: E402
from mg.matching import report as R  # noqa: E402

try:
    import glayout

    HAVE_GLAYOUT = True
except Exception:  # pragma: no cover
    HAVE_GLAYOUT = False


def _mos(name, nf=4, w=4.0, l=1.0, kind="nmos", body=None, m=1):
    body = body or ("vss" if kind == "nmos" else "vdd")
    d = Device(
        name=name,
        model=f"{kind[0]}fet_03v3",
        kind=kind,
        terminals={"drain": f"d_{name}", "gate": "g", "source": "s", "body": body},
        width=w,
        length=l,
        fingers=nf,
        multipliers=m,
    )
    d.finger_width = w / nf  # SPICE: W is per instance, m copies of it
    return d


def _ctx(netlist):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context

    return build_design_context(parse_netlist_with_pdk(netlist, mode="analog"), None)


MIRROR = """.lib "{lib}" typical
.subckt mir vdd vss iref iout
XM1 iref iref vss vss nfet_03v3 L=1u W={wa}u nf={na}
XM2 iout iref vss vss nfet_03v3 L=1u W={wb}u nf={nb}
XM3 iout iout vdd vdd pfet_03v3 L=1u W=2u nf=1
.ends
"""


def _mirror(na, nb, wf=1.0):
    return MIRROR.format(lib=fixtures.pdk_lib(), na=na, nb=nb, wa=na * wf, wb=nb * wf)


class Eligibility(unittest.TestCase):
    def test_equal_multi_finger_pair_is_an_array(self):
        self.assertIsNone(array_ineligible(_mos("A"), _mos("B"), 48))

    def test_ratioed_mirror_is_an_array(self):
        # 1:2 and 1:4 differ only in unit count
        self.assertIsNone(array_ineligible(_mos("A", nf=2, w=2), _mos("B", nf=4, w=4), 48))
        self.assertIsNone(array_ineligible(_mos("A", nf=2, w=2), _mos("B", nf=8, w=8), 48))

    def test_single_finger_pair_has_no_common_centroid_row(self):
        why = array_ineligible(_mos("A", nf=1, w=2), _mos("B", nf=1, w=2), 48)
        self.assertIn("no single-row common-centroid", why)

    def test_two_odd_counts_have_no_common_centroid_row(self):
        self.assertIsNotNone(array_ineligible(_mos("A", nf=3, w=3), _mos("B", nf=3, w=3), 48))
        self.assertIsNone(_best_row(3, 5))

    def test_one_odd_count_takes_the_centre(self):
        self.assertIsNone(array_ineligible(_mos("A", nf=1, w=1), _mos("B", nf=2, w=2), 48))
        self.assertEqual(_best_row(1, 2).grid, [["B", "A", "B"]])

    def test_different_bulk_nets_are_refused(self):
        why = array_ineligible(_mos("A", body="vbb"), _mos("B", body="vss"), 48)
        self.assertIn("different bulk nets", why)

    def test_different_finger_width_or_length_or_type_is_refused(self):
        self.assertIn("finger widths", array_ineligible(_mos("A", w=4), _mos("B", w=8), 48))
        self.assertIn("channel lengths", array_ineligible(_mos("A"), _mos("B", l=2.0), 48))
        self.assertIn("device types", array_ineligible(_mos("A"), _mos("B", kind="pmos", body="vss"), 48))

    def test_too_long_a_row_is_refused(self):
        why = array_ineligible(_mos("A", nf=8, w=8), _mos("B", nf=32, w=32), 24)
        self.assertIn("max_array_units", why)

    def test_multipliers_count_as_units(self):
        # SPICE: m copies of the whole W=4 nf=2 instance -> 4 units of 2 um;
        # B is 2 units of 2 um.  Same unit width, so they can share an array.
        a, b = _mos("A", nf=2, w=4, m=2), _mos("B", nf=2, w=4)
        self.assertIsNone(array_ineligible(a, b, 48))

    def test_multiplier_is_not_a_narrower_finger(self):
        a, b = _mos("A", nf=2, w=4, m=2), _mos("B", nf=4, w=4)
        self.assertIn("finger widths", array_ineligible(a, b, 48))


class Planning(unittest.TestCase):
    def test_mirror_cluster_becomes_one_array(self):
        ctx = _ctx(_mirror(2, 4))
        arrays = _plan_arrays(ctx, PlacementConfig(verbosity=0), None)
        self.assertEqual(list(arrays), ["ARRAY_XM1_XM2"])
        a = arrays["ARRAY_XM1_XM2"]
        self.assertEqual(a["members"], ["XM1", "XM2"])
        self.assertEqual(a["units"], {"XM1": 2, "XM2": 4})
        self.assertEqual(sorted(a["score"].grid[0]), list("AABBBB"))
        self.assertAlmostEqual(a["score"].centroid_error, 0.0)

    def test_switches_off(self):
        ctx = _ctx(_mirror(2, 4))
        self.assertEqual(_plan_arrays(ctx, PlacementConfig(verbosity=0, matched_arrays=False), None), {})

    def test_hints_take_over(self):
        ctx = _ctx(_mirror(2, 4))
        cfg = PlacementConfig(verbosity=0, hints={"rows": {"XM1": 1}})
        self.assertEqual(_plan_arrays(ctx, cfg, None), {})

    def test_single_finger_reference_designs_get_no_array(self):
        from mg.matching.symmetry import from_context

        for name in ("ota_5t", "strongarm", "cmp_2stage_clk"):
            ctx = _ctx(fixtures.load(name))
            arrays = _plan_arrays(ctx, PlacementConfig(verbosity=0), from_context(ctx))
            self.assertEqual(arrays, {}, name)

    def test_body_biased_pair_is_not_merged_but_its_mirror_load_is(self):
        from mg.matching.symmetry import from_context

        ctx = _ctx(fixtures.load("ota_bb"))
        arrays = _plan_arrays(ctx, PlacementConfig(verbosity=0), from_context(ctx))
        self.assertEqual(list(arrays), ["ARRAY_XM3_XM4"])
        self.assertEqual(arrays["ARRAY_XM3_XM4"]["score"].grid, [list("ABBABAAB")])

    def test_a_device_is_in_at_most_one_array(self):
        ctx = _ctx(_mirror(4, 4))
        arrays = _plan_arrays(ctx, PlacementConfig(verbosity=0), None)
        members = [d for a in arrays.values() for d in a["members"]]
        self.assertEqual(len(members), len(set(members)))


class PortNames(unittest.TestCase):
    def test_labels_keep_first_appearance_order(self):
        self.assertEqual(labels_of("BABBAB"), ["B", "A"])
        self.assertEqual(labels_of("CABBAC"), ["C", "A", "B"])

    def test_terminal_ports(self):
        p = array_terminal_ports("A")
        self.assertEqual(p["drain"], ["A_drain_N", "A_drain_E", "A_drain_S", "A_drain_W"])
        self.assertEqual(sorted(p), ["body", "drain", "gate", "source"])
        self.assertTrue(all(n.startswith("welltie_") for n in p["body"]))


@unittest.skipUnless(HAVE_GLAYOUT, "glayout is not importable")
class DrawnRow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mg.matching.layout import matched_row

        cls.pdk = glayout.gf180
        cls.pdk.activate()
        cls.matched_row = staticmethod(matched_row)
        cls.abba = matched_row(cls.pdk, "nmos", "ABBA", width=2.0, length=1.0)

    def test_every_device_has_all_terminal_ports(self):
        for label in "AB":
            for names in array_terminal_ports(label).values():
                for n in names:
                    self.assertIn(n, self.abba.ports, n)

    def test_each_device_has_its_own_straps(self):
        # six straps (2 devices x source/drain/gate) at six different heights
        ys = {
            round(float(self.abba.ports[f"{label}_{t}_E"].center[1]), 3)
            for label in "AB"
            for t in ("source", "drain", "gate")
        }
        self.assertEqual(len(ys), 6)

    def test_straps_span_the_whole_row(self):
        pitch = self.abba.info["unit_pitch"]
        for label in "AB":
            for t in ("source", "drain", "gate"):
                w = float(self.abba.ports[f"{label}_{t}_W"].center[0])
                e = float(self.abba.ports[f"{label}_{t}_E"].center[0])
                self.assertGreater(e - w, 3 * pitch - 1e-6, f"{label}_{t}")

    def test_row_is_centred(self):
        bb = self.abba.bbox
        self.assertAlmostEqual(float(bb[0][0] + bb[1][0]), 0.0, places=3)
        self.assertAlmostEqual(float(bb[0][1] + bb[1][1]), 0.0, places=3)

    def test_info_records_what_was_drawn(self):
        self.assertEqual(self.abba.info["sequence"], "ABBA")
        self.assertEqual(self.abba.info["dummy_gates"], 2)
        self.assertGreater(self.abba.info["unit_pitch"], 0)

    def test_gate_bus_ends_follow_outermost_contacts(self):
        pitch = self.abba.info["unit_pitch"]
        for side in ("west", "east", "both"):
            with self.subTest(side=side):
                row = self.matched_row(
                    self.pdk, "nmos", "ABBA", width=2.0, length=1.0, trim_gate_bus=side
                )
                self.assertEqual(row.info["dummy_gates"], self.abba.info["dummy_gates"])
                for label in "AB":
                    for term in ("gate", "drain", "source"):
                        for suffix, offset in (("W", pitch), ("E", -pitch)):
                            name = f"{label}_{term}_{suffix}"
                            old = self.abba.ports[name].center
                            new = row.ports[name].center
                            moved = (label == "B" and term == "gate"
                                     and (side == "both" or side[0].upper() == suffix))
                            self.assertAlmostEqual(new[0] - old[0], offset if moved else 0, places=3)
                            self.assertAlmostEqual(new[1], old[1], places=3)

    def test_row_grows_by_one_pitch_per_unit(self):
        longer = self.matched_row(self.pdk, "nmos", "ABBABAAB", width=2.0, length=1.0)
        grow = float(longer.bbox[1][0] - longer.bbox[0][0]) - float(
            self.abba.bbox[1][0] - self.abba.bbox[0][0]
        )
        # the tie ring is re-fitted to its contact grid, so allow a few nm
        self.assertAlmostEqual(grow, 4 * self.abba.info["unit_pitch"], delta=0.05)

    def test_no_dummies_when_asked(self):
        bare = self.matched_row(self.pdk, "pmos", "BAB", width=1.0, length=1.0, dummies=False)
        self.assertEqual(bare.info["dummy_gates"], 0)

    def test_one_well_for_the_whole_row(self):
        for kind, well in (("nmos", "pwell"), ("pmos", "nwell")):
            row = self.matched_row(self.pdk, kind, "ABBA", width=1.0, length=1.0)
            polys = row.get_polygons(by_spec=True).get(tuple(self.pdk.get_glayer(well)), [])
            self.assertEqual(len(polys), 1, kind)

    def test_bad_arguments(self):
        with self.assertRaises(ValueError):
            self.matched_row(self.pdk, "res", "ABBA", width=1.0, length=1.0)
        with self.assertRaises(ValueError):
            self.matched_row(self.pdk, "nmos", "", width=1.0, length=1.0)
        with self.assertRaises(ValueError):
            self.matched_row(self.pdk, "nmos", "ABBA", width=1.0, length=1.0, dummies=True, with_tie=False)


#: The deck this run was started with. Other test files change
#: MG_KLAYOUT_DECK while they run; a test that signs a layout off pins it.
_DECK_AT_IMPORT = os.environ.get("MG_KLAYOUT_DECK")


def _signoff_available():
    """Whether a layout can be signed off here: tools and the KLayout deck."""
    try:
        from mg.drc import KLayoutDRC
        from mg import config

        ok, _why = KLayoutDRC().available()
        return bool(ok and config.magic_bin() and config.netgen_bin())
    except Exception:
        return False


class TestMatrix(unittest.TestCase):
    """The array matrix, through the whole flow: Magic DRC, KLayout DRC, LVS
    and internal connectivity for every case.

    One case runs by default when sign-off is available. Set
    ``MG_ARRAY_MATRIX=1`` for all eighteen ({2, 4, 8} units x {1:1, 1:2,
    1:4}, NMOS and PMOS); it takes about six minutes.
    """

    FULL = [(k, u, u * r) for k in ("nmos", "pmos") for u in (2, 4, 8) for r in (1, 2, 4)]
    DEFAULT = [("nmos", 2, 4)]

    @staticmethod
    def _netlist(kind, na, nb):
        lib = f'.lib "{fixtures.pdk_lib()}" typical\n'
        name = f"mir_{kind}_{na}_{nb}"
        if kind == "nmos":
            body = (
                f"XM1 iref iref vss vss nfet_03v3 L=1u W={na}u nf={na}\n"
                f"XM2 iout iref vss vss nfet_03v3 L=1u W={nb}u nf={nb}\n"
                f"XM3 iout iout vdd vdd pfet_03v3 L=1u W=2u nf=1\n"
            )
        else:
            body = (
                f"XM1 iref iref vdd vdd pfet_03v3 L=1u W={na}u nf={na}\n"
                f"XM2 iout iref vdd vdd pfet_03v3 L=1u W={nb}u nf={nb}\n"
                f"XM3 iout iout vss vss nfet_03v3 L=1u W=2u nf=1\n"
            )
        return name, f"{lib}.subckt {name} vdd vss iref iout\n{body}.ends\n"

    def setUp(self):
        self._deck_before = os.environ.get("MG_KLAYOUT_DECK")
        if _DECK_AT_IMPORT:
            os.environ["MG_KLAYOUT_DECK"] = _DECK_AT_IMPORT

    def tearDown(self):
        if self._deck_before is None:
            os.environ.pop("MG_KLAYOUT_DECK", None)
        else:
            os.environ["MG_KLAYOUT_DECK"] = self._deck_before

    def test_arrays_pass_all_four_legs(self):
        import tempfile
        from mg.pipeline import spice_to_gds_with_checks

        if not _signoff_available():
            self.skipTest("sign-off tools or the KLayout deck are not configured (set MG_KLAYOUT_DECK)")
        cases = self.FULL if os.environ.get("MG_ARRAY_MATRIX") == "1" else self.DEFAULT
        with tempfile.TemporaryDirectory() as td:
            for kind, na, nb in cases:
                with self.subTest(kind=kind, units=(na, nb)):
                    name, net = self._netlist(kind, na, nb)
                    r = spice_to_gds_with_checks(net, outdir=os.path.join(td, name), verbosity=0)
                    m = r["context"].metrics
                    arrays = m["matched_arrays"]
                    self.assertEqual(len(arrays), 1)
                    a = next(iter(arrays.values()))
                    self.assertEqual(a["units"], {"XM1": na, "XM2": nb})
                    self.assertAlmostEqual(a["centroid_error_um"], 0.0)
                    self.assertTrue(r["drc"]["clean"], r["drc"].get("summary"))
                    self.assertEqual(r["drc_signoff"]["verdict"], "PASS", r["drc_signoff"].get("reason"))
                    self.assertTrue(r["lvs"]["match"], r["lvs"]["summary"].get("message"))
                    self.assertTrue(r["verification"]["clean"])
                    self.assertTrue(r["all_pass"])
                    filtered = r["lvs"]["summary"]["unused_mos_filtered"]
                    self.assertEqual(filtered["layout"], m["dummy_fingers_expected"])
                    self.assertTrue(os.path.isfile(r["matching_report"]["md"]))


class Report(unittest.TestCase):
    METRICS = {
        "floorplan": "symmetric",
        "floorplan_bands": ["XM3 | XM4", "XM1 | XM2", "[XM5]"],
        "matched_arrays": {
            "ARRAY_XM3_XM4": {
                "members": ["XM3", "XM4"],
                "origin": "current_mirror",
                "units": {"XM3": 4, "XM4": 4},
                "pattern": "balanced_1d",
                "grid": ["A B B A B A A B"],
                "labels": {"XM3": "A", "XM4": "B"},
                "unit_pitch_um": 2.95,
                "dummy_gates": 2,
                "isolated": False,
                "centroid_error_um": 0.0,
                "second_moment_error_um2": 0.0,
                "linear_mismatch_per_1e-3_per_um": 0.0,
                "quadratic_mismatch_per_1e-4_per_um2": 0.0,
            }
        },
        "matching_report": {
            "XM3/XM4": {"origin": "current_mirror", "centroid_distance_um": 0.0},
            "XM1/XM2": {
                "origin": "diff_pair",
                "units_per_device": 1,
                "centroid_distance_um": 5.86,
                "interleaved_array_available": False,
                "best_pattern": None,
            },
        },
        "symmetry_pair_gap_um": {"XM1/XM2": 1.0, "XM3/XM4": 0.0},
        "shared_islands": {"ISLAND_XM1_XM2": ["XM1", "XM2"]},
        "symmetry_pairs": 2,
        "symmetry_axis_offset_max_um": 0.0,
        "dummy_fingers_expected": 6,
    }

    def test_groups(self):
        rep = R.build_report("ota", self.METRICS)
        by = {tuple(g["devices"]): g for g in rep["groups"]}
        self.assertEqual(by[("XM3", "XM4")]["drawn_as"], "unit array")
        self.assertEqual(by[("XM3", "XM4")]["linear_mismatch"], 0.0)
        pair = by[("XM1", "XM2")]
        self.assertTrue(pair["shared_island"])
        # two blocks 5.86 um apart under 0.1 %/um
        self.assertAlmostEqual(pair["linear_mismatch"], 5.86e-3)
        self.assertEqual(len(rep["groups"]), 2)  # the array is not listed twice

    def test_markdown_states_the_caveat_and_unmeasured_offset(self):
        md = R.render_markdown(R.build_report("ota", self.METRICS))
        self.assertIn("A B B A B A A B", md)
        self.assertIn("Not measured.", md)
        self.assertIn("cannot see position", md)

    def test_offsets_are_shown_with_runs_and_seeds(self):
        offs = {
            "post-layout, extracted": {
                "status": "PASS",
                "kind": "ota_unity_gain",
                "systematic_v": 1.5e-3,
                "monte_carlo": {
                    "n": 100,
                    "runs": 100,
                    "mean_v": 1.2e-3,
                    "sigma_v": 4.0e-3,
                    "seed_first": 1,
                    "seed_last": 100,
                },
            }
        }
        md = R.render_markdown(R.build_report("ota", self.METRICS, offs))
        self.assertIn(
            "| post-layout, extracted | ota_unity_gain | +1.500 | +1.200 | 4.000 | 100 of 100 | 1–100 |", md
        )

    def test_write_and_add_offsets(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            paths = R.write_report(td, "ota", self.METRICS)
            self.assertTrue(os.path.isfile(paths["json"]) and os.path.isfile(paths["md"]))
            R.add_offsets(
                td,
                "ota",
                {"pre-layout schematic": {"status": "PASS", "kind": "ota_unity_gain", "systematic_v": 2e-3}},
            )
            rep = json.load(open(paths["json"]))
            self.assertIn("pre-layout schematic", rep["offsets"])
            self.assertIn("+2.000", open(paths["md"]).read())

    def test_no_matched_group(self):
        md = R.render_markdown(R.build_report("inv", {"floorplan": "rows"}))
        self.assertIn("No matched group", md)


def _ngspice_available():
    try:
        from mg import config

        return bool(config.resolve_ngspice().ok) and os.path.isfile(fixtures.pdk_lib())
    except Exception:
        return False


@unittest.skipUnless(_ngspice_available(), "ngspice or the PDK models are not available")
class OffsetIsMeasuredCorrectly(unittest.TestCase):
    """Inject a known offset and check it comes back.

    A wrapper puts a DC source in series with one input; the measured offset
    must move by exactly that much. This is what catches a wrong sign, a
    factor of two in the stimulus, or a measurement that ignores the input.
    """

    SHIFT = 5e-3

    @staticmethod
    def _wrapped(name, ports, shifted_pin, shift):
        inner = fixtures.load(name)
        inner_ports = " ".join(p + "_i" if p == shifted_pin else p for p in ports)
        return (
            f".subckt {name}_shift {' '.join(ports)}\n"
            f"Vshift {shifted_pin} {shifted_pin}_i {shift}\n"
            f"Xdut {inner_ports} {name}\n.ends\n" + inner
        )

    def test_comparator_offset_tracks_an_injected_offset(self):
        import tempfile
        from mg.matching.offset import comparator_offset

        ports = ["vdd", "vss", "clk", "inn", "inp", "outn", "outp"]
        kw = dict(outp="outp", outn="outn", inp="inp", inn="inn", clk="clk")
        with tempfile.TemporaryDirectory() as td:
            base = comparator_offset(fixtures.load("strongarm"), workdir=os.path.join(td, "base"), **kw)
            moved = comparator_offset(
                self._wrapped("strongarm", ports, "inp", self.SHIFT), workdir=os.path.join(td, "moved"), **kw
            )
        self.assertEqual(base["status"], "PASS")
        self.assertEqual(moved["status"], "PASS")
        self.assertEqual(base["systematic_flips"], 1)
        # a symmetric schematic has no offset beyond the measurement step
        self.assertLessEqual(abs(base["systematic_v"]), base["resolution_v"])
        # the DUT sees inp - SHIFT, so the threshold moves by +SHIFT
        self.assertAlmostEqual(
            moved["systematic_v"] - base["systematic_v"], self.SHIFT, delta=1.5 * base["resolution_v"]
        )

    def test_ota_offset_tracks_an_injected_offset(self):
        import tempfile
        from mg.matching.offset import ota_offset

        ports = ["vdd", "vss", "inn", "inp", "out", "vb"]
        kw = dict(out="out", inp="inp", inn="inn", bias={"vb": 1.0})
        with tempfile.TemporaryDirectory() as td:
            base = ota_offset(fixtures.load("ota_5t"), workdir=os.path.join(td, "base"), **kw)
            # shift the driven (non-inverting) input, whichever pin that is
            driven = "inn" if base["inverting_input"] == "inp" else "inp"
            moved = ota_offset(
                self._wrapped("ota_5t", ports, driven, self.SHIFT), workdir=os.path.join(td, "moved"), **kw
            )
        self.assertEqual(base["status"], "PASS")
        self.assertEqual(moved["inverting_input"], base["inverting_input"])
        # the amplifier input is SHIFT lower, so the output follows it down
        self.assertAlmostEqual(moved["systematic_v"] - base["systematic_v"], -self.SHIFT, delta=0.2e-3)

    def test_monte_carlo_is_reproducible_and_spreads(self):
        import tempfile
        from mg.matching.offset import ota_offset

        kw = dict(out="out", inp="inp", inn="inn", bias={"vb": 1.0}, runs=8)
        with tempfile.TemporaryDirectory() as td:
            a = ota_offset(fixtures.load("ota_5t"), workdir=os.path.join(td, "a"), seed0=1, **kw)
            b = ota_offset(fixtures.load("ota_5t"), workdir=os.path.join(td, "b"), seed0=1, **kw)
            c = ota_offset(fixtures.load("ota_5t"), workdir=os.path.join(td, "c"), seed0=50, **kw)
        self.assertEqual(a["samples_v"], b["samples_v"])  # same seeds, same samples
        self.assertNotEqual(a["samples_v"], c["samples_v"])  # other seeds, other samples
        self.assertEqual(len(set(a["samples_v"])), 8)  # mismatch is really on
        self.assertEqual(a["monte_carlo"]["seed_last"], 8)

    def test_extracted_netlist_scale_is_undone_for_mismatch(self):
        from mg.matching.offset import descale_netlist

        text = (
            ".option scale=5n\n.subckt t d g s b\n"
            "X0 d g s b nfet_03v3 ad=48n pd=1.04m as=48n ps=1.04m w=400 l=200\n"
            "C0 d g 0.25f\n.ends\n"
        )
        out, scale = descale_netlist(text)
        self.assertEqual(scale, 5e-9)
        self.assertNotIn(".option scale", out)
        self.assertIn("w=2e-06 l=1e-06", out)
        self.assertIn("ad=1.2e-12 pd=5.2e-06", out)  # counts restored, then scaled
        self.assertIn("C0 d g 0.25f", out)  # capacitors untouched
        same, none = descale_netlist(out)
        self.assertEqual((same, none), (out, None))  # nothing to undo twice
        with self.assertRaises(NotImplementedError):
            descale_netlist(".option scale=5n\nX1 a b c ppolyf_u r_width=200 r_length=2000\n")


class CapacitanceBalance(unittest.TestCase):
    PEX = """.subckt cmp vdd vss clk inn inp outn outp
C0 outp vss 10f
C1 outn vss 10f
C2 clk outp 0.25f
C3 clk outn 1.0f
C4 inp vss 4f
C5 inn vss 4f
C6 a_100_200# vss 7f
.ends
"""
    IMAGE = {"outp": "outn", "outn": "outp", "inp": "inn", "inn": "inp", "d1": "d2", "d2": "d1", "clk": "clk"}

    def setUp(self):
        from mg.matching.balance import capacitance_balance

        self.bal = capacitance_balance(self.PEX, self.IMAGE)
        self.by = {tuple(p["nets"]): p for p in self.bal["pairs"]}

    def test_totals_and_difference(self):
        p = self.by[("outn", "outp")]
        self.assertAlmostEqual(p["total_f"][0], 11.0e-15)
        self.assertAlmostEqual(p["total_f"][1], 10.25e-15)
        self.assertAlmostEqual(p["delta_f"], 0.75e-15)
        self.assertAlmostEqual(p["relative"], 0.75 / 10.625)

    def test_unequal_clock_coupling_is_named(self):
        worst = self.by[("outn", "outp")]["unequal_coupling"][0]
        self.assertEqual(worst["net"], "clk")
        self.assertAlmostEqual(worst["to_first_f"], 1.0e-15)
        self.assertAlmostEqual(worst["to_second_f"], 0.25e-15)

    def test_a_supply_is_not_an_aggressor(self):
        from mg.matching.balance import capacitance_balance

        pex = self.PEX.replace("C1 outn vss 10f", "C1 outn vss 12f")
        loud = capacitance_balance(pex, self.IMAGE)
        quiet = capacitance_balance(pex, self.IMAGE, supplies={"vdd", "vss"})
        pair = lambda b: {tuple(p["nets"]): p for p in b["pairs"]}[("outn", "outp")]
        # without the supply list the 2 fF to vss outranks the clock
        self.assertEqual(pair(loud)["unequal_coupling"][0]["net"], "vss")
        self.assertEqual([a["net"] for a in pair(quiet)["unequal_coupling"]], ["clk"])
        # it still counts toward the totals
        self.assertAlmostEqual(pair(quiet)["total_f"][0], 13.0e-15)

    def test_balanced_pair_reports_zero(self):
        p = self.by[("inn", "inp")]
        self.assertAlmostEqual(p["delta_f"], 0.0)
        self.assertEqual(p["unequal_coupling"], [])

    def test_pairs_lost_in_extraction_are_listed_not_guessed(self):
        self.assertEqual(self.bal["not_compared"], [["d1", "d2"]])
        self.assertEqual(len(self.bal["pairs"]), 2)

    def test_each_pair_once_and_summary(self):
        self.assertAlmostEqual(self.bal["worst_relative"], 0.75 / 10.625)
        self.assertAlmostEqual(self.bal["worst_coupling_delta_f"], 0.75e-15)

    def test_report_shows_the_balance(self):
        md = R.render_markdown(R.build_report("cmp", {"capacitance_balance": self.bal}))
        self.assertIn("| outn / outp | 11.00 / 10.25 | +7.1% | clk: 1.00 vs 0.25 fF |", md)
        self.assertIn("Not compared", md)

    def test_no_capacitors_no_pairs(self):
        from mg.matching.balance import capacitance_balance

        bal = capacitance_balance(".subckt t a b\n.ends\n", self.IMAGE)
        self.assertEqual(bal["pairs"], [])
        self.assertIsNone(bal["worst_relative"])


class OffsetHelpers(unittest.TestCase):
    def test_stats(self):
        from mg.matching.offset import _stats

        s = _stats([1e-3, 3e-3, None, 2e-3])
        self.assertEqual(s["n"], 3)
        self.assertAlmostEqual(s["mean_v"], 2e-3)
        self.assertAlmostEqual(s["sigma_v"], 1e-3)
        self.assertEqual(_stats([None]), {"n": 0})

    def test_pelgrom(self):
        from mg.matching.offset import pelgrom_sigma_v

        self.assertAlmostEqual(pelgrom_sigma_v(7.148e-3, 2.0, 1.0), 7.148e-3 / 2**0.5)


if __name__ == "__main__":
    unittest.main()
