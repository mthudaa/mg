"""Physical hierarchy must keep instance boundaries, parameter variants and pins."""

from collections import Counter
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import klayout.db as db
import pytest

from mg.assembly_em import fixtures
from mg.elaboration import for_profile, read_hierarchy
from mg.hierarchical_pex import terminal_groups
from mg.hierarchy_routes import _clear, _plan
from mg.hierarchy_views import audit_library, compare_hierarchy
from mg.pdk_profile import resolve
from mg.physical_hierarchy import signature

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples/spice/hierarchy"
MODELS = {"nch": "@nmos", "pch": "@pmos"}
PDKS = ["gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l"]


@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.parametrize("case,count", [("repeated", 4), ("chain", 7)])
def test_physical_variants_are_local(case, count, pdk):
    rows = []
    source, _ = read_hierarchy(EXAMPLES / (case + ".spice"))
    for_profile(source, "auto", resolve(pdk), MODELS, "si", hierarchy=rows)
    keys = {}
    for row in reversed(rows):
        children = [(c, keys[c["path"]]) for c in row["children"]]
        keys[row["path"]] = SimpleNamespace(cell=signature(row, children))
    assert len(set(k.cell for k in keys.values())) == count
    assert len(rows) == 7
    assert rows[1]["children"][0]["nodes"] == ["a", "mid", "vdd", "vss"]
    assert rows[2]["leaves"][0]["nodes"] == ["o", "i", "vdd", "vdd"]


def test_flattened_netgen_result_cannot_qualify():
    deck = ".subckt inv a b\n.ends\n.subckt wrapper a b\n.ends\n"
    log = "Device classes wrapper and wrapper are equivalent.\nFinal result: Circuits match uniquely."
    assert compare_hierarchy(deck, log, ["inv", "wrapper"])["missing_comparisons"] == ["inv"]
    assert compare_hierarchy(".subckt wrapper a b\n.ends", log, ["inv", "wrapper"])[
        "missing_subcircuits"
    ] == ["inv"]


def test_physical_readback_rejects_edited_master(tmp_path):
    layout = db.Layout()
    master = layout.create_cell("leaf")
    top = layout.create_cell("parent")
    layer = layout.layer(36, 0)
    master.shapes(layer).insert(db.Box(0, 0, 400, 400))
    leaf = tmp_path / "leaf.gds"
    path = tmp_path / "parent.gds"
    master.write(str(leaf))
    for x in (0, 1000):
        top.insert(db.CellInstArray(master.cell_index(), db.Trans(x, 0)))
    top.write(str(path))
    definitions = {"leaf": SimpleNamespace(path=leaf), "parent": SimpleNamespace(path=path)}
    counts = Counter(parent=1, leaf=2)
    assert audit_library(path, definitions, counts)["masters"] == 2
    with pytest.raises(ValueError, match="occurrence"):
        audit_library(path, definitions, Counter(parent=1, leaf=1))
    master.shapes(layer).insert(db.Box(600, 0, 1000, 300))
    top.write(str(path))
    with pytest.raises(ValueError, match="mask"):
        audit_library(path, definitions, counts)


def test_magic_terminal_aliases():
    text = 'node "a" 0 0\nequiv "a" "b"\nnode "c" 0 0\n'
    assert terminal_groups(text) == [["a", "b"], ["c"]]
    with pytest.raises(ValueError):
        terminal_groups(text + 'equiv "bad" "d"\n')
    with pytest.raises(ValueError):
        terminal_groups(text + "use child instance\n")


def test_em_fixture_polarity_and_access():
    locations = {"a": (3000, 3000), "b": (7000, 7000), "c": (11000, 11000)}
    ports, feeds = fixtures({"reverse": ["b", "a"]}, locations, 2.5)
    assert ports[0]["sign"] == -1 and len(feeds) == 2
    for bad in (
        {},
        {"a": ["a", "c"]},
        {"a": ["b", "b"]},
        {"a": ["a", "b"], "b": ["b", "c"]},
        {"a": ["x", "y"]},
    ):
        with pytest.raises(ValueError):
            fixtures(bad, locations, 2.5)


