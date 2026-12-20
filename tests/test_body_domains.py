"""Independent well ties, readback, and full-RC current screening."""

import json
import os
from pathlib import Path

import klayout.db as db
import pytest

from mg import body_domains
from mg.elaboration import for_profile
from mg.ihp_rc import extracted_rc
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve
from mg.unified_layout import ADAPTERS


BIAS = """\
.subckt stage VDD VSS IN OUT PB NB
Xtop OUT IN VDD PB sky130_fd_pr__pfet_01v8 w=2 l=0.5
Xbot OUT IN VSS NB sky130_fd_pr__nfet_01v8 w=1 l=0.5
.ends stage
"""


def test_hierarchical_body_mapping():
    profile = resolve("sky130A")
    design = BIAS + """.subckt main VDD VSS A Y WELL
Xbuf VDD VSS A Y WELL VSS stage
.ends main
"""
    text, origins = for_profile(design, "auto", profile)
    spec = validate_layout_netlist(text, profile)
    assert body_domains.required(spec, profile)
    assert len(origins) == 2
    assert [d["nodes"][3].upper() for d in spec["devices"]] == ["WELL", "VSS"]
    ordinary = BIAS.replace(" OUT PB NB", " OUT").replace("VDD PB sky", "VDD VDD sky").replace("VSS NB sky", "VSS VSS sky")
    assert not body_domains.required(validate_layout_netlist(ordinary, profile), profile)


def test_reject_ambiguous_top():
    with pytest.raises(ValueError, match="one top"):
        for_profile(BIAS + BIAS.replace("stage", "other"), "auto", resolve("sky130A"))


def test_never_share_a_centroid_between_distinct_bodies():
    devices = [{"name": n, "nodes": ("D", "G", "S", n)} for n in ("A", "B")]
    weights = {"A": 0, "B": 0}
    with pytest.raises(ValueError, match="different body"):
        body_domains.partition({"pmos": devices}, weights,
                               [{"members": ["A", "B"], "grid": [["A", "B"]]}], "VDD", "VSS")


def test_distributed_current_in_tree(tmp_path):
    path = tmp_path / "load.spice"
    path.write_text(""".subckt cell D G S
R1 D tap 2
R2 tap d1 4
R3 tap d2 8
X1 d1 G S S nfet_03v3 w=1u l=1u
X2 d2 G S S nfet_03v3 w=1u l=1u
X3 tap d2 D tap nfet_03v3 w=1u l=1u
.ends cell
""")
    rc = extracted_rc(path)
    # 1 mA through the trunk, 0.5 mA through each branch. Ignore the dummy.
    assert rc["equal_current_screen"] == {
        "D": dict(diffusion_terminals=2, max_drop_mv_per_ma=6, peak_branch_ma_per_ma=1)
    }


@pytest.mark.skipif(os.getenv("MG_TEST_MULTI_PDK") != "1", reason="requires SKY130A EDA")
def test_checked_independent_wells_and_corrupted_mask(tmp_path):
    from mg.pipeline import spice_to_gds_with_checks

    run = spice_to_gds_with_checks(BIAS, pdk="sky130A", outdir=str(tmp_path), pex_mode=3)
    assert run["all_pass"] and run["pex_evidence"]["valid"]
    snap = json.loads(Path(run["views"]["layout"]).read_text())
    isolation = snap["metrics"]["isolation"]
    assert isolation["islands"][0]["body"].upper() == "NB"
    layout = db.Layout()
    layout.read(str(Path(run["gds_path"])))
    tech = ADAPTERS["sky130A"]
    cell = layout.top_cell()

    def check():
        return body_domains.verify(layout, cell, tech, isolation, snap["guard_rings"], snap["devices"])

    assert not check()
    cell.shapes(layout.layer(*tech.isolation_masks[1])).clear()
    assert any("Deep N-well mask" in error for error in check())


def test_entry_sizing_is_an_estimate():
    import runpy

    screen = runpy.run_path(str(Path(__file__).parents[1] / "scripts/mg_current_screen.py"))["screen"]
    port = dict(diffusion_terminals=4, max_drop_mv_per_ma=3.0, peak_branch_ma_per_ma=0.7)
    metrics = dict(all_pass=True, pex_mode=3, pex_evidence=dict(valid=True), pdk="sky130A",
                   extracted_rc=dict(equal_current_screen={"VDD": port}))
    result = dict(tool="layout.generate", status="PASS", metrics=metrics)
    estimate = screen(result, "VDD", 2, via_ma=0.8, metal_ma_um=0.5, drop_mv=5)
    assert estimate["required_parallel_entry_cuts"] == 3
    assert estimate["required_entry_width_um"] == 4
    assert not estimate["estimated_drop_within_budget"]
    assert estimate["em_signoff"] == "NOT RUN"
    with pytest.raises(ValueError):
        screen(result, "VDD", float("nan"))
    with pytest.raises(ValueError):
        screen(result, "G", 1)
    with pytest.raises(ValueError):
        screen(dict(result, status="FAIL"), "VDD", 1)


def test_bias_rail_alias_is_independent():
    profile = resolve("sky130A")
    text = BIAS.replace("PB", "VPWR").replace("VSS NB sky", "VSS VSS sky").replace(" VPWR NB\n", " VPWR\n")
    assert body_domains.required(validate_layout_netlist(text, profile), profile)
