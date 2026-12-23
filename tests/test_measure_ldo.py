"""measure.ldo: regulator screening recipe (ports by name, grid, worst sample, spec,
operating-point confirmation, loop break, Tian loop gain, load step).

Fast tests use a fake Testbench that answers the DC-grid session analytically; the
slow test runs the real sky130A LDO source netlist and is skipped without ngspice.
"""
import cmath
import math
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from mg import measure, pdk_profile
from mg.agent import registry
from mg.analysis import Testbench
from mg.measure import (LdoUsageError, bind_ldo_ports, find_loop_breaks, insert_loop_break,
                         ldo_aggregate, ldo_grid, ldo_spec_worst, ldo_step_metrics,
                         loop_summary, measure_ldo, tian_loop_gain)
from mg.specs import Spec

ROOT = Path(__file__).resolve().parent.parent
SKY = ROOT / "tests" / "netlists" / "sky130"
SRC = (SKY / "ldo_v12_source.spice").read_text()
PEX = (SKY / "ldo_v12_pex.spice").read_text()
S130 = pdk_profile.resolve("sky130A")
needs_sky = pytest.mark.skipif(not (shutil.which("ngspice") and S130.installed()),
                               reason="ngspice + sky130A models required")


class FakeTB(Testbench):
    """Answers the DC-grid session with a closed-form regulator; records constructions."""
    built = []

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        FakeTB.built.append(kw)

    def tran(self, *a, **kw):
        return SimpleNamespace(ok=False, x=[])

    def run(self, control, *, analysis="custom", **kw):
        v = load = 0.0
        out = []
        for ln in control:
            if ln.startswith("alter Vsupply0 dc="):
                v = float(ln.split("=")[1])
            elif ln.startswith("alter Iisrc0 dc="):
                load = -float(ln.split("=")[1])
            elif ln.startswith('echo "mg_pt'):
                k = ln.split("mg_pt")[1].split()[0]
                vout = 1.2 - 2.0 * load - 0.003 * (v - 1.8) + 1e-4 * (self.temp - 27)
                out.append(f"mg_pt{k} = {vout} {-(30e-6 + load)}")
        return SimpleNamespace(stdout="\n".join(out), workdir="", stderr="", returncode=0)


@pytest.fixture
def fake():
    FakeTB.built = []
    ok = lambda *a, **k: {"op_confirmed": True}  # noqa: E731
    with mock.patch("mg.measure.Testbench", FakeTB), mock.patch("mg.measure._confirm_op", ok):
        yield


GRID = dict(pdk="sky130A", supplies=[1.62, 1.8, 1.98], temps=[-40.0, 27.0, 125.0],
            loads=[0.0, 1e-3], dynamic="none")


# -- port binding --------------------------------------------------------------

def test_bind_by_name_survives_a_reordered_pex_header():
    src = Testbench._ports_from_netlist(SRC, "ldo_sky130")
    pex = Testbench._ports_from_netlist(PEX, "ldo_sky130")
    assert src == ["VDD", "VSS", "VREF", "VOUT"] and pex == ["VOUT", "VREF", "VSS", "VDD"]
    assert bind_ldo_ports(src) == bind_ldo_ports(pex) == {
        "vdd": "VDD", "vss": "VSS", "vref": "VREF", "vout": "VOUT"}


def test_bind_is_case_insensitive_and_keeps_netlist_spelling():
    got = bind_ldo_ports(["avdd", "gnd", "ref", "Out"],
                         {"vdd": "AVDD", "vss": "GND", "vref": "REF", "vout": "out"})
    assert got == {"vdd": "avdd", "vss": "gnd", "vref": "ref", "vout": "Out"}


def test_unknown_port_is_refused_with_the_port_list():
    with pytest.raises(LdoUsageError, match="not a port"):
        bind_ldo_ports(["VDD", "VSS", "VREF", "OUT"])        # VOUT absent, default unmapped
    with pytest.raises(LdoUsageError, match="'NOPE'"):
        bind_ldo_ports(["VDD", "VSS", "VREF", "VOUT"], {"vout": "NOPE"})
    with pytest.raises(LdoUsageError, match="unknown port role"):
        bind_ldo_ports(["VDD", "VSS", "VREF", "VOUT"], {"gnd": "VSS"})
    with pytest.raises(LdoUsageError, match="both mapped"):
        bind_ldo_ports(["VDD", "VSS", "VREF", "VOUT"], {"vref": "VOUT"})


