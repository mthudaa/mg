"""Hybrid policy, geometry consistency and verified feedback."""

from types import SimpleNamespace

import klayout.db as db
import pytest

from mg import hybrid
from mg.agent.handlers.hybrid_balance import next_landings, balance
from mg.agent.envelope import Result
from mg.ihp_layout import verify_routes
from mg.unified_layout import ADAPTERS, requested, transistor_sizes


def mos(name, d, g, s, k="nmos", size=(1, 0.5, 2)):
    return dict(name=name, kind=k, size=size, nodes=(d, g, s, "vdd" if k == "pmos" else "vss"))


@pytest.mark.parametrize("down", [True, False])
def test_sky130_dummy_strap_meets_body_feed_without_metal1_notch(down):
    from mg.unified_layout import Array

    array = Array(ADAPTERS["sky130A"], "dummy")
    dev = mos("XP", "BL", "PREB", "vdd", "pmos", (1, 0.15, 1))
    dev["model"] = "sky130_fd_pr__pfet_01v8"
    array.edge_dummy(dev, 5000, 5000, 0, -1, 2000, None, down=down)
    metal = array.t.metals[1]
    array.put(metal, db.Box(3000, 4800, 5000, 5200))
    shapes = db.Region(array.cell.shapes(array.layout.layer(*metal))).merged()
    assert shapes.notch_check(140).is_empty()
    assert (db.Region(db.Box(4800, 4780, 5200, 5220)) - shapes).is_empty()


def test_rc_pin_direction_depends_on_load_only_for_passive_networks():
    extras = [
        {"kind": "res", "nodes": ("vin", "vout")},
        {"kind": "cap", "nodes": ("vout", "vss")},
    ]
    pins = {"vin": {"S"}, "vout": {"G"}}
    assert hybrid._signal_direction("vin", pins, [], extras) == "INPUT"
    assert hybrid._signal_direction("vout", pins, [], extras) == "OUTPUT"

    active = [mos("m1", "drain", "vout", "vin")]
    assert hybrid._signal_direction("vin", pins, active, extras) == "INOUT"
    assert hybrid._signal_direction("vout", pins, active, extras) == "INPUT"


@pytest.mark.parametrize("wide, width_nm", [(False, 520), (True, 5400)])
def test_coincident_taps_share_one_pad_without_a_zero_length_wire(wide, width_nm):
    from mg.unified_layout import Array

    array = Array(ADAPTERS["gf180mcuD"], "landing")
    spines = {"left": {"out": 4000}}
    taps = {("out", "left"): [2000, 2000]}
    hybrid._draw_signal_spines(array, spines, taps, {"out"} if wide else set())

    layer = array.layout.layer(*array.t.metals[3])
    assert array.cell.shapes(layer).size() == 1
    box = array.cell.bbox(layer)
    assert box.center() == db.Point(4000, 2000)
    assert (box.width(), box.height()) == (width_nm, 520)
    assert array.routes == []


def test_weight_uses_both_conducting_terminals_only():
    devices = [
        mos("load", "vdd", "vss", "out", "pmos"),
        mos("pair", "out", "vdd", "tail"),
        mos("foot", "tail", "vdd", "vss"),
    ]
    expected = {"load": 1, "pair": 0, "foot": -1}
    assert hybrid.electrical_levels(devices, "vdd", "vss") == expected
    assert hybrid.electrical_levels(devices[::-1], "vdd", "vss") == expected


def test_fold_matched_pair_as_two_reflected_bands():
    groups = {"nmos": [mos("x", "n", "plus", "tail"), mos("y", "m", "minus", "tail")]}
    rows = hybrid._active(groups, {"x": 0, "y": 0}, 0, 7500)
    assert [[d["name"] for tile in row.items for d in tile] for row in rows] == [
        ["x", "y"],
        ["y", "x"],
    ]