def test_nested_route_needs_clear_metal_and_two_contacts():
    layout = db.Layout()
    top = layout.create_cell("parent")
    child = layout.create_cell("obstacle")
    top.insert(db.CellInstArray(child.cell_index(), db.Trans()))
    fab = SimpleNamespace(
        placements=[dict(origin_nm=[x, 0], size_nm=[10000, 20000]) for x in (1000, 12300)],
        columns={"A": [(2000, 5000, 2)], "mid": [(9000, 5000, 2), (14000, 5000, 2)]},
        ports=["A"],
        layout=layout,
        top=top,
        metals={2: (20, 0), 3: (30, 0)},
        base=0,
        contacts=[],
    )
    rules = dict(supply_names=["VDD"], ground_names=["VSS"])
    paths = _plan(fab, rules, True, align=False)
    assert paths["mid"][0] == [(9000, 5000), (14000, 5000)]
    assert _clear(fab, paths, True)
    for layer, x in [(2, 10000), (3, 2000)]:
        shapes = child.shapes(layout.layer(*fab.metals[layer]))
        shapes.insert(db.Box(x - 200, 3000, x + 200, 6000))
        assert not _clear(fab, paths, True)
        shapes.clear()
    fab.columns["mid"].append((15000, 9500, 2))
    assert _plan(fab, rules, True, align=False) is None


@pytest.mark.skipif(os.getenv("MG_TEST_PHYSICAL_HIERARCHY") != "1", reason="requires physical EDA tools")
@pytest.mark.parametrize("pdk", PDKS)
def test_live_repeated_pair(pdk, tmp_path):
    cmd = [
        ROOT / "scripts/mg",
        "layout",
        "generate",
        EXAMPLES / "repeated.spice",
        "--physical-hierarchy",
        "--top",
        "auto",
        "--model-map",
        json.dumps(MODELS),
        "--spice-units",
        "si",
        "--pdk",
        pdk,
        "--wait-s",
        "900",
    ]
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=950,
        env={**os.environ, "MG_OUT": str(tmp_path)},
    )
    report = json.loads(proc.stdout)
    assert report["status"] == "PASS", report["summary"]
    metrics = report["metrics"]
    assert metrics["hierarchical_lvs"] and metrics["parent_lvs"] and metrics["internal"]
    assert metrics["pex"]["valid"] and metrics["pex"]["mode"] == 3
    assert metrics["unique_subcircuits"] == 4 and metrics["reused"] == 3
    files = report["artifacts"]
    cells = json.loads(Path(files["physical"]).read_text())
    assert cells["paths"]["xleft"] == cells["paths"]["xright"]
    assert cells["paths"]["xleft/xi"] != cells["paths"]["xleft/xo"]
    deck = Path(files["hierarchical_pex"]).read_text()
    assert deck.count(".subckt ") == 4 and "Rwire" in deck and "Cwire" in deck
    assert all(Path(files[k]).is_file() for k in ["gds", "abstract", "lvs", "pex", "svg"])
    pair = cells["cells"][cells["paths"]["xleft"]]
    assert len(pair["dependencies"]) == 2
    routing = json.loads(Path(pair["gds"]).with_name("routing.json").read_text())
    left, right = routing["placements"]
    gap = right["origin_nm"][0] - left["origin_nm"][0] - left["size_nm"][0]
    assert gap == 1300
    parent = json.loads(Path(files["gds"]).with_name("routing.json").read_text())
    # All three two-contact links must stay local at both levels. A clean
    # LVS alone would also accept dropping every port onto a distant bus.
    for snapshot in [routing, parent]:
        routes = snapshot["verification"]["routing"]
        assert all(routes[n]["kind"] == "direct_link" for n in ("mid", "VDD", "VSS"))
        assert all(p["origin_nm"][1] == 1000 for p in snapshot["placements"])
    assert parent["verification"]["vias"] == 0
    assert routing["verification"]["ports_m2_nm"]["a"][1] == routing["verification"]["ports_m2_nm"]["b"][1]
    assert parent["verification"]["wire_length_um"] < 65
    assert routing["verification"]["wire_length_um"] < 45
    for a, b in zip(parent["placements"], parent["placements"][1:]):
        assert a["origin_nm"][0] + a["size_nm"][0] <= b["origin_nm"][0]
    for key in ("gds", "lef", "schematic", "pex"):
        assert Path(pair[key]).is_file()
    for key in ("schematic", "pex"):
        child = Path(pair[key]).read_text()
        assert child.count(".subckt ") == 3
        assert ".subckt repeated" not in child


