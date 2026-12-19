"""Nominal functional checks for all three Sky130 fixture circuits.

Requires ngspice and the installed sky130A model library. Set PDK_ROOT or
PDKPATH to select an isolated installation. Decks and numerical evidence are
retained in outputs/ota-audit/sky130; these checks make no physical sign-off
or performance-specification claim.
"""
import json
import math
from pathlib import Path
import shutil
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from mg.analysis import Testbench as CircuitTestbench
from mg.pdk_profile import load

PROFILE = load("sky130A")
READY = shutil.which("ngspice") and PROFILE.model_file().is_file()


@unittest.skipUnless(READY, "ngspice and sky130A model library are required")
class Sky130FixtureElectricalTests(unittest.TestCase):
    def bench(self, name, *, supplies=None, sources=None, isources=None, probes=()):
        text = (ROOT / "tests/netlists/sky130" / f"{name}.spice").read_text()
        return CircuitTestbench(
            text, name + "_sky130", pdk="sky130A", corner="tt", temp=27,
            supplies=supplies or {"vdd": 1.8, "vss": 0}, sources=sources,
            isources=isources, probes=probes,
            workdir=str(ROOT / "outputs/ota-audit/sky130" / name))

    def evidence(self, result):
        folder = Path(result.workdir)
        (folder / "stdout.txt").write_text(result.stdout)
        (folder / "stderr.txt").write_text(result.stderr)
        (folder / "measurements.json").write_text(json.dumps({
            "pdk": "sky130A", "corner": "tt", "temperature_c": 27,
            "model_library": str(PROFILE.model_file().resolve()),
            "analysis": result.analysis, "axis": result.x,
            "signals": result.signals, "scalars": result.scalars,
            "simulator_returncode": result.returncode,
        }, indent=2) + "\n")
        self.assertTrue(result.ok, result.stderr + result.stdout[-2000:])
        self.assertTrue(result.x, "sweep produced no samples")
        self.assertTrue(all(math.isfinite(v) for v in result.x))
        for name, values in result.signals.items():
            self.assertEqual(len(values), len(result.x), name)
            self.assertTrue(all(math.isfinite(v) for v in values), name)

    def test_inverter_reverses_logic_levels(self):
        tb = self.bench("inverter", sources={"in": 0},
                        probes=["out", "i(Vsupply0)"])
        result = tb.dc("in", 0, 1.8, .05)
        self.evidence(result)
        output = result.get("out")
        self.assertGreater(output[0], 1.62)
        self.assertLess(output[-1], .18)
        self.assertTrue(all(b <= a + .001 for a, b in zip(output, output[1:])))
        # Both MOS branches conduct around the switching point.
        self.assertGreater(max(-i for i in result.get("i(Vsupply0)")), 1e-7)

    def test_ota_has_finite_bias_and_reverses_differential_response(self):
        tb = self.bench("ota_5t", sources={"inp": 1., "inn": 1., "bias": .8},
                        probes=["out", "v(xdut.tail)", "v(xdut.out1)",
                                "i(Vsupply0)"])
        result = tb.dc("inp", .98, 1.02, .001)
        self.evidence(result)
        center = min(range(len(result.x)), key=lambda i: abs(result.x[i] - 1.))
        output = result.get("out")
        self.assertGreater(output[center], .18)
        self.assertLess(output[center], 1.62)
        self.assertGreater(result.get("v(xdut.tail)")[center], .01)
        self.assertGreater(-result.get("i(Vsupply0)")[center], 1e-7)
        # INP is connected to the output-side NMOS gate in this fixture.
        self.assertGreater(output[0] - output[center], .01)
        self.assertGreater(output[center] - output[-1], .01)

    def test_mirror_copies_reference_current_with_output_compliance(self):
        reference = 10e-6
        tb = self.bench("cmirror", supplies={"vss": 0}, sources={"iout": .9},
                        isources={"iref": reference}, probes=["iref", "i(Vsrc0)"])
        result = tb.dc("iout", 0, 1.8, .05)
        self.evidence(result)
        output_current = [-i for i in result.get("i(Vsrc0)")]
        for voltage, current in zip(result.x, output_current):
            if voltage >= .6:
                self.assertLess(abs(current / reference - 1), .2, (voltage, current))
        self.assertLess(abs(output_current[0]), .05 * reference)
        self.assertGreater(min(result.get("iref")), .1)
        self.assertLess(max(result.get("iref")), 1.8)


if __name__ == "__main__":
    unittest.main()
