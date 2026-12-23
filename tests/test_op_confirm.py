"""Operating-point confirmation against a supply ramp (sim.run op, measure.*).

ngspice's plain `op` can return a false DC point on an extracted netlist, so
`sim run --analysis op` re-derives the point with a supply ramp and flags a
disagreement (OP_UNCONFIRMED) or a ramp that never settles (OP_RAMP_UNSETTLED).

Fast tests mock ngspice's output (GF180 PDK files are only needed to build the
deck). The slow regression uses the real LDO source / PEX pair under
tests/netlists/sky130 and is skipped without ngspice and sky130A.
"""
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from mg import analysis, pdk_profile
from mg.analysis import SimResult, compare_op_ramp
from mg.agent import registry
from mg.agent.handlers import sim as hs

TB = analysis.Testbench

ROOT = Path(__file__).resolve().parent.parent
OTA = ROOT / "tests" / "netlists" / "ota_5t.spice"
SKY = ROOT / "tests" / "netlists" / "sky130"
GF = pdk_profile.resolve("gf180mcuD")
S130 = pdk_profile.resolve("sky130A")

needs_gf = pytest.mark.skipif(not GF.installed(), reason="gf180mcuD PDK required to build the deck")
needs_sky = pytest.mark.skipif(not (shutil.which("ngspice") and S130.installed()),
                               reason="ngspice + sky130A models required")


def ramp_result(final, wiggle=0.0, n=100, t_end=200e-6):
    """A fake supply-ramp transient: each probe settles to ``final`` (plus an
    optional slope of ``wiggle`` over the last 10% of the window)."""
    x = [t_end * i / (n - 1) for i in range(n)]
    sig = {}
    for k, v in final.items():
        sig[k] = [v * min(1.0, t / 20e-6) + (wiggle * (t - 0.9 * t_end) / (0.1 * t_end)
                                              if t > 0.9 * t_end else 0.0) for t in x]
    return SimResult(analysis="tran", x_name="time", x=x, signals=sig)


# -- comparison ------------------------------------------------------------

def test_compare_agreement_is_confirmed():
    c = compare_op_ramp({"OUT": 1.2033, "i(Vsupply0)": -29.15e-6},
                        ramp_result({"OUT": 1.2034, "i(Vsupply0)": -29.2e-6}))
    assert c["confirmed"] and c["settled"] and not c["differences"]
    assert abs(c["ramp"]["OUT"] - 1.2034) < 1e-9


def test_compare_names_the_differing_probes_with_both_values():
    c = compare_op_ramp({"OUT": 1.979, "i(Vsupply0)": -11.68e-3},
                        ramp_result({"OUT": 1.2033, "i(Vsupply0)": -29.15e-6}))
    assert not c["confirmed"] and c["settled"]
    assert {d["probe"] for d in c["differences"]} == {"OUT", "i(Vsupply0)"}
    d = next(d for d in c["differences"] if d["probe"] == "OUT")
    assert d["op"] == 1.979 and d["ramp"] == pytest.approx(1.2033)


def test_compare_flags_an_unsettled_ramp():
    c = compare_op_ramp({"OUT": 1.2}, ramp_result({"OUT": 1.2}, wiggle=0.3))
    assert c["unsettled"] == ["OUT"] and not c["settled"] and not c["confirmed"]


def test_compare_reports_missing_probe_as_not_confirmed():
    c = compare_op_ramp({"OUT": 1.2, "X": 0.1}, ramp_result({"OUT": 1.2}))
    assert c["missing"] == ["X"] and not c["confirmed"]


def test_tolerances_are_documented_constants():
    for name in ("OP_RTOL", "OP_VABS", "OP_IABS", "SETTLE_RTOL", "SETTLE_VABS", "SETTLE_IABS",
                 "RAMP_TIME", "RAMP_STOP", "RAMP_SETTLE_FRACTION"):
        assert getattr(analysis, name) > 0


def _plan(deck, supplies):
    stub = SimpleNamespace(build_deck=lambda a, c: deck + "\n".join(c), supplies=supplies)
    return TB.ramp_plan(stub, ["OUT", "i(Vsupply0)"])