def test_handler_turns_a_bad_port_into_a_usage_error(tmp_path):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import measure as hm
    ctx = SimpleNamespace(path=lambda n: tmp_path / n, stage=lambda *_: None, design=None)
    with pytest.raises(UsageError, match="not a port"):
        hm.ldo({"netlist": str(SKY / "ldo_v12_source.spice"), "pdk": "sky130A",
                "ports": {"vout": "NOPE"}}, ctx)


def test_gf180_has_no_regulator_netlist_so_binding_is_unit_tested_only():
    # tests/netlists holds no GF180 regulator; a GF180 OTA is refused cleanly.
    with pytest.raises(LdoUsageError):
        bind_ldo_ports(Testbench._ports_from_netlist(
            (ROOT / "tests/netlists/ota_5t.spice").read_text(), "ota_5t"))


# -- grid, worst sample, spec ---------------------------------------------------

def test_grid_size_and_order():
    g = ldo_grid(["tt", "ss"], [1.62, 1.8, 1.98], [-40, 27, 125], [0, 1e-3])
    assert len(g) == 2 * 3 * 3 * 2 and g[0] == {"corner": "tt", "temp": -40, "vdd": 1.62,
                                                 "load_a": 0}


def test_measure_binds_names_and_covers_the_grid(fake):
    out = measure_ldo(PEX, workdir=tempfile.mkdtemp(), **GRID)
    c = out["conditions"]
    assert c["grid_size"] == c["n_samples"] == c["n_confirmed"] == 18
    kw = FakeTB.built[0]
    assert set(kw["supplies"]) == {"VDD", "VSS", "VREF"} and kw["supplies"]["VREF"] == 1.2
    assert list(kw["isources"]) == ["VOUT"]
    assert Testbench._ports_from_netlist(PEX, "ldo_sky130")[0] == "VOUT"   # header order differs


def test_worst_samples_and_group_metrics(fake):
    out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), **GRID)
    m, w = out["metrics"], out["worst"]
    # VOUT = 1.2 - 2*I - 0.003*(V-1.8) + 1e-4*(T-27): lowest at 1 mA, 1.98 V, -40 C
    assert w["vout_min_v"]["load_a"] == 1e-3 and w["vout_min_v"]["vdd"] == 1.98 \
        and w["vout_min_v"]["temp"] == -40.0
    assert w["vout_max_v"]["load_a"] == 0.0 and w["vout_max_v"]["vdd"] == 1.62 \
        and w["vout_max_v"]["temp"] == 125.0
    assert m["line_reg_mv_v"] == pytest.approx(3.0, rel=1e-3)
    assert m["load_reg_mv_ma"] == pytest.approx(2.0, rel=1e-3)      # 2 ohm
    assert w["dropout_v"]["vdd"] == 1.98 and w["dropout_v"]["load_a"] == 1e-3
    assert m["iq_ua"] == pytest.approx(30.0, rel=1e-3)
    assert w["iq_ua"]["load_a"] == 0.0 and m["vout_v"] == pytest.approx(1.2, abs=1e-9)


def test_spec_is_judged_on_every_condition_and_names_the_worst_failing_sample(fake):
    out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), **GRID)
    specs = [Spec("vout_v", "==", 1.2, " V", tol=0.0015), Spec("iq_ua", "<=", 40.0, " uA")]
    sm, failing = ldo_spec_worst(out["rows"], specs)
    assert [f["metric"] for f in failing] == ["vout_v"]
    f = failing[0]
    assert f["conditions"]["load_a"] == 0.0 and f["conditions"]["vdd"] == 1.62 \
        and f["conditions"]["temp"] == 125.0           # +10.3 mV beats -9.2 mV
    assert 0 < f["n_failing"] < f["n_samples"]
    assert sm["vout_v"] == pytest.approx(f["value"])
    assert "iq_ua" in sm