@pytest.mark.parametrize("pdk", ADAPTERS)
@pytest.mark.parametrize("count,wide,bonus", [(1, False, 3800), (2, False, 2660), (1, True, 0)])
def test_pack_bridge_bundle_between_facing_rows(pdk, count, wide, bonus):
    # The lower gap has 10 nm left after snapping. It must not be combined
    # with the upper gap's remainder to create another 20 nm step.
    trial = SimpleNamespace(
        t=ADAPTERS[pdk],
        hybrid={"extensions": {}},
        rings=[
            dict(rows=[0], device_bounds_nm=[0, 0, 2000, 3000], bounds_nm=[0, 0, 2000, 4500]),
            dict(rows=[1], device_bounds_nm=[0, 19500, 2000, 20500], bounds_nm=[0, 18000, 2000, 22000]),
        ],
        floorplan=dict(
            bridges_nm={1: 9010}, bridge_tracks=count, power_banks=["supply"] if wide else [],
            channels=[
                dict(region="center", tracks_nm={"lower": 6500}),
                dict(region="center", tracks_nm={"upper": 14320}),
            ],
        ),
    )
    shifts = {}
    trims = hybrid._vertical_trims(trial, bridge_shifts=shifts)
    assert trims == {1: 1000 + bonus}
    assert shifts == ({1: bonus} if bonus else {})
    first = 9010 - trims[1] + shifts.get(1, 0)
    last = first + (count - 1) * 1150
    assert first - 6500 >= 1500
    assert 14320 - trims[1] - last >= 1500


@pytest.mark.parametrize("pdk", ADAPTERS)
@pytest.mark.parametrize(
    "landing,bridge,expected",
    [(0, {}, 3500), (800, {}, 2700), (0, {2: 9500}, 1000), (1800, {2: 9000}, 0)],
)
def test_vertical_compaction_preserves_centroid_and_real_escapes(pdk, landing, bridge, expected):
    def block(rows, bottom, top):
        return dict(rows=rows, device_bounds_nm=[0, bottom, 2000, top],
                    bounds_nm=[-900, bottom - 1000, 2900, top + 1000])

    trial = SimpleNamespace(
        t=ADAPTERS[pdk], hybrid={"extensions": {"in": landing}},
        rings=[block([0, 1], 1000, 4000), block([2], 14000, 16000),
               block([3], 38000, 40000)],
        floorplan=dict(bridges_nm=bridge, channels=[
            dict(region="center", tracks_nm={}),
            dict(region="center", tracks_nm={"in": 7000}),
            dict(region="center", tracks_nm={"out": 12000}),
            dict(region="left", tracks_nm={}),
        ]),
    )
    # No cut inside the two-row centroid or before a side bank.
    assert hybrid._vertical_trims(trial) == ({2: expected} if expected else {})
    trial.floorplan["channels"][1]["tracks_nm"] = {}
    trial.floorplan["channels"][2]["tracks_nm"] = {}
    trial.floorplan["bridges_nm"] = {}
    saved = hybrid._vertical_trims(trial)[2]
    assert saved % 20 == 0
    assert 10000 - saved >= 2 * trial.t.gate_guard_nm + 2000


def test_resistor_guard_tap_avoids_signal_across_strap():
    ring = db.Box(0, 0, 4000, 10000)
    metal = db.Region(db.Box(9000, 4520, 16000, 4980))
    assert hybrid._guard_tap_y(metal, ring, 4000, 10000, 5000) == 5700
    assert hybrid._guard_tap_y(metal, ring, 4000, 10000, 7000) == 7000
    metal.insert(db.Box(6000, 0, 7000, 10000))
    with pytest.raises(ValueError, match="No clear M2 tap"):
        hybrid._guard_tap_y(metal, ring, 4000, 10000, 5000)


@pytest.mark.parametrize(
    "hint",
    [
        {"target_aspect_ratio": float("nan")},
        {"passive_placement": {"allowed_regions": []}},
        {"passive_placement": {"allowed_regions": ["center"]}},
        {"groups": [{"members": ["c1", "C1"]}]},
        {"groups": [{"members": ["absent"]}]},
        {"input_landing_nm": {"a": 1801}},
        {"isolation": "unsupported"},
        {"unexpected": True},
    ],
)
def test_hints_fail_closed(hint):
    with pytest.raises(ValueError):
        hybrid.options(dict(routing_style="hybrid", **hint), [dict(name="C1", kind="cap")])


