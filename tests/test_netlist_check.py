"""Static netlist checks (mg.netlist_check). Pure Python."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mg import pdk_profile  # noqa: E402
from mg.netlist_check import check_netlist  # noqa: E402

HERE = os.path.dirname(__file__)


def codes(out):
    return {i["code"] for i in out["issues"]}


class NetlistCheckTests(unittest.TestCase):

    def setUp(self):
        self.gf = pdk_profile.load("gf180mcuD")
        self.sky = pdk_profile.load("sky130A")

    def test_regression_netlists_have_no_errors(self):
        d = os.path.join(HERE, "netlists")
        for name in sorted(os.listdir(d)):
            if not name.endswith(".spice"):
                continue
            with self.subTest(name=name):
                text = open(os.path.join(d, name)).read()
                out = check_netlist(text, self.gf)
                errs = [i for i in out["issues"] if i["severity"] == "error"]
                self.assertEqual(errs, [], name)

    def test_m2m3_mim_is_simulatable_and_layout_supported(self):
        for model in ("cap_mim_1f0_m2m3_noshield", "cap_mim_1f5_m2m3_noshield",
                      "cap_mim_2f0_m2m3_noshield"):
            with self.subTest(model=model):
                text = f""".subckt c VDD VSS IN
XC1 IN VSS {model} c_width=10u c_length=10u
.ends"""
                out = check_netlist(text, self.gf)
                self.assertNotIn("UNKNOWN_MODEL", codes(out))
                errs = [i for i in out["issues"] if i["severity"] == "error"]
                self.assertEqual(errs, [])
                self.assertNotIn("LAYOUT_UNSUPPORTED", codes(out))
                self.assertTrue(out["metrics"]["layout_supported"])

    def test_m4m5_mim_stays_layout_supported(self):
        text = """.subckt c VDD VSS IN
XC1 IN VSS cap_mim_2f0_m4m5_noshield c_width=10u c_length=10u
.ends"""
        out = check_netlist(text, self.gf)
        self.assertNotIn("LAYOUT_UNSUPPORTED", codes(out))
        self.assertNotIn("UNKNOWN_MODEL", codes(out))

    def test_each_mistake_has_its_code(self):
        text = """.subckt bad VDD VSS OUT IN
M1 OUT IN VSS VSS nfet_03v3 W=2 L=0.5u
XM3 OUT IN VDD OUT pfet_03v3 W=2u L=0.5u
XM2 OUT IN VDD VDD pfet_03v3 W=12u L=0.1u m=2
XQ1 VDD VSS OUT pnp_10p00x10p00
XR1 OUT n1 VSS ppolyf_u_2k W=1u L=10u
.ends"""
        c = codes(check_netlist(text, self.gf))
        for code in ("UNIT_MISSING", "BODY_TIE", "SIZE_RANGE", "UNKNOWN_MODEL",
                     "INSTANCE_PREFIX", "MULTIPLIER", "FLOATING_NET",
                     "SUBSTRATE_TERMINAL"):
            self.assertIn(code, c)

    def test_sky130_units_are_microns(self):
        text = """.subckt inv VDD VSS A Y
XM1 Y A VDD VDD sky130_fd_pr__pfet_01v8 W=2u L=0.15u
XM2 Y A VSS VSS sky130_fd_pr__nfet_01v8 W=1 L=0.15
.ends"""
        out = check_netlist(text, self.sky)
        self.assertIn("UNIT_SUFFIX", codes(out))
        self.assertNotIn("SIZE_RANGE", codes(out))

    def test_sky130_passives_are_simulation_only(self):
        text = """.subckt r VDD VSS