def test_ramp_deck_ramps_every_nonzero_supply_and_nothing_else():
    deck = ("Vsupply0 VDD 0 1.98\nVsupply1 VSS 0 0.0\nVsupply2 VREF 0 1.2\n"
            "Vsrc0 INP 0 0.9\n")
    out, ramped, unramped = _plan(deck, {"VDD": 1.98, "VSS": 0.0, "VREF": 1.2})
    assert "Vsupply0 VDD 0 PWL(0 0 2e-05 1.98)" in out
    assert "Vsupply2 VREF 0 PWL(0 0 2e-05 1.2)" in out
    assert "Vsupply1 VSS 0 0.0" in out and "Vsrc0 INP 0 0.9" in out
    assert "tran " in out and "wrdata tran.dat v(OUT) i(Vsupply0)" in out
    assert ramped == ["VDD", "VREF"] and unramped == []


def test_ramp_plan_names_nonzero_supplies_it_cannot_ramp():
    deck = "Vsupply0 VDD 0 1.98\nVsupply1 X 0 PWL(0 0 1u 1)\nVsupply2 Y 0 DC 1.2\n"
    out, ramped, unramped = _plan(deck, {"VDD": 1.98, "X": "PWL(0 0 1u 1)", "Y": "DC 1.2"})
    assert ramped == ["VDD"] and unramped == ["X", "Y"]


def test_ramp_plan_with_no_nonzero_supply_ramps_nothing():
    _, ramped, unramped = _plan("Vsupply0 VSS 0 0\n", {"VSS": 0})
    assert ramped == [] and unramped == []


def test_schema_has_confirm_op_boolean():
    prop = registry.get("sim.run").schema["properties"]["confirm_op"]
    assert prop["type"] == "boolean"


# -- handler (mocked ngspice) ---------------------------------------------

def _run_handler(tmp, op_vals, ramp_final, wiggle=0.0, **extra):
    def fake_run(self, analysis_name, deck, x_name, probes, workdir=None, datfile=None,
                 complex_data=False):
        if "\ntran " in deck:
            r = ramp_result({p: ramp_final.get(p, -1e-4) for p in probes}, wiggle=wiggle)
            r.deck = deck
            return r
        return SimResult(analysis="op", scalars={p.lower(): op_vals.get(p, -1e-4) for p in probes}, deck=deck)

    ctx = SimpleNamespace(path=lambda n: Path(tmp) / n, stage=lambda *_: None, design=None,
                          run_dir=Path(tmp))
    args = {"analysis": "op", "netlist": str(OTA), "supplies": {"VDD": 3.3, "VSS": 0},
            "sources": {"INP": 1.65, "INN": 1.65, "VB": 0.8}, "probes": ["OUT"], **extra}
    with mock.patch.object(TB, "_run", fake_run):
        return hs.run(args, ctx)


@needs_gf
def test_handler_agreement_sets_op_confirmed():
    with tempfile.TemporaryDirectory() as tmp:
        r = _run_handler(tmp, {"OUT": 2.39}, {"OUT": 2.3905})
    assert r.status == "PASS" and r.metrics["op_confirmed"] is True
    assert r.metrics["op"] == {"OUT": 2.39} and not r.issues


@needs_gf
def test_handler_disagreement_is_op_unconfirmed_fail():
    with tempfile.TemporaryDirectory() as tmp:
        r = _run_handler(tmp, {"OUT": 3.1}, {"OUT": 1.2})
    assert r.status == "FAIL" and r.metrics["op_confirmed"] is False
    assert r.metrics["ramp"]["OUT"] == pytest.approx(1.2)
    issue = next(i for i in r.issues if i["code"] == "OP_UNCONFIRMED")
    assert issue["severity"] == "error" and "OUT" in issue["message"]
    assert "3.1" in issue["message"] and "1.2" in issue["message"]
    assert r.metrics["op"] == {"OUT": 3.1}          # the op result is still reported


