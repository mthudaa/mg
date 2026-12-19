"""`measure vref --corners` must not report PASS when a non-nominal corner misses the VREF window."""
from mg import pdk_profile
from mg.agent.envelope import Result
from mg.agent.handlers.measure import corner_gate
from mg.agent.handlers.spec import corner_misses

SPEC = {"vref_v": "== 1.2 +- 0.05 V", "tc_ppm_c": "<= 300 ppm/C"}
MISS = {"tt": {"vref_v": 1.203}, "ss": {"vref_v": 1.383}, "ff": {"vref_v": 1.059}}
GOOD = {"tt": {"vref_v": 1.199}, "ss": {"vref_v": 1.210}, "ff": {"vref_v": 1.186}}


def test_corner_misses_names_only_the_corners_outside_the_window():
    assert sorted(corner_misses(MISS, SPEC)) == ["ff", "ss"]
    assert corner_misses(GOOD, SPEC) == {}


def test_a_spec_without_vref_has_nothing_to_gate():
    assert corner_misses(MISS, {"tc_ppm_c": "<= 300 ppm/C"}) == {}


def test_sky130_corner_miss_fails_the_run():
    r = Result(tool="measure.vref")
    assert corner_gate(r, MISS, SPEC, pdk_profile.resolve("sky130A"), True) is False
    assert [(i["code"], i["severity"]) for i in r.to_dict()["issues"]] == [("SPEC_CORNER_MISS", "error")]


def test_gf180_corner_miss_warns_and_keeps_its_verdict():
    r = Result(tool="measure.vref")
    assert corner_gate(r, MISS, SPEC, pdk_profile.resolve("gf180mcuD"), True) is True
    assert [(i["code"], i["severity"]) for i in r.to_dict()["issues"]] == [("SPEC_CORNER_MISS", "warning")]


def test_clean_corners_add_no_issue_and_never_turn_a_failure_into_a_pass():
    r = Result(tool="measure.vref")
    sky = pdk_profile.resolve("sky130A")
    assert corner_gate(r, GOOD, SPEC, sky, True) is True
    assert corner_gate(r, GOOD, SPEC, sky, False) is False
    assert r.to_dict()["issues"] == []
