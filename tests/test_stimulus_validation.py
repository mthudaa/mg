"""Stimulus checks need neither an installed PDK nor an EDA executable."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from mg.analysis import Testbench as Bench


OTA = """.subckt ota VDD VSS INP INN OUT VB
XM1 OUT INP tail VSS nfet_03v3 W=2u L=1u
XM2 n1 INN tail VSS nfet_03v3 W=2u L=1u
XM3 OUT OUT VDD VDD pfet_03v3 W=2u L=1u
XM4 n1 OUT VDD VDD pfet_03v3 W=2u L=1u
XM5 tail VB VSS VSS nfet_03v3 W=2u L=1u
.ends ota
"""


def bench(netlist=OTA, cell="ota", **kwargs):
    """Exercise the validation itself without even resolving a PDK profile."""
    tb = Bench.__new__(Bench)
    tb.netlist, tb.cell = netlist, cell
    tb.ports = tb._ports_from_netlist(netlist, cell)
    tb.supplies = kwargs.get("supplies", {"VDD": 3.3, "VSS": 0})
    tb.sources = kwargs.get("sources", {"INP": 1.65, "INN": 1.65, "VB": 0.8})
    tb.isources = kwargs.get("isources", {})
    tb.loads = kwargs.get("loads", {"OUT": "1p"})
    tb.extra_lines = kwargs.get("extra_lines", [])
    tb.probes = kwargs.get("probes", [])
    return tb


class StimulusValidationTests(unittest.TestCase):
    def test_unknown_node_in_each_stimulus_mapping_is_rejected(self):
        for mapping in ("supplies", "sources", "isources", "loads"):
            with self.subTest(mapping=mapping):
                tb = bench()
                getattr(tb, mapping)["tail"] = 1
                with self.assertRaisesRegex(ValueError, "tail.*top-level port"):
                    tb._stimulus()

    def test_unknown_current_source_return_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "tail.*top-level port"):
            bench(isources={"OUT": ("tail", "1u")})._stimulus()

    def test_missing_bias_lists_required_port(self):
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*VB"):
            bench(sources={"INP": 1.65, "INN": 1.65})._stimulus()

    def test_missing_differential_input_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*INN"):
            bench(sources={"INP": 1.65, "VB": 0.8})._stimulus()

    def test_outputs_internal_probes_and_explicit_bias_are_allowed(self):
        lines = bench(probes=["tail", "v(xdut.tail)"])._stimulus()
        self.assertIn("Vsrc2 VB 0 0.8", lines)
        self.assertFalse(any(line.startswith("Vsrc") and " OUT " in line for line in lines))

    def test_case_insensitive_port_names_and_ground_return(self):
        bench(sources={"inp": 1.65, "inn": 1.65, "vb": 0.8},
              isources={"out": ("0", "1u")})._stimulus()

    def test_case_insensitive_ac_source_selection(self):
        tb = bench(sources={"inp": 1.65, "inn": 1.65, "vb": 0.8})
        self.assertEqual(tb._source_name("INP"), "Vsrc0")
        with patch.object(tb, "build_deck", return_value="Vsrc0 inp 0 DC 1.65\n"), \
                patch.object(tb, "_run", return_value="ran") as run:
            self.assertEqual(tb.ac(1, 1e6, ac_node="INP"), "ran")
        self.assertIn("Vsrc0 inp 0 DC 1.65 AC 1", run.call_args.args[1])

    def test_gate_bias_cannot_be_replaced_by_capacitive_load(self):
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*VB"):
            bench(sources={"INP": 1.65, "INN": 1.65}, loads={"VB": "1p"})._stimulus()

    def test_external_body_bias_is_required_and_can_be_supplied(self):
        net = ".subckt body D G S B\nM1 D G S B nmos W=1u L=1u\n.ends body"
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*B"):
            bench(net, "body", supplies={"D": 1, "S": 0}, sources={"G": 1}, loads={})._stimulus()
        bench(net, "body", supplies={"D": 1, "S": 0, "B": 0}, sources={"G": 1}, loads={})._stimulus()

    def test_diode_connected_current_reference_accepts_explicit_current(self):
        net = ".subckt mirror VDD VSS IREF OUT\nXM1 IREF IREF VSS VSS nfet_03v3\nXM2 OUT IREF VSS VSS nfet_03v3\n.ends"
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*IREF"):
            bench(net, "mirror", sources={})._stimulus()
        bench(net, "mirror", sources={}, isources={"iref": ("VDD", "10u")})._stimulus()

    def test_explicit_extra_voltage_source_can_drive_bias(self):
        bench(sources={"INP": 1.65, "INN": 1.65},
              extra_lines=["Vbias VB 0 DC 0.8"])._stimulus()

    def test_pex_wrapper_and_gate_resistor_still_require_bias(self):
        net = """.subckt extracted VDD VSS INP INN OUT VB