@needs_gf
def test_handler_unsettled_ramp_is_partial():
    with tempfile.TemporaryDirectory() as tmp:
        r = _run_handler(tmp, {"OUT": 1.2}, {"OUT": 1.2}, wiggle=0.4)
    assert r.status == "PARTIAL" and r.metrics["op_confirmed"] is False
    assert any(i["code"] == "OP_RAMP_UNSETTLED" for i in r.issues)


@needs_gf
def test_handler_skip_says_so_and_runs_no_ramp():
    seen = []
    orig = TB.confirm_op
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(TB, "confirm_op",
                              lambda *a, **k: seen.append(1) or orig(*a, **k)):
        r = _run_handler(tmp, {"OUT": 3.1}, {"OUT": 1.2}, confirm_op=False)
    assert not seen
    assert r.status == "PASS" and "op_confirmed" not in r.metrics
    assert r.metrics["op_confirmation"] == "skipped" and "confirm_op=false" in r.summary


@needs_gf
def test_handler_flags_wrong_supply_current_with_matching_port_voltage():
    with tempfile.TemporaryDirectory() as tmp:
        r = _run_handler(tmp, {"OUT": 2.39, "i(Vsupply0)": -11.7e-3},
                         {"OUT": 2.3905, "i(Vsupply0)": -29e-6})
    assert r.status == "FAIL" and r.metrics["op_confirmed"] is False
    issue = next(i for i in r.issues if i["code"] == "OP_UNCONFIRMED")
    assert "i(Vsupply0) [VDD]" in issue["message"] and "OUT" not in issue["message"].split("differs at")[1]
    assert r.metrics["supply_currents"]["VDD"] == -11.7e-3
    assert r.metrics["op"] == {"OUT": 2.39}        # requested probes only


@needs_gf
def test_handler_compares_every_supply_current_by_default():
    with tempfile.TemporaryDirectory() as tmp:
        r = _run_handler(tmp, {"OUT": 2.39}, {"OUT": 2.39})
    assert set(r.metrics["supply_currents"]) == {"VDD", "VSS"} and r.status == "PASS"


@needs_gf
@pytest.mark.parametrize("supplies", [{"VDD": "PWL(0 0 1u 3.3)", "VSS": 0}, {"VDD": 0, "VSS": 0}])
def test_handler_incomplete_ramp_is_partial_never_confirmed(supplies):
    with tempfile.TemporaryDirectory() as tmp:
        r = _run_handler(tmp, {"OUT": 2.39}, {"OUT": 2.39}, supplies=supplies)
    assert r.status == "PARTIAL" and r.metrics["op_confirmed"] is False
    issue = next(i for i in r.issues if i["code"] == "OP_RAMP_INCOMPLETE")
    assert issue["severity"] == "warning"
    if "VDD" in str(supplies["VDD"]) or isinstance(supplies["VDD"], str):
        assert "VDD" in issue["message"]


# -- slow regression: the real LDO pair -------------------------------------

LDO_ARGS = dict(pdk="sky130A", analysis="op", temp=-40,
                supplies={"VDD": 1.98, "VREF": 1.2, "VSS": 0}, probes=["VOUT", "i(Vsupply0)"])


def _ldo(netlist, **extra):
    with tempfile.TemporaryDirectory() as tmp:
        ctx = SimpleNamespace(path=lambda n: Path(tmp) / n, stage=lambda *_: None, design=None,
                              run_dir=Path(tmp))
        return hs.run({**LDO_ARGS, "netlist": str(SKY / netlist), **extra}, ctx)


@needs_sky
def test_ldo_pex_false_op_is_flagged_with_the_true_ramp_point():
    r = _ldo("ldo_v12_pex.spice", post_layout=True)
    # Some ngspice builds converge directly to the ramp solution. Require
    # independent ramp evidence in both cases and reject any third point.
    assert r.metrics["ramp"]["VOUT"] == pytest.approx(1.2033, abs=1e-3)
    if r.metrics["op"]["VOUT"] == pytest.approx(1.2033, abs=1e-3):
        assert r.status == "PASS" and r.metrics["op_confirmed"] is True
        assert not any(i["code"] == "OP_UNCONFIRMED" for i in r.issues)
        return
    assert r.status == "FAIL"
    assert any(i["code"] == "OP_UNCONFIRMED" for i in r.issues)
    assert r.metrics["op_confirmed"] is False
    assert r.metrics["op"]["VOUT"] == pytest.approx(1.979, abs=0.01)      # the false point


