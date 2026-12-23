"""Regression checks for RC selection and shared channel assignment."""
import pytest
import klayout.db as db

from mg.direct_routes import Link, candidates, method, shorten
from mg.route_cost import assign_channels
from mg.unified_layout import ADAPTERS, Array


def test_nominal_cost_uses_physical_layer_and_via():
    model = ADAPTERS["sky130A"].route_model
    free = {2: db.Region(), 3: db.Region()}
    m2 = model.estimate(Link(((2, 0, 0, 4600, 0),), frozenset()), free)
    m3 = model.estimate(Link(((3, 0, 0, 0, 4600),), frozenset()), free)
    via = model.estimate(Link(((3, 0, 0, 0, 4600),), frozenset({(0, 0)})), free)
    assert m2.r_ohm == pytest.approx(1.25)
    assert m3.r_ohm == pytest.approx(0.47)
    assert via.r_ohm == pytest.approx(0.47 + 3.41)
    assert via.cost(m2) > m3.cost(m2)
    assert m2.c_ff == pytest.approx(4.6 * (18.430 * .46 + 2 * 32.926) / 1000)


def test_nearby_metal_breaks_tie_between_identical_length_routes():
    model = ADAPTERS["gf180mcuD"].route_model
    near = {2: db.Region(db.Box(-500, 0, 5000, 400)), 3: db.Region()}
    first, second = [model.estimate(Link(((2, 0, y, 4000, y),), frozenset()), near) for y in (0, 2000)]
    assert first.r_ohm == second.r_ohm
    assert first.c_ff == second.c_ff
    assert first.cost(first) > second.cost(first)


def test_channel_choice_preserves_clearance_and_prefers_high_fanout():
    spans = {"p": (0, 1000), "q": (4000, 5000), "r": (500, 6000)}
    count, tracks = assign_channels(spans, {"p": [1], "q": [1], "r": [1, 2, 3]})
    assert count == 2
    assert tracks["p"] == tracks["q"] == 1
    assert tracks["r"] == 0


@pytest.mark.parametrize("pdk", ADAPTERS)
def test_live_choice_on_shared_net_keeps_pin_and_removes_obsolete_track(pdk):
    array = Array(ADAPTERS[pdk], "bank")
    array.floorplan = {"fitted_spines": True, "spines_nm": {"left": {"a": 1000}}}
    for i, x in enumerate([4000, 7000, 10000]):
        array.terminals.append((f"Q{i}.G", "a", 1, x, 2000))
        array.join("a", 1, x, 2000, single=True)
        for y in (2000, 6000):
            array.join("a", 2, x, y, single=True)
        array.wire("a", 3, x, 2000, 6000)
    array.wire("a", 2, 1000, 6000, 10000)
    array.join("a", 2, 1000, 6000, single=True)
    array.pin("a", 1000, 6000)
    summary = shorten(array, [])["a"]
    choice = array.route_choices["a"]
    assert summary["kind"] == "shared" and summary["after_nm"] < summary["before_nm"]
    assert choice["selected_cost"] < choice["baseline_cost"]
    assert choice["method"] == "elbow"
    assert choice["selected"]["c_ff"] < choice["baseline"]["c_ff"]
    assert any(r["layer"] == 2 and r["start_nm"][1] == 2000 for r in array.routes)
    assert array.floorplan["spines_nm"]["left"]["a"] == 1000
    assert len(array.launches["a"]) == 3


def test_elbow_and_both_bus_orientations_available():
    paths = candidates([(2, 0, 0), (2, 5000, 9000)], [])
    assert {"horizontal_bus", "vertical_spine", "elbow"} <= {method(p) for p in paths}


def test_cut_bins_preserve_pitch_at_edges_and_negative_coordinates():
    from mg.direct_routes import _cuts_clear

    assert _cuts_clear({(-820, 0), (0, 0), (820, 0), (0, 820)})
    assert not _cuts_clear({(-1, -1), (818, 818)})
    assert not _cuts_clear({(819, 819), (820, 820)})
    assert _cuts_clear({(x * 820, 0) for x in range(1024)})