def test_explicit_passive_group_is_atomic():
    hints = {"placement_style": "hybrid", "groups": [{"members": ["c1", "c2"], "region": "top"}]}
    assert requested(hints)
    opts = hybrid.options(hints, [dict(name=n, kind="cap") for n in ("C1", "C2")])
    assert opts["groups"] == [(["C1", "C2"], "top", False)]


def test_ratio_units_are_not_duplicated_or_dropped():
    tiles = [SimpleNamespace(device=dict(nodes=(n, "ground"))) for n in "aabbbb"]
    items, matched = hybrid._passive_grid(tiles, True)
    assert matched and {id(t) for t in items} == {id(t) for t in tiles}
    keys = [t.device["nodes"] for t in items]
    assert keys == keys[::-1]
    with pytest.raises(ValueError, match="odd"):
        hybrid._passive_grid(tiles[1:3], True)


def test_pex_slope_is_quantized_and_bounded():
    rc = dict(
        pair_balance=[dict(nets=["a", "b"], c_relative=0.1)],
        port_capacitance_ff={"a": 2.0, "b": 2.25},
    )
    probe = next_landings(rc)
    assert probe == {"a": 1000}
    assert next_landings(rc, dict(port_capacitance_ff={"a": 2.5, "b": 2.25}), probe) == {"a": 500}
    assert next_landings(rc, dict(port_capacitance_ff={"a": 2.01, "b": 2.25}), probe) == {"a": 1800}
    assert next_landings(rc, dict(port_capacitance_ff={"a": 2.0, "b": 2.3}), probe) == {"a": 1800}


def test_explicit_landing_cannot_bypass_gate():
    r = Result(tool="layout.generate")
    r.metrics.update(
        diff_pairs=[{}], extracted_rc=dict(pair_balance=[dict(c_relative=0.03, r_relative=0.01)])
    )
    r.set("PASS")
    assert balance({"hints": {"input_landing_nm": {"a": 300}}}, None, r).status == "FAIL"
    assert r.errors[0]["code"] == "PAIR_RC"


def test_wrong_length_fails_gds_readback_even_if_the_center_is_correct(tmp_path):
    tech = ADAPTERS["gf180mcuD"]
    layout = db.Layout()
    c = layout.create_cell("test")
    c.shapes(layout.layer(*tech.active)).insert(db.Box(-1000, -500, 1000, 500))
    c.shapes(layout.layer(*tech.poly)).insert(db.Box(-250, -800, 250, 800))
    c.shapes(layout.layer(*tech.metals[1])).insert(db.Box(-250, -250, 250, 250))
    path = tmp_path / "device.gds"
    layout.write(str(path))
    devices = {"m": dict(kind="nmos", center_nm=[0, 0], channel_nm=[500, 1000])}
    terminals = [("m.S", "vss", 1, 0, 0)]
    assert verify_routes(path, terminals, devices, tech=tech)["clean"]
    devices["m"]["channel_nm"] = [600, 1000]
    assert not verify_routes(path, terminals, devices, tech=tech)["clean"]


@pytest.mark.parametrize("name", ADAPTERS)
def test_model_and_finger_sizing_from_device_generator(name):
    tech = ADAPTERS[name]
    suffix = "" if tech.local else "u"
    params = {"w": "6" + suffix, "l": "0.5" + suffix, tech.fingers: "3", "m": "2"}
    dev = dict(name="x", kind="nmos", model=tech.models[0], params=params)
    assert transistor_sizes({"devices": [dev]}, tech) == {"x": (2.0, 0.5, 6)}


def test_isolation_resolution_does_not_mutate_reusable_hints():
    from mg.unified_layout import with_isolation

    hints = {"routing_style": "hybrid"}
    deep = with_isolation(hints, "dnwell")
    assert "isolation" not in hints and deep["isolation"] == "dnwell"
    assert with_isolation(deep, "dnwell") == deep
    with pytest.raises(ValueError, match="Conflicting"):
        with_isolation(deep, "auto")