def test_ge_spec_picks_the_smallest_value_as_the_worst():
    rows = {"pm_deg": [{"value": 70, "conditions": {"corner": "tt"}},
                       {"value": 40, "conditions": {"corner": "ss"}},
                       {"value": 80, "conditions": {"corner": "ff"}}]}
    sm, failing = ldo_spec_worst(rows, [Spec("pm_deg", ">=", 45.0)])
    assert sm["pm_deg"] == 40 and failing[0]["conditions"]["corner"] == "ss"


# -- operating-point confirmation ------------------------------------------------

def test_unconfirmed_points_are_reported_and_excluded():
    def confirm(t, op, wd, label, warnings, enabled=True):
        bad = t.supplies["VDD"] == 1.98 and t.isources["VOUT"] == -1e-3 and t.temp == 125.0
        if bad:
            warnings.append(f"{label}OP_UNCONFIRMED: test")
            return {"op_confirmed": False, "op_ramp": {"VOUT": 1.1}}
        return {"op_confirmed": True}
    FakeTB.built = []
    with mock.patch("mg.measure.Testbench", FakeTB), mock.patch("mg.measure._confirm_op", confirm):
        out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), workers=1, **GRID)
    assert len(out["unconfirmed"]) == 1
    u = out["unconfirmed"][0]
    assert (u["vdd"], u["load_a"], u["temp"]) == (1.98, 1e-3, 125.0) and u["op_ramp"] == {"VOUT": 1.1}
    assert out["conditions"]["n_confirmed"] == 17
    assert out["metrics"]["op_confirmed"] is False
    assert any("unconfirmed" in w for w in out["warnings"])
    assert not any(r["conditions"].get("temp") == 125.0 and r["conditions"].get("vdd") == 1.98
                   and r["conditions"].get("load_a") == 1e-3 for r in out["rows"]["vout_v"])


def test_false_plain_op_is_recovered_from_a_settled_ramp_and_reported():
    def confirm(t, op, wd, label, warnings, enabled=True):
        if t.isources["VOUT"] == -1e-3:                  # plain op is wrong at the 1 mA points
            return {"op_confirmed": False, "ramp_settled": True,
                    "op_ramp": {"VOUT": 1.1977, "i(Vsupply0)": -1.03e-3}}
        return {"op_confirmed": True}
    with mock.patch("mg.measure.Testbench", FakeTB), mock.patch("mg.measure._confirm_op", confirm):
        out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), workers=1, **GRID)
        off = measure_ldo(SRC, workdir=tempfile.mkdtemp(), workers=1, ramp_fallback=False, **GRID)
    assert len(out["recovered"]) == 9 and not out["unconfirmed"]
    assert out["metrics"]["op_recovered"] == 9 and out["conditions"]["n_confirmed"] == 9
    assert out["conditions"]["n_counted"] == 18 and out["conditions"]["n_recovered"] == 9
    assert out["metrics"]["op_confirmed"] is False       # plain op did not confirm every point
    rec = [s for s in out["samples"] if s.get("recovered")]
    assert all(s["vout_v"] == 1.1977 and "op_plain_v" in s for s in rec)
    assert any("OP_RECOVERED_FROM_RAMP" in w for w in out["warnings"])
    assert len(off["unconfirmed"]) == 9 and off["conditions"]["n_confirmed"] == 9


def test_none_confirmation_results_are_counted_as_unverified_not_confirmed():
    with mock.patch("mg.measure.Testbench", FakeTB), \
            mock.patch("mg.measure._confirm_op", lambda *a, **k: {"op_confirmed": None}):
        out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), workers=1, **GRID)
    c = out["conditions"]
    assert c["n_counted"] == 18 and c["n_confirmed"] == 0 and c["n_unverified"] == 18
    assert "op_confirmed" not in out["metrics"]


def test_skipped_confirmation_is_not_reported_as_confirmed(fake):
    out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), confirm_op=False, **GRID)
    assert "op_confirmed" not in out["metrics"]