def test_route_neck_patch_is_local_and_respects_foreign_spacing():
    from types import SimpleNamespace

    from mg.router import BoundingBox, RouterConfig, _same_net_step_fills

    rules = SimpleNamespace(
        manufacturing_grid=lambda: .005,
        min_width=lambda layer: .28,
        min_spacing=lambda layer: .28,
        layer_tuple=lambda layer: (42, 0),
    )

    def repairs(obstacles):
        routes = {("met3", "p"): [
            BoundingBox(56.41, 65.895, 58.4, 66.175),
            BoundingBox(55.94, 66.135, 56.50, 101.375),
        ]}
        return _same_net_step_fills(
            SimpleNamespace(rules=rules), RouterConfig(verbosity=0),
            routes, {}, {"met3": obstacles}, runs_only=True,
        )

    assert repairs([]) == [
        ([[56.13, 65.855], [56.78, 65.855], [56.78, 66.455], [56.13, 66.455]], (42, 0))
    ]
    assert not repairs([(BoundingBox(56.9, 66.5, 57.5, 67.), "other")])


def test_pex_landing_only_extends_on_a_converging_slope():
    from mg.agent.handlers.hybrid_balance import _extend_saturated

    base = dict(pair_balance=[dict(nets=["a", "b"])], port_capacitance_ff={"a": 1, "b": 4})
    changes = [{"a": 1300}, {"a": 1800}]
    probes = [{"a": 2, "b": 4}, {"a": 3, "b": 4}]
    assert _extend_saturated(base, probes, changes) == {"a": 2200}
    assert _extend_saturated(base, probes[::-1], changes) == {"a": 1800}
    assert _extend_saturated(base, [probes[0], {"a": 5, "b": 4}], changes) == {"a": 1800}
    assert changes[-1] == {"a": 1800}


def test_polarity_limits_are_hard_constraints_before_rc_ranking():
    from mg.direct_routes import _slot_bounds
    from mg.ihp_layout import _check_slot_sides

    devices = {
        "n": dict(row=0, kind="nmos", y=1, h=2),
        "p": dict(row=1, kind="pmos", y=6, h=3),
    }
    slots = [
        dict(row=0, polarity="nmos", slot_side="above", unit_y_nm=[1000, 3000], tracks_nm={"g": 4000}),
        dict(row=1, polarity="pmos", slot_side="below", unit_y_nm=[6000, 9000], tracks_nm={"g": 4000}),
    ]
    assert _slot_bounds(slots, "g") == (3230, 5770)
    errors = []
    _check_slot_sides(slots, devices, errors)
    assert not errors
    slots[0]["tracks_nm"]["g"] = 3229
    slots[1]["tracks_nm"]["g"] = 5771
    _check_slot_sides(slots, devices, errors)
    assert len(errors) == 2


def test_internal_mos_slots_do_not_create_extra_supply_rows():
    from mg.hybrid import Band, _orient_mos_slots

    rows = []
    for kind in ("nmos", "nmos", "pmos", "pmos"):
        rail = "vss" if kind == "nmos" else "vdd"
        tile = (dict(nodes=("drain", "gate", "source", rail)),)
        rows.append(Band(kind, [tile], 4000, 1000, ("drain", "gate", "source")))
    _orient_mos_slots(rows, "vdd", "vss", 0, True)
    assert [r.inward for r in rows] == [1, 1, -1, -1]
    assert [r.supply for r in rows] == ["vss", "", "", "vdd"]
    for row in rows:
        assert row.below == (row.nets if row.kind == "pmos" else ())


def test_private_gap_only_for_two_rows_of_one_polarity():
    from mg.direct_routes import _direct_gap

    lower = dict(slot_side="below", polarity="pmos", tracks_nm={"p": 1000}, unit_y_nm=[2000, 3000])
    upper = dict(slot_side="below", polarity="pmos", tracks_nm={"p": 4000}, unit_y_nm=[5000, 6500])
    assert _direct_gap([upper, lower], "p") == (3230, 4770)
    assert _direct_gap([lower, upper, upper], "p") is None
    assert _direct_gap([dict(lower, polarity="nmos"), upper], "p") is None