def test_pass_bank_detection_uses_geometry_and_connectivity():
    def bank(name, d, g, s):
        return dict(mos(name, d, g, s, "pmos", (8, 0.28, 24)), model="pfet")

    a = bank("a", "x", "g", "vdd")
    b = bank("b", "vdd", "g", "x")
    ports = {"x", "vdd", "vss"}
    assert hybrid._power_banks([a, b], ports, "vdd", "vss") == {"x", "vdd"}
    assert not hybrid._power_banks([a, b], {"vdd"}, "vdd", "vss")
    for other in (bank("c", "x", "h", "vdd"), dict(b, model="other")):
        assert not hybrid._power_banks([a, other], ports, "vdd", "vss")
    narrow, span = hybrid._trunk_offsets(["x", "y"], set())
    assert narrow == {"x": 2300, "y": 3450}
    wide, larger = hybrid._trunk_offsets(["x", "y"], {"x"})
    assert wide["y"] - narrow["y"] == larger - span > 5400


@pytest.mark.parametrize("kind", ["nmos", "pmos"])
def test_outer_escape_and_shared_center_drain(kind):
    def make(name):
        return mos(name, "d" + name, "g" + name, "s", k=kind, size=(1, 0.5, 4))

    devices = {k: make(k) for k in "AB"}
    lower, upper = hybrid._bundle(devices, ["ABBA", "BAAB"], 0, 0)
    assert lower.below == lower.nets and not upper.below
    assert lower.edge == "bottom" and upper.edge == "top"
    assert lower.span - lower.offset - lower.height == 1100
    for row in (lower, upper):
        assert hybrid._stitch(*row.items)
        assert row.width == sum(hybrid._tile(t, 0)[2] for t in row.items) - 1100
    different = next(hybrid._bundle(devices, ["ABAB", "BABA"], 0, 0))
    assert not hybrid._stitch(*different.items)
    assert different.width > lower.width


def test_compact_split_row_sends_conducting_nets_opposite_gates():
    devices = {k: mos(k, "d" + k, "g" + k, "s") for k in "AB"}
    row, = hybrid._bundle(devices, ["ABBA"], 0, 0)
    assert row.edge == "split"
    assert set(row.below) == {"dA", "dB", "s"}
    assert set(row.nets) - set(row.below) == {"gA", "gB"}


def test_landing_refinement_is_bounded_by_physical_probes():
    from mg.agent.handlers.hybrid_balance import _bracketed_landings

    base = dict(pair_balance=[dict(nets=["a", "b"])], port_capacitance_ff={"a": 2, "b": 3})
    changes = [{"a": 1800}, {"a": 1400}]
    left, right = {"a": 3.2, "b": 3}, {"a": 2.8, "b": 3}
    assert _bracketed_landings(base, [left, right], changes) == {"a": 1600}
    assert _bracketed_landings(base, [right, right], changes) == changes[-1]


@pytest.mark.parametrize("direction", [1, -1])
def test_supply_edge_faces_both_mirror_rows_inward(direction):
    devices = {k: mos(k, "d" + k, "bias", "vss") for k in "AB"}
    rows = list(hybrid._bundle(devices, ["ABBA", "BAAB"], 0, 0))
    hybrid._face_channel(rows[::direction], "vss", direction, 0)
    assert [r.tandem for r in rows] == [-direction, direction]
    assert rows[0].width == rows[1].width
    assert rows[0].span - rows[0].height - rows[0].offset + rows[1].offset == 1700
    assert all(r.below == (r.nets if direction < 0 else ()) for r in rows)


@pytest.mark.parametrize("fault", [None, "signal", "gap"])
def test_supply_channel_readback(tmp_path, fault):
    from mg.unified_layout import GF

    layout = db.Layout()
    cell = layout.create_cell("test")
    rail = cell.shapes(layout.layer(*GF.metals[3]))
    rail.insert(db.Box(0, 600, 2000 if fault == "gap" else 5000, 1400))
    terms = [("VSS", "VSS", 3, 1000, 1000)]
    if fault == "signal":
        cell.shapes(layout.layer(*GF.metals[2])).insert(db.Box(0, 1500, 5000, 1900))
        terms.append(("OUT", "OUT", 2, 1000, 1700))
    path = tmp_path / "test.gds"
    cell.shapes(layout.layer(*GF.active)).insert(db.Box(500, 2000, 4500, 3000))
    cell.shapes(layout.layer(*GF.poly)).insert(db.Box(2200, 1900, 2800, 3100))
    layout.write(str(path))
    units = {"N": dict(kind="nmos", x=.5, y=2, w=4, h=1, center_nm=[2500, 2500])}
    rails = {"VSS": dict(y_nm=1000, half_width_nm=400, use="GROUND")}
    result = verify_routes(path, terms, units, tech=GF, rails=rails)
    assert result["power_rails"]["VSS"]["gap_nm"] == 600
    assert result["clean"] is (fault is None)
    if fault:
        assert "VSS" in result["placement_errors"][0]