def test_handler_status_partial_when_points_unconfirmed(tmp_path):
    from mg.agent.handlers import measure as hm
    out = {"metrics": {"vout_v": 1.2, "vout_min_v": 1.19, "vout_max_v": 1.21, "dropout_v": 0.6,
                       "iq_ua": 30.0, "line_reg_mv_v": 3.0, "load_reg_mv_ma": 2.0,
                       "op_confirmed": False},
           "worst": {}, "rows": {}, "samples": [], "per_corner": {}, "dynamic": {},
           "unconfirmed": [{"corner": "tt"}], "recovered": [], "corners": ["tt"], "warnings": [],
           "conditions": {"n_confirmed": 17, "n_counted": 17, "n_samples": 18}}
    ctx = SimpleNamespace(path=lambda n: tmp_path / n, stage=lambda *_: None, design=None)
    with mock.patch("mg.measure.measure_ldo", return_value=out):
        r = hm.ldo({"netlist": str(SKY / "ldo_v12_source.spice"), "pdk": "sky130A"}, ctx)
    assert r.status == "PARTIAL" and any(i["code"] == "OP_UNCONFIRMED" for i in r.issues)
    out["metrics"] = {"op_confirmed": False, "vout_min_v": None, "vout_max_v": None}
    out["conditions"].update(n_confirmed=0, n_counted=0, n_samples=1)
    with mock.patch("mg.measure.measure_ldo", return_value=out):
        r = hm.ldo({"netlist": str(SKY / "ldo_v12_source.spice"), "pdk": "sky130A"}, ctx)
    assert r.status == "PARTIAL" and "nan" not in r.summary.lower()
    assert any("--cl" in i.get("hint", "") for i in r.issues)


def _handler_out(recovered):
    return {"metrics": {"vout_v": 1.2, "vout_min_v": 1.19, "vout_max_v": 1.21, "dropout_v": 0.6,
                        "iq_ua": 30.0, "line_reg_mv_v": 3.0, "load_reg_mv_ma": 2.0,
                        "op_confirmed": not recovered},
            "worst": {}, "rows": {"iq_ua": [{"value": 30.0, "conditions": {
                "corner": "tt", "vdd": 1.8, "temp": 27.0, "load_a": 0.0}}]},
            "samples": [], "per_corner": {}, "dynamic": {}, "unconfirmed": [],
            "recovered": recovered, "corners": ["tt"], "warnings": [],
            "dynamic_status": {"loop_expected": 2, "loop_delivered": 2, "step_expected": 1,
                               "step_delivered": 1, "incomplete": False},
            "conditions": {"n_confirmed": 18 - len(recovered), "n_recovered": len(recovered),
                           "n_unverified": 0, "n_counted": 18, "n_samples": 18}}


def _run_handler(tmp_path, out, **extra):
    from mg.agent.handlers import measure as hm
    ctx = SimpleNamespace(path=lambda n: tmp_path / n, stage=lambda *_: None, design=None)
    with mock.patch("mg.measure.measure_ldo", return_value=out):
        return hm.ldo({"netlist": str(SKY / "ldo_v12_source.spice"), "pdk": "sky130A", **extra}, ctx)


def test_recovered_points_cap_the_status_at_partial_and_are_named(tmp_path):
    rec = [{"corner": "tt", "vdd": 1.98, "temp": 125.0, "load_a": 1e-3, "vout_plain_v": 1.9,
            "vout_v": 1.2}]
    r = _run_handler(tmp_path, _handler_out(rec))
    assert r.status == "PARTIAL"
    iss = [i for i in r.issues if i["code"] == "OP_RECOVERED"]
    assert len(iss) == 1 and "VDD=1.98 V" in iss[0]["message"] and "T=125 C" in iss[0]["message"]
    # a passing spec does not lift the cap
    assert _run_handler(tmp_path, _handler_out(rec), spec={"iq_ua": "<= 40"}).status == "PARTIAL"
    # a missed spec is still a FAIL
    assert _run_handler(tmp_path, _handler_out(rec), spec={"iq_ua": "<= 10"}).status == "FAIL"


