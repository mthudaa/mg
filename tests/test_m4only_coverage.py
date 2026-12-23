"""Metal1-4 routing coverage: scripts/qualify_m4only_routing.py.

The pure parts (cap conversion, case discovery and skip reasons, the Metal5
counter, the verdict) always run. The native sub-set -- a real layout flow with
Magic, KLayout and netgen on three small designs -- runs only with
``MG_M4ONLY_COVERAGE=1`` because it takes minutes and several GB of RAM.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "qualify_m4only_routing.py"


@pytest.fixture(scope="module")
def q():
    spec = importlib.util.spec_from_file_location("qualify_m4only_routing", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qualify_m4only_routing"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def cases(q):
    return {c.id: c for c in q.discover_cases(ROOT)}


def test_m4_caps_become_m2m3_caps_and_nothing_else(q):
    text = ("XC1 a b cap_mim_2f0_m4m5_noshield c_width=10u c_length=10u\n"
            "XC2 c d CAP_MIM_1F0_M4M5_NOSHIELD c_width=8u c_length=8u\n"
            "XM1 a b c vss nfet_03v3 W=1u L=0.28u\n"
            "XC3 e f cap_mim_2f0_m2m3_noshield c_width=6u c_length=6u\n")
    out, n = q.to_m2m3(text)
    assert n == 2
    assert out.lower().count("m2m3_noshield") == 3 and "m4m5" not in out.lower()
    assert "nfet_03v3 W=1u L=0.28u" in out
    # no caps: untouched
    t2 = "XM1 a b c vss nfet_03v3 W=1u L=0.28u\n"
    assert q.to_m2m3(t2) == (t2, 0)


def test_router_config_is_the_documented_metal1_4_policy(q):
    cfg = q.m4only_router()
    assert cfg["routing_layers"] == ["met2", "met3", "met4"]
    assert cfg["supply_rail_layer"] == "met4"
    assert "met5" not in json.dumps(cfg)


def test_the_requested_designs_are_all_cases(cases):
    ten = sorted(p.stem for p in (ROOT / "tests/netlists").glob("*.spice"))
    assert len(ten) == 10
    for stem in ten:
        assert f"tests/{stem}" in cases, stem
    assert "extra/rc_filter_m2m3" in cases
    for stem, path in (("pll_lf", "macros"), ("vco_stage_c", "leaves"), ("ring3_c", "macros")):
        c = cases[f"tt2/{path}/{stem}"]
        assert c.skip is None, (stem, c.skip)
        assert "m2m3_noshield" in c.text and "m4m5" not in c.text.lower()
        assert c.caps_converted >= 1


def test_caps_in_reference_netlists_are_run_as_m2m3(cases):
    c = cases["tests/rc_filter"]
    assert c.caps_converted == 1 and "m4m5" not in c.text.lower()
    assert "m2m3_noshield" in c.text
    # the original file is untouched
    assert "m4m5" in (ROOT / "tests/netlists/rc_filter.spice").read_text().lower()


def test_unsupported_netlists_are_skipped_with_a_reason(cases):
    assert "another worker" in cases["tt2/leaves/bias_ctat"].skip
    for key in ("tt2/pll", "tt2/ctat_osc", "tt2/macros/tt_outbuf_hier"):
        assert cases[key].skip, key
        assert "hierarch" in cases[key].skip.lower() or "sub-circuit" in cases[key].skip.lower() \
            or "subckt" in cases[key].skip.lower(), (key, cases[key].skip)
    assert cases["tt2/ctat_osc"].skip != cases["tt2/leaves/bias_ctat"].skip


def test_every_skip_has_a_reason_and_no_sky130(cases):
    for c in cases.values():
        assert c.skip is None or len(c.skip) > 10, c.id
        assert "sky130" not in c.source


def test_metal5_polygon_counter(q, tmp_path):
    import gdstk
    lib = gdstk.Library()
    cell = lib.new_cell("top")
    cell.add(gdstk.rectangle((0, 0), (1, 1), layer=46, datatype=0))
    p = tmp_path / "a.gds"
    lib.write_gds(str(p))
    assert q.layer_polygons(str(p), (81, 0)) == 0
    sub = lib.new_cell("sub")
    sub.add(gdstk.rectangle((0, 0), (1, 1), layer=81, datatype=0))
    cell.add(gdstk.Reference(sub, (5, 5)), gdstk.Reference(sub, (9, 9)))
    cell.add(gdstk.rectangle((0, 0), (1, 1), layer=81, datatype=0))
    lib.write_gds(str(p))
    assert q.layer_polygons(str(p), (81, 0)) == 3          # through hierarchy
    cell.add(gdstk.rectangle((0, 0), (1, 1), layer=81, datatype=5))
    lib.write_gds(str(p))
    assert q.layer_polygons(str(p), (81, 0)) == 3
    assert q.layer_polygons(str(p), (81, 0), any_datatype=True) == 4


def _result(**kw):
    r = {"drc": {"clean": True}, "drc_signoff": {"verdict": "PASS"},
         "lvs": {"match": True}, "verification": {"clean": True}, "all_pass": True}
    r.update(kw)
    return r


def test_verdict_needs_all_four_legs_and_no_metal5(q):
    assert q.judge(_result(), metal5=0)[0] == "PASS"
    assert q.judge(_result(), metal5=2)[0] == "FAIL"
    for key, bad in (("drc", {"clean": False}), ("drc_signoff", {"verdict": "FAIL"}),
                     ("lvs", {"match": False}), ("verification", {"clean": False})):
        status, legs = q.judge(_result(**{key: bad}), metal5=0)
        assert status == "FAIL", key
        assert False in legs.values()
    # an engine that did not run is not a pass
    assert q.judge(_result(drc_signoff={"verdict": "NOT_CONFIGURED"}), metal5=0)[0] == "FAIL"
    assert q.judge(_result(drc_signoff=None), metal5=0)[0] == "FAIL"
    # a flag that says pass while a leg does not
    assert q.judge(_result(lvs={"match": False}, all_pass=True), metal5=0)[0] == "FAIL"


@pytest.mark.skipif(os.environ.get("MG_M4ONLY_COVERAGE") != "1",
                    reason="native Metal1-4 coverage run: set MG_M4ONLY_COVERAGE=1")
def test_native_subset_passes_all_four_legs_without_metal5(tmp_path):
    import subprocess
    env = dict(os.environ, MG_KLAYOUT_THREADS="1")
    env.pop("MG_KLAYOUT_DECK", None)
    only = "tests/inverter,extra/rc_filter_m2m3,tt2/leaves/vco_stage_c"
    r = subprocess.run([sys.executable, str(SCRIPT), "--only", only, "--out", str(tmp_path)],
                       env=env, capture_output=True, text=True, timeout=3600)
    summary = json.loads((tmp_path / "summary.json").read_text())
    got = {c["id"]: c for c in summary["cases"]}
    assert set(got) == set(only.split(",")), (r.stdout[-800:], r.stderr[-800:])
    for cid, c in got.items():
        assert c["status"] == "PASS", (cid, c)
        assert c["metal5_polygons"] == 0 and all(c["legs"].values()), (cid, c)
