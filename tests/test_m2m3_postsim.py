"""Measurement and parsing helpers of scripts/qualify_m2m3_postsim.py.

Pure Python on small synthetic data. The native test (pre vs post simulation of
real extracted M2/M3 designs with ngspice) runs only with MG_M2M3_POSTSIM=1.
"""
import importlib.util
import json
import math
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "qualify_m2m3_postsim", ROOT / "scripts" / "qualify_m2m3_postsim.py")
q = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(q)


# ── parsing ──

def test_spice_number_suffixes():
    assert q.spice_number("5n") == pytest.approx(5e-9)
    assert q.spice_number("1.5meg") == pytest.approx(1.5e6)
    assert q.spice_number("0.2f") == pytest.approx(2e-16)
    assert q.spice_number("4.68623f") == pytest.approx(4.68623e-15)
    assert q.spice_number("3") == 3.0
    assert q.spice_number("1e-3") == pytest.approx(1e-3)
    assert q.spice_number("1.84m") == pytest.approx(1.84e-3)
    with pytest.raises(ValueError):
        q.spice_number("abc")


PRE = """* sch
.lib "{PDK_LIB}" typical
.subckt cell vdd vss in out vbp vbn
XM1 x1 vbp vdd vdd pfet_03v3 L=0.5u W=4u nf=1
XM3 out in x2 vss nfet_03v3 L=0.5u W=2u nf=1
XC1 out vss cap_mim_2f0_m2m3_noshield c_width=22u c_length=22u
XR1 in out vss ppolyf_u r_width=1u r_length=4u
.ends
"""
POST = """* PEX
.option scale=5n

.subckt cell vdd vss in out vbp vbn
X0 out in a_1# vdd pfet_03v3 ad=96n pd=1.84m as=96n ps=1.84m w=800 l=100
X1 out vss cap_mim_2f0_m2m3_noshield c_width=22u c_length=22u
X2 a_2# vbn vss vss nfet_03v3 ad=48n pd=1.04m as=48n ps=1.04m w=400 l=100
X3 in out vss ppolyf_u r_width=1u r_length=4u
C0 vdd out 0.2f
C1 out vss 4.5f
C2 in vss 1.0f
C3 vdd vss 36f
.ends
"""


def test_parse_scale_and_ports():
    assert q.parse_scale(POST) == pytest.approx(5e-9)
    assert q.parse_scale(PRE) is None
    assert q.subckt_ports(PRE, "cell") == ["vdd", "vss", "in", "out", "vbp", "vbn"]


def test_device_key_scales_unitless_geometry_only():
    d = q.subckt_devices(POST, "cell")[0]
    key = q.device_key(d, q.parse_scale(POST))
    assert key[0] == "pfet_03v3"
    assert dict(key[1]) == {"w": 4000, "l": 500}        # nm
    assert key[2] == 1
    # a value with a suffix is taken as written, not scaled again
    mim = q.subckt_devices(POST, "cell")[1]
    assert dict(q.device_key(mim, 5e-9)[1]) == {"c_width": 22000, "c_length": 22000}


def test_compare_devices_match_and_mismatch():
    pre = q.subckt_devices(PRE, "cell")
    post = q.subckt_devices(POST, "cell")
    # schematic W=4u/L=0.5u (pfet) and W=2u/L=0.5u (nfet) equal the extracted w=800/400, l=100
    # at scale=5n; the MIM and the poly resistor are written with explicit units
    assert q.compare_devices(pre, post, None, 5e-9)["ok"]
    wrong = [dict(d) for d in post]
    wrong[0] = dict(wrong[0], params=dict(wrong[0]["params"], w="900"))
    r = q.compare_devices(pre, wrong, None, 5e-9)
    assert not r["ok"] and r["missing"] and r["extra"]
    r = q.compare_devices(pre, post[:-1], None, 5e-9)
    assert not r["ok"] and r["missing"]


def test_all_m2m3_detects_other_stacks():
    ok = q.subckt_devices(POST, "cell")
    assert q.all_m2m3(ok)
    other = [{"name": "X", "nodes": ["a", "b"], "model": "cap_mim_2f0_m4m5_noshield", "params": {}}]
    assert not q.all_m2m3(other)
    assert not q.all_m2m3([])


def test_parasitic_caps_and_node_sums():
    caps = q.parasitic_caps(POST, "cell")
    assert [c[0] for c in caps] == ["C0", "C1", "C2", "C3"]
    assert caps[1][3] == pytest.approx(4.5e-15)
    assert q.node_parasitic(caps, "out") == pytest.approx(4.7e-15)
    # only signal<->supply elements load a low-frequency node
    assert q.lf_ground_parasitic(caps) == pytest.approx(0.2e-15 + 4.5e-15 + 1.0e-15)


# ── waveforms ──

def test_crossings_and_avg():
    x = [0, 1, 2, 3, 4]
    y = [0, 2, 0, 2, 0]
    assert q.crossings(x, y, 1.0, "rise") == pytest.approx([0.5, 2.5])
    assert q.crossings(x, y, 1.0, "fall") == pytest.approx([1.5, 3.5])
    assert q.avg_over(x, y, 0, 4) == pytest.approx(1.0)
    assert q.avg_over(x, y, 0.5, 1.5) == pytest.approx(1.5)
    assert q.avg_over(x, y, 5, 6) is None


