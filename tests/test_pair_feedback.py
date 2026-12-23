"""Professional RC refinement must preserve sign-off, matching and manual intent."""
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest
from mg.agent.envelope import Result
from mg.agent.handlers import pair_feedback as feedback


def sample(root, skew=0.12):
    path = root / "design.spice"
    path.write_text(".subckt pair a b\n.ends pair\n")
    result = Result(tool="layout.generate", status="PASS")
    result.artifacts["sch_spice"] = str(path)
    result.metrics.update(
        engine="DesignContext", cell="pair", pdk="sky130A", layout_profile="professional",
        pex=True, pex_mode=3, pex_evidence=dict(mode=3, valid=True, complete=True),
        all_pass=True, magic_clean=True, drc_signoff="PASS", lvs_match=True, internal_clean=True,
        final_outline=dict(area_um2=100, within_limits=True), wire_length_um=100, vias=40,
        diff_pairs=[dict(p="a", n="b")], unbalanced_pairs=[],
        finger_bridges=dict(bridged=["A"], partial=["B"]),
        extracted_rc=dict(
            pair_balance=[dict(nets=["a", "b"], r_relative=0.01, c_relative=skew)],
            max_port_to_terminal_ohm=dict(a=30, b=30), port_capacitance_ff=dict(a=10, b=10),
            discrete_capacitance_ff=100, unresolved_ports=[],
        ),
    )
    return result


@pytest.mark.parametrize("key", [
    "router", "placement", "macro_config", "config", "edits", "hints", "isolation",
    "rc_candidates", "fixed_geometry", "pdk_path", "design",
])
def test_explicit_overrides_never_implicitly_search(key):
    assert not feedback.automatic(dict(layout_profile="professional", **{key: {}}))
    assert not feedback.automatic({})
    assert feedback.automatic(dict(layout_profile="professional"))


@pytest.mark.parametrize("field,value", [
    ("magic_clean", False), ("drc_signoff", "FAIL"), ("lvs_match", False), ("internal_clean", False),
    ("pex_mode", 2), ("pex_evidence", dict(valid=True, complete=False, mode=3)),
    ("wire_length_um", float("nan")), ("unbalanced_pairs", ["a"]), ("pdk", "unsupported"),
])
def test_missing_proof_blocks_candidate(tmp_path, field, value):
    trial = sample(tmp_path)
    trial.metrics[field] = value
    assert feedback.measure(trial) is None


def test_reject_worse_coverage_load_or_schematic(tmp_path):
    base = sample(tmp_path)
    good = sample(tmp_path, 0.03)
    old = feedback.measure(base)

    def rejection(trial):
        return feedback.compare(base.metrics, trial.metrics, old, feedback.measure(trial))

    assert rejection(good) is None
    bad = deepcopy(good)
    bad.metrics["extracted_rc"]["max_port_to_terminal_ohm"]["b"] = 100
    assert rejection(bad) == "peak terminal load"
    bad = deepcopy(good)
    bad.metrics["finger_bridges"]["bridged"] = ["B"]
    assert rejection(bad) == "lost finger access"
    bad = deepcopy(good)
    bad.metrics["extracted_rc"]["pair_balance"][0]["c_relative"] = float("nan")
    assert rejection(bad) == "incomplete verification or extraction"
    bad = deepcopy(good)
    bad.metrics["vias"] += 5
    assert rejection(bad) == "routing cost"
    (tmp_path / "design.spice").write_text("different reference")
    assert rejection(good) == "changed LVS reference"


def test_best_verified_grid_and_view_use_the_same_child(tmp_path, monkeypatch):
    from mg.agent.handlers import flow, layout
    ctx = SimpleNamespace(run_dir=tmp_path)
    base = sample(tmp_path)
    calls = []
    def attempt(tool, args, parent, sub):
        assert tool == "layout.generate" and not feedback.automatic(args)
        calls.append(sub)
        trial = sample(tmp_path, 0.04 if len(calls) == 1 else 0.001)
        if len(calls) == 2:
            trial.metrics["internal_clean"] = False
        child = parent.run_dir / sub
        child.mkdir()
        (child / "layout.json").write_text(json.dumps(dict(cell=sub, size_um=[10, 10])))
        return trial

    monkeypatch.setattr(flow, "_call", attempt)
    winner = feedback.refine({"layout_profile": "professional"}, ctx, base)
    assert len(calls) == 2
    assert winner.metrics["pair_feedback"]["selected"] == "pair_grid_1"
    assert layout.view(dict(run=str(tmp_path), format="json"), ctx).data["layout"]["cell"] == "pair_grid_1"
    assert feedback.refine({}, ctx, winner) is winner
    assert len(calls) == 2


