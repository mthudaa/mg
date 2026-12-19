"""The same AMS tools must be available to shell and MCP clients."""
import csv
import hashlib
import json
from pathlib import Path


def test_ams_tool_registry_and_flow_recipes():
    from mg.agent import registry
    for name in ('measure.adc','measure.dac','macro.harden','ams.check','ams.run'):
        t=registry.get(name)
        assert t is not None,name
        assert callable(registry.load_handler(t))
    assert {'adc','dac'}<=set(registry.get('flow.run').schema['properties']['recipe']['enum'])
    names={x['name'] for x in registry.mcp_tools()}
    assert 'ams' in names and 'macro_harden' in names


def test_checked_demo_project_configuration():
    from mg.ams import check_project
    root=Path(__file__).resolve().parents[1]
    cfg=json.loads((root/'projects/ams_mcu8/project.json').read_text())
    r=check_project(cfg,root=root)
    assert len(r['leaves'])==6 and set(r['leaves'].values())=={'PASS'}
    assert r['qualification']=='NOT RUN'


def test_measurement_is_bound_to_the_simulated_netlist(tmp_path,monkeypatch):
    from mg.agent.handlers.converters import dac
    from mg.agent.cli import Ctx
    from mg.agent.registry import get
    monkeypatch.chdir(tmp_path)
    import mg.config
    monkeypatch.setattr(mg.config,'repo_root',lambda:tmp_path)
    net=tmp_path/'dut.spice';net.write_text('.subckt dac a b\n.ends\n')
    data=tmp_path/'data.csv'
    with data.open('w') as f:
        w=csv.writer(f);w.writerow(['code','voltage']);w.writerows((k,k*.075) for k in range(16))
    meta=tmp_path/'data.meta.json'
    meta.write_text(json.dumps({'netlist_sha256':hashlib.sha256(net.read_bytes()).hexdigest(),
                               'scope':'schematic','engine':'ngspice'}))
    ctx=Ctx(tool=get('measure.dac'),run_dir=tmp_path/'run');ctx.run_dir.mkdir()
    args={'data':'data.csv','vref':1.2,'netlist':'dut.spice'}
    assert dac(args,ctx).status=='PASS'
    net.write_text('* changed\n'+net.read_text())
    r=dac(args,ctx)
    assert r.status=='FAIL' and any(i['code']=='MEASUREMENT_SOURCE' for i in r.issues)


def test_harden_reports_the_composition_pdk(tmp_path, monkeypatch):
    """macro harden names the PDK of the composition in its metrics (prepare-only path; no EDA runs)."""
    import sys
    import types
    from mg.agent.handlers import ams
    from mg.agent.cli import Ctx
    import mg.composition as composition
    monkeypatch.setattr(ams, '_load', lambda args: (tmp_path, tmp_path / 'c.json', {'pdk': args['pdk']} if 'pdk' in args else {}))
    monkeypatch.setattr(composition, 'validate_composition', lambda cfg, root=None: cfg)
    monkeypatch.setattr(composition, 'prepare_composition',
                        lambda cfg, root, outdir: {'config': str(tmp_path / 'config.json'), 'rtl': str(tmp_path / 'top.v')})
    monkeypatch.setattr(ams.runio, 'rel', lambda p: str(p))
    ctx = types.SimpleNamespace(run_dir=tmp_path)
    for args, expected in (({'pdk': 'sky130A', 'prepare_only': True}, 'sky130A'),
                           ({'pdk': 'gf180mcuD', 'prepare_only': True}, 'gf180mcuD'),
                           ({'prepare_only': True}, 'gf180mcuD')):
        result = ams.harden(args, ctx)
        assert result.metrics['pdk'] == expected and result.status == 'NOT RUN'
