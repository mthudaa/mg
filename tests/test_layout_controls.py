"""Public regression tests for layout controls. No process kit required."""
from copy import deepcopy

import pytest

from mg.agent.envelope import Result
from mg.agent.handlers import area_search
from mg.component_layout import component_slots
from mg.unified_layout import check_unit_centers


def candidate(area=100):
    result = Result(tool="layout.generate").set("PASS")
    result.metrics.update(all_pass=True, drc=True, drc_signoff="PASS", internal=True,
                          lvs=True, pex=True, pex_evidence=dict(valid=True, complete=True, mode=3),
                          final_outline=dict(area_um2=area), units=4, dummy_count=2,
                          centroid_groups=[dict(status="PASS", members=["RA", "RB"])])
    result.artifacts.update(gds="array.gds", pex="array.pex.spice")
    return result


@pytest.mark.parametrize("override", [
    {"lvs": False}, {"drc_signoff": "NOT RUN"}, {"pex_evidence": {"mode": 1, "valid": True}},
    {"units": 2}, {"dummy_count": 0}, {"centroid_groups": []},
])
def test_smaller_area_does_not_excuse_unverified_geometry(override):
    trial = candidate(20)
    trial.metrics.update(override)
    assert area_search.compare(candidate(), trial)


def test_area_search_honors_trial_budget_and_keeps_best(tmp_path, monkeypatch):
    from mg.agent.handlers import flow
    from types import SimpleNamespace

    seen = []

    def evaluate(tool, args, ctx, name):
        policy = args["hints"]["resistor_orientation"]
        seen.append(policy)
        return candidate({"auto": 100, "R0": 120, "prefer_R90": 85}[policy])

    monkeypatch.setattr(flow, "_call", evaluate)
    ctx = SimpleNamespace(run_dir=tmp_path)
    best = area_search.run({}, ctx, max_trials=1)
    assert seen == ["auto", "prefer_R90"]
    assert best.metrics["area_search"]["selected"] == "prefer_R90"
    assert best.metrics["area_search"]["saving_pct"] == pytest.approx(15)
    assert area_search.run({"hints": {"fixed": {"RA": {"x": 10, "y": 10}}}}, ctx).status == "FAIL"


def test_centers_must_include_every_unit_and_dummy():
    slots = {"X1[0]": [1230, 4560], "Xdummy": [3500, 3200]}
    devices = {key: dict(center_nm=point[:]) for key, point in slots.items()}
    check_unit_centers(devices, slots)
    changed = deepcopy(slots)
    changed["X1[0]"][0] += 5
    with pytest.raises(ValueError, match="required center"):
        check_unit_centers(devices, changed)
    del slots["Xdummy"]
    with pytest.raises(ValueError, match="every physical unit"):
        check_unit_centers(devices, slots)


def test_component_origins():
    good = {"core": [5000, 125000, "R0"], "L1": [25000, 100000, "MX"]}
    assert component_slots(good) == 125000
    for item in ([0, 125000, "MX"], [25123, 0, "R0"], [-5, 0, "MX"], [20, 0, "R90"]):
        with pytest.raises(ValueError):
            component_slots({**good, "L1": item})
