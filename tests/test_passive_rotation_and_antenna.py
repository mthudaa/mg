"""Physical policy regressions. No generated PDK data required."""

from types import SimpleNamespace

import klayout.db as db
import pytest

from mg.agent.handlers.layout import _antenna_layers
from mg.antenna import jump
from mg.component_layout import _terminal_windows
from mg.device_generator import _mim_coverage
from mg.hybrid import _square_plate, options
from mg.ihp_cells import dimensions
from mg.ihp_layout import _island_index
from mg.unified_layout import ADAPTERS, Array, GF


def test_mim_coverage_bounds_contact_only():
    assert _mim_coverage(12, 60) == 100
    for width in (30.01, 33.33, 34.5, 70, 100):
        pct = _mim_coverage(width, 34)
        assert 0 < pct < 100 and pct * (width - 0.4) <= 2900
    assert _square_plate({GF.cap_marker: db.Region(db.Box(0, 0, 2000, 2000))}, GF)
    assert not _square_plate({GF.cap_marker: db.Region(db.Box(0, 0, 2000, 2010))}, GF)
    assert not _square_plate({}, GF)


def test_long_poly_preserves_length_and_grid():
    inst = dict(kind="res", name="XR1", model="rhigh", params=dict(w="1.41u", l="115.19u"))
    assert dimensions(inst) == (1.41, 115.19, 1)
    inst["params"]["l"] = "115.195u"
    with pytest.raises(ValueError, match="10 nm grid"):
        dimensions(inst)
    with pytest.raises(ValueError, match="boolean"):
        options(dict(routing_style="hybrid", rotate_passives="yes"), [])


def test_retry_does_not_waive_top_antenna_or_other_errors():
    hints = {"routing_style": "hybrid"}
    def layers(name, *rules):
        run = dict(drc_signoff=dict(verdict="FAIL", results=[dict(rules=dict.fromkeys(rules))]))
        return _antenna_layers(name, hints, run)

    assert layers("gf180mcuD", "ANT.16_i_ANT.3", "ANT.16_i_ANT.4") == [2, 3]
    assert layers("gf180mcuD", "ANT.16_i_ANT.6") == []
    assert layers("gf180mcuD", "ANT.16_i_ANT.3", "M2.1") == []
    assert layers("ihp-sg13g2", "Ant.b_Metal3") == [3]
    assert layers("sky130A", "ANT.16_i_ANT.3") == []


@pytest.mark.parametrize("tech", ADAPTERS.values(), ids=list(ADAPTERS))
def test_gate_jump_real_gap_pad_and_obstacle(tech):
    a = Array(tech, "test")
    a.wire("IN", 2, 0, 10000, 30000)
    a.wire("OUT", 2, 0, 40000, 30000)
    spec = dict(devices=[dict(name="M", nodes=["OUT", "IN", "S", "B"])])
    block = a.put(tech.metals[4], db.Box(0, 9500, 30000, 10500))
    assert not jump(a, spec, {"M": True}, [2])
    block.delete()
    changes = jump(a, spec, {"M": True}, [2])
    assert len(changes) == 1 and changes[0]["net"] == "IN"
    assert a.vias["IN"] == 4 and sum(a.length["IN"].values()) == 30000
    assert db.Region(a.cell.shapes(a.layout.layer(*tech.metals[2]))).merged().count() == 3
    pads = db.Region(a.cell.shapes(a.layout.layer(*tech.metals[3]))).merged()
    assert len(list(pads.each())) == 2 and all(p.area() >= 240000 for p in pads.each())
    with pytest.raises(ValueError):
        jump(a, spec, {}, [4])


def test_landing_rejects_swapped_ends_of_continuous_coil():
    child = SimpleNamespace(interface=dict(pins=[
        dict(name=k, shapes=[dict(layer="met3", rect=[x, 0, x + 1, 1])])
        for k, x in (("P", 0), ("N", 8))
    ]))
    fab = SimpleNamespace(pdk="gf180mcuD", placements=[dict(instance="L", origin_nm=[200, 100])],
                          landings=[("L", "P", "a", 3, 700, 600), ("L", "N", "b", 3, 8700, 600)])
    _terminal_windows(fab, [("L", child, None)])
    fab.landings[0] = ("L", "P", "a", 3, 8700, 600)
    with pytest.raises(ValueError, match="outside named terminal"):
        _terminal_windows(fab, [("L", child, None)])


def test_spatial_index_preserves_first_hit_with_long_rails_and_holes():
    rail = db.Polygon(db.Box(-500000, -1000, 800000, 2000))
    rail.insert_hole(db.Box(-4000, -500, 4000, 500))
    islands = [rail, db.Polygon(db.Box(-8000, -8000, 8000, 8000))]
    candidates = _island_index(islands)
    for x in (-500001, -8000, -1, 0, 4000, 8000, 12000, 800001):
        point = db.Point(x, 0)
        assert [i for i in candidates(point) if islands[i].inside(point)] == [
            i for i, poly in enumerate(islands) if poly.inside(point)
        ]


def test_sky_poly_below_pdk_minimum_is_reported_and_never_rewritten():
    from mg.netlist_check import check_netlist
    from mg.pdk_profile import resolve

    for length, expected in (("0.5", 0), ("0.49", 1)):
        rows = [f"XR{i} A B VSS sky130_fd_pr__res_xhigh_po_5p73 w=5.73 l={length}" for i in range(114)]
        text = "\n".join([".subckt bank A B VSS", *rows, ".ends bank"])
        checked = check_netlist(text, resolve("sky130A"))
        warnings = [i for i in checked["issues"] if i["code"] == "SKY_POLY_LENGTH"]
        assert len(warnings) == expected
        assert len(checked["devices"]) == 114 and all(d["params"]["l"] == length for d in checked["devices"])
