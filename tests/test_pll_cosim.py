import pytest

from mg.analysis import Testbench as Bench
from mg.pll_cosim import lock_window


def test_feedback_requires_three_distinct_cycles():
    # The first complete group of eight starts at 625 ns.
    edges = [625 + 125*i for i in range(60)]
    assert lock_window(edges, 8)["status"] == "PASS"
    assert lock_window([e+51 for e in edges], 8)["status"] == "FAIL"
    assert lock_window(edges[:-8], 8)["status"] == "FAIL"
    assert lock_window([], 8)["status"] == "FAIL"


def test_xspice_bias_is_directional(tmp_path):
    dut = """.subckt switch gate vss out
XM1 out gate vss vss nfet_03v3 W=1u L=1u
.ends"""
    def check(inputs, outputs, model):
        bench = Bench(dut, "switch", pdk="gf180mcuD", supplies={"vss": 0},
                      extra_lines=[f"A1 [{inputs}] [{outputs}] bridge",
                                   f".model bridge {model}(out_high=3.3)"],
                      workdir=str(tmp_path))
        bench.validate_stimulus()

    check("logic", "gate", "dac_bridge")
    with pytest.raises(ValueError, match="undriven"):
        check("gate", "logic", "dac_bridge")
    with pytest.raises(ValueError, match="undriven"):
        check("logic", "gate", "adc_bridge")


def test_sta_requires_clean_and_complete_reports():
    from projects.ams8.sta_pll import evaluate
    log = """Found 0 unannotated drivers.
Found 0 partially unannotated drivers.
worst slack min 0.15000
worst slack max 36.00000
MG_DIGITAL_REPORT_COMPLETE"""
    assert evaluate(log)["status"] == "PASS"
    for failure in (log.replace("0.15000", "-0.01000"), log + "\n(VIOLATED)",
                    log.replace("Found 0", "Found 2"), log + "\nError: missing clock",
                    log.replace("COMPLETE", "truncated")):
        assert evaluate(failure)["status"] == "FAIL"