@pytest.mark.parametrize("pdk", ["ihp-sg13g2", "ihp-sg13cmos5l"])
def test_ihp_uses_channel_feedback_only_after_signoff(tmp_path, monkeypatch, pdk):
    from mg.agent.handlers import flow

    base = sample(tmp_path, 0.08)
    base.metrics["pdk"] = pdk
    channels = []

    def attempt(tool, args, parent, sub):
        channels.append(args["placement"]["channel_y"])
        trial = deepcopy(base)
        pair, = trial.metrics["extracted_rc"]["pair_balance"]
        pair["c_relative"] = 0.001 if len(channels) == 1 else 0.04
        trial.metrics["pex_evidence"]["complete"] = len(channels) != 1
        return trial

    monkeypatch.setattr(flow, "_call", attempt)
    winner = feedback.refine({"layout_profile": "professional"}, SimpleNamespace(run_dir=tmp_path), base)
    assert channels == [3.5, 4.0]
    assert winner.metrics["pair_feedback"]["selected"] == "pair_grid_2"
    assert winner.metrics["pdk"] == pdk


def test_equal_worst_skew_requires_no_tradeoffs(tmp_path):
    base = feedback.measure(sample(tmp_path))
    improved = deepcopy(base)
    improved["total_c"] -= 1
    assert feedback._better(improved, base)
    for key in ("wire", "area", "vias"):
        worse = deepcopy(improved)
        worse[key] += 1
        assert not feedback._better(worse, base)


def test_professional_grid_four_has_consistent_view_and_immutable_request(tmp_path, monkeypatch):
    from mg.agent.handlers import flow, layout

    ctx = SimpleNamespace(run_dir=tmp_path)
    base = sample(tmp_path)
    base.metrics["matched_arrays"] = {"X": {"origin": "diff_pair", "grid": ["A B B A"]}}
    base.metrics["diff_pairs"].append(dict(n="y", p="x"))
    base.metrics["inferred_pin_groups"] = [dict(pins=["a", "b"], edge="N")]
    requests = []

    def trial(tool, args, parent, sub):
        requests.append(args)
        attempt = deepcopy(base)
        attempt.metrics["extracted_rc"]["pair_balance"][0]["c_relative"] = 0.12 - len(requests) * 0.02
        child = parent.run_dir / sub
        child.mkdir()
        (child / "layout.json").write_text(json.dumps(dict(cell=sub, size_um=[10, 10])))
        return attempt

    monkeypatch.setattr(flow, "_call", trial)
    args = dict(layout_profile="professional")
    winner = feedback.refine(args, ctx, base)
    assert args == dict(layout_profile="professional")
    assert winner.metrics["pair_feedback"]["selected"] == "pair_grid_4"
    assert len(requests) == 4
    assert requests[-1]["placement"] == {"trim_gate_bus": "west"}
    assert requests[-1]["router"]["pair_pin_tracks"] == 2
    assert layout.view(dict(run=str(tmp_path), format="json"), ctx).data["layout"]["cell"] == "pair_grid_4"


@pytest.mark.parametrize("value", [True, -1, 0.5, "3"])
def test_invalid_pin_spacing_is_rejected(value):
    from mg.router import RouterConfig
    with pytest.raises(ValueError, match="pair_pin_tracks"):
        RouterConfig(pair_pin_tracks=value)


