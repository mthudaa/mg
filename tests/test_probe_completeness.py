"""Requested device vectors must be preserved; partial data is not a full probe pass."""
from mg.analysis import SimResult, _vec, _parse_print


def test_ngspice_device_current_is_not_wrapped_as_voltage():
    assert _vec('@m.xdut.xm5.m0[id]') == '@m.xdut.xm5.m0[id]'


def test_print_parser_preserves_device_current_names():
    result = SimResult('op', stdout='@m.xdut.xm5.m0[id] = 2.9e-6\nv(out) = 2.39\n')
    _parse_print(result, ['@m.xdut.xm5.m0[id]', 'out'])
    assert result.value('@m.xdut.xm5.m0[id]') == 2.9e-6
    assert result.value('out') == 2.39


def test_simulation_handler_rejects_missing_requested_probe(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from mg.analysis import Testbench
    from mg.agent.handlers import sim
    text = '''.subckt inv vdd vss in out
XM1 out in vdd vdd pfet_03v3 W=2u L=1u
XM2 out in vss vss nfet_03v3 W=2u L=1u
.ends'''
    monkeypatch.setattr(sim, 'read_netlist', lambda _: (text, tmp_path / 'inv.spice'))
    monkeypatch.setattr(sim, 'ensure_pdk', lambda *args: True)
    monkeypatch.setattr(Testbench, 'op', lambda _: SimResult('op', scalars={'v(out)': 1.0}))
    ctx = SimpleNamespace(path=lambda name: tmp_path / name, stage=lambda _: None)
    result = sim.run({'analysis': 'op', 'pdk': 'gf180mcuD',
                      'sources': {'in': 1.65}, 'probes': ['out', 'missing_probe']}, ctx)
    assert result.status == 'FAIL'
    assert any(issue['code'] == 'SIM_PROBE_MISSING' for issue in result.issues)