@pytest.mark.parametrize("kind", ["nmos", "pmos"])
def test_vertical_neighbours_choose_opposite_sides_without_empty_slots(kind):
    from mg.hybrid import Band, _orient_mos_slots

    def band(polarity, nets):
        rail = "vss" if polarity == "nmos" else "vdd"
        return Band(polarity, [(dict(nodes=(*nets, rail)),)], 4000, 1000, nets)

    bottom = band("nmos", ("tail", "vb", "vss"))
    middle = band(kind, ("output", "in", "tail"))
    top = band("pmos", ("output", "vc", "vdd"))
    _orient_mos_slots([bottom, middle, top], "vdd", "vss", 0, True)
    assert middle.dual_slots and not bottom.dual_slots and not top.dual_slots
    assert middle.opposite == ({"tail"} if kind == "nmos" else {"output"})
    assert middle.reverse_space > 0
    assert bottom.reverse_space == top.reverse_space == 0

    local = band(kind, ("a", "b", "c"))
    _orient_mos_slots([bottom, local, top], "vdd", "vss", 0, True)
    assert local.dual_slots and not local.opposite and local.reverse_space == 0


def test_slot_segments_can_share_disjoint_windows_and_fill_a_hole():
    from mg.hybrid import _slot_lane

    lanes = []
    assert _slot_lane(lanes, [3000], "left") == 0
    assert _slot_lane(lanes, [10000], "right") == 0
    assert _slot_lane(lanes, [4150, 8850], None) == 0
    assert _slot_lane(lanes, [4149], None) == 1
    assert _slot_lane(lanes, [17000], "right") == 1
    assert len(lanes) == 2


def test_middle_slot_checks_actual_side_and_keeps_the_centroid_seam_empty():
    from mg.direct_routes import _slot_bounds
    from mg.ihp_layout import _check_slot_sides

    devices = {
        i: dict(kind="nmos" if i < 3 else "pmos", row=i, y=5 * i, h=1)
        for i in range(4)
    }
    lower = dict(row=1, polarity="nmos", edge="bottom", slot_side="both", unit_y_nm=[5000, 6000],
                 tracks_nm={"tail": 3000}, track_sides={"tail": "below"})
    upper = dict(row=2, polarity="nmos", edge="top", slot_side="both", unit_y_nm=[10000, 11000],
                 tracks_nm={"out": 13000}, track_sides={"out": "above"})
    channels = [lower, upper]
    errors = []
    _check_slot_sides(channels, devices, errors)
    assert not errors
    assert _slot_bounds(channels, "tail")[1] == 4770
    assert _slot_bounds(channels, "out")[0] == 11230
    lower["tracks_nm"]["tail"] = 7500
    lower["track_sides"]["tail"] = "above"
    _check_slot_sides(channels, devices, errors)
    assert len(errors) == 1
    errors.clear()
    _check_slot_sides([upper], {i: dev for i, dev in devices.items() if i > 0}, errors)
    assert len(errors) == 1


def test_widened_landing_can_be_bracketed_by_latest_pex_probes():
    from mg.agent.handlers.hybrid_balance import _bracketed_landings

    base = dict(pair_balance=[dict(nets=["inp", "inn"])],
                port_capacitance_ff={"inp": 3.58, "inn": 3.98})
    assert _bracketed_landings(
        base, [{"inp": 3.86, "inn": 3.98}, {"inp": 4.10, "inn": 3.98}],
        [{"inp": 1800}, {"inp": 2200}],
    ) == {"inp": 2000}


@pytest.mark.parametrize("kind", ["nmos", "pmos"])
def test_standalone_centroid_perimeter_checks_tracks_and_stack(kind):
    from mg.ihp_layout import _check_slot_sides

    devices = {i: dict(kind=kind, row=i, y=i * 5, h=1) for i in range(2)}
    channels = [
        dict(row=0, polarity=kind, edge="bottom", slot_side="below",
             tracks_nm={"DA": -1500}, centroid_perimeter=True),
        dict(row=1, polarity=kind, edge="top", slot_side="above",
             tracks_nm={"DB": 7500}, centroid_perimeter=True),
    ]
    errors = []
    _check_slot_sides(channels, devices, errors)
    assert not errors
    channels[0]["tracks_nm"]["DA"] = 2500
    _check_slot_sides(channels, devices, errors)
    assert errors
    errors.clear()
    channels[0]["tracks_nm"]["DA"] = -1500
    devices[2] = dict(kind=kind, row=2, y=10, h=1)
    _check_slot_sides(channels, devices, errors)
    assert any("Invalid standalone centroid" in error for error in errors)
