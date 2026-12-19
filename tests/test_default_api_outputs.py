"""Direct Python APIs use the same generated root as the CLI and MCP."""
from pathlib import Path


def test_testbench_and_fullauto_defaults_follow_output_root(tmp_path, monkeypatch):
    from mg.analysis import Testbench
    from mg.full_auto import FullAutoConfig
    root = tmp_path / 'generated'
    monkeypatch.setenv('MG_OUT', str(root))
    source = '.subckt trivial vdd vss inp out\nXM1 out inp vss vss nfet_03v3 W=2u L=1u\n.ends\n'
    a = Testbench(source, 'trivial')
    b = Testbench(source, 'trivial')
    assert Path(a.workdir).is_relative_to(root / 'simulation')
    assert a.workdir != b.workdir
    assert FullAutoConfig().outdir is None
    assert FullAutoConfig(outdir='explicit').outdir == 'explicit'


def test_reused_fullauto_configuration_allocates_separate_runs(tmp_path, monkeypatch):
    from mg.full_auto import FullAutoConfig, run_full_auto
    from mg.flow import FlowHooks, LayoutResult
    from mg.specs import Spec
    root = tmp_path / 'generated'
    monkeypatch.setenv('MG_OUT', str(root))
    cfg = FullAutoConfig(verbosity=0)
    hooks = FlowHooks(simulate_pre=lambda d: {"gain": 1}, build_layout=lambda d: LayoutResult(ok=False),
                      simulate_pex=lambda d, r: {})
    netlist = (Path(__file__).parent / "netlists/inverter.spice").read_text()
    for _ in range(2):
        run_full_auto(hooks, netlist=netlist, specs=[Spec("gain", ">=", 2)], config=cfg)
    runs = list((root / 'full_auto').glob('*/full_auto_result.json'))
    assert len(runs) == 2
    assert cfg.outdir is None
