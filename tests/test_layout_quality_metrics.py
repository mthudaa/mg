"""Layout-quality metrics: strip detection, density math, profile thresholds,
and that the warnings never change a verdict."""
import math

import pytest

from mg import layout_quality, pdk_profile
from mg.agent.envelope import Result


def _snap(devs, bbox, rows):
    return {"bbox": list(bbox),
            "devices": {n: {"x": x, "y": y, "w": w, "h": h} for n, (x, y, w, h) in devs.items()},
            "rows": rows}


def _row(n, w=2.0, h=2.0, pitch=10.0):
    return {f"XM{i}": (i * pitch, 0.0, w, h) for i in range(n)}


def test_strip_detected_for_long_single_row():
    devs = _row(5)
    snap = _snap(devs, (0, 0, 42, 2), {"0": list(devs)})
    q = layout_quality.compute(snap)
    assert q["row_count"] == 1 and q["aspect_ratio"] == 21.0
    assert q["strip"] is True
    assert [w["code"] for w in layout_quality.warnings(q)].count("LAYOUT_STRIP") == 1


def test_not_strip_when_two_rows_or_square_or_few_devices():
    devs = _row(5)
    two = _snap(devs, (0, 0, 42, 2), {"0": ["XM0", "XM1"], "1": ["XM2", "XM3", "XM4"]})
    assert layout_quality.compute(two)["strip"] is False
    square = _snap(devs, (0, 0, 10, 9), {"0": list(devs)})
    assert layout_quality.compute(square)["strip"] is False
    few = _snap(_row(3), (0, 0, 42, 2), {"0": ["XM0", "XM1", "XM2"]})
    assert layout_quality.compute(few)["strip"] is False


def test_density_and_area_ratio_math():
    devs = {"A": (0, 0, 4, 5), "B": (6, 0, 4, 5)}          # 20 + 20
    snap = _snap(devs, (0, 0, 10, 10), {"0": ["A", "B"]})   # bbox 100
    q = layout_quality.compute(snap)
    assert q["active_density"] == pytest.approx(0.4) and q["active_density_basis"] == "bbox"
    assert q["area_ratio"] == pytest.approx(100 / 40)
    assert q["aspect_ratio"] == 1.0
    # measured active areas override the bbox basis
    snap["quality"] = {"active_by_device": {"A": 5.0, "B": 5.0}, "basis": "active"}
    q = layout_quality.compute(snap)
    assert q["active_density"] == pytest.approx(0.1) and q["active_density_basis"] == "active"


def test_low_density_warning():
    snap = _snap({"A": (0, 0, 1, 1), "B": (50, 0, 1, 1)}, (0, 0, 100, 100), {"0": ["A"], "1": ["B"]})
    q = layout_quality.compute(snap)
    assert q["low_density"] and any(w["code"] == "LOW_DENSITY" for w in layout_quality.warnings(q))
    assert layout_quality.penalty(q) > 0
    ok = layout_quality.compute(_snap({"A": (0, 0, 9, 9)}, (0, 0, 10, 10), {"0": ["A"]}))
    assert not ok["low_density"] and layout_quality.penalty(ok) == 0.0


@pytest.mark.parametrize("name", ["gf180mcuD", "sky130A"])
def test_thresholds_read_from_profile(name):
    prof = pdk_profile.load(name)
    cfg = prof.layout_quality
    assert cfg["strip_aspect"] > 1 and 0 < cfg["min_active_density"] < 1
    assert cfg["active_layers"] and all(len(x) == 2 for x in cfg["active_layers"])
    th = layout_quality.thresholds(prof)
    assert th["strip_aspect"] == cfg["strip_aspect"]
    assert th["min_active_density"] == cfg["min_active_density"]
    # the profile threshold is what compute() uses
    devs = _row(5)
    snap = _snap(devs, (0, 0, 42, 2), {"0": list(devs)})
    assert layout_quality.compute(snap, prof)["thresholds"]["strip_aspect"] == cfg["strip_aspect"]


def test_code_default_is_fallback_only():
    class Bare:
        layout_quality = {"strip_aspect": 9.0}
    th = layout_quality.thresholds(Bare())
    assert th["strip_aspect"] == 9.0
    assert th["min_active_density"] == layout_quality.DEFAULTS["min_active_density"]
    assert layout_quality.thresholds(None) == layout_quality.DEFAULTS


def test_warnings_do_not_change_status():
    devs = _row(5)
    q = layout_quality.compute(_snap(devs, (0, 0, 42, 2), {"0": list(devs)}))
    r = Result(tool="layout.generate", status="PASS")
    layout_quality.add_to_result(r, q)
    assert r.status == "PASS"
    assert {i["code"] for i in r.issues} >= {"LAYOUT_STRIP"}
    assert all(i["severity"] == "warning" for i in r.issues)
    assert r.metrics["layout_quality"]["strip"] is True


def test_search_quality_weight_zero_is_identity():
    from mg.placement_opt.search import SearchConfig, _energy, quality_term
    base = {"area_um2": 100.0, "resistance_ohm": 10.0, "capacitance_f": 1e-12}
    cand = dict(base, area_um2=90.0, quality_penalty=2.0)
    for obj in ("area", "area_rc", "rc_first"):
        assert _energy(cand, base, obj) == _energy(cand, base, obj, 0.0)
        assert _energy(cand, base, obj, 1.5) == pytest.approx(_energy(cand, base, obj) + 3.0)
    assert quality_term(cand, SearchConfig()) == 0.0
    assert quality_term(cand, SearchConfig(quality_weight=0.5)) == 1.0
    with pytest.raises(ValueError):
        SearchConfig(quality_weight=-1)
