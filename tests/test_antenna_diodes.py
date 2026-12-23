"""Protection diodes for gates on a GF180 Metal5 winding (opt-in)."""

import math
from types import SimpleNamespace

import pytest

from mg.agent.cli import main
from mg.agent.registry import TOOLS
from mg.antenna import diode_sides
from mg.pdk_profile import resolve

CORE = """.subckt mg_active_core G OUT VSS
XM1 OUT G VSS VSS nfet_03v3 W=1 L=0.28
.ends
"""


def _marker(rule, gate, perimeter, diodes=0.0):
    return f"""<item><category>'{rule}'</category><values>
<value>polygon: (10,10;10,20;20,20;20,10)</value>
<value>[#DIODES_AREA] float: {diodes}</value><value>[#GATE_AREA] float: {gate}</value>
<value>[#ANT_PERIMETER] float: {perimeter}</value></values></item>"""


def _case(tmp_path, *markers, rules=None, pins=None, core=CORE):
    report = tmp_path / "drc.lyrdb"
    report.write_text("<report-database><items>" + "".join(markers) + "</items></report-database>")
    circuit = SimpleNamespace(
        core=core,
        instances=[
            dict(name="XL1", model="coil", pins=pins or {"P": "G", "N": "VDD"}),
            dict(name="XC1", model="cap", pins={"P": "OUT", "N": "VSS"}),
        ],
        parts={"coil": SimpleNamespace(native=False), "cap": SimpleNamespace(native=True)},
    )
    placed = dict(origin_nm=(0, 0), size_nm=(100_000, 100_000), mirrored=False)
    assembly = dict(
        drc_signoff=dict(results=[dict(rules=rules or {"ANT.16_i_ANT.6": 1}, report_path=str(report))]),
        metrics=dict(placements=[dict(placed, instance="XL1"), dict(placed, instance="XC1")]),
    )
    return circuit, assembly, resolve("gf180mcuD")


def test_diode_is_the_smallest_that_meets_the_rule(tmp_path):
    marker = _marker("ANT.16_i_ANT.6", 0.28, 2274.328)
    sides = diode_sides(*_case(tmp_path, marker))
    assert sides == {"G": 1.73}
    ratio = 2274.328 / (0.28 + 2 * sides["G"] ** 2)
    assert 0.85 * 400 < ratio <= 400


def test_worst_marker_and_existing_diode_are_counted(tmp_path):
    markers = [_marker("ANT.16_i_ANT.6", 0.28, p) for p in (2274.328, 9000)]
    side = diode_sides(*_case(tmp_path, *markers))["G"]
    assert 9000 / (0.28 + 2 * side**2) <= 400
    with_diode = diode_sides(*_case(tmp_path, _marker("ANT.16_i_ANT.6", 0.28, 9000, diodes=5.0)))["G"]
    assert 9000 / (0.28 + 2 * (5.0 + with_diode**2)) <= 400
    assert with_diode < side


def test_thick_gate_uses_its_own_factor_and_the_minimum_size(tmp_path):
    marker = _marker("ANT.16_ii_ANT.6", 0.5, 2274.328)
    assert diode_sides(*_case(tmp_path, marker, rules={"ANT.16_ii_ANT.6": 1})) == {"G": 1.4}


@pytest.mark.parametrize(
    "change",
    [
        dict(rules={"ANT.16_i_ANT.6": 1, "M5.2a": 1}),  # another violation: no diode is offered
        dict(rules={"ANT.8_i_ANT.2": 1}),  # a lower metal can be cut by a jumper
        dict(pins={"P": "OUT", "N": "VDD"}),  # the winding drives no gate
        dict(core=None),
    ],
)
def test_other_problems_get_no_diode(tmp_path, change):
    marker = _marker("ANT.16_i_ANT.6", 0.28, 2274.328)
    assert diode_sides(*_case(tmp_path, marker, **change)) == {}


def test_option_is_off_by_default_and_needs_components(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("MG_OUT", str(tmp_path))
    schema = next(t for t in TOOLS if t.id == "layout.generate").schema["properties"]["antenna_diodes"]
    assert schema["type"] == "boolean" and "default" not in schema
    netlist = tmp_path / "a.spice"
    netlist.write_text(".subckt a G OUT VSS\nXM1 OUT G VSS VSS nfet_03v3 W=1 L=0.28\n.ends\n")
    code = main(["layout", "generate", str(netlist), "--antenna-diodes", "true"])
    assert code == 1
    assert "applies to component assemblies" in capsys.readouterr().out


def test_margin_is_ten_percent():
    needed = (2274.328 / 400 - 0.28) / 2
    assert math.isclose(1.73**2 / needed, 1.1, rel_tol=0.01)
