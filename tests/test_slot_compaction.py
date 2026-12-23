"""Post-vote clearance budgeting and rigid movement of real layout shapes."""

import klayout.db as db
import pytest

from mg.slot_compaction import CLEARANCE, GRID, MAX_STEPS, _gaps, _plan, _windows, compact
from mg.unified_layout import ADAPTERS, Array


def test_disjoint_strips_share_one_guard_budget_and_stop_on_grid():
    gaps = [(1, 0, 9000, 3559)]
    windows = [(100, 2300), (3000, 6500), (7000, 7600)]
    cuts = _plan(gaps, windows)
    assert [amount for _, amount, _ in cuts] == [2460, 1080]
    assert all(amount % GRID == 0 for _, amount, _ in cuts)
    assert _plan([(1, 0, 9000, 19)], windows) == []
    assert _plan(gaps, [(200, 200 + CLEARANCE + 19)]) == []


def test_iteration_limit_and_determinism():
    gaps = [(1, 0, 500000, 250000)]
    windows = [(i, i + 2000) for i in range(0, 490000, 3000)]
    cuts = _plan(gaps, windows)
    assert len(cuts) == MAX_STEPS
    assert _plan(gaps, windows[::-1]) == cuts


def test_obstacles_are_unioned_and_nested_pads_do_not_create_gaps():
    intervals = [(3000, 3600), (0, 1200), (100, 200), (800, 1400)]
    assert list(_windows(intervals)) == [(1400, 3000)]


def bank(row, y, polarity):
    return dict(
        bounds_nm=[0, y, 6000, y + 4000],
        device_bounds_nm=[1000, y + 1500, 5000, y + 2500],
        polarity=polarity,
        rows=[row],
    )


def test_existing_well_seam_is_never_closed():
    rings = [bank(0, 0, "pmos"), bank(1, 7700, "pmos")]
    assert not list(_gaps(rings, 1460))
    rings[1] = bank(1, 7900, "pmos")
    assert list(_gaps(rings, 1460)) == [(1, 4000, 7900, 200)]


def routed_array(pdk):
    a = Array(ADAPTERS[pdk], "compact_test")
    a.rings = [bank(0, 0, "nmos"), bank(1, 13000, "pmos")]
    for ring in a.rings:
        a.put(a.t.metals[1], db.Box(*ring["bounds_nm"]))
    a.floorplan = dict(
        strategy="weighted_channels",
        spines_nm={},
        channels=[dict(unit_y_nm=[14500, 15500], tracks_nm={"out": 12000})],
        power_rails={"vdd": dict(y_nm=18000)},
        bridges_nm={1: 12000},
    )
    a.wire("out", 3, 3000, 3000, 15000)
    a.wire("out", 2, 2000, 12000, 3000)
    a.join("out", 2, 3000, 12000, single=True)
    a.pin("out", 3000, 15000)
    a.devices["Q"] = dict(center_nm=[3000, 15000], x=2, y=14.5)
    return a


@pytest.mark.parametrize("pdk", ("gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l"))
def test_final_cut_preserves_pads_and_snapshot_without_reclaiming_twice(pdk):
    a = routed_array(pdk)
    routes = {"out": {"after_nm": 13000}}
    matches = [dict(centroids_nm=[[3000, 15000]])]
    dims = compact(a, (6000, 19000), matches, [], routes)
    saved = 19000 - dims[1]
    assert saved == a.floorplan["post_route_compaction_nm"] > 0
    assert a.floorplan["channels"][0]["tracks_nm"]["out"] == 12000 - saved
    assert a.floorplan["power_rails"]["vdd"]["y_nm"] == 18000 - saved
    assert a.floorplan["bridges_nm"][1] == 12000 - saved
    assert a.devices["Q"]["y"] == (14500 - saved) / 1000
    assert matches[0]["centroids_nm"] == [[3000, 15000 - saved]]
    assert a.terminals[-1][-1] == a.pins["out"][2].center().y == 15000 - saved
    assert a.routes[0]["end_nm"][1] == 15000 - saved
    assert routes["out"]["after_nm"] == sum(a.length["out"].values()) == 13000 - saved
    cuts = a.cell.shapes(a.layout.layer(*a.t.vias[1]))
    assert [s.bbox().center().y for s in cuts.each()] == [12000 - saved]
    assert compact(a, dims, matches, [], routes) == dims


def test_matched_vertical_wire_blocks_cut():
    a = routed_array("gf180mcuD")
    dims = (6000, 19000)
    assert compact(a, dims, [], [{"p": "out", "n": "ref"}], {}) == dims
    assert a.floorplan["post_route_steps"] == []


def test_recover_space_only_after_pex_overshoot_and_valid_probes():
    from types import SimpleNamespace

    from mg.agent.handlers.hybrid_balance import _smaller_landing

    def result(space, cap, error=None):
        return SimpleNamespace(
            status="FAIL" if error else "PASS",
            errors=[{"code": error}] if error else [],
            metrics={
                "floorplan": {"post_route_compaction_nm": space},
                "extracted_rc": {
                    "port_capacitance_ff": {"P": cap, "N": 10.0},
                    "pair_balance": [{"nets": ["P", "N"]}],
                },
            },
        )

    probes = [result(660, 9), result(180, 9.6, "PAIR_RC"), result(0, 10.1)]
    pads = [{}, {"P": 500}, {"P": 1500}]
    assert _smaller_landing(probes, pads) == {"P": 1200}
    assert _smaller_landing(probes + [result(0, 9.95)], pads + [{"P": 1200}]) is None
    assert _smaller_landing([*probes[:2], result(660, 10.1)], pads) is None
    assert _smaller_landing([*probes[:2], result(0, 9.95)], pads) is None
    assert _smaller_landing([probes[0], result(180, 9.6, "DRC"), probes[2]], pads) is None
