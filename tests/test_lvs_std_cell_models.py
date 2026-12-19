"""run_lvs must compare a composed parent that carries GF180 standard cells.

The standard-cell SPICE declares nfet_06v0/pfet_06v0, Magic extracts the
same devices as nfet_05v0/pfet_05v0. The schematic comparison copy is
aligned inside `.subckt gf180mcu_*` bodies only; macro leaves are untouched.
"""
from mg.checks import align_std_cell_models

SCH = """.subckt gf180mcu_fd_sc_mcu7t5v0__fillcap_4 VDD VNW VPW VSS
M1 VDD VSS VDD VNW pfet_06v0 w=1u l=1u
M2 VSS VDD VSS VPW nfet_06v0 w=1u l=1u
.ends
.subckt leaf a z vdd vss
XM1 z a vdd vdd pfet_06v0 w=1u l=1u
.ends
.subckt top a z vdd vss
X1 a z vdd vss leaf
.ends
"""


def test_std_cell_bodies_are_aligned():
    out, n = align_std_cell_models(SCH)
    assert n == 2
    body = out.split(".subckt leaf")[0]
    assert "pfet_05v0" in body and "nfet_05v0" in body
    assert "_06v0" not in body


def test_macro_leaves_are_untouched():
    out, _ = align_std_cell_models(SCH)
    leaf = out.split(".subckt leaf")[1].split(".ends")[0]
    assert "pfet_06v0" in leaf


def test_no_std_cells_no_change():
    text = ".subckt a x\nM1 x x x x nfet_06v0\n.ends\n"
    assert align_std_cell_models(text) == (text, 0)
