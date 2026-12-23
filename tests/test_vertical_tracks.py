"""Regression tests for vertical column reuse and protected gaps."""

from itertools import permutations

from mg.hybrid import _trunk_offsets
from mg.vertical_tracks import pack_columns


def test_adjacent_pin_clearance_and_protected_columns():
    windows = {"a": (0, 1500), "b": (2645, 3000), "c": (2650, 3000), "d": (5000, 6000)}
    nets = ["a", "b", "c", "vdd", "d"]
    owners = pack_columns(nets, windows, 1150)
    assert owners == {"a": "a", "b": "b", "c": "a", "vdd": "vdd", "d": "d"}
    offsets, span = _trunk_offsets(nets, {"vdd"}, owners)
    original, full = _trunk_offsets(nets, {"vdd"})
    assert span == full - 1150
    assert offsets["d"] - offsets["vdd"] == original["d"] - original["vdd"]
    assert all(offsets[n] <= original[n] for n in nets)


def test_row_windows_use_minimum_columns_for_any_input_order():
    windows = {"a": (0, 2), "b": (2, 4), "c": (3, 5), "d": (5, 8), "e": (6, 7)}
    for order in permutations(windows):
        owners = pack_columns(order, windows, 1)
        assert len(set(owners.values())) == 2
        for n, m in permutations(order, 2):
            if owners[n] == owners[m]:
                assert windows[n][1] < windows[m][0] or windows[m][1] < windows[n][0]
        assert all(order.index(owners[n]) <= order.index(n) for n in order)
