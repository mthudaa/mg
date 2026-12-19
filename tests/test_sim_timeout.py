"""The ngspice timeout is configurable end to end: env var, argument, chain."""
from types import SimpleNamespace

import pytest

from mg import simulation


def _capture_run(monkeypatch, seen):
    def fake(cmd, **kw):
        seen.update(kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(simulation.subprocess, "run", fake)


def test_env_timeout_is_used_when_no_argument(monkeypatch, tmp_path):
    monkeypatch.delenv("MG_TOOL_TIMEOUT", raising=False)
    monkeypatch.setenv("MG_NGSPICE_TIMEOUT", "1234")
    seen = {}
    _capture_run(monkeypatch, seen)
    simulation.run_spice("* x\n.end\n", workdir=str(tmp_path))
    assert seen["timeout"] == 1234


def test_explicit_timeout_wins_over_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MG_NGSPICE_TIMEOUT", "1234")
    seen = {}
    _capture_run(monkeypatch, seen)
    simulation.run_spice("* x\n.end\n", workdir=str(tmp_path), timeout=7)
    assert seen["timeout"] == 7


def test_default_without_env_is_the_config_default(monkeypatch, tmp_path):
    from mg.config import tool_timeout
    monkeypatch.delenv("MG_NGSPICE_TIMEOUT", raising=False)
    monkeypatch.delenv("MG_TOOL_TIMEOUT", raising=False)
    seen = {}
    _capture_run(monkeypatch, seen)
    simulation.run_spice("* x\n.end\n", workdir=str(tmp_path))
    assert seen["timeout"] == tool_timeout("ngspice") == 600


def test_timeout_keeps_contract_and_is_actionable(monkeypatch, tmp_path, capsys):
    import subprocess

    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(simulation.subprocess, "run", boom)
    r = simulation.run_spice("* x\n.end\n", workdir=str(tmp_path), timeout=42)
    assert r["returncode"] == -1 and r["raw_path"] is None and r["dat_paths"] == []
    out = capsys.readouterr().out
    for text in ("42", "MG_NGSPICE_TIMEOUT", "timeout_s"):
        assert text in out and text in r["stderr"]


def test_testbench_forwards_timeout(monkeypatch, tmp_path):
    from mg import analysis
    monkeypatch.delenv("MG_TOOL_TIMEOUT", raising=False)
    monkeypatch.setenv("MG_NGSPICE_TIMEOUT", "321")
    net = ".subckt c A VSS\nXM1 A A VSS VSS nfet_03v3 W=1u L=1u\n.ends\n"
    assert analysis.Testbench(net, "c", pdk="gf180mcuD",
                              workdir=str(tmp_path)).timeout == 321
    assert analysis.Testbench(net, "c", pdk="gf180mcuD", workdir=str(tmp_path),
                              timeout=9).timeout == 9


def _stub_testbench(monkeypatch, seen):
    from mg import measure

    class Stop(Exception):
        pass

    class TB(measure.Testbench):
        def __init__(self, *a, **kw):
            seen["timeout"] = kw.get("timeout")
            raise Stop
    monkeypatch.setattr(measure, "Testbench", TB)
    return Stop


NET = (".subckt c VDD VSS VREF IBIAS INP INN OUT\n"
       "XM1 VREF VREF VSS VSS nfet_03v3 W=1u L=1u\n.ends\n")


@pytest.mark.parametrize("given,env,expect", [(None, "55", 55), (8, "55", 8)])
def test_measure_vref_and_ota_forward_timeout(monkeypatch, tmp_path, given, env, expect):
    from mg import measure
    monkeypatch.delenv("MG_TOOL_TIMEOUT", raising=False)
    monkeypatch.setenv("MG_NGSPICE_TIMEOUT", env)
    for fn, kw in ((measure.measure_vref, {}),
                   (measure.measure_ota, dict(out="OUT", inp="INP", inn="INN"))):
        seen = {}
        Stop = _stub_testbench(monkeypatch, seen)
        extra = {} if given is None else {"timeout": given}
        with pytest.raises(Stop):
            fn(NET, pdk="gf180mcuD", workdir=str(tmp_path), **kw, **extra)
        assert seen.get("timeout") == expect, fn.__name__


def test_offset_functions_resolve_and_forward_timeout(monkeypatch, tmp_path):
    from mg import analysis
    from mg.matching import offset
    monkeypatch.delenv("MG_TOOL_TIMEOUT", raising=False)
    seen = {}

    class Stop(Exception):
        pass

    class TB(analysis.Testbench):
        def __init__(self, *a, **kw):
            seen["timeout"] = kw.get("timeout")
            raise Stop
    monkeypatch.setattr(analysis, "Testbench", TB)
    monkeypatch.setenv("MG_NGSPICE_TIMEOUT", "77")
    for fn in (offset.ota_offset, offset.comparator_offset):
        for given, expect in ((None, 77), (5, 5)):
            seen.clear()
            kw = {} if given is None else {"timeout": given}
            pins = (dict(out="OUT") if fn is offset.ota_offset
                    else dict(outp="OUT", outn="VREF", clk="IBIAS"))
            with pytest.raises(Stop):
                fn(NET, inp="INP", inn="INN", pdk="gf180mcuD",
                   workdir=str(tmp_path), **pins, **kw)
            assert seen["timeout"] == expect, (fn.__name__, given)