@needs_sky
def test_ldo_source_op_is_confirmed():
    r = _ldo("ldo_v12_source.spice")
    assert r.status == "PASS" and r.metrics["op_confirmed"] is True
    assert r.metrics["op"]["VOUT"] == pytest.approx(1.2033, abs=1e-3)


def test_provenance_fixture_headers():
    for name in ("ldo_v12_source.spice", "ldo_v12_pex.spice"):
        assert (SKY / name).read_text().startswith("* PROVENANCE")


# -- measure.* and PEX provenance ------------------------------------------

def test_measure_confirm_helper_reports_without_changing_values():
    from mg import measure
    ok = SimpleNamespace(confirm_op=lambda op, workdir=None: {
        "confirmed": True, "differences": [], "ramp": {}})
    bad = SimpleNamespace(confirm_op=lambda op, workdir=None: {
        "confirmed": False, "ramp": {"VREF": 1.2},
        "differences": [{"probe": "VREF", "op": 3.0, "ramp": 1.2, "tol": 0.1}]})
    boom = SimpleNamespace(confirm_op=mock.Mock(side_effect=RuntimeError("no ngspice")))
    w = []
    assert measure._confirm_op(ok, {"VREF": 1.2}, "/x", "", w) == {"op_confirmed": True}
    assert measure._confirm_op(bad, {"VREF": 3.0}, "/x", "[tt] ", w)["op_ramp"] == {"VREF": 1.2}
    assert "OP_UNCONFIRMED" in w[-1] and "[tt]" in w[-1]
    assert measure._confirm_op(boom, {"VREF": 1}, "/x", "", w) == {"op_confirmed": None}
    assert measure._confirm_op(ok, {}, "/x", "", w, enabled=False) == {"op_confirmed": None}


def test_pex_provenance_records_script_magic_rcfile_deck(tmp_path):
    from mg import checks
    (tmp_path / "pex_top.tcl").write_text(
        "extract path /x\nextract all\next2spice cthresh 0.01\next2spice -p /x -o y\nquit\n")
    prov = checks._pex_provenance({"MG_MAGIC": "/opt/magic", "MG_MAGIC_RCFILE": "/rc/x.magicrc"},
                                  {"patched_tech": "/t/patched.tech"}, str(tmp_path), "top", 2,
                                  {2: "C-coupled"})
    assert prov["extractor_script"].endswith("iic-pex.sh")
    assert prov["rcfile"] == "/rc/x.magicrc" and prov["deck"] == "/t/patched.tech"
    assert prov["mode"] == "C-coupled" and "extract all" in prov["extract_commands"]
    assert "technology default" in prov["extract_style"]
    assert json.loads((tmp_path / "pex_provenance.json").read_text())["magic_path"] == "/opt/magic"


# -- vref / ota: an unconfirmed op point caps the status at PARTIAL -----------

def _vref_out(oc):
    m = {"vref_v": 1.2, "tc_ppm_c": 10.0, "line_reg_mv_v": 1.0, "ivdd_ua": 5.0}
    if oc is not None:
        m["op_confirmed"] = oc
    return {"metrics": m, "conditions": {}, "per_corner": {"tt": dict(m)}, "corners": ["tt"],
            "data": {}, "warnings": []}


def _ota_out(oc):
    m = {"gain_db": 40.0, "bw_hz": 1e6, "ugf_hz": 1e8, "phase_margin_deg": 60.0}
    if oc is not None:
        m["op_confirmed"] = oc
    return {"metrics": m, "conditions": {}, "warnings": []}


def _measure_ctx(tmp_path):
    return SimpleNamespace(path=lambda n: tmp_path / n, stage=lambda *_: None, design=None,
                           run_dir=tmp_path)


