"""Layout dummy gates are listed in the schematic netlist and LVS compares them."""
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from mg.spice_parser import add_layout_dummies  # noqa: E402
from mg.checks import _dummy_mode  # noqa: E402

GF = (".subckt t out inn tail vss\n"
      "XM1 out inn tail vss nfet_03v3 L=1u W=2u nf=1\n"
      ".ends\n")
SKY = (".subckt t out inn tail vss\n"
       "XM1 out inn tail vss sky130_fd_pr__nfet_01v8 L=1 W=16 nf=8\n"
       ".ends\n")


def rec(name, model="nfet_03v3", w=2.0, l=1.0, net="vss", parent="XM1"):
    return {"name": name, "for": parent, "model": model, "w": w, "l": l, "net": net}


class Writer(unittest.TestCase):
    def test_gf180_units(self):
        out = add_layout_dummies(GF, [rec("XDUMMY_M1_0", w=0.5)])
        self.assertIn("XDUMMY_M1_0 vss vss vss vss nfet_03v3 L=1u W=0.5u nf=1", out)
        self.assertLess(out.index("XDUMMY_M1_0"), out.index(".ends"))
        self.assertIn("MG layout dummy gates", out)

    def test_sky130_unitless(self):
        out = add_layout_dummies(SKY, [rec("XDUMMY_M1_0", model="sky130_fd_pr__nfet_01v8", w=2.0)])
        self.assertIn("L=1 W=2 nf=1", out)
        self.assertNotIn("W=2u", out)

    def test_multiple_before_ends_and_idempotent(self):
        d = [rec(f"XDUMMY_M1_{k}") for k in range(4)]
        once = add_layout_dummies(GF, d)
        self.assertEqual(once.count("XDUMMY_"), 4)
        self.assertTrue(once.rstrip().endswith(".ends"))
        self.assertEqual(add_layout_dummies(once, d), once)
        fewer = add_layout_dummies(once, d[:2])
        self.assertEqual(fewer.count("XDUMMY_"), 2)

    def test_continuation_removed(self):
        t = GF.replace(".ends", "XDUMMY_old vss vss vss vss nfet_03v3\n+ L=1u W=2u\n.ends")
        out = add_layout_dummies(t, [rec("XDUMMY_new")])
        self.assertNotIn("XDUMMY_old", out)
        self.assertNotIn("+ L=1u", out)

    def test_no_dummies_passthrough(self):
        self.assertEqual(add_layout_dummies(GF, []), GF)

    def test_no_subckt_appends(self):
        out = add_layout_dummies("XM1 a b c d nfet_03v3 W=2u L=1u\n", [rec("XDUMMY_M1_0")])
        self.assertTrue(out.rstrip().endswith("nf=1"))


class Mode(unittest.TestCase):
    def test_mode(self):
        self.assertEqual(_dummy_mode(GF), "filtered")
        self.assertEqual(_dummy_mode(add_layout_dummies(GF, [rec("XDUMMY_M1_0")])), "explicit")


class Placement(unittest.TestCase):
    def test_instances_match_expected_count(self):
        from mg.pipeline import spice_to_gds_ctx
        with open(os.path.join(ROOT, "tests", "netlists", "ota_5t.spice")) as f:
            res = spice_to_gds_ctx(f.read(), pdk="gf180mcuD", place_only=True, verbosity=0)
        m = res["context"].metrics
        inst = m["dummy_instances"]
        self.assertEqual(len(inst), m["dummy_fingers_expected"])
        names = [i["name"] for i in inst]
        self.assertEqual(len(set(names)), len(names))
        self.assertTrue(all(n.startswith("XDUMMY_") for n in names))
        self.assertTrue(all(i["net"] for i in inst))


if __name__ == "__main__":
    unittest.main()