def _trap(period, n, vdd=3.3, dt=None):
    dt = dt or period / 400
    t = [i * dt for i in range(int(n * period / dt))]
    v = [vdd * (0.5 + 0.5 * math.sin(2 * math.pi * ti / period - math.pi / 2)) for ti in t]
    return t, v


def test_oscillation_frequency_and_swing():
    t, v = _trap(100e-9, 12)
    r = q.oscillation(t, v, 1.65)
    assert r["osc"]
    assert r["freq_hz"] == pytest.approx(10e6, rel=1e-3)
    assert r["vmax"] == pytest.approx(3.3, abs=0.01) and r["vmin"] == pytest.approx(0.0, abs=0.01)


def test_oscillation_late_start_and_none():
    t1, v1 = _trap(100e-9, 4)
    quiet = [1.0] * 800                                 # stuck below the mid level
    t = t1 + [t1[-1] + 100e-9 / 400 * (i + 1) for i in range(len(quiet))]
    r = q.oscillation(t, v1 + quiet, 1.65)
    assert not r["osc"]                                 # fewer than 6 periods left
    t2, v2 = _trap(100e-9, 10)
    shift = t2[-1] + 100e-9 / 400
    late = list(t2) + [shift + ti for ti in t2]
    vl = [1.0] * len(t2) + list(v2)                     # quiet first half, then oscillation
    r = q.oscillation(late, vl, 1.65)
    assert r["osc"] and r["onset_s"] >= shift
    assert q.oscillation([0, 1], [0, 0], 1.65)["osc"] is False


def test_propagation_delays_inverting_stage():
    dt = 0.5e-9
    t = [i * dt for i in range(2600)]

    def pulse(ti):                                      # in: high 100..700 ns
        return 3.3 if 100e-9 <= ti < 700e-9 else 0.0

    def delayed_inv(ti, dh, dl):                        # out falls dh after in rise, rises dl after fall
        if ti < 100e-9 + dh:
            return 3.3
        if ti < 700e-9 + dl:
            return 0.0
        return 3.3
    vin = [pulse(x) for x in t]
    vout = [delayed_inv(x, 60e-9, 20e-9) for x in t]
    d = q.propagation_delays(t, vin, vout, 3.3)
    assert d["tpHL"] == pytest.approx(60e-9, abs=1.5e-9)
    assert d["tpLH"] == pytest.approx(20e-9, abs=1.5e-9)
    assert d["tp_avg"] == pytest.approx(40e-9, abs=1.5e-9)
    flat = q.propagation_delays(t, vin, [3.3] * len(t), 3.3)
    assert flat["tp_avg"] is None


# ── AC ──

def _rc(f, r, c):
    w = 2 * math.pi * f
    return 1 / complex(1, w * r * c)


def test_rc_ac_metrics_matches_analytic_pole():
    r, c = 1.2e3, 54.5e-15
    freq = [10 ** (6 + 6 * i / 360) for i in range(361)]
    h = [_rc(f, r, c) for f in freq]
    m = q.rc_ac_metrics(freq, [x.real for x in h], [x.imag for x in h])
    fc = 1 / (2 * math.pi * r * c)
    assert m["f3db_hz"] == pytest.approx(fc, rel=2e-3)
    assert m["phase_at_f3db_deg"] == pytest.approx(-45.0, abs=0.5)
    assert m["gain_lf"] == pytest.approx(1.0, abs=1e-6)


def test_admittance_metrics_recovers_series_rc_and_shunt_c():
    R, C1, C2 = 120e3, 5.6e-12, 1.17e-12
    freq = [10 ** (2 + 8 * i / 320) for i in range(321)]
    i_re, i_im = [], []
    for f in freq:
        s = 1j * 2 * math.pi * f
        y = s * C2 + 1.0 / (R + 1.0 / (s * C1))
        i_re.append(-y.real)                            # SPICE: delivered current is negative
        i_im.append(-y.imag)
    m = q.admittance_metrics(freq, i_re, i_im)
    assert m["c_low_f"] == pytest.approx(C1 + C2, rel=2e-3)
    assert m["c_high_f"] == pytest.approx(C2, rel=1e-2)
    assert m["r_ohm"] == pytest.approx(R, rel=1e-2)
    assert m["fz_hz"] == pytest.approx(1 / (2 * math.pi * R * C1), rel=0.02)
    assert m["c1_f"] == pytest.approx(C1, rel=0.03)


def test_value_at_and_three_db_edge_cases():
    assert q.value_at([1, 10, 100], [0, 1, 2], 10) == pytest.approx(1)
    assert q.value_at([1, 10, 100], [0, 1, 2], 1000) is None
    assert q.three_db_frequency([1, 10], [1.0, 0.99]) is None      # never falls 3 dB
    assert q.three_db_frequency([], []) is None


# ── judgement ──