@pytest.mark.parametrize("planned,actual", [(0, 0), (499, 499), (500, 500), (700, 700), (700, 490)])
def test_vdd_clearance_uses_physical_bar_edge(tmp_path, planned, actual):
    from mg.unified_layout import GF

    layout = db.Layout()
    cell = layout.create_cell("clearance")
    cell.shapes(layout.layer(*GF.active)).insert(db.Box(500, 2000, 4500, 3000))
    cell.shapes(layout.layer(*GF.poly)).insert(db.Box(2200, 1900, 2800, 3100))
    metal = cell.shapes(layout.layer(*GF.metals[3]))
    metal.insert(db.Box(0, 3000 + actual, 5000, 3800 + planned))
    metal.insert(db.Box(800, 2500, 1200, 3400 + planned))
    path = tmp_path / "clearance.gds"
    layout.write(str(path))
    devices = {"P": dict(kind="pmos", x=.5, y=2, w=4, h=1, center_nm=[2500, 2500])}
    terms = [("VPWR", "VPWR", 3, 1000, 3400 + planned)]
    rails = {"VPWR": dict(y_nm=3400 + planned, half_width_nm=400, use="POWER")}
    result = verify_routes(path, terms, devices, tech=GF, rails=rails)
    assert result["power_rails"]["VPWR"]["gap_nm"] == actual
    assert result["clean"] is (actual >= 500)
    if actual < 500:
        assert "500 nm minimum" in result["placement_errors"][0]


def test_conducting_supply_resistance_excludes_bulk_and_dummies(tmp_path):
    from mg.ihp_rc import extracted_rc

    path = tmp_path / "rc.spice"
    path.write_text(""".subckt test vdd out g
X0 out g s bulk pfet_03v3 w=2u l=1u
X1 x x x bulk pfet_03v3 w=2u l=1u
R1 s vdd 2
R2 bulk vdd 50
R3 x vdd 100
.ends test
""")
    rc = extracted_rc(path)
    assert rc["max_port_to_terminal_ohm"]["vdd"] == 100
    assert rc["max_port_to_diffusion_ohm"]["vdd"] == 2
    assert "g" not in rc["max_port_to_diffusion_ohm"]


@pytest.mark.parametrize("fault", [None, "cut", "stripe"])
def test_boundary_supply_feed_requires_redundant_vias_and_direct_stripe(fault):
    from mg.ihp_layout import _check_direct_feeds

    power = {"vdd": dict(use="POWER", y_nm=4000, direct_feeds=1)}
    channels = [dict(row=1, inward=-1)]
    devices = {"P": dict(row=1)}
    terminals = [("P.S", "vdd", 1, 2000, 2000)]
    cuts = [db.Point(1730, 2000), db.Point(2270, 2000)]
    via_centers = {1: cuts, 2: cuts[:1] if fault == "cut" else cuts}
    top = 2900 if fault == "stripe" else 4500
    islands = {3: [db.Polygon(db.Box(1700, 1500, 2300, top))]}
    errors = []
    _check_direct_feeds(power, channels, terminals, devices, islands, via_centers, errors)
    assert bool(errors) == (fault is not None)
    assert power["vdd"]["edge_contacts"] == 1


def test_column_spans_merge_repeated_drops_without_crossing_columns():
    drops = [(1000, 400), (1000, 2000), (1000, 400), (3000, 1900)]
    assert hybrid._column_spans(drops, 1000) == {1000: (400, 2000), 3000: (1000, 1900)}


