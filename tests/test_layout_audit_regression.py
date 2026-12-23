"""Regression checks for physical evidence and test process accounting."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from mg import checks
from mg.outline import balanced_bounds, measure_outline


@pytest.mark.parametrize("source,success", [
    ("def test_good(): assert True", True),
    ("def test_bad(): assert False", False),
    ("raise RuntimeError('collection stopped')", False),
    ("# no tests", False),
])
def test_parallel_runner_propagates_pytest_result(tmp_path, source, success):
    suite = tmp_path / "tests"
    suite.mkdir()
    (suite / "test_example.py").write_text(source + "\n")
    (tmp_path / "durations.json").write_text(json.dumps({"tests/test_example.py": {"total": 46, "tests": {}}}))
    runner = Path(__file__).resolve().parents[1] / "scripts/parallel_tests.py"
    result = subprocess.run([sys.executable, str(runner), str(tmp_path), str(tmp_path / "logs"), "-j", "1"],
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == (0 if success else 1), result.stderr
    assert list((tmp_path / "logs").glob("test_example-*.log"))


@pytest.mark.parametrize("installed,local", [(True, True), (True, False), (False, True), (False, False)])
def test_resistor_rule_requires_both_magic_decks(tmp_path, monkeypatch, installed, local):
    seen = []

    def simulate(path, cell, engine, cwd, clean, timeout, **kwargs):
        stock = kwargs.get("installed", False)
        seen.append((path, cell, Path(cwd)))
        passed = installed if stock else local
        return dict(clean=passed, status="PASS" if passed else "FAIL", error_count=0 if passed else 2,
                    compatibility=None if stock else {"patch": "sky130-poly-resistor-length"})

    monkeypatch.setattr(checks, "_run_drc", simulate)
    gds = tmp_path / "r.gds"
    gds.write_bytes(b"test")
    result = checks.run_drc(gds, "r", workdir=tmp_path)
    assert result["clean"] is (installed and local)
    assert result["magic_decks"]["installed"]["clean"] is installed
    assert result["magic_decks"]["compatibility"]["clean"] is local
    assert seen == [(str(gds), "r", tmp_path), (str(gds), "r", tmp_path / "magic-installed")]


@pytest.mark.parametrize("box", [(-2.51, 0, 2.52, 0.65), (-2.11, -6, 1.12, 2.52), (0, 0, 20, 10)])
def test_pr_boundary_is_minimal_on_grid(box):
    left, bottom, right, top = balanced_bounds(box, 0.005)
    assert left <= box[0] and bottom <= box[1] and right >= box[2] and top >= box[3]
    assert max(box[0] - left, box[1] - bottom, right - box[2], top - box[3]) < 0.005 + 1e-9


def test_final_aspect_uses_entire_written_hierarchy(tmp_path):
    import klayout.db as db

    layout = db.Layout()
    top, child = layout.create_cell("top"), layout.create_cell("child")
    layer = layout.layer(68, 20)
    top.shapes(layer).insert(db.Box(0, 0, 2000, 1000))
    child.shapes(layer).insert(db.Box(0, 0, 100, 100))
    top.insert(db.CellInstArray(child.cell_index(), db.Trans(1901, 0)))
    path = tmp_path / "example.gds"
    layout.write(str(path))
    assert not measure_outline(path, "top")["within_limits"]


def test_blocked_midpoint_moves_the_jog_without_changing_vias():
    from mg.design_context import RoutePlan, Segment
    from test_diff_pair_routing import build

    _, router, _, (x, y) = build({"direction_mode": "preferred"})
    def straight(net, end, row):
        segment = Segment(net, "met3", x(30), y(row), x(end), y(row), 0.28)
        return RoutePlan(net=net, segments=[segment])

    short = straight("INP", 50, 30)
    long = straight("INN", 54, 50)
    for j in (29, 31):
        for i in (38, 42):
            router.occ.block("met3", (i, j), "other")
    assert router._balance_short_run(short, long) > 0
    assert short.wire_length() == pytest.approx(long.wire_length())
    assert not short.vias
    assert all(s.x1 not in (x(38), x(42)) for s in short.segments if s.x1 == s.x2)


def test_clearance_between_grid_points_is_bidirectional():
    from mg.design_context import BoundingBox
    from test_diff_pair_routing import build

    _, router, _, (x, y) = build()
    centre = (x(30) + x(31)) / 2
    router.ctx.bridge_clearances = (BoundingBox(centre - 0.01, y(30) - 0.01, centre + 0.01, y(30) + 0.01),)
    _, edges, _ = router._finger_reservations()
    assert {(30, 30, 1, 0), (31, 30, -1, 0)} <= edges
    assert (30, 33, 1, 0) not in edges


def test_only_series_resistor_can_leave_the_passive_band():
    from types import SimpleNamespace
    from mg.placement_engine import _SubRow
    from mg.row_packing import local_compensation

    devices = {
        "r": SimpleNamespace(name="r", kind="res", terminals={"p": "drive", "n": "comp"}),
        "c": SimpleNamespace(name="c", kind="cap", terminals={"p": "comp", "n": "out"}),
        "m": SimpleNamespace(name="m", kind="pmos", terminals={"gate": "drive"}),
    }
    ctx = SimpleNamespace(devices=devices)
    plan = SimpleNamespace(net_image={"drive": "mirror", "mirror": "drive"})
    host, passive = _SubRow(0), _SubRow(3)
    host.pairs = [object()]
    host.right = [["m"]]
    passive.plain = [["r", "c"]]
    rows = [[host], [passive]]
    devices["c"].terminals["p"] = "other"
    assert local_compensation(ctx, rows, plan) is None
    assert passive.plain == [["r", "c"]]
    devices["c"].terminals["p"] = "comp"
    assert local_compensation(ctx, rows, plan) == ("r", "R180")
    assert host.right == [["r"], ["m"]]
    assert passive.plain == [["c"]]


@pytest.mark.parametrize("branch", [False, True])
def test_bridge_bend_preserves_length_and_leaves_junctions_in_place(branch):
    from types import SimpleNamespace
    from mg.design_context import BoundingBox, RoutePlan, Segment
    from mg.glayout_devices import clear_bridge_bends

    ctx = SimpleNamespace(
        rules=SimpleNamespace(min_spacing=lambda layer: 0.14, manufacturing_grid=lambda: 0.005,
                              snap=lambda x: round(200*x)/200),
        bridge_clearances=(BoundingBox(2.0, -0.1, 2.5, 0.1),),
        reserved_zones=[], obstacles=[], net_to_access={},
    )
    def wire(*xy):
        return Segment("A", "met3", *xy, 0.14)

    plan = RoutePlan(net="A", segments=[wire(0, 0, 5, 0), wire(5, 0, 5, 3)])
    if branch:
        plan.segments.append(wire(3, 0, 3, -2))
    length = plan.wire_length()
    assert clear_bridge_bends(ctx, {"A": plan}) == int(not branch)
    assert plan.wire_length() == pytest.approx(length)
    if branch:
        assert plan.segments[0] == wire(0, 0, 5, 0)
    else:
        assert all(not seg.bbox().inflate(0.14).overlaps(ctx.bridge_clearances[0]) for seg in plan.segments)


@pytest.mark.parametrize("wire,vias,clean,accepted", [
    (100, 21, True, True),
    (101, 20, True, False),
    (90, 22, True, False),
    (90, 20, False, False),
])
def test_bridge_phase_is_bounded_and_accounts_for_every_device(wire, vias, clean, accepted):
    from types import SimpleNamespace
    from mg.pipeline import _choose_bridge_phase

    def layout(bridges, length, count, connected):
        return {
            "context": SimpleNamespace(metrics={"finger_bridges": bridges}),
            "metrics": {"wire_length": length, "via_count": count},
            "verification": {"clean": connected},
        }

    ref = layout(dict(bridged=["A"], partial=[], blocked=["B"]), 100, 20, True)
    trial = layout(dict(bridged=["A"], partial=["B"], blocked=[]), wire, vias, clean)
    assert _choose_bridge_phase(ref, trial) is accepted
    trial["context"].metrics["finger_bridges"]["partial"].clear()
    assert not _choose_bridge_phase(ref, trial)


@pytest.mark.parametrize("pdk", ["ihp-sg13g2", "ihp-sg13cmos5l"])
def test_internal_gf180_isolation_flag_does_not_enter_ihp_pwell_generation(pdk):
    from mg.pdk_profile import resolve
    from mg.pipeline import _select_macro
    from mg.placement_engine import PlacementConfig

    placement = PlacementConfig()
    placement.isolation_mode = "unified_dnwell"
    with pytest.raises(ValueError, match="spice_to_gds_with_checks"):
        _select_macro(resolve(pdk), None, placement, None)
