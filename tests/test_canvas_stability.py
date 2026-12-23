"""Regression cases for ported circuits, independent wells and GF180 model bins."""

from types import SimpleNamespace

import pytest

from mg import body_domains, device_generator
from mg.model_fingers import model_fingers
from mg.passive_sizing import plan_units
from mg.pdk_profile import resolve
from mg.pipeline import _canonical_passive_params


def test_lvs_uses_model_instead_of_instance_name():
    mos = "XREF x y z z pfet_03v3 W=4u L=1u"
    original = [mos, "Xa a b vss ppolyf_u W=1u L=4u",
                "Xb a b cap_mim_2f0_m2m3_noshield W=10u L=11u"]
    result = _canonical_passive_params("\n".join(original)).splitlines()
    assert result[0] == mos
    assert result[1].endswith("r_width=1u r_length=4u")
    assert result[2].endswith("c_width=10u c_length=11u")


def test_wide_gf180_preserves_finger_width_and_multiplicity():
    line = "XCLK a b c d nfet_03v3 W=120u L=0.5u nf=24 m=2"
    pdk = resolve("gf180mcuD")
    assert model_fingers(line, pdk) == "XCLK a b c d nfet_03v3 w=5u l=0.5u nf=1 m=48"
    for other in (line + " ad=10p", line.replace("120u", "10u"),
                  line.replace("120u", "{W}"), line.replace("nf=24", "nf=1")):
        assert model_fingers(other, pdk) == other


def test_isolated_bodies_need_distinct_clearances_and_rails():
    def row(net):
        return SimpleNamespace(kind="nmos", edge="center", items=[({"nodes": ["d", "g", "s", net]},)])

    assert body_domains.spacing([row("VSS"), row("a"), row("b")], "VSS") == {1: 6000, 2: 10000}
    floating = dict(name="P", nodes=["d", "g", "s", "a"])
    body_domains.partition({"pmos": [floating]}, {"P": 0}, [], None, "VSS")
    with pytest.raises(ValueError, match="VDD"):
        body_domains.partition({"nmos": [floating]}, {"P": 0}, [], None, "VSS")


def test_g2_wide_turns_preserve_custom_spacing():
    args = dict(name="coil", pdk="ihp-sg13g2", kind="spiral", turns=3, shape="square",
                outer_um=200, width_um=6)
    assert device_generator.spec_for(args)["spacing_um"] == 5.2
    assert device_generator.spec_for(dict(args, spacing_um=3))["spacing_um"] == 3


def test_series_and_parallel_capacitors_are_explicit_new_devices():
    gf = "cap_mim_2f0_m4m5_noshield"
    assert plan_units("gf180mcuD", gf, 6, 8) is None
    small = plan_units("gf180mcuD", gf, 2, 3)
    parts = [line.split() for line in small.instances("XC", ["P", "N"])]
    assert len(parts) == small.series == 5
    assert parts[0][1] == "P" and parts[-1][2] == "N"
    assert all(a[2] == b[1] for a, b in zip(parts, parts[1:]))
    assert abs(small.width_um * small.length_um / small.series / 6 - 1) <= 0.001
    big = plan_units("ihp-sg13g2", "cap_cmim", 50, 50)
    assert max(big.width_um, big.length_um) <= 28
    assert big.parallel == 4
    assert all(line.split()[1:3] == ["P", "N"] for line in big.instances("XC", ["P", "N"]))


@pytest.mark.parametrize("pdk", ["ihp-sg13g2", "ihp-sg13cmos5l"])
def test_poly_sheet_count_and_substrate_are_preserved(pdk):
    units = plan_units(pdk, "rhigh", 0.5, 150)
    assert units.length_um / units.width_um * units.series / units.parallel == pytest.approx(300)
    assert all(line.split()[3] == "B" for line in units.instances("XR", ["P", "N", "B"]))
    with pytest.raises(ValueError):
        list(units.instances("XR", ["P", "N"]))
    with pytest.raises(ValueError):
        plan_units(pdk, "rhigh", float("inf"), 1)


def test_dc_comparison_requires_matching_experiments():
    from mg.operating_point import compare_op

    bias = dict(pdk="gf180mcuD", temperature_c=27, corner="tt", supplies={"VDD": 3.3},
                sources={"in": 1.0}, isources={})
    before = {"vdd": 3.3, "x": 1.2, "y": 1.0}
    after = {"vdd": 3.3, "x": 1.21, "y": 0.88}
    deltas = compare_op(before, after, pre_bias=bias, post_bias=bias)
    assert [d["probe"] for d in deltas] == ["y", "x"]
    assert deltas[0]["delta_mv"] == pytest.approx(-120)
    assert [d["review"] for d in deltas] == [True, False]
    for change in (dict(pdk="sky130A"), dict(isources={"bias": 1e-5}), dict(temperature_c=85)):
        with pytest.raises(ValueError):
            compare_op(before, after, pre_bias=bias, post_bias=dict(bias, **change))
    for readings in ({"x": 1.2}, dict(after, y=float("nan"))):
        with pytest.raises(ValueError):
            compare_op(before, readings, pre_bias=bias, post_bias=bias)


def test_ngspice_ground_does_not_drive_itself(tmp_path):
    from mg.analysis import Testbench

    tb = Testbench(".subckt dut VDD VSS GND\n.ends dut", "dut", ports=["VDD", "VSS", "GND"],
                   supplies={"GND": 0, "VSS": 0, "VDD": 3.3}, workdir=str(tmp_path))
    assert tb._stimulus() == ["Vsupply1 VSS 0 0", "Vsupply2 VDD 0 3.3"]
    with pytest.raises(ValueError, match="ground"):
        tb._source_name("gnd")
    tb.supplies["GND"] = 1
    with pytest.raises(ValueError, match="ground"):
        tb._stimulus()


def test_via_retry_is_limited_to_an_isolated_gf180_antenna_error():
    from mg.agent.handlers.layout import _retry_mim_vias

    rules = {"ANT.16_i_ANT.12": 1}
    report = dict(drc_signoff=dict(verdict="FAIL", results=[dict(rules=rules)]),
                  lvs=dict(match=True), verification=dict(clean=True), pex_evidence=dict(valid=True))
    hints = dict(routing_style="hybrid")
    assert _retry_mim_vias("gf180mcuD", hints, report)
    assert not _retry_mim_vias("sky130A", hints, report)
    assert not _retry_mim_vias("gf180mcuD", dict(hints, mim_antenna_relief=False), report)
    assert not _retry_mim_vias("gf180mcuD", hints, dict(report, lvs=dict(match=False)))
    rules["M3.2a"] = 1
    assert not _retry_mim_vias("gf180mcuD", hints, report)


def test_mim_and_core_switches_require_boolean_values():
    from mg.hybrid import options

    for name in ("core_access", "mim_antenna_relief"):
        with pytest.raises(ValueError, match="boolean"):
            options({"routing_style": "hybrid", name: "false"}, [])
