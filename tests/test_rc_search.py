"""Professional macro search must compare the same physical and electrical evidence."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from mg.agent.envelope import Result
from mg.agent.handlers import rc_search
from mg.macro import MacroConfig, MacroConfigError
from mg.placement_opt.parasitics import ParasiticError


def checked(scale=1.):
    r = Result(tool="layout.generate").set("PASS", "checked layout")
    r.metrics.update(
        pdk="gf180mcuD", cell="dut", area_um2=50, all_pass=True,
        pex_evidence=dict(valid=True, complete=True, mode=3), macro=dict(status="PASS"),
        isolation=dict(requested="auto", effective="auto", contains_dnwell=False),
        matched_arrays={"a": dict(members=["a", "b"], units=[2, 2], grid=["A B B A"],
                                  centroid_error_um=0, dummy_gates=2)},
        diff_pairs=[dict(p="a", n="b")],
        capacitance_balance=dict(pairs=[dict(nets=["a", "b"], relative=-.02)]),
        rc=dict(port_r_ohm=scale, port_c_f=scale, total_c_f=scale, unmapped_r_ohm=0, worst_port_moment_s=scale,
                ports={"in": {}, "out": {}}))
    return r


def test_macro_roundtrip():
    assert "compact_rings" not in MacroConfig.from_dict().as_dict()
    assert MacroConfig.from_dict({"compact_rings": True}).as_dict()["compact_rings"] is True
    with pytest.raises(MacroConfigError):
        MacroConfig.from_dict({"compact_rings": 1})


def test_rc_aggregates_by_connected_port_and_excludes_supply_mesh(tmp_path):
    r = checked()
    pex = tmp_path / "dut.pex.spice"
    source = ".subckt dut in out vp vn\n.ends"
    pex.write_text(""".subckt dut in out vp vn
R1 in n 10
R2 out m 5
R3 vn sub 100000
R4 x y 30
C1 n sub 2f
C2 n m 1f
C3 vn vp 2f
.ends
""")
    r.artifacts["pex"] = str(pex)
    m = rc_search.measure(r, source, ["vp", "vn"])
    assert m["port_r_ohm"] == 15 and m["total_r_ohm"] == 100045 and m["unmapped_r_ohm"] == 30
    assert m["port_c_f"] * 1e15 == pytest.approx(4)
    assert m["total_c_f"] * 1e15 == pytest.approx(5)
    for bad in (source.replace("out", "other"),):
        with pytest.raises(ParasiticError, match="coverage"):
            rc_search.measure(r, bad, ["vp", "vn"])
    pex.write_text(pex.read_text().replace("R2 out m", "R2 out n"))
    with pytest.raises(ParasiticError, match="ambiguous"):
        rc_search.measure(r, source, ["vp", "vn"])
    r.metrics["pex_evidence"]["complete"] = False
    with pytest.raises(ParasiticError, match="verification"):
        rc_search.measure(r, source, ["vp", "vn"])


@pytest.mark.parametrize("change", [
    {"area_um2": 60}, {"matched_arrays": {}}, {"diff_pairs": []},
    {"isolation": {"effective": "dnwell"}}, {"capacitance_balance": {}},
    {"capacitance_balance": {"pairs": [{"nets": ["b", "a"], "relative": .03}]}},
])
def test_cheaper_trial_cannot_lose_evidence(change):
    base, trial = checked(), checked(.75)
    trial.metrics.update(change)
    assert rc_search.compare(base, trial)[0]


@pytest.mark.parametrize("field", ["port_r_ohm", "port_c_f", "total_c_f", "unmapped_r_ohm", "worst_port_moment_s"])
def test_no_tradeoff(field):
    base, trial = checked(), checked(.7)
    trial.metrics["rc"][field] = 1.1
    assert rc_search.compare(base, trial)[0]


def test_score_and_status():
    base, trial = checked(), checked(.75)
    assert rc_search.compare(base, trial) == ([], .75)
    trial.set("FAIL")
    assert rc_search.compare(base, trial)[0]
    assert rc_search.compare(base, base)[0]


def test_user_constraints():
    macro = {"compact_rings": False, "groups": [{"pins": ["a", "b"], "edge": "S"}]}
    args = dict(router={"via_cost": 5}, placement={"channel_x": 3.5})
    previous = deepcopy(macro)
    choices = dict(rc_search.variants(args, macro, None))
    assert set(choices) == {"compact_channels"}
    trial = choices["compact_channels"]
    assert trial["macro_config"] == macro == previous
    assert trial["placement"]["channel_x"] == 3.5
    assert trial["router"]["via_cost"] == 5


def test_selection_preserves_winner_and_isolates_trials(tmp_path, monkeypatch):
    from mg.agent.handlers import flow
    src = tmp_path / "dut.spice"
    src.write_text(".subckt dut in out vdd vss\n.ends")
    calls = []
    def call(tool, args, ctx, sub):
        assert "rc_candidates" not in args and "design" not in args
        assert args["isolation"] == "auto"
        calls.append(sub)
        result = checked({"rc_0": 1, "rc_1": .7, "rc_2": .8}[sub])
        folder = tmp_path / sub
        folder.mkdir()
        file = folder / "layout.json"
        file.write_text(json.dumps({"cell": sub}))
        result.artifacts["layout_json"] = str(file)
        return result
    monkeypatch.setattr(flow, "_call", call)
    monkeypatch.setattr(rc_search, "measure", lambda result, *_: result.metrics["rc"])
    result = rc_search.run(dict(layout_profile="professional", pdk="gf180mcuD", netlist=str(src), rc_candidates=3,
                                isolation="auto"), SimpleNamespace(run_dir=tmp_path))
    assert calls == ["rc_0", "rc_1", "rc_2"]
    assert result.metrics["rc_search"]["selected"] == "compact"
    assert json.loads((tmp_path / "layout.json").read_text())["cell"] == "rc_1"
    assert len(json.loads((tmp_path / "rc_search.json").read_text())["candidates"]) == 3


def test_first_moment_handles_parallel_paths_shorts_and_quiet_coupling():
    from mg.placement_opt.parasitics import summarize_pex
    netlist = """.subckt dut a b
