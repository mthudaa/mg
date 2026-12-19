"""Constraint report read back from a synthetic GDS built with gdstk."""
from types import SimpleNamespace

import gdstk
import pytest

from mg import constraint_report as cr

ACT, TAP = (22, 0), (22, 0)
PROFILE = SimpleNamespace(layout_quality={"active_layers": [list(ACT)], "tap_layers": [list(TAP)]})


def _snap(devs, **extra):
    return {"devices": {n: {"x": x, "y": y, "w": w, "h": h} for n, (x, y, w, h) in devs.items()},
            "bbox": [0, 0, 100, 100], **extra}


def _gds(tmp_path, rects, name="t.gds"):
    lib = gdstk.Library()
    cell = lib.new_cell("top")
    for (x0, y0, x1, y1), (layer, dt) in rects:
        cell.add(gdstk.rectangle((x0, y0), (x1, y1), layer=layer, datatype=dt))
    p = tmp_path / name
    lib.write_gds(str(p))
    return p


def _dev_rects(devs):
    return [((x + 1, y + 1, x + w - 1, y + h - 1), ACT) for (x, y, w, h) in devs.values()]


def test_symmetric_pair_passes(tmp_path):
    devs = {"A": (10, 10, 10, 10), "B": (30, 10, 10, 10)}        # mids 15 / 35, axis 25
    snap = _snap(devs)
    gds = _gds(tmp_path, _dev_rects(devs))
    rep = cr.build(gds, snap, {"symmetry": {"pairs": [["A", "B"]]}}, profile=PROFILE, grid_um=0.5)
    s = rep["symmetry"][0]
    assert s["met"] and s["axis_err_um"] == 0 and s["dy_um"] == 0
    assert s["gds_polygons"] == {"A": 1, "B": 1}
    assert cr.summarize(rep)["symmetry_max_err_um"] == 0
    assert cr.unmet(rep) == []


def test_shifted_pair_fails(tmp_path):
    devs = {"A": (10, 10, 10, 10), "B": (30, 12, 10, 10),        # B is 2 um high
            "C": (60, 10, 10, 10), "D": (80, 10, 10, 10)}
    snap = _snap(devs)
    gds = _gds(tmp_path, _dev_rects(devs))
    rep = cr.build(gds, snap, {"symmetry": {"pairs": [["A", "B"], ["C", "D"]]}}, profile=PROFILE, grid_um=0.5)
    by = {tuple(s["pair"]): s for s in rep["symmetry"]}
    assert not by[("A", "B")]["met"] and by[("A", "B")]["dy_um"] == pytest.approx(2.0)
    assert by[("C", "D")]["met"] is False or by[("C", "D")]["axis_err_um"] > 0.5   # axis dragged by the other pair
    issues = cr.unmet(rep)
    assert issues and issues[0]["ref"] == "symmetry.pairs"
    assert cr.summarize(rep)["symmetry_max_err_um"] >= 2.0


def test_pair_without_gds_polygons_not_met(tmp_path):
    devs = {"A": (10, 10, 10, 10), "B": (30, 10, 10, 10)}
    gds = _gds(tmp_path, [((11, 11, 19, 19), ACT)])              # nothing inside B
    rep = cr.build(gds, _snap(devs), {"symmetry": {"pairs": [["A", "B"]]}}, profile=PROFILE)
    assert rep["symmetry"][0]["gds_polygons"]["B"] == 0 and not rep["symmetry"][0]["met"]


def _ring(x0, y0, x1, y1, w=1.0, skip=None):
    sides = {"bottom": (x0, y0, x1, y0 + w), "top": (x0, y1 - w, x1, y1),
             "left": (x0, y0, x0 + w, y1), "right": (x1 - w, y0, x1, y1)}
    return [(b, TAP) for s, b in sides.items() if s != skip]


def test_guard_ring_present_and_missing(tmp_path):
    devs = {"A": (20, 20, 10, 10), "B": (35, 20, 10, 10)}
    hints = {"guard": [{"devices": ["A", "B"], "kind": "pfet", "margin": 3.0}]}
    snap = _snap(devs, guards=[{"devices": ["A", "B"], "margin_um": 0.5, "tap_width_um": 1.0,
                                "bbox_um": [-99, -99, -98, -98]}])    # pre-shift frame: ignored
    ring = (18.5, 18.5, 46.5, 31.5)
    ok = _gds(tmp_path, _dev_rects(devs) + _ring(*ring), "ok.gds")
    rep = cr.build(ok, snap, hints, profile=PROFILE)
    assert rep["guards"][0]["present"] is True
    assert cr.summarize(rep)["guards_present"] == "1/1" and cr.unmet(rep) == []
    bad = _gds(tmp_path, _dev_rects(devs) + _ring(*ring, skip="right"), "bad.gds")
    rep = cr.build(bad, snap, hints, profile=PROFILE)
    g = rep["guards"][0]
    assert g["present"] is False and g["side_coverage"]["right"] < 0.5
    assert cr.summarize(rep)["guards_present"] == "0/1"
    assert cr.unmet(rep)[0]["ref"] == "guard[0]"


def test_guard_falls_back_to_device_box_plus_margin(tmp_path):
    devs = {"A": (20, 20, 10, 10)}
    hints = {"guard": [{"devices": ["A"], "kind": "nfet", "margin": 2.0}]}
    gds = _gds(tmp_path, _ring(17.6, 17.6, 32.4, 32.4, w=0.4))
    rep = cr.build(gds, _snap(devs), hints, profile=PROFILE)
    assert rep["guards"][0]["ring_box_basis"] == "devices+margin" and rep["guards"][0]["present"]


def test_write_and_missing_gds(tmp_path):
    rep = cr.build(tmp_path / "nope.gds", _snap({}), {}, profile=PROFILE)
    assert "error" in rep
    p = cr.write(rep, tmp_path)
    assert p.name == "constraint_report.json" and p.is_file()
