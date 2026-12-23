"""Terminal cardinality, Manhattan links, obstacles and physical readback."""

import os
from pathlib import Path

import pytest

from mg.direct_routes import candidates, shorten
from mg.ihp_layout import verify_routes
from mg.ihp_tracks import direct_columns
from mg.unified_layout import ADAPTERS, Array


@pytest.mark.parametrize("pdk", ("gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l"))
def test_local_link_preserves_launch_cuts_and_readback(tmp_path, pdk):
    tech = ADAPTERS[pdk]
    a = Array(tech, "probe")
    for i, (x, y) in enumerate([(1000, 1000), (5000, 7000)]):
        a.terminals.append((f"Q{i}.G", "test", 1, x, y))
        a.join("test", 1, x, y, single=True)
        a.wire("test", 2, x, y, 9000)
        a.join("test", 2, 9000, y, single=True)
    a.wire("test", 3, 9000, 1000, 7000)
    result = shorten(a, [])
    assert result["test"] == dict(terminals=2, kind="direct", before_nm=18000, after_nm=10000)
    assert a.vias["test"] == 4
    assert sum(a.length["test"].values()) == 10000
    assert a.cell.bbox().right < 6000
    path = tmp_path / "probe.gds"
    a.layout.write(str(path))
    assert verify_routes(path, a.terminals, tech=tech)["clean"]


def test_aligned_contacts_and_fixed_external_pin():
    path = candidates([(2, 1500, 2000), (2, 4500, 2000)], [])[0]
    assert path.length == 3000 and len(path.wires) == 1 and not path.cuts
    tap = candidates([(2, 1500, 2000), (2, 4500, 2000), (3, 3000, 4000)], [])[0]
    assert tap.length == 5000 and tap.cuts == {(3000, 2000)}


@pytest.mark.parametrize("case", ["blocked", "supply", "branched", "matched"])
def test_leave_constrained_and_shared_paths_intact(case):
    a = Array(ADAPTERS["gf180mcuD"], "probe")
    net = "VSS" if case == "supply" else "signal"
    xs = [1000, 5000]
    if case == "blocked":
        for level in (2, 3):
            a.pad(a.t.metals[level], 3000, 1000, 350, 750)
    elif case == "supply":
        a.pin(net, 3000, 5000, "INOUT", "GROUND")
    elif case == "branched":
        xs.append(8000)
    for i, x in enumerate(xs):
        a.terminals.append((f"device{i}.P", net, 2, x, 1000))
        a.pad(a.t.metals[2], x, 1000, 250, 250)
        a.join(net, 2, x, 1000, single=True)
        a.wire(net, 3, x, 1000, 5000)
        a.join(net, 2, x, 5000, single=True)
    a.wire(net, 2, min(xs), 5000, max(xs))
    original = list(a.routes)
    status = shorten(a, [{"p": net, "n": "other"}] if case == "matched" else [])
    assert status[net]["kind"] != "direct"
    assert a.routes == original
    if case == "branched":
        assert status[net]["kind"] == "shared"


def test_native_two_row_escape_avoids_pcell_metal_and_supply():
    sites = {"A": [1000, 4000], "B": [1000, 4000], "C": [1000, 2000, 4000], "VDD": [3000, 4000]}
    links = direct_columns(sites, set(sites), {"VDD"}, [(700, 1400)])
    assert links == {"A": 4000, "B": 2500}


@pytest.mark.skipif(os.environ.get("MG_TEST_DIRECT_ROUTES") != "1", reason="requires physical EDA tools")
@pytest.mark.parametrize("pdk", ("gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l"))
def test_flat_two_terminal_net_and_fanout(tmp_path, pdk):
    from mg.pipeline import spice_to_gds_with_checks

    source = Path(__file__).parent / "netlists" / "portable" / "point_link.spice"
    result = spice_to_gds_with_checks(
        source,
        pdk=pdk,
        top="auto",
        model_map={"nch": "@nmos", "pch": "@pmos"},
        spice_units="si",
        outdir=str(tmp_path),
        pex_mode=3,
    )
    assert result["all_pass"] and result["pex_evidence"]["valid"]
    routes = result["metrics"]["point_routes"]
    assert routes["P"]["kind"] == "direct"
    assert routes["P"]["after_nm"] < routes["P"]["before_nm"]
    assert routes["Y"]["kind"] == "shared" and routes["Y"]["terminals"] > 2
    plan = result["metrics"]["floorplan"]
    assert plan["column_compaction_nm"] > 0
    left = plan["spines_nm"]["left"]
    assert plan["fitted_spines"] and min(plan["outline_trim_nm"]) > 0
    assert left["B"] == left["C"] == left["D"]
    assert left["VSS"] < left["A"] < left["B"]
    # N spans two adjacent NMOS bands. Their facing slots can share a bus.
    assert all("N" not in spines for spines in plan["spines_nm"].values())
    assert routes["N"]["kind"] == "shared" and routes["N"]["terminals"] == 3
    assert routes["N"]["after_nm"] < routes["N"]["before_nm"]
    assert result["metrics"]["route_choices"]["N"]["method"] == "horizontal_bus"
    lower, middle = plan["channels"][:2]
    assert middle["slot_side"] == "both"
    assert middle["track_sides"]["N"] == "below"
    assert middle["track_sides"]["Y"] == "above"
    bus = lower["tracks_nm"]["N"]
    assert bus == middle["tracks_nm"]["N"]
    assert lower["unit_y_nm"][1] < bus < middle["unit_y_nm"][0]
    # Compaction acts on the routing envelope. The macro boundary must
    # additionally contain the 1:2 aspect reserve on the 10 nm grid.
    import klayout.db as db

    outline = result["metrics"]["outline"]
    width, height = outline["routed_nm"]
    assert width < 18_000
    expected = (max(width, ((height + 19) // 20) * 10), height)
    assert tuple(outline["final_nm"]) == expected
    assert outline["reserved_nm"] == [expected[0] - width, 0]
    layout = db.Layout()
    layout.read(str(result["gds_path"]))
    bbox = layout.top_cell().dbbox()
    assert (bbox.width(), bbox.height()) == pytest.approx([n / 1000 for n in expected])
    assert 0.5 <= bbox.width() / bbox.height() <= 2


@pytest.mark.skipif(os.environ.get("MG_TEST_DIRECT_ROUTES") != "1", reason="requires physical EDA tools")
@pytest.mark.parametrize("pdk", ("ihp-sg13g2", "ihp-sg13cmos5l"))
def test_disjoint_fanout_in_manual_rows(tmp_path, pdk):
    from mg.pipeline import spice_to_gds_with_checks

    source = Path(__file__).parent / "netlists" / "ihp" / "vertical_fanout.spice"
    rows = {"XM1": 0, "XM2": 1, "XM3": 0, "XM4": 2, "XM5": 3, "XM6": 2}
    result = spice_to_gds_with_checks(
        source.read_text(),
        pdk=pdk,
        placement_config={"routing_style": "compact", "rows": rows},
        outdir=str(tmp_path),
        pex_mode=3,
    )
    assert result["all_pass"] and result["pex_evidence"]["valid"]
    assert result["metrics"]["vertical_trunks"] == 6
    assert result["metrics"]["vertical_columns"] == 4