R1 a x 20
R2 a x 20
R3 x y 0
R4 y z 5
C1 y 0 1p
C2 z b 2p
C3 x z 100p
.ends"""
    result = summarize_pex(netlist, ".subckt dut a b\n.ends", moment_ports=["a", "b"])
    # Elmore for the equivalent tree is 10*(1+2) + 5*2 ps.
    assert result["port_moments_s"]["a"] * 1e12 == pytest.approx(40)
    assert result["port_moments_s"]["b"] == 0
    assert "port_moments_s" not in summarize_pex(netlist, ".subckt dut a b\n.ends")


@pytest.mark.parametrize("change", [
    dict(rc_candidates=5), dict(verify=False), dict(pex_mode=2),
    dict(layout_profile="standard"), dict(macro_config={"enabled": False}),
])
def test_rc_preflight_rejects_incompatible_options(change):
    from mg.agent.cli import UsageError
    with pytest.raises(UsageError):
        rc_search.validate({"rc_candidates": 3, "layout_profile": "professional", **change})


def test_baseline_without_full_evidence_stops_search(tmp_path, monkeypatch):
    from mg.agent.handlers import flow
    src = tmp_path / "dut.spice"
    src.write_text(".subckt dut in out vdd vss\n.ends")
    def call(tool, args, ctx, sub):
        assert sub == "rc_0"
        r = checked()
        r.metrics["pex_evidence"]["complete"] = False
        return r
    monkeypatch.setattr(flow, "_call", call)
    result = rc_search.run(dict(layout_profile="professional", pdk="gf180mcuD", netlist=str(src), rc_candidates=3),
                           SimpleNamespace(run_dir=tmp_path))
    assert result.status == "PARTIAL"
    assert result.errors[0]["code"] == "RC_BASELINE_UNAVAILABLE"
    assert result.metrics["rc_search"]["evaluated"] == 1


def test_context_size_and_extracted_pair_survive_search():
    base, trial = checked(), checked(.75)
    for result in (base, trial):
        result.metrics.update(pdk="ihp-sg13g2", size_um=[34, 54], engine="DesignContext",
                              extracted_rc={"pair_balance": [
                                  dict(nets=["INP", "INN"], r_relative=.03, c_relative=.05)]})
    assert rc_search.compare(base, trial) == ([], .75)
    trial.metrics["size_um"] = [12, 60]
    assert "aspect ratio" not in rc_search.compare(base, trial)[0]
    trial.metrics.pop("extracted_rc")
    assert "extracted pair R/C mismatch" in rc_search.compare(base, trial)[0]
