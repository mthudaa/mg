"""Identical inputs must give identical layouts (canonical geometry, not file bytes)."""
from pathlib import Path

import gdstk
import pytest

from mg.geometry_hash import canonical_gds_hash, raw_gds_hash

ROOT = Path(__file__).resolve().parents[1]


def _write(path, order, shift=0.0, timestamp=None):
    lib = gdstk.Library()
    cells = {}
    for name in order:
        cell = lib.new_cell(name)
        cell.add(gdstk.rectangle((0 + shift, 0), (1 + shift, 2), layer=34))
        cell.add(gdstk.Label("A", (0.5, 0.5), layer=34, texttype=10))
        cells[name] = cell
    top = lib.new_cell("top")
    for name in order:
        top.add(gdstk.Reference(cells[name], (3.0, 0.0)))
    lib.write_gds(str(path), timestamp=timestamp)
    return path


def test_canonical_hash_ignores_timestamp_and_write_order(tmp_path):
    import datetime
    a = _write(tmp_path / "a.gds", ["x", "y"], timestamp=datetime.datetime(2020, 1, 1))
    b = _write(tmp_path / "b.gds", ["y", "x"], timestamp=datetime.datetime(2026, 1, 1))
    assert raw_gds_hash(a) != raw_gds_hash(b)
    assert canonical_gds_hash(a) == canonical_gds_hash(b)


def test_canonical_hash_sees_a_one_grid_move(tmp_path):
    a = _write(tmp_path / "a.gds", ["x", "y"])
    b = _write(tmp_path / "b.gds", ["x", "y"], shift=0.005)
    assert canonical_gds_hash(a) != canonical_gds_hash(b)


@pytest.mark.parametrize("name", ["inverter", "ring_osc_3"])
def test_same_netlist_twice_gives_the_same_geometry(name):
    from mg.pipeline import spice_to_gds_with_checks
    netlist = (ROOT / "tests" / "netlists" / f"{name}.spice").read_text()
    first = spice_to_gds_with_checks(netlist)
    second = spice_to_gds_with_checks(netlist)
    assert first["all_pass"] and second["all_pass"]
    assert canonical_gds_hash(first["gds_path"]) == canonical_gds_hash(second["gds_path"])
    assert first["outdir"] != second["outdir"]
