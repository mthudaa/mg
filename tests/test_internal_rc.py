"""Comparable branch diameters require unambiguous node identification."""
import pytest

from mg.internal_rc import internal_balance


@pytest.mark.parametrize("swapped,expected", [(False, "PASS"), (True, "FAIL")])
def test_anonymous_differential_branch(tmp_path, swapped, expected):
    src, pex = tmp_path / "input.spice", tmp_path / "full.spice"
    src.write_text(""".subckt a in1 in2 vdd vss
XM1 u in1 vss vss nfet_03v3
XM2 v in2 vss vss nfet_03v3
XM3 u u vdd vdd pfet_03v3
XM4 v v vdd vdd pfet_03v3
.ends
""")
    pex.write_text(f""".subckt a in1 in2 vdd vss
X1 vss in1 a0 vss nfet_03v3
X2 b0 in2 vss vss nfet_03v3
X3 a1 a1 vdd vdd pfet_03v3
X4 vdd b1 b1 vdd pfet_03v3
R0 a0 a1 10
R1 b1 b0 {12 if swapped else 10}
C1 a1 vss 1f
C2 b1 vss 1f
C3 b1 b0 100f
.ends
""")
    result, = internal_balance(src, pex, [dict(p="u", n="v")])
    assert result["status"] == expected
    assert result["branches"][0]["terminals"] == ["a0", "a1"]
    assert result["c_relative"] == 0
    assert result["r_relative"] == pytest.approx(2 / 11 if swapped else 0)
    src.write_text(src.read_text().replace("in2", "in1").replace("in1 in1", "in1 in2"))
    assert internal_balance(src, pex, [dict(p="u", n="v")])[0]["status"] == "NOT AVAILABLE"