def test_judge_pass_partial_fail():
    assert q.judge(True, True, -0.027, -0.03)[0] == q.PASS
    s, why = q.judge(True, True, -0.15, -0.15)
    assert s == q.PARTIAL and "exceeds" in why[0]
    assert q.judge(True, True, -0.35, -0.35)[0] == q.FAIL
    s, why = q.judge(True, True, -0.08, -0.01)
    assert s == q.PARTIAL and "not explained" in why[-1]
    assert q.judge(False, True, -0.01, -0.01)[0] == q.FAIL
    assert q.judge(True, False, -0.01, -0.01)[0] == q.FAIL
    assert q.judge(True, True, None, None)[0] == q.FAIL
    assert q.judge(True, True, 0.01, None)[0] == q.PARTIAL


def test_combine_status_and_deviation():
    assert q.combine_status([q.PASS, q.PASS]) == q.PASS
    assert q.combine_status([q.PASS, q.PARTIAL]) == q.PARTIAL
    assert q.combine_status([q.PASS, q.FAIL, q.PARTIAL]) == q.FAIL
    assert q.combine_status([]) == q.NOT_RUN
    assert q.deviation(100.0, 97.0) == pytest.approx(-0.03)
    assert q.deviation(None, 1.0) is None and q.deviation(0.0, 1.0) is None


def test_predict_deviation_formulas():
    caps = [("C0", "out", "vss", 5e-15), ("C1", "vdd", "out", 5e-15), ("C2", "x", "y", 99e-15)]
    mim = [{"post_node": "out", "c_extracted_f": 1e-12}]
    # vco: delay grows by Cpar/C
    assert q.predict_deviation("vco_stage_c", caps, mim, 1.0, "", "c") == pytest.approx(0.01)
    # ring: frequency falls by 1/(1+ratio)
    assert q.predict_deviation("ring3_c", caps, mim, 1.0, "", "c") == pytest.approx(1 / 1.01 - 1)
    assert q.predict_deviation("rc_filter_m2m3", caps, mim, 1.0, "", "c") == pytest.approx(1 / 1.01 - 1)
    assert q.predict_deviation("pll_lf", caps, mim, 1e-12, "", "c") == pytest.approx(0.01)
    assert q.predict_deviation("vco_stage_c", caps, [], 1.0, "", "c") is None


def test_render_markdown_has_table_and_status():
    summary = {"created": "t", "status": q.PARTIAL, "counts": {"PASS": 1, "PARTIAL": 1},
               "run_root": "/r", "variants": {}, "notes": ["n1"],
               "cases": [{"design": "d", "variant": "default", "corner": "typical", "temp_c": 27.0,
                          "primary_metric": "f3db_hz", "pre": {"f3db_hz": 1.8e9},
                          "post": {"f3db_hz": 1.7e9}, "dev": -0.055, "pred_dev": -0.05,
                          "status": q.PASS, "reasons": [], "secondary": {}}]}
    md = q.render_markdown(summary)
    assert "| d | default | typical | 27 | f3db_hz |" in md and "-5.50%" in md and "n1" in md


def test_main_refuses_nonempty_out_dir(tmp_path):
    (tmp_path / "x").write_text("1")
    assert q.main(["--out", str(tmp_path), "--run-root", str(tmp_path)]) == 2


def test_missing_run_dir_is_not_available(tmp_path):
    info, cases = q.run_variant("rc_filter_m2m3", "default", tmp_path, tmp_path / "o", {})
    assert info["status"] == q.NOT_AVAILABLE and cases == []


# ── native ──

NATIVE = os.environ.get("MG_M2M3_POSTSIM") == "1"
RUN_ROOT = Path(os.environ.get("MG_OUT") or Path.home() / "mg") / "mim-m2m3" / "final10"


@pytest.mark.skipif(not NATIVE, reason="set MG_M2M3_POSTSIM=1 (needs ngspice, the GF180 PDK and the final10 runs)")
@pytest.mark.skipif(not RUN_ROOT.is_dir(), reason="no ~/mg/mim-m2m3/final10 run directories")
def test_native_postsim_rc_filter_and_vco_default(tmp_path):
    out = tmp_path / "postsim"
    rc = q.main(["--run-root", str(RUN_ROOT), "--out", str(out),
                 "--designs", "rc_filter_m2m3", "vco_stage_c", "--variants", "default"])
    summary = json.loads((out / "summary.json").read_text())
    assert (out / "summary.md").is_file()
    assert summary["schema"] == "mg.m2m3-postsim/1"
    assert len(summary["cases"]) == 2
    for c in summary["cases"]:
        assert c["pre"]["ok"] and c["post"]["ok"], c
        assert c["dev"] is not None and abs(c["dev"]) < q.TOL_FAIL
        assert c["status"] in (q.PASS, q.PARTIAL)
    for key, v in summary["variants"].items():
        assert v["inventory"]["ok"] and v["all_m2m3"] and v["mim_ok"], v
        assert all(abs(m["ratio"] - 1) < 1e-3 for m in v["mim"])
    assert rc in (0, 1)