@pytest.mark.parametrize("oc,status", [(True, "PASS"), (False, "PARTIAL"), (None, "PARTIAL")])
def test_vref_unconfirmed_op_caps_at_partial(tmp_path, oc, status):
    from mg.agent.handlers import measure as hm
    with mock.patch("mg.measure.measure_vref", return_value=_vref_out(oc)), \
            mock.patch.object(hm, "read_netlist", return_value=("* x", Path("x.spice"))), \
            mock.patch.object(hm, "ensure_pdk", return_value=True):
        r = hm.vref({"pdk": "gf180mcuD"}, _measure_ctx(tmp_path))
    assert r.status == status
    assert any(i["code"] == "OP_UNCONFIRMED" for i in r.issues) == (status == "PARTIAL")


@pytest.mark.parametrize("oc,status", [(True, "PASS"), (False, "PARTIAL"), (None, "PARTIAL")])
def test_ota_unconfirmed_op_caps_at_partial(tmp_path, oc, status):
    from mg.agent.handlers import measure as hm
    with mock.patch("mg.measure.measure_ota", return_value=_ota_out(oc)), \
            mock.patch.object(hm, "read_netlist", return_value=("* x", Path("x.spice"))), \
            mock.patch.object(hm, "ensure_pdk", return_value=True):
        r = hm.ota({"pdk": "gf180mcuD", "out": "OUT", "inp": "INP"}, _measure_ctx(tmp_path))
    assert r.status == status
    assert any(i["code"] == "OP_UNCONFIRMED" for i in r.issues) == (status == "PARTIAL")


def test_unconfirmed_op_never_hides_a_failed_spec(tmp_path):
    from mg.agent.handlers import measure as hm
    with mock.patch("mg.measure.measure_ota", return_value=_ota_out(False)), \
            mock.patch.object(hm, "read_netlist", return_value=("* x", Path("x.spice"))), \
            mock.patch.object(hm, "ensure_pdk", return_value=True), \
            mock.patch.object(hm, "apply", return_value=False):
        r = hm.ota({"pdk": "gf180mcuD", "out": "OUT", "inp": "INP", "spec": "x"},
                   _measure_ctx(tmp_path))
    assert r.status == "FAIL"


def test_pex_provenance_names_the_binary_the_run_used_not_a_stale_cache(tmp_path):
    from mg import checks, config
    stale = SimpleNamespace(path="/stale/magic", version_string="8.0.0")
    with mock.patch.dict(config._CACHE, {"magic": stale}):
        prov = checks._pex_provenance({"MG_MAGIC": "/run/magic"}, {}, str(tmp_path), "top", 2,
                                      {2: "C-coupled"})
        assert prov["magic_path"] == "/run/magic" and prov["magic_version"] is None
        prov = checks._pex_provenance({"MG_MAGIC": "/stale/magic"}, {}, str(tmp_path), "top", 2,
                                      {2: "C-coupled"})
        assert prov["magic_path"] == "/stale/magic" and prov["magic_version"] == "8.0.0"


@pytest.mark.parametrize("kind",["missing_tail","nonfinite_tail","single_sample"])
def test_confirmation_needs_complete_finite_settling_window(kind):
    ramp = ramp_result({"OUT":1.2},n=2 if kind=="single_sample" else 100)
    if kind=="missing_tail":
        ramp.x.append(ramp.x[-1]+1e-6)
    elif kind=="nonfinite_tail":
        ramp.get("OUT")[-1] = float("nan")
    assert not compare_op_ramp({"OUT":1.2},ramp)["confirmed"]


def test_long_ramp_retains_supply_rise():
    stub = SimpleNamespace(supplies={"VDD":3.3}, build_deck=lambda _, c:"Vsupply0 VDD 0 3.3\n"+"\n".join(c))
    deck, ramped, _ = TB.ramp_plan(stub,["OUT"],stop_s=.02)
    assert ramped==["VDD"] and "tran 2e-05 0.02" in deck
    with pytest.raises(ValueError):
        TB.ramp_plan(stub,["OUT"],stop_s=1e-6)