def test_positional_pex_interface():
    from mg.physical_hierarchy import check_pin_order

    cell = SimpleNamespace(
        cell="leaf", ports=["a", "b"], schematic=".subckt LEAF a B\n.ends", pex=".subckt leaf b a\n.ends"
    )
    with pytest.raises(ValueError, match="PEX subcircuit pin order"):
        check_pin_order(cell)
    cell.pex = ".subckt LEAF A\n+ B\n.ends"
    check_pin_order(cell)


def test_nonfinite_em_rejected(tmp_path):
    from mg.planar_response import read_drive

    (tmp_path / "openEMS_stats.txt").write_text("8 1 100 1\n")
    (tmp_path / "solver.json").write_text('{"drive": 0, "cells": 8, "version": "test"}')
    (tmp_path / "port.csv").write_text("1000000000,1,0,1,0\n")
    (tmp_path / "solver.log").write_text("Energy: ~inf (nan dB)")
    cfg = {"frequencies_hz": [1e9], "ports": [{}], "mesh_um": [[0, 1]] * 3}
    with pytest.raises(ValueError, match="Non-finite openEMS"):
        read_drive(tmp_path, cfg, 0)


def test_active_hierarchy_rejects_joint_em_before_placement(tmp_path):
    from mg.pipeline import spice_to_gds_with_checks

    with pytest.raises(ValueError, match="metal-only"):
        spice_to_gds_with_checks(
            EXAMPLES / "repeated.spice",
            top="auto",
            pdk="gf180mcuD",
            model_map=MODELS,
            spice_units="si",
            outdir=tmp_path,
            physical_hierarchy=True,
            em_ports={"input": ["A", "Y"]},
        )
    assert not list(tmp_path.rglob("*.gds"))


@pytest.mark.parametrize("pdk", PDKS)
@pytest.mark.skipif(os.getenv("MG_TEST_PHYSICAL_HIERARCHY") != "1", reason="requires physical EDA tools")
def test_live_core_pin_escape(pdk, tmp_path):
    from mg.pipeline import spice_to_gds_with_checks

    run = spice_to_gds_with_checks(
        ROOT / "tests/netlists/portable/interlock.spice",
        top="auto",
        pdk=pdk,
        model_map=MODELS,
        spice_units="si",
        outdir=tmp_path,
        physical_hierarchy=True,
        pex_mode=3,
    )
    assert run["all_pass"] and run["lvs"]["hierarchical_match"]
    assert run["metrics"]["parent_lvs"] and run["pex_evidence"]["valid"]
    assert run["metrics"]["unique_subcircuits"] == 3


@pytest.mark.skipif(not os.getenv("MG_TEST_COMPONENTS"), reason="uses local generated components and EDA")
def test_wrapped_components_keep_their_spacing(tmp_path):
    from mg.pipeline import spice_to_gds_with_checks

    library = Path(os.environ["MG_TEST_COMPONENTS"]) / "gf180mcuD" / "components.json"
    result = spice_to_gds_with_checks(
        EXAMPLES / "receiver.spice",
        pdk="gf180mcuD",
        top="auto",
        outdir=tmp_path,
        components=str(library),
        physical_hierarchy=True,
    )
    assert result["drc_signoff"]["verdict"] == "PASS" and result["metrics"]["parent_lvs"]
    # Two nested MOM load cells and a generated balun share this parent.
    (routing,) = tmp_path.rglob("h_split_*/routing.json")
    placements = json.loads(routing.read_text())["placements"]
    assert len(placements) == 3
    for left, right in zip(placements, placements[1:]):
        assert right["origin_nm"][0] - left["origin_nm"][0] - left["size_nm"][0] >= 10000
