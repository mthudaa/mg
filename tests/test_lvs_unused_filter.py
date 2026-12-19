"""The LVS unused-device filter (mg.checks.filter_unused_mos).

A dummy gate is a transistor with all four terminals on one net. It carries
no current at any bias, so it is not part of the circuit and the schematic
does not list it. The filter removes exactly those from a netlist before the
comparison, on both sides, and says how many — it must never remove a device
that does anything.
"""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg.checks import filter_unused_mos  # noqa: E402

EXTRACTED = """* NGSPICE file created from ota_5t.ext - technology: gf180mcuD
.subckt ota_5t vdd vss inn inp out vb
X0 n1 n1 vdd vdd pfet_03v3 ad=2.4p pd=9.2u as=2.4p ps=9.2u w=4u l=1u
X1 vss vss vss vss nfet_03v3 ad=1.16p pd=5.16u as=15.12p ps=67.12u w=2u l=1u
X2 out n1 vdd vdd pfet_03v3 ad=2.4p pd=9.2u as=2.4p ps=9.2u w=4u l=1u
X3 vdd vdd vdd vdd pfet_03v3 ad=2.32p pd=9.16u as=23.36p ps=91.68u w=4u l=1u
X4 out inp tail vss nfet_03v3 ad=1.2p pd=5.2u as=1.2p ps=5.2u w=2u l=1u
X5 tail vb vss vss nfet_03v3 ad=1.2p pd=5.2u as=1.2p ps=5.2u w=2u l=1u
X6 n1 inn tail vss nfet_03v3 ad=1.2p pd=5.2u as=1.2p ps=5.2u w=2u l=1u
.ends
"""


class Filter(unittest.TestCase):

    def test_removes_only_fully_shorted_mos(self):
        text, removed = filter_unused_mos(EXTRACTED)
        self.assertEqual([r["name"] for r in removed], ["X1", "X3"])
        self.assertEqual([r["net"] for r in removed], ["vss", "vdd"])
        self.assertEqual([r["model"] for r in removed], ["nfet_03v3", "pfet_03v3"])
        kept = [l.split()[0] for l in text.splitlines() if l.startswith("X")]
        self.assertEqual(kept, ["X0", "X2", "X4", "X5", "X6"])

    def test_everything_else_is_untouched(self):
        text, _ = filter_unused_mos(EXTRACTED)
        original = [l for l in EXTRACTED.splitlines() if not l.startswith(("X1 ", "X3 "))]
        self.assertEqual(text.splitlines(), original)

    def test_a_device_with_any_distinct_terminal_is_kept(self):
        cases = [
            "X1 a vss vss vss nfet_03v3 w=2u l=1u",      # drain elsewhere
            "X1 vss a vss vss nfet_03v3 w=2u l=1u",      # gate elsewhere
            "X1 vss vss a vss nfet_03v3 w=2u l=1u",      # source elsewhere
            "X1 vss vss vss a nfet_03v3 w=2u l=1u",      # bulk elsewhere
            "X1 d g vss vss nfet_03v3 w=2u l=1u",        # a grounded-source switch
            "X1 vdd vss vdd vdd pfet_03v3 w=2u l=1u",    # a MOS capacitor that is on
        ]
        for line in cases:
            text, removed = filter_unused_mos(f".subckt t a d g vdd vss\n{line}\n.ends\n")
            self.assertEqual(removed, [], line)
            self.assertIn(line, text)

    def test_diode_connected_and_off_devices_are_not_dummies(self):
        # gate tied to source but drain elsewhere: off, yet it loads a net and
        # the schematic may well contain it (an ESD clamp). Not ours to drop.
        line = "X9 pad vss vss vss nfet_03v3 w=20u l=1u"
        _, removed = filter_unused_mos(f".subckt t pad vss\n{line}\n.ends\n")
        self.assertEqual(removed, [])

    def test_passives_and_bjts_are_never_filtered(self):
        body = ("X1 a a a ppolyf_u r_width=1u r_length=10u\n"
                "X2 a a cap_mim_2f0_m4m5_noshield c_width=5u c_length=5u\n"
                "X3 a a a pnp_10p00x10p00\n"
                "R1 a a 1k\n")
        text, removed = filter_unused_mos(f".subckt t a\n{body}.ends\n")
        self.assertEqual(removed, [])
        self.assertEqual(text, f".subckt t a\n{body}.ends\n")

    def test_continuation_lines_belong_to_their_instance(self):
        netlist = (".subckt t vss a\n"
                   "X1 vss vss vss vss nfet_03v3 w=2u\n"
                   "+ l=1u ad=1p\n"
                   "X2 a vss vss vss nfet_03v3 w=2u\n"
                   "+ l=1u\n"
                   ".ends\n")
        text, removed = filter_unused_mos(netlist)
        self.assertEqual([r["name"] for r in removed], ["X1"])
        self.assertEqual(text, (".subckt t vss a\n"
                                "X2 a vss vss vss nfet_03v3 w=2u\n"
                                "+ l=1u\n"
                                ".ends\n"))

    def test_m_prefix_and_case(self):
        netlist = ".subckt t VSS\nM1 VSS VSS VSS VSS NFET_03V3 W=2u L=1u\n.ends\n"
        _, removed = filter_unused_mos(netlist)
        self.assertEqual(len(removed), 1)

    def test_net_names_are_compared_exactly(self):
        # vss and VSS are the same node to SPICE, but two differently spelled
        # names in an extracted netlist are a reason to look, not to delete.
        netlist = ".subckt t vss\nX1 vss VSS vss vss nfet_03v3 w=2u l=1u\n.ends\n"
        _, removed = filter_unused_mos(netlist)
        self.assertEqual(removed, [])

    def test_nothing_to_remove_returns_the_same_text(self):
        clean = ".subckt t a b vss\nX1 a b vss vss nfet_03v3 w=2u l=1u\n.ends\n"
        text, removed = filter_unused_mos(clean)
        self.assertEqual(text, clean)
        self.assertEqual(removed, [])

    def test_sky130_model_names(self):
        netlist = (".subckt t vss\n"
                   "X1 vss vss vss vss sky130_fd_pr__nfet_01v8 w=1 l=0.15\n.ends\n")
        _, removed = filter_unused_mos(netlist)
        self.assertEqual(len(removed), 1)


if __name__ == "__main__":
    unittest.main()