def test_gf180_inferred_pitch_preserves_the_best_grid(tmp_path, monkeypatch):
    from mg.agent.handlers import flow

    base = sample(tmp_path)
    base.metrics.update(pdk="gf180mcuD", inferred_pin_groups=[dict(pins=["a", "b"], edge="N")])
    calls = []

    def trial(tool, args, parent, sub):
        calls.append(args)
        attempt = deepcopy(base)
        skew = (0.06, 0.09, 0.11, 0.015)[len(calls) - 1]
        attempt.metrics["extracted_rc"]["pair_balance"][0]["c_relative"] = skew
        return attempt

    monkeypatch.setattr(flow, "_call", trial)
    winner = feedback.refine({}, SimpleNamespace(run_dir=tmp_path), base)
    assert calls[-1] == {"router": {"margin": 6.5, "pair_pin_tracks": 2}, "placement": {"channel_y": 5.0}}
    assert winner.metrics["pair_feedback"]["target_met"]
    assert winner.metrics["pair_feedback"]["selected"] == "pair_grid_4"


def test_pair_imbalance_can_seed_but_cannot_win(tmp_path, monkeypatch):
    from mg.agent.handlers import flow

    base = sample(tmp_path, skew=0.01)
    base.metrics["unbalanced_pairs"] = [dict(p="a", n="b", vias_p=9, vias_n=10)]
    base.issue("PAIR_IMBALANCE", "Unequal via count")
    base.set("FAIL")
    assert feedback.measure(base) is None
    assert feedback.measure(base, reference_only=True)
    monkeypatch.setattr(flow, "_call", lambda *args: deepcopy(base))
    winner = feedback.refine({}, SimpleNamespace(run_dir=tmp_path), base)
    assert winner.status == "FAIL"
    assert not winner.metrics["pair_feedback"]["target_met"]


def test_gf180_repair_requires_passing_via_balance(tmp_path, monkeypatch):
    from mg.agent.handlers import flow

    base = sample(tmp_path)
    base.metrics.update(pdk="gf180mcuD", inferred_pin_groups=[{"pins": ["a", "b"]}],
                        unbalanced_pairs=[{"p": "a", "n": "b", "vias_p": 10, "vias_n": 9}])
    base.issue("PAIR_IMBALANCE", "Pair failed verification")
    base.set("FAIL")
    requests = []

    def reroute(tool, args, parent, sub):
        requests.append(args)
        clean = sample(tmp_path, skew=0.01)
        clean.metrics["pdk"] = "gf180mcuD"
        clean.metrics["inferred_pin_groups"] = base.metrics["inferred_pin_groups"]
        return clean

    monkeypatch.setattr(flow, "_call", reroute)
    winner = feedback.refine({}, SimpleNamespace(run_dir=tmp_path), base)
    assert len(requests) == 1
    assert requests[0]["router"]["pair_pin_tracks"] == 2
    assert winner.status == "PASS" and winner.metrics["pair_feedback"]["target_met"]
    assert not winner.metrics["unbalanced_pairs"]


@pytest.mark.parametrize("reverse", [False, True])
def test_gf180_wider_trial_requires_same_light_side(tmp_path, monkeypatch, reverse):
    from mg.agent.handlers import flow

    base = sample(tmp_path)
    base.metrics.update(pdk="gf180mcuD", inferred_pin_groups=[{"pins": ["a", "b"]}])
    bad = deepcopy(base)
    bad.metrics["unbalanced_pairs"] = [{"p": "a", "n": "b", "vias_p": 10, "vias_n": 9}]
    bad.issue("PAIR_IMBALANCE", "Pair failed verification")
    bad.set("FAIL")
    requests = []

    def reroute(tool, args, parent, sub):
        requests.append(args)
        clean = deepcopy(base)
        rc = clean.metrics["extracted_rc"]
        rc["pair_balance"][0]["c_relative"] = (0.09, 0.05, 0.01)[len(requests) - 1]
        rc["port_capacitance_ff"]["b" if reverse and len(requests) > 1 else "a"] = 9
        return clean

    monkeypatch.setattr(flow, "_call", reroute)
    monkeypatch.setattr(feedback, "_reinforcement", lambda _: {"a": {"met2": 1.80}, "b": {"met3": 0.03}})
    winner = feedback.refine({}, SimpleNamespace(run_dir=tmp_path), bad)
    assert len(requests) == (2 if reverse else 3)
    assert requests[1]["router"]["pair_reinforce"]["a"]["met2"] == 1.80
    if not reverse:
        assert requests[2]["router"]["pair_reinforce"]["a"]["met2"] == 2.50
    assert winner.metrics["pair_feedback"]["target_met"] == (not reverse)