def test_unverified_points_cap_at_partial_with_op_not_confirmed(tmp_path):
    out = _handler_out([])
    out["conditions"].update(n_confirmed=15, n_unverified=3)
    r = _run_handler(tmp_path, out, spec={"iq_ua": "<= 40"})
    assert r.status == "PARTIAL"
    assert any(i["code"] == "OP_NOT_CONFIRMED" and "no confirmation result" in i["message"]
               for i in r.issues)
    assert "3 not verified" in r.summary and "15/18 plain-op-confirmed" in r.summary


def test_skipped_confirmation_cannot_be_pass(tmp_path):
    r = _run_handler(tmp_path, _handler_out([]), confirm_op=False, spec={"iq_ua": "<= 40"})
    assert r.status == "PARTIAL" and "op confirmation skipped" in r.summary
    assert any(i["code"] == "OP_NOT_CONFIRMED" and "skipped" in i["message"] for i in r.issues)
    assert "plain-op-confirmed" not in r.summary


def test_headline_counts_only_plain_confirmed_and_reports_recovered_apart(tmp_path):
    rec = [{"corner": "tt", "vdd": 1.8, "temp": 27.0, "load_a": 0.0}] * 4
    r = _run_handler(tmp_path, _handler_out(rec))
    assert "14/18 plain-op-confirmed" in r.summary and "4 recovered from the supply ramp" in r.summary


def test_incomplete_dynamic_measurements_cap_at_partial_even_without_a_spec(tmp_path):
    out = _handler_out([])
    out["dynamic_status"] = {"loop_expected": 2, "loop_delivered": 0, "step_expected": 1,
                             "step_delivered": 1, "incomplete": True}
    r = _run_handler(tmp_path, out)
    assert r.status == "PARTIAL"
    assert any(i["code"] == "DYNAMIC_INCOMPLETE" and "loop 0/2" in i["message"] for i in r.issues)


def test_measure_reports_dropped_loop_and_step_in_dynamic_status(fake):
    out = measure_ldo(SRC, workdir=tempfile.mkdtemp(), pdk="sky130A", supplies=[1.8],
                      temps=[27.0], loads=[0.0, 1e-3], dynamic="nominal")
    ds = out["dynamic_status"]
    assert ds["incomplete"] and ds["loop_expected"] == 2 and ds["loop_delivered"] == 0
    assert ds["step_expected"] == 1 and ds["step_delivered"] == 0
    assert any("LOOP_OP_MISMATCH" in w or "loop gain" in w for w in out["warnings"])
    off = measure_ldo(SRC, workdir=tempfile.mkdtemp(), loop=False, step=False, **GRID)
    assert not off["dynamic_status"]["incomplete"] and off["dynamic_status"]["loop_expected"] == 0


def test_all_plain_op_confirmed_is_pass(tmp_path):
    r = _run_handler(tmp_path, _handler_out([]), spec={"iq_ua": "<= 40"})
    assert r.status == "PASS" and not any(i["code"] == "OP_RECOVERED" for i in r.issues)


# -- loop break, Tian, step -----------------------------------------------------

def test_loop_break_is_auto_detected_on_source_and_pex():
    s = find_loop_breaks(SRC, "ldo_sky130", "VOUT", ["VDD", "VSS", "VREF"])
    p = find_loop_breaks(PEX, "ldo_sky130", "VOUT", ["VDD", "VSS", "VREF"])
    assert s == [{"element": "XROUT1", "net": "VOUT"}]
    assert p == [{"element": "X32", "net": "VOUT"}]


def test_insert_loop_break_moves_one_terminal_and_adds_the_probes():
    new, info = insert_loop_break(SRC, "ldo_sky130", "XROUT1", "VOUT",
                                  ["VDD", "VSS", "VREF", "VOUT"])
    assert "XROUT1 mg_lb_b VOUT_FB" in new
    assert "Vloopprobe VOUT mg_lb_b dc 0 ac 0" in new and "Iloopinj 0 mg_lb_b dc 0 ac 0" in new
    assert new.count("XROUT1") == 1 and info["probe_a"] == "VOUT"
    assert new.index("Vloopprobe") < new.index(".ends")
    with pytest.raises(LdoUsageError):
        insert_loop_break(SRC, "ldo_sky130", "XNOPE", "VOUT", [])
    with pytest.raises(LdoUsageError, match="no terminal"):
        insert_loop_break(SRC, "ldo_sky130", "XRB", "VOUT", [])