XR1 VDD VSS VSS sky130_fd_pr__res_xhigh_po_0p35 L=10 W=0.35
.ends"""
        out = check_netlist(text, self.sky)
        self.assertIn("LAYOUT_UNSUPPORTED", codes(out))
        self.assertFalse(out["metrics"]["layout_supported"])

    def test_mos_count_is_unbounded_in_layout_preflight(self):
        from mg.netlist_check import validate_layout_netlist

        for profile, model in (
            (self.sky, "sky130_fd_pr__nfet_01v8 W=0.42 L=0.15"),
            (self.gf, "nfet_03v3 W=1u L=0.5u"),
        ):
            for count in (19, 512, 1024):
                with self.subTest(pdk=profile.name, count=count):
                    cards = [f"XM{i} D G VSS VSS {model}" for i in range(count)]
                    text = "\n".join([".subckt bank D G VSS", *cards, ".ends bank"])
                    out = validate_layout_netlist(text, profile)
                    self.assertEqual(out["metrics"]["mos"], count)
                    self.assertNotIn("mos", profile.tested_ceiling)
                    for issue in out["issues"]:
                        self.assertNotIn("MOS >", issue["message"])

    def test_complexity_ceiling_is_reported(self):
        lines = [".subckt big VDD VSS " + " ".join(f"n{i}" for i in range(14))]
        for i in range(13):
            lines.append(f"XM{i} n{i} n{i + 1} VSS VSS nfet_03v3 W=1u L=0.5u")
        lines.append(".ends")
        out = check_netlist("\n".join(lines), self.gf)
        self.assertIn("ABOVE_TESTED_CEILING", codes(out))


class FloatingConnectivityTests(unittest.TestCase):
    def setUp(self):
        self.gf = pdk_profile.load('gf180mcuD')

    def errors(self, text):
        return [issue for issue in check_netlist(text, self.gf)['issues']
                if issue['severity'] == 'error']

    def test_unexposed_tail_bias_is_a_blocking_error(self):
        text = '''.subckt ota VDD VSS OUT IN
XM1 OUT IN tail VSS nfet_03v3 W=2u L=1u
XM2 tail floating_bias VSS VSS nfet_03v3 W=2u L=1u
.ends'''
        self.assertTrue(any(i['code'] == 'FLOATING_NET' and i['net'] == 'floating_bias'
                            for i in self.errors(text)))

    def test_multiple_connected_gates_are_still_floating(self):
        text = '''.subckt pair VDD VSS OUT
XM1 OUT floating VSS VSS nfet_03v3 W=2u L=1u
XM2 OUT FLOATING VDD VDD pfet_03v3 W=2u L=1u
.ends'''
        self.assertTrue(any(i['code'] == 'FLOATING_GATE' for i in self.errors(text)))

    def test_capacitance_does_not_provide_a_gate_dc_bias(self):
        text = '''.subckt cap_gate VDD VSS OUT
XM1 OUT floating VSS VSS nfet_03v3 W=2u L=1u
XC1 floating VSS cap_mim_2f0_m4m5_noshield W=5u L=5u
.ends'''
        self.assertTrue(any(i['code'] == 'FLOATING_GATE' for i in self.errors(text)))

    def test_external_bias_and_driven_internal_mirror_are_valid(self):
        text = '''.subckt mirror VDD VSS OUT VB
XM1 internal internal VDD VDD pfet_03v3 W=2u L=1u
XM2 OUT internal VDD VDD pfet_03v3 W=2u L=1u
XM3 internal VB VSS VSS nfet_03v3 W=2u L=1u
.ends'''
        self.assertEqual(self.errors(text), [])

    def test_spice_net_names_are_case_insensitive(self):
        text = '''.subckt mirror VDD VSS OUT IN
XM1 node IN VSS VSS nfet_03v3 W=2u L=1u
XM2 OUT NODE VDD VDD pfet_03v3 W=2u L=1u
.ends'''
        self.assertEqual(self.errors(text), [])

    def test_regression_ota_exports_tail_bias_and_matches_pair_sources(self):
        from pathlib import Path
        from mg.spice_parser import parse_netlist_with_pdk, build_design_context
        text = (Path(__file__).parent / 'netlists/ota_5t.spice').read_text()
        out = check_netlist(text, self.gf)
        self.assertIn('vb', [p.lower() for p in out['metrics']['ports']])
        self.assertEqual(self.errors(text), [])
        ctx = build_design_context(parse_netlist_with_pdk(text))
        self.assertEqual(ctx.devices['XM1'].terminals['source'], 'tail')
        self.assertEqual(ctx.devices['XM2'].terminals['source'], 'tail')


def test_checked_pipeline_rejects_a_floating_bias_before_geometry(monkeypatch):
    import pytest
    from mg import pipeline
    def no_geometry(*args, **kwargs):
        raise AssertionError('geometry must not run for an invalid schematic')
    monkeypatch.setattr(pipeline, '_with_checks_ctx', no_geometry)
    text = '''.subckt broken VDD VSS OUT IN
XM1 OUT IN tail VSS nfet_03v3 W=2u L=1u
XM2 tail hidden_bias VSS VSS nfet_03v3 W=2u L=1u
.ends'''
    with pytest.raises(ValueError,match='(?i)floating|hidden_bias'):
        pipeline.spice_to_gds_with_checks(text,pdk='gf180mcuD')


EXTRACTED = """.option scale=5n
.subckt top a b vss vdd
X0 a b vss vss nfet_05v0 ad=1n pd=1m as=1n ps=1m w=164 l=200
X1 b a vdd vdd pfet_05v0 ad=1n pd=1m as=1n ps=1m w=164 l=200
C0 a vss 0.15f
.ends
"""


class ExtractedModelAliasTests(unittest.TestCase):

    def setUp(self):
        self.gf = pdk_profile.load("gf180mcuD")

    def test_extracted_names_are_info_not_unknown(self):
        out = check_netlist(EXTRACTED, self.gf)
        got = codes(out)
        self.assertNotIn("UNKNOWN_MODEL", got)
        self.assertNotIn("UNIT_MISSING", got)
        self.assertIn("EXTRACTED_MODEL_ALIAS", got)
        self.assertFalse([i for i in out["issues"] if i["severity"] == "error"])
        self.assertEqual(out["metrics"]["extracted_model_aliases"]["nfet_05v0"]["device"],
                         "nfet_06v0")
        self.assertEqual(out["metrics"]["lumped_elements"], {"C": 1})
        self.assertEqual({d["alias_of"] for d in out["devices"]}, {"nfet_06v0", "pfet_06v0"})

    def test_alias_message_does_not_claim_wl_checks(self):
        out = check_netlist(EXTRACTED, self.gf)
        msg = next(i["message"] for i in out["issues"]
                   if i["code"] == "EXTRACTED_MODEL_ALIAS")
        self.assertIn("terminals and kind checked against nfet_06v0", msg)
        self.assertIn("the catalogue has no W/L limits for it", msg)

    def test_aliased_instance_needs_x_prefix(self):
        out = check_netlist(EXTRACTED.replace("\nX0 ", "\nM0 "), self.gf)
        self.assertIn("ALIAS_REQUIRES_SUBCKT", codes(out))

    def test_terminal_count_checked_against_alias_target(self):
        out = check_netlist(EXTRACTED.replace("a b vss vss nfet_05v0", "a b vss nfet_05v0"),
                            self.gf)
        self.assertIn("TERMINAL_COUNT", codes(out))

    def test_unknown_name_still_fails(self):
        out = check_netlist(EXTRACTED.replace("pfet_05v0", "pfet_99v9"), self.gf)
        self.assertIn("UNKNOWN_MODEL", codes(out))

    def test_alias_is_not_a_catalogue_or_sky130_device(self):
        self.assertIsNone(self.gf.device("nfet_05v0"))
        self.assertIsNotNone(self.gf.model_alias("NFET_05V0"))
        self.assertIsNone(self.gf.model_alias("nfet_03v3"))
        self.assertIsNone(pdk_profile.load("sky130A").model_alias("nfet_05v0"))

    def test_layout_preflight_still_rejects_extracted_models(self):
        from mg.netlist_check import validate_layout_netlist
        with self.assertRaises(ValueError) as ctx:
            validate_layout_netlist(EXTRACTED, self.gf)
        self.assertIn("EXTRACTED_MODEL_ALIAS", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