@pytest.mark.parametrize("top", [True, False])
@pytest.mark.parametrize("gap", [490, 500, 600, 1000, 1010])
def test_actual_guard_clearance(top, gap):
    from mg.ihp_layout import _check_guard_gaps

    sign = 1 if top else -1
    ring = [0, -3000, 5000, 0] if top else [0, 0, 5000, 3000]
    rail = dict(use="POWER" if top else "GROUND", edge_nm=-1000 * sign,
                bank_x_nm=2500, bank_left_nm=500, bank_right_nm=4500,
                y_nm=sign * (270 + gap + 400))
    islands = {1: [db.Polygon(db.Box(0, -270, 5000, 270))],
               3: [db.Polygon(db.Box(0, rail["y_nm"] - 400, 5000, rail["y_nm"] + 400)),
                   db.Polygon(db.Box(1000, -2000, 1500, 2000))]}
    errors = []
    _check_guard_gaps({"s": rail}, [dict(net="s", bounds_nm=ring)], islands, errors)
    assert rail["guard_gap_nm"] == gap
    assert bool(errors) == (gap < 500 or gap > 1000)


def test_gds_reports_free_stub_and_unconnected_island(tmp_path):
    tech = ADAPTERS["gf180mcuD"]
    layout = db.Layout()
    cell = layout.create_cell("stub")
    metal = cell.shapes(layout.layer(*tech.metals[2]))
    metal.insert(db.Box(0, 0, 5000, 460))
    ports = [("in", "signal", 2, 230, 230), ("out", "signal", 2, 3000, 230)]
    run = dict(net="signal", layer=2, start_nm=[230, 230], end_nm=[4770, 230])
    gds = tmp_path / "stub.gds"
    layout.write(str(gds))
    result = verify_routes(gds, ports, tech=tech, routes=[run])
    assert not result["clean"] and not result["opens"] and not result["shorts"]
    assert result["dangling_ends"] == [dict(net="signal", layer=2, xy_nm=[4770, 230])]
    ports.append(("tap", "signal", 2, 4770, 230))
    assert verify_routes(gds, ports, tech=tech, routes=[run])["clean"]
    metal.insert(db.Box(0, 4000, 5000, 4460))
    layout.write(str(gds))
    result = verify_routes(gds, ports, tech=tech, routes=[run])
    assert not result["clean"] and len(result["floating_metal"]) == 1


def test_dc_reference_is_limited_to_internal_capacitive_pex_substrate(tmp_path):
    from mg.analysis import Testbench

    raw = "* PEX produced on test\n.subckt inv y vss\nC0 y VSUBS 1f\n.ends inv\n"

    def bench(text, pdk="gf180mcuD"):
        return Testbench(text, "inv", pdk=pdk, workdir=str(tmp_path))

    tb = bench(raw)
    assert "R_mbg_vsubs_dc VSUBS VSS 1e12" in tb._core()
    assert tb.netlist == raw
    assert not bench(raw, "sky130A").vsubs_dc_return
    assert not bench(raw.replace("PEX produced on", "schematic")).vsubs_dc_return
    assert not bench(raw.replace("inv y vss", "inv y vss VSUBS")).vsubs_dc_return
    assert not bench(raw.replace(".ends", "R1 vss VSUBS 50\n.ends")).vsubs_dc_return


def test_wider_feed_replaces_only_covered_drop():
    from mg.unified_layout import Array

    a = Array(ADAPTERS["gf180mcuD"], "power")
    a.devices = {"M1": {}, "M2": {}}
    a.terminals = [("M1.S", "vdd", 1, 5000, 9000), ("M2.S", "vdd", 1, 5000, 5000)]
    a.wire("vdd", 3, 5000, 9000, 12000, 300)
    local = a.wire("vdd", 3, 5000, 5000, 7000)
    a.join("vdd", 2, 5000, 7000, single=True)
    feeds = {"vdd": {(5000, 9000)}}
    drops = {("vdd", 5000): {(5000, 7000): local}}
    hybrid._extend_supply_columns(a, feeds, {"vdd": 12000}, drops)
    assert feeds["vdd"] == {(5000, 9000), (5000, 5000)}
    assert len(a.routes) == 2 and a.length["vdd"][3] == 7000
    assert a.cell.shapes(a.layout.layer(*a.t.vias[1])).size() == 1


