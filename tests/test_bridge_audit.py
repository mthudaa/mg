"""Regression for excess space above M2 bridges in mixed MOS/passive cores."""

from types import SimpleNamespace

import klayout.db as db
import pytest

from mg.bridge_audit import audit_bridges
from mg.hybrid import _vertical_trims
from mg.unified_layout import ADAPTERS


def bundle(tech, *, tracks=1, free=0):
    # The last bridge faces a PMOS track. A wide supply on the same side
    # as an unrelated passive connection must not freeze the entire bank.
    layout = db.Layout()
    layout.dbu = 0.001
    cell = layout.create_cell("bundle")
    routes = []
    left = {}
    right = {"VDD": 25000}
    for index in range(tracks):
        net = f"link{index}"
        y = 10500 + index * 1150
        left[net], right[net] = 1000, 20000
        routes.append(dict(net=net, layer=2, start_nm=[1000, y], end_nm=[20000, y]))
        cell.shapes(layout.layer(*tech.metals[2])).insert(db.Box(770, y - 230, 20230, y + 230))
    top = 12000 + (tracks - 1) * 1150 + free
    channels = [
        dict(row=0, region="center", tracks_nm={"lower": 9000}),
        dict(row=1, region="center", tracks_nm={"upper": top}),
    ]
    guards = [
        dict(rows=[0], polarity="nmos", bounds_nm=[0, 0, 22000, 8000],
             device_bounds_nm=[0, 2000, 22000, 6000]),
        dict(rows=[1], polarity="pmos", bounds_nm=[0, top + 500, 22000, top + 7000],
             device_bounds_nm=[0, top + 2500, 22000, top + 5000]),
    ]
    plan = dict(
        strategy="weighted_channels", channels=channels, power_banks=["VDD"],
        spines_nm=dict(left=left, right=right), bridges_nm={1: 10500},
        bridge_tracks=tracks,
    )
    return plan, guards, routes, layout


@pytest.mark.parametrize("pdk", ADAPTERS)
@pytest.mark.parametrize("tracks,free", [(1, 3800), (2, 7250), (2, 4950)])
def test_reclaim_opa_bgr_ldo_gap_and_reject_old_gds(tmp_path, pdk, tracks, free):
    tech = ADAPTERS[pdk]
    plan, guards, routes, layout = bundle(tech, tracks=tracks, free=free)
    path = tmp_path / "original.gds"
    layout.write(str(path))
    readback = db.Layout()
    readback.read(str(path))
    with pytest.raises(ValueError, match="Unused M2 bridge slot"):
        audit_bridges(plan, guards, routes, tech, readback.top_cell())

    shifts = {}
    trial = SimpleNamespace(t=tech, floorplan=plan, rings=guards, hybrid={"extensions": {}})
    trims = _vertical_trims(trial, bridge_shifts=shifts)
    assert shifts == trims == {1: free // 20 * 20}
    plan, guards, routes, layout = bundle(tech, tracks=tracks, free=free - trims[1])
    result = audit_bridges(plan, guards, routes, tech, layout.top_cell())
    assert result["below_nm"] == 1500
    assert result["above_nm"] == 1500 + free % 20
    assert not result["wide"]


@pytest.mark.parametrize("problem", ["missing", "pitch", "origin", "metal"])
def test_bridge_check_does_not_trust_plan_or_trim_counter(problem):
    tech = ADAPTERS["sky130A"]
    plan, guards, routes, layout = bundle(tech, tracks=2)
    plan["bridge_compaction_nm"] = 99999
    if problem == "missing":
        routes.pop()
    elif problem == "pitch":
        routes[1]["start_nm"][1] += 1150
        routes[1]["end_nm"][1] += 1150
    elif problem == "origin":
        plan["bridges_nm"].clear()
    else:
        layout.top_cell().shapes(layout.layer(*tech.metals[2])).clear()
    with pytest.raises(ValueError, match="bridge"):
        audit_bridges(plan, guards, routes, tech, layout.top_cell())


def test_wide_bridge_and_extended_facing_pin_keep_their_clearance():
    tech = ADAPTERS["gf180mcuD"]
    plan, guards, routes, layout = bundle(tech, free=2000)
    plan["power_banks"].append("link0")
    trial = SimpleNamespace(t=tech, floorplan=plan, rings=guards, hybrid={"extensions": {}})
    assert _vertical_trims(trial, bridge_shifts={}) == {}
    assert audit_bridges(plan, guards, routes, tech, layout.top_cell())["wide"]
    plan["power_banks"].clear()
    plan["input_landing_nm"] = {"upper": 2000}
    assert audit_bridges(plan, guards, routes, tech, layout.top_cell())["above_nm"] == 1500
