"""GF180 access for explicitly powered LibreLane compositions."""
import klayout.db as db
import pytest

from mg.hybrid_access import add_access
from mg.ihp_layout import _abstract
from mg.unified_layout import ADAPTERS, Array


def _example():
    a = Array(ADAPTERS["gf180mcuD"], "example")
    a.pin("vss", 10000, 1000, "INOUT", "GROUND", 4000)
    a.pin("vdd", 10000, 9000, "INOUT", "POWER", 4000)
    a.pin("d", 2000, 5000, "OUTPUT")
    a.rings.append(dict(net="vss", bounds_nm=[7000, 2000, 13000, 8000]))
    return a


@pytest.mark.parametrize("directions", [{}, {"d": "bad"}, {"d": "input", "vdd": "inout"}, None])
def test_bad_signal_interface(directions):
    with pytest.raises(ValueError, match="composition_pins"):
        add_access(_example(), [20000, 10000], [], directions, None)


@pytest.mark.parametrize("upper", [False, True])
def test_power_landings_and_signal_escape(tmp_path, upper):
    a = _example()
    if upper:
        a.pad(a.t.metals[4], 10000, 5000, 1000, 1000)
    isolation = dict(deep_nm=[1000, 1000, 19000, 9000], pwell_nm=[2000, 2000, 18000, 8000])
    dims, access = add_access(a, [20000, 10000], [], {"d": "input"}, isolation)
    core = db.Box(*access["core_nm"])
    assert a.rings[0]["bounds_nm"] == [7000, 8000, 13000, 14000]
    assert isolation["deep_nm"] == [1000, 7000, 19000, 15000]
    assert a.pins["d"][0] == "INPUT"
    assert core.overlaps(a.pins["d"][2]) != upper
    assert a.vias == {"vdd": 8, "vss": 8}
    for name in ("vdd", "vss"):
        assert not core.overlaps(a.pins[name][2])
        c = a.pins[name][2].center()
        assert (name, name, 4, c.x, c.y) in a.terminals
    assert (a.pins["vdd"][2].center().y - a.pins["vss"][2].center().y) % 12000 == 6000
    _abstract(tmp_path, "example", *dims, a.pins, ["Metal4"] if upper else [],
              upper_box=core, supply_layer=access["supply_layer"])
    lef = (tmp_path / "example.lef").read_text()
    assert "LAYER Metal4" in lef.split("PIN vdd")[1].split("END vdd")[0]
    assert "LAYER Metal3" in lef.split("PIN d")[1].split("END d")[0]
    verilog = (tmp_path / "example.v").read_text()
    assert "input d" in verilog and "inout vdd" in verilog and "ifdef" not in verilog


def test_blocked_supply_rejected():
    a = _example()
    a.pad(a.t.metals[3], 10000, 9600, 9000, 100)
    with pytest.raises(ValueError, match="No clear Metal3 access for vdd"):
        add_access(a, [20000, 10000], [], {"d": "input"}, None)


def test_fixture_directions_and_grid():
    from projects.ams8.hybrid import composition, hints, ladder

    dac = composition("dac", ["ladder.views.json"])
    assert dac["pdn"]["hwidth"] + dac["pdn"]["hspacing"] == 6
    assert dac["children"][-1]["placement"]["align_power"]
    pins = hints("cdac8")["composition_pins"]
    assert all(pins[f"d{i}"] == "input" for i in range(8))
    assert pins["top"] == "output"
    source = ladder()
    assert source.count("ppolyf_u_1k") == 25
    assert source.count("XMDUMMY vdd vdd vdd vdd") == 1
    assert ".subckt r2r8 vdd vss " in source
    with pytest.raises(ValueError, match="Expected manifests"):
        composition("pll", ["only-one.views.json"])


def test_exported_supplies_visible_to_hierarchical_verilog(tmp_path):
    import re

    a = _example()
    dims, access = add_access(a, [20000, 10000], [], {"d": "output"}, None)
    _abstract(tmp_path, "example", *dims, a.pins, [], supply_layer=access["supply_layer"])
    text = (tmp_path / "example.v").read_text()
    assert set(re.findall(r"^(?:input|output|inout) (\w+);", text, re.M)) == set(a.pins)