@pytest.mark.parametrize("pdk,mask", [
    ("gf180mcuD", (12, 0)), ("sky130A", (64, 18)), ("ihp-sg13g2", (32, 0)),
])
def test_hybrid_isolation_readback_detects_missing_masks_and_bias(pdk, mask):
    from mg.hybrid_isolation import verify_masks

    tech = ADAPTERS[pdk]
    pw_mask, deep_mask = tech.isolation_masks
    assert deep_mask == mask
    layout = db.Layout()
    cell = layout.create_cell("well")
    deep = db.Box(0, 0, 20000, 24000)
    pw = db.Box(3000, 3000, 17000, 12000)
    info = dict(bias="VDD", substrate="VSS", deep_layer=list(mask),
                pwell_nm=[3000, 3000, 17000, 12000], deep_nm=[0, 0, 20000, 24000])
    rings = [
        dict(net="VSS", scope="devices", bounds_nm=[4000, 4000, 16000, 11000]),
        dict(net="VDD", scope="devices", bounds_nm=[4000, 14000, 16000, 21000]),
        dict(net="VSS", scope="substrate", bounds_nm=[-3000, -3000, 23000, 27000]),
    ]
    nw = cell.shapes(layout.layer(*tech.nwell))
    if pw_mask:
        cell.shapes(layout.layer(*pw_mask)).insert(pw)
        nw.insert(db.Box(3000, 13000, 17000, 22000))
    else:
        nw.insert(db.Region(deep.enlarged(tech.well_collar_nm[-1])) - db.Region(pw))

    assert "Deep well mask" in verify_masks(layout, cell, tech, info, rings)[0]
    cell.shapes(layout.layer(*deep_mask)).insert(deep)
    assert not verify_masks(layout, cell, tech, info, rings)
    assert verify_masks(layout, cell, tech, info, rings[:-1])
    assert verify_masks(layout, cell, tech, dict(info, bias="VSS"), rings)
    if pw_mask:
        cell.shapes(layout.layer(*pw_mask)).clear()
        assert "P-well mask" in verify_masks(layout, cell, tech, info, rings)[0]
    else:
        frame = db.Region(cell.begin_shapes_rec(layout.layer(*tech.nwell)))
        cut = frame - db.Region(db.Box(-1000, 7000, 3500, 7100))
        nw.clear()
        nw.insert(cut)
        assert "collar" in verify_masks(layout, cell, tech, info, rings)[0]


def test_bare_isolation_request_preserves_explicit_backends():
    from mg.unified_layout import isolation_hints

    sky = SimpleNamespace(name="sky130A")
    assert isolation_hints(sky, {}, "dnwell") == {"routing_style": "hybrid"}
    assert isolation_hints(sky, None, None) is None
    assert isolation_hints(SimpleNamespace(name="gf180mcuD"), {}, "dnwell") == {}
    explicit = {"routing_style": "unified"}
    assert isolation_hints(sky, explicit, "dnwell") is explicit
    cmos = ADAPTERS["ihp-sg13cmos5l"]
    assert not cmos.isolation_masks and "forbids nBuLay" in cmos.isolation_restriction


@pytest.mark.parametrize("pdk", ["sky130A", "sg13g2", "sg13cmos5l"])
@pytest.mark.parametrize("mode", ["dnwell", "auto"])
def test_isolation_does_not_inject_default_grid_router(pdk, mode):
    from mg.agent.handlers import resolve_router_config
    from mg.pdk_profile import resolve
    from mg.unified_layout import isolation_hints

    assert isolation_hints(resolve(pdk), None, mode) == {"routing_style": "hybrid"}
    assert resolve_router_config(dict(pdk=pdk, isolation=mode)) == {}