Xcore VDD VSS INP INN OUT vb_local ota
Rgate VB vb_local 0.5
Cgate vb_local VSS 1f
.ends extracted
""" + OTA
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*VB"):
            bench(net, "extracted", sources={"INP": 1.65, "INN": 1.65})._stimulus()
        bench(net, "extracted")._stimulus()

    def test_capacitive_internal_dynamic_nodes_are_allowed(self):
        net = OTA.replace(".ends ota", "Cdynamic floating VSS 1f\n.ends ota")
        bench(net)._stimulus()

    def test_hidden_internal_gate_bias_cannot_converge_via_gmin(self):
        net = OTA.replace("OUT VB\n", "OUT\n")
        with self.assertRaisesRegex(ValueError, "(?i)floating internal.*vb"):
            bench(net, sources={"INP": 1.65, "INN": 1.65})._stimulus()

    def test_shared_internal_gate_with_capacitor_still_needs_bias(self):
        net = OTA.replace("OUT VB\n", "OUT\n").replace(
            ".ends ota", "XM6 n1 VB VSS VSS nfet_03v3\nCgate VB VSS 1f\n.ends ota")
        with self.assertRaisesRegex(ValueError, "(?i)floating internal.*vb"):
            bench(net, sources={"INP": 1.65, "INN": 1.65})._stimulus()

    def test_hidden_gate_can_be_biased_by_internal_resistor_or_source(self):
        net = OTA.replace("OUT VB\n", "OUT\n")
        for device in ("Rbias VB VDD 100k", "Vbias VB VSS DC 0.8"):
            with self.subTest(device=device):
                bench(net.replace(".ends ota", device + "\n.ends ota"),
                      sources={"INP": 1.65, "INN": 1.65})._stimulus()

    def test_node_name_injection_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "top-level port"):
            bench(sources={"INP\nVbad OUT 0 3.3": 1.65})._stimulus()

    def test_revalidates_mutated_sources(self):
        tb = bench()
        tb._stimulus()
        del tb.sources["VB"]
        with self.assertRaisesRegex(ValueError, "(?i)undriven.*VB"):
            tb._stimulus()

    def test_measure_ota_rejects_missing_bias_before_running(self):
        from mg.measure import measure_ota
        with patch.object(Bench, "run", side_effect=AssertionError("must not simulate")):
            with self.assertRaisesRegex(ValueError, "(?i)undriven.*VB"):
                measure_ota(OTA, out="OUT", inp="INP", inn="INN", pdk="gf180mcuD")

    def test_sim_handler_reports_actionable_failure(self):
        from mg.agent.handlers import sim
        ctx = SimpleNamespace(path=lambda _: Path("outputs/unused"), stage=lambda _: None)
        args = {"analysis": "op", "pdk": "gf180mcuD", "corner": "typical",
                "sources": {"INP": 1.65, "INN": 1.65}}
        with patch.object(sim, "read_netlist", return_value=(OTA, Path("ota.spice"))), \
                patch.object(sim, "ensure_pdk", return_value=True):
            result = sim.run(args, ctx)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("VB", result.summary)
        self.assertEqual(result.issues[0]["code"], "SIM_STIMULUS")

    def test_ota_handler_reports_actionable_failure(self):
        from mg.agent.handlers import measure
        ctx = SimpleNamespace(path=lambda _: Path("outputs/unused"))
        args = {"out": "OUT", "inp": "INP", "inn": "INN", "pdk": "gf180mcuD"}
        with patch.object(measure, "read_netlist", return_value=(OTA, Path("ota.spice"))), \
                patch.object(measure, "ensure_pdk", return_value=True):
            result = measure.ota(args, ctx)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("VB", result.summary)
        self.assertEqual(result.issues[0]["code"], "SIM_STIMULUS")


if __name__ == "__main__":
    unittest.main()


def test_current_injection_does_not_bias_an_insulated_gate():
    import pytest
    tb = bench(sources={'INP':1.65,'INN':1.65}, isources={'VB':'1u'})
    with pytest.raises(ValueError,match='(?i)undriven.*VB'):
        tb.validate_stimulus()


def test_extra_current_source_is_not_a_gate_voltage_anchor():
    import pytest
    tb = bench(sources={'INP':1.65,'INN':1.65}, extra_lines=['Igate 0 VB 1u'])
    with pytest.raises(ValueError,match='(?i)undriven.*VB'):
        tb.validate_stimulus()


def test_internal_current_source_is_not_a_gate_voltage_anchor():
    import pytest
    text=OTA.replace('.ends ota','Igate 0 VB 1u\n.ends ota')
    tb = bench(text,sources={'INP':1.65,'INN':1.65})
    with pytest.raises(ValueError,match='(?i)undriven.*VB'):
        tb.validate_stimulus()
