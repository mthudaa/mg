"""Replay invariants and local CLI/MCP round trips for placement edits."""
from copy import deepcopy
import json
from pathlib import Path
from xml.etree import ElementTree

import pytest

from mg.placement_opt.interactive import edit_slots, selected_hints
from mg.placement_opt.planning import build_model
from mg.placement_opt.preview import estimate_rc


@pytest.fixture
def model():
    m = build_model({n: {"x": i*4, "y": 0} for i, n in enumerate("ABC")},
                    {n: [2, 2] for n in "ABC"}, groups=[["A", "B"]], fixed=["C"])
    m["grid_um"] = .005
    return m


def test_rigid_move_lock_unlock_and_optimizer_export(model):
    initial = deepcopy(model)
    first, offsets, locked = edit_slots(model, None, {"move": {"A": {"dy": 3}}, "lock": ["B"]})
    assert first["B"]["y"] == first["A"]["y"] == 3
    assert first["C"] == initial["placements"]["C"]
    state = dict(offsets=offsets, locked=locked)
    with pytest.raises(ValueError, match="unlock"):
        edit_slots(model, state, {"move": {"A": {"dy": 3}}})
    after, _, _ = edit_slots(model, state, {"unlock": ["B"], "move": {"B": {"y": -1}}})
    best = selected_hints({"interactive": dict(state, locked=[])}, first, after)
    assert edit_slots(model, best["interactive"], {})[0] == after
    assert initial == model


@pytest.mark.parametrize("bad", [
    {"unlock": ["C"]}, {"move": {"A": {"x": 4}}}, {"move": {"A": {"x": 0.001}}},
    {"move": {"D": {"y": 5}}}, {"move": {"A": {"dx": True}}},
    {"move": {"C": {"y": 4}}}, {"move": {"A": {"x": 1, "dy": 4}}},
    {"move": {"A": {"dx": 1}, "B": {"dx": 2}}}, {"lock": "A"},
    {"move": {"B": {"x": float("nan")}}}, {"size": {"A": {"nf": 4}}},
])
def test_invalid_edit_is_atomic(model, bad):
    old = deepcopy(model)
    with pytest.raises(ValueError):
        edit_slots(model, None, bad)
    assert old == model


def test_hpwl_ignores_supply_and_does_not_mix_pdks():
    pins = [dict(dev=n, term="gate", net="in", x=x, y=y)
            for n, x, y in [("A", 0, 0), ("B", 3, 4)]]
    nets = {"in": dict(degree=2, power=False, ground=False),
            "vss": dict(degree=1, power=False, ground=True)}
    r = estimate_rc("gf180mcuD", pins, nets)
    assert r["nets"]["in"]["wire_r_ohm"] == pytest.approx(7*.09/.28)
    assert r["nets"]["in"]["area_c_ff"] == pytest.approx(.28*(3*.30 + 4*.28))
    assert r["incomplete_nets"] == []
    assert estimate_rc("sky130A", pins, nets)["summary"]["status"] == "NOT AVAILABLE"


def test_mcp_edit_replay_and_stale_isolation(tmp_path, monkeypatch):
    pytest.importorskip("glayout")
    from mg.agent.mcp import call_tool
    monkeypatch.setenv("MG_OUT", str(tmp_path))
    args = dict(netlist=str(Path(__file__).parent / "netlists/inverter.spice"), isolation="dnwell")
    first = call_tool("layout_edit", dict(args, edits={"lock": ["XM1n"]}))
    if first["status"] == "NOT AVAILABLE":
        pytest.skip(first["summary"])
    assert first["status"] == "PASS", first
    args["hints"] = first["artifacts"]["hints"]
    before = Path(args["hints"]).read_bytes()
    assert ElementTree.parse(first["artifacts"]["preview"]).getroot().tag.endswith("svg")
    device = json.loads(Path(first["artifacts"]["layout_json"]).read_text())["devices"]["XM1n"]
    slots = first["metrics"]["slots"]
    assert device["x"] > slots["XM1n"]["x"]
    bad = call_tool("layout_edit", dict(args, edits={"move": {"XM1n": {"dx": 1}}}))
    assert bad["status"] == "FAIL" and bad["issues"][0]["code"] == "HINT_EDIT_INVALID"
    assert "hints" not in bad["artifacts"]
    moved = call_tool("layout_edit", dict(args, edits={"move": {"XM1p": {"dy": 1}}}))
    assert moved["status"] == "PASS", moved
    assert moved["metrics"]["placement_weighted_hpwl"] > first["metrics"]["placement_weighted_hpwl"]
    assert moved["metrics"]["slots"]["XM1n"] == slots["XM1n"]
    assert moved["metrics"]["slots"]["XM1p"]["y"] == pytest.approx(slots["XM1p"]["y"]+1)
    stale = call_tool("layout_plan", dict(args, isolation="auto"))
    assert stale["status"] == "FAIL" and stale["issues"][0]["code"] == "HINT_EDIT_STALE"
    assert Path(args["hints"]).read_bytes() == before


def test_centroid_is_rigid_across_revisions(tmp_path, monkeypatch):
    pytest.importorskip("glayout")
    from mg.agent.mcp import call_tool
    monkeypatch.setenv("MG_OUT", str(tmp_path))
    args = dict(netlist=str(Path(__file__).parent / "benchmarks/gf180/ota_5t.spice"),
                isolation="dnwell")
    first = call_tool("layout_edit", args)
    if first["status"] == "NOT AVAILABLE":
        pytest.skip(first["summary"])
    assert first["status"] == "PASS", first
    args["hints"] = first["artifacts"]["hints"]
    moved = call_tool("layout_edit", dict(args, edits={"move": {"XM1": {"dy": -1}}, "lock": ["XM5"]}))
    assert moved["status"] == "PASS", moved
    old, new = first["metrics"], moved["metrics"]
    for n, pos in old["slots"].items():
        assert new["slots"][n]["x"] == pos["x"]
        assert new["slots"][n]["y"] == pytest.approx(pos["y"] - (n in ("XM1", "XM2")))
    assert new["matched_arrays"]["ARRAY_XM1_XM2"]["grid"] == ["A B B A"]
    assert new["matched_arrays"] == old["matched_arrays"]
    invalid = call_tool("layout_edit", dict(args, edits={"move": {"XM1": {"dx": 1}}}))
    assert invalid["status"] == "FAIL" and invalid["issues"][0]["code"] == "HINT_EDIT_INVALID"
