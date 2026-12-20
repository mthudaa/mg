"""Physical capacitor copies are preserved, including the single LSB."""

from collections import Counter

import pytest

from mg.centroid import bundle, capacitor_grid
from mg.hybrid import options
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve


@pytest.mark.parametrize("counts,shape", [
    ([4, 4], (2, 4)),
    ([8, 8], (4, 4)),
    ([1, 2, 4], (3, 3)),
    ([1, 2, 4, 8], (3, 5)),
    ([1, 2, 4, 8, 16], (5, 7)),
    ([1, 2, 4, 8, 16, 32], (7, 9)),
    ([64, 64], (11, 12)),
    ([1, 2, 4, 8, 16, 32, 64, 128], (15, 17)),
    ([2] * 128, (16, 16)),
])
def test_auto_matrix(counts, shape):
    grid = capacitor_grid(counts)
    assert (len(grid), len(grid[0])) == shape
    assert all(len(row) == shape[1] for row in grid)
    # ABBA / BAAB has zero first moments without rotational symmetry.
    for group in range(len(counts)):
        sites = [(y, x) for y, row in enumerate(grid) for x, i in enumerate(row) if i == group]
        assert sum(2 * y + 1 - shape[0] for y, x in sites) == 0
        assert sum(2 * x + 1 - shape[1] for y, x in sites) == 0
    if shape[0] > 2:
        assert grid == [row[::-1] for row in reversed(grid)]
    assert Counter(i for row in grid for i in row if i is not None) == dict(enumerate(counts))
    if sum(counts) % 2:
        assert grid[shape[0] // 2][shape[1] // 2] == 0


def test_force_one_row_and_preserve_explicit_shape():
    p = resolve("gf180mcuD")
    counts = [1, 2, 4, 8, 16]
    row, = capacitor_grid(counts, 1, 31)
    assert row == row[::-1] and len(row) == 31
    text, hints = bundle(p, "cap", [8, 8], rows=4, cols=4)
    devices = validate_layout_netlist(text, p)["devices"]
    shape = options(hints, devices)["matrix_shapes"]
    assert shape[frozenset(d["name"] for d in devices)] == (4, 4)


def test_extended_pin_names_and_explicit_large_shape():
    text, hints = bundle(resolve("gf180mcuD"), "cap", [2] * 28, rows=10, cols=20)
    assert "XCZ1 PZ " in text and "XCAA0 PAA " in text and "XCAB1 PAB " in text
    assert len(set(hints["groups"][0]["members"])) == 56
    assert len(capacitor_grid([2] * 28, 10, 20)) == 10


@pytest.mark.parametrize("rows,cols", [(4, 4), (4, 8), (5, None), (None, 7), (5, 0), (15, 14)])
def test_impossible_matrix_is_rejected(rows, cols):
    with pytest.raises(ValueError):
        capacitor_grid([1, 2, 4, 8, 16], rows, cols)


def test_manual_shape_rejects_non_capacitor():
    with pytest.raises(ValueError, match="capacitor"):
        bundle(resolve("gf180mcuD"), "nmos", [8, 8], rows=4, cols=4)