def test_tian_recovers_the_return_ratio_for_any_impedance_ratio():
    for g, r in ((200 - 50j, 0.3), (5 + 2j, 4.0), (1000 + 0j, 0.01)):
        va_over_vb = -(g + r)                          # Tv = -va/vb = G + r
        ia = -(1 + g) / (1 + g + r)                    # current run, 1 A injected into B
        t = tian_loop_gain([va_over_vb], [1.0], [ia])[0]
        assert t == pytest.approx(g / (1 + r), rel=1e-9)


def test_loop_summary_two_pole_phase_margin():
    f = [10 ** (i / 20) for i in range(0, 20 * 9 + 1)]
    t = [1000 / ((1 + 1j * x / 100) * (1 + 1j * x / 1e6)) for x in f]
    s = loop_summary(f, t)
    assert s["loop_gain_db"] == pytest.approx(60.0, abs=0.1)
    assert s["ugf_hz"] == pytest.approx(1e5, rel=0.05)
    assert s["pm_deg"] == pytest.approx(180 - math.degrees(math.atan(1e5 / 100))
                                        - math.degrees(math.atan(0.1)) , abs=2.0)
    # never crosses 0 dB, negative DC gain
    assert loop_summary(f, [10 + 0j] * len(f))["pm_deg"] is None
    assert loop_summary(f, [-5 + 0j] * len(f))["pm_deg"] is None


def _step_wave(under=0.3, over=0.2, tau=1e-6):
    td, tr, pw, tf = 20e-6, 1e-7, 150e-6, 1e-7
    t = [i * 1e-7 for i in range(3400)]
    y = []
    for x in t:
        if x < td:
            y.append(1.2)
        elif x <= td + tr + pw + 1e-12:
            y.append(1.19 - (under - 0.01) * math.exp(-(x - td) / tau))
        else:
            y.append(1.2 + over * math.exp(-(x - td - tr - pw) / tau))
    return t, y, dict(td=td, tr=tr, pw=pw, tf=tf)


def test_step_metrics_on_a_synthetic_response():
    t, y, kw = _step_wave()
    m = ldo_step_metrics(t, y, **kw)
    assert m["settled"] and m["undershoot_mv"] == pytest.approx(300, abs=40)
    assert m["overshoot_mv"] == pytest.approx(200, abs=25)
    assert 3 < m["settle_us"] < 8                       # ~4.6 tau to 1 %
    t2 = t[:int(len(t) * 0.5)]
    assert not ldo_step_metrics(t2, y[:len(t2)], **kw)["settled"]


def test_aggregate_names_conditions():
    rows = {"pm_deg": [{"value": 70, "conditions": {"corner": "tt"}},
                       {"value": 40, "conditions": {"corner": "ss"}}],
            "settle_us": [{"value": 3, "conditions": {"corner": "tt"}},
                          {"value": 9, "conditions": {"corner": "ss"}}]}
    m, w = ldo_aggregate(rows)
    assert m["pm_deg"] == 40 and w["pm_deg"]["corner"] == "ss"
    assert m["settle_us"] == 9 and w["settle_us"]["corner"] == "ss"


def test_registry_and_flow_expose_the_ldo_recipe():
    t = registry.get("measure.ldo")
    assert t.schema["properties"]["ports"]["type"] == "object"
    assert "ldo" in registry.get("flow.run").schema["properties"]["recipe"]["enum"]


# -- slow: the real source netlist ------------------------------------------------

@needs_sky
def test_real_ldo_source_reduced_grid():
    out = measure_ldo(SRC, pdk="sky130A", supplies=[1.8], temps=[27.0], loads=[0.0, 1e-3],
                      dynamic="none", workdir=tempfile.mkdtemp())
    m = out["metrics"]
    assert m["op_confirmed"] is True and not out["unconfirmed"]
    assert m["vout_v"] == pytest.approx(1.2, abs=0.02) and 10 < m["iq_ua"] < 100