@pytest.mark.parametrize("pdk", ["gf180mcuD", "sky130A", "ihp-sg13g2"])
def test_deep_guards_follow_device_banks_and_ignore_routing_canvas(pdk):
    from mg.hybrid_isolation import _device_bounds, _well_bounds, verify_masks

    tech = ADAPTERS[pdk]
    devices, terminals, guards = {}, [], []
    layout = db.Layout()
    cell = layout.create_cell("isolated")
    metal = cell.shapes(layout.layer(*tech.metals[1]))
    for row, (name, y, kind, net) in enumerate([
        ("tail", 0, "nmos", "VSS"), ("input", 8, "nmos", "VSS"), ("load", 17, "pmos", "VDD")
    ]):
        unit = dict(row=row, kind=kind, x=2, y=y, w=4, h=2)
        devices[name] = unit
        terminals.append((name + ".G", "input", 1, 4000, y * 1000 + 2730))
        box, ring = _device_bounds({name: unit}, terminals, tech)
        guards.append(dict(net=net, scope="devices", rows=[row],
                           device_bounds_nm=[box.left, box.bottom, box.right, box.top],
                           bounds_nm=[ring.left, ring.bottom, ring.right, ring.top]))
    banks = [db.Box(*g["bounds_nm"]) for g in guards]
    pw, deep = _well_bounds(tech, banks[:2], banks[2:])
    outer = deep.enlarged(tech.substrate_tap_nm)
    guards.append(dict(scope="substrate", net="VSS",
                       bounds_nm=[outer.left, outer.bottom, outer.right, outer.top]))
    info = dict(bias="VDD", substrate="VSS", deep_layer=list(tech.isolation_masks[1]),
                pwell_nm=[pw.left, pw.bottom, pw.right, pw.top],
                deep_nm=[deep.left, deep.bottom, deep.right, deep.top])
    cell.shapes(layout.layer(*tech.isolation_masks[1])).insert(deep)
    nw = cell.shapes(layout.layer(*tech.nwell))
    if tech.isolation_masks[0]:
        cell.shapes(layout.layer(*tech.isolation_masks[0])).insert(pw)
        nw.insert(banks[2].enlarged(850))
    else:
        nw.insert(db.Region(deep.enlarged(tech.well_collar_nm[-1])) - db.Region(pw))
    # M2 extends far beyond the outer tap in both directions.
    cell.shapes(layout.layer(*tech.metals[2])).insert(db.Box(-20000, 5000, 28000, 5460))

    def check():
        return verify_masks(layout, cell, tech, info, guards, devices=devices, terminals=terminals)

    for loop in banks + [outer]:
        metal.insert(db.Region(loop.enlarged(270)) - db.Region(loop.enlarged(-270)))
    assert not check()
    guards[1]["bounds_nm"][0] -= 1000
    assert "Guard differs from local device envelope" in check()
    guards[1]["bounds_nm"][0] += 1000
    guards[-1]["bounds_nm"][0] -= 1000
    assert check()
    guards[-1]["bounds_nm"][0] += 1000
    metal.clear()
    assert "Incomplete isolated M1 guard ring" in check()


def test_inward_supply_pin_and_bar_share_manufacturing_grid():
    from mg.unified_layout import Array

    array = Array(ADAPTERS["gf180mcuD"], "inward_rail")
    array.rings = [{"net": "VDD", "bounds_nm": [2510, 32710, 16280, 39130]}]
    hybrid._draw_supply_pins(
        array,
        {"left": {}, "right": {"VDD": 16885}},
        {("VDD", "right"): [35000]},
        {"VDD": 40600},
        set(),
        vdd="VDD",
        vss=None,
        width=21000,
        height=43000,
        core_edges=(2000, 17000),
        local_guards=True,
        fitted=True,
    )
    pin = array.pins["VDD"][2]
    assert pin.left == 2110 and 16885 <= pin.right <= 16890
    assert pin.center().x % 5 == 0
    assert array.terminals[-1][-2] == pin.center().x
    bar = array.cell.bbox(array.layout.layer(*array.t.metals[3]))
    assert (bar.left, bar.right) == (pin.left, pin.right)


def test_standalone_input_pad_transfers_height_to_width_before_hitting_rail():
    from mg.hybrid import _perimeter_landing

    rails = (650, 12950)
    assert _perimeter_landing(650, 1300, 10480, rails) == (650, 1300)
    assert _perimeter_landing(900, 2200, 10480, ()) == (900, 2200)
    for y in (10480, 3120):
        dx, dy = _perimeter_landing(900, 2200, y, rails)
        assert dx % 10 == dy % 10 == 0
        assert dx * dy >= 900 * 2200
        assert all(abs(y - rail) - dy - 400 >= 400 for rail in rails)
    with pytest.raises(ValueError, match="gate landing"):
        _perimeter_landing(500, 1000, 11800, rails)
