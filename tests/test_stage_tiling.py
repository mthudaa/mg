"""Identical repeated stages are detected and placed as identical tiles."""
from types import SimpleNamespace as NS

import pytest

from mg.matching.repetition import find_repeated_stages
from mg.placement_engine import Placement, PlacementConfig, _tile_stages


def _mos(kind, d, g, s, w):
    return NS(kind=kind, model=f"{kind}_03v3", width=w, length=1.0, fingers=1, multipliers=1,
              terminals={"drain": d, "gate": g, "source": s, "bulk": s})


def _ring(n=3, odd_width=None):
    devices, nets = {}, {}
    for i in range(1, n + 1):
        out, inp = f"n{i}", f"n{i - 1 if i > 1 else n}"
        devices[f"XM{i}p"] = _mos("pmos", out, inp, "vdd", 4.0)
        devices[f"XM{i}n"] = _mos("nmos", out, inp, "vss", odd_width if odd_width and i == 2 else 2.0)
    for name, dev in devices.items():
        for term, net in dev.terminals.items():
            nets.setdefault(net, NS(terminals=[], is_power=net == "vdd", is_ground=net == "vss")).terminals.append((name, term))
    return devices, nets


def test_ring_stages_found_in_signal_order_with_corresponding_devices():
    devices, nets = _ring(5)
    (group,) = find_repeated_stages(devices, nets)
    assert group["stages"] == [[f"XM{i}n", f"XM{i}p"] for i in range(1, 6)]


def test_stage_with_different_sizing_is_not_part_of_the_group():
    devices, nets = _ring(3, odd_width=3.0)
    (group,) = find_repeated_stages(devices, nets)
    assert sorted(group["stages"]) == [["XM1n", "XM1p"], ["XM3n", "XM3p"]]


def test_single_stage_or_single_device_cells_are_not_repetition():
    devices, nets = _ring(1)
    assert find_repeated_stages(devices, nets) == []


def test_tiles_share_one_axis_per_stage_and_one_pitch():
    devices, nets = _ring(3)
    devices["XB"] = _mos("nmos", "bias", "bias", "vss", 2.0)
    ctx = NS(devices=devices, nets=nets, matching_groups={}, metrics={})
    sizes = {n: ((8.0, 5.0) if n.endswith("n") else (4.0, 6.0)) for n in devices}
    sizes["XB"] = (3.0, 5.0)
    placements = {n: Placement(instance=n, x=float(3 * i), y=0.0 if d.kind == "nmos" else 20.0,
                               orientation="R0", row=2 if d.kind == "nmos" else 0)
                  for i, (n, d) in enumerate(devices.items())}
    cfg = PlacementConfig(verbosity=0)
    out = _tile_stages(ctx, placements, sizes, cfg)
    axes = [out[f"XM{i}n"].x + 4.0 for i in (1, 2, 3)]
    assert axes == pytest.approx([out[f"XM{i}p"].x + 2.0 for i in (1, 2, 3)])
    assert axes[1] - axes[0] == pytest.approx(axes[2] - axes[1])
    assert axes[1] == pytest.approx(0.0)
    assert out["XB"].x >= out["XM3n"].x + 8.0 + cfg.channel_x - 1e-6
    assert all(out[n].y == placements[n].y for n in out)
    assert ctx.metrics["repeated_stages"][0]["pitch_um"] == pytest.approx(axes[1] - axes[0])
    assert _tile_stages(ctx, placements, sizes, PlacementConfig(verbosity=0)) == out


def _fold_fixture(n=7):
    devices, nets = _ring(n)
    devices["XB"] = _mos("nmos", "bias", "bias", "vss", 2.0)
    ctx = NS(devices=devices, nets=nets, matching_groups={}, metrics={})
    sizes = {name: ((8.0, 5.0) if name.endswith("n") else (4.0, 6.0)) for name in devices}
    sizes["XB"] = (3.0, 5.0)
    placements = {name: Placement(instance=name, x=float(3 * i), y=0.0 if d.kind == "nmos" else 20.0,
                                  orientation="R0", row=2 if d.kind == "nmos" else 0)
                  for i, (name, d) in enumerate(devices.items())}
    return ctx, placements, sizes


def _axis(out, i):
    return out[f"XM{i}n"].x + 4.0


def test_folded_stages_serpentine_uniform_pitch_and_no_overlap():
    ctx, placements, sizes = _fold_fixture(7)
    cfg = PlacementConfig(verbosity=0, stage_tiles_per_row=4)
    out = _tile_stages(ctx, placements, sizes, cfg)
    axes = [_axis(out, i) for i in range(1, 8)]
    fold0 = axes[:4]
    assert fold0[1] - fold0[0] == pytest.approx(fold0[2] - fold0[1])
    assert fold0[2] - fold0[1] == pytest.approx(fold0[3] - fold0[2])
    assert fold0[1] > fold0[0]
    # serpentine: stage index 4 sits under stage index 3, 5 under 2, 6 under 1
    assert axes[4] == pytest.approx(axes[3])
    assert axes[5] == pytest.approx(axes[2])
    assert axes[6] == pytest.approx(axes[1])
    entry = ctx.metrics["repeated_stages"][0]
    assert entry["folds"] == 2 and entry["tiles_per_row"] == 4
    assert entry["pitch_um"] == pytest.approx(fold0[1] - fold0[0])
    boxes = [(out[n].x, out[n].y, sizes[n][0], sizes[n][1]) for n in out]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert (a[0] + a[2] <= b[0] + 1e-9 or b[0] + b[2] <= a[0] + 1e-9
                    or a[1] + a[3] <= b[1] + 1e-9 or b[1] + b[3] <= a[1] + 1e-9), (a, b)


def test_fold_one_is_strictly_below_fold_zero_and_keeps_relative_y():
    ctx, placements, sizes = _fold_fixture(7)
    out = _tile_stages(ctx, placements, sizes, PlacementConfig(verbosity=0, stage_tiles_per_row=4))
    fold0 = [f"XM{i}{s}" for i in (1, 2, 3, 4) for s in "np"]
    fold1 = [f"XM{i}{s}" for i in (5, 6, 7) for s in "np"]
    low0 = min(out[n].y for n in fold0)
    assert max(out[n].y + sizes[n][1] for n in fold1) < low0
    dy = {round(out[f"XM{i}n"].y - out[f"XM{i}p"].y, 6) for i in range(1, 8)}
    assert len(dy) == 1
    assert out["XB"].y == placements["XB"].y


def test_unlimited_tiles_per_row_is_unchanged():
    ctx, placements, sizes = _fold_fixture(7)
    base = _tile_stages(ctx, placements, sizes, PlacementConfig(verbosity=0))
    ctx0, placements0, sizes0 = _fold_fixture(7)
    zero = _tile_stages(ctx0, placements0, sizes0, PlacementConfig(verbosity=0, stage_tiles_per_row=0))
    ctx1, placements1, sizes1 = _fold_fixture(7)
    wide = _tile_stages(ctx1, placements1, sizes1, PlacementConfig(verbosity=0, stage_tiles_per_row=9))
    assert zero == base == wide
    assert all(base[n].y == placements[n].y for n in base)
