"""Public AMS callers preserve external outputs; all EDA/Docker boundaries are mocked."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_ams_composition import fixture as composition_fixture


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    source = tmp_path/'source'; source.mkdir()
    generated = tmp_path/'home/mg'
    monkeypatch.setenv('HOME', str(tmp_path/'home'))
    monkeypatch.delenv('MG_OUT', raising=False)
    config = composition_fixture(source)
    path = source/'composition.json'; path.write_text(json.dumps(config))
    return source, generated, config, path


@pytest.fixture
def qualifier(workspace, monkeypatch):
    script = Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec = importlib.util.spec_from_file_location('output_caller_qualification', script)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'REPO', workspace[0])
    return module


def test_ams_run_default_external_output_preserves_source_checks(workspace):
    from mg.ams import run_project
    source, generated, _, _ = workspace
    from mg.ams_blocks import leaf_netlists
    cfg = dict(schema='mg.ams/1', pdk='gf180mcuD', bits=4, clock_hz=1000000, leaves={}, rtl=[])
    for name, text in leaf_netlists().items():
        path = source/(name+'.spice'); path.write_text(text); cfg['leaves'][name] = path.name
    result = run_project(cfg, root=source, outdir=generated/'runs/ams', stage='compose')
    assert result['stages']['compositions'] == 'NOT AVAILABLE'
    assert json.loads((generated/'runs/ams/ams.json').read_text()) == result
    cfg['leaves'][next(iter(cfg['leaves']))] = str(generated/'outside.spice')
    with pytest.raises(ValueError, match='relative'):
        run_project(cfg, root=source, outdir=generated/'unused', stage='compose')
    assert not (generated/'unused').exists()


def test_agent_harden_passes_external_destination(workspace, monkeypatch):
    from mg.agent.handlers import ams
    from mg.agent.cli import Ctx
    from mg.agent.registry import get
    import mg.config
    source, generated, _, _ = workspace
    monkeypatch.setattr(mg.config, 'repo_root', lambda: source)
    out = generated/'runs/harden'; out.mkdir(parents=True)
    def execute(command, **kwargs):
        assert command[command.index('--outdir')+1] == str(out)
        (out/'qualification.json').write_text(json.dumps({'status':'PARTIAL'}))
        return SimpleNamespace(returncode=1, stdout='', stderr='')
    monkeypatch.setattr(ams.subprocess, 'run', execute)
    result = ams.harden({'config':'composition.json'}, Ctx(tool=get('macro.harden'), run_dir=out))
    assert result.status == 'PARTIAL'
    assert result.artifacts['qualification'] == str(out/'qualification.json')


def test_ams_composition_subprocess_accepts_generated_input(workspace, qualifier, monkeypatch):
    from mg.ams import _harden_project_composition
    source, generated, config, _ = workspace
    out = generated/'runs/ams/composition'
    def execute(command, **kwargs):
        destination = Path(command[command.index('--outdir')+1])
        input_path = command[command.index('--composition')+1]
        assert qualifier.main(['--composition', input_path, '--outdir', str(destination), '--prepare-only']) == 0
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    monkeypatch.setattr(qualifier, 'revalidate_manifest', lambda _: {'status':'PASS'})
    monkeypatch.setattr('subprocess.run', execute)
    result = _harden_project_composition(config, source, out)
    assert result['status'] == 'NOT RUN'
    assert (out/'flow/config.json').is_file()


@pytest.mark.parametrize('explicit', [False, True])
def test_qualifier_prepare_uses_home_root_and_generated_manifests(workspace, qualifier, monkeypatch, explicit):
    import shutil
    source, generated, config, _ = workspace
    generated.mkdir(parents=True)
    shutil.copytree(source/'leaf', generated/'leaf')
    for child in config['children']:
        child['manifest'] = str(generated/'leaf/leaf.views.json')
    path = source/'composition.json'; path.write_text(json.dumps(config))
    monkeypatch.setattr(qualifier, 'revalidate_manifest', lambda _: {'status':'PASS'})
    args = ['--composition', 'composition.json', '--prepare-only']
    if explicit:
        args += ['--outdir', str(generated/'chosen')]
    assert qualifier.main(args) == 0
    outputs = list(generated.rglob('qualification.json'))
    assert len(outputs) == 1
    assert json.loads(outputs[0].read_text())['status'] == 'NOT RUN'
    assert outputs[0].parent.is_relative_to(generated)
    assert not (source/'outputs').exists()


def test_qualifier_rejects_external_source_and_escaping_generated_alias(workspace, qualifier):
    source, generated, _, _ = workspace
    with pytest.raises((ValueError, SystemExit)):
        qualifier.main(['--composition', str(source.parent/'untrusted.json'), '--prepare-only'])
    generated.mkdir(parents=True)
    (generated/'escape.json').symlink_to(source.parent/'untrusted.json')
    with pytest.raises((ValueError, SystemExit)):
        qualifier.main(['--composition', str(generated/'escape.json'), '--prepare-only'])


def test_container_state_reverse_mapping_is_limited_to_selected_run(workspace, qualifier):
    source, generated, _, _ = workspace
    out = generated/'runs/one'
    assert qualifier.container_output_path('/generated/runs/one/state.def', out, root=source) == out/'state.def'
    for value in ['/generated/runs/two/state.def', '/generated/runs/one/../../escape', '/work/composition.json']:
        with pytest.raises(ValueError):
            qualifier.container_output_path(value, out, root=source)


def test_qualifier_mocked_resume_uses_generated_container_namespace(workspace, qualifier, monkeypatch):
    source, generated, _, _ = workspace
    pdk = source/'pdk'; pdk.mkdir()
    monkeypatch.setenv('PDKPATH', str(pdk))
    monkeypatch.setattr(qualifier, 'revalidate_manifest', lambda _: {'status':'PASS'})
    monkeypatch.setattr(qualifier, 'prepare_container_magic', lambda *a, **k: None)
    out = generated/'runs/full'
    calls = []
    def execute(command, log, timeout):
        calls.append(command)
        mounts = [command[i+1] for i, value in enumerate(command) if value == '-v']
        assert all(not value.startswith('-') for value in mounts)
        assert str(generated)+':/generated:ro' in mounts
        assert str(out)+':/generated/runs/full:rw' in mounts
        assert command[command.index('-w')+1] == '/generated/runs/full'
        assert command[-1] == '/generated/runs/full/config.json'
        tag = command[command.index('--run-tag')+1]
        if len(calls) == 1:
            stage = out/'runs'/tag/'01-openroad-irdropreport'; stage.mkdir(parents=True)
            (out/'routed.def').write_text('fixture def')
            (stage/'state_out.json').write_text(json.dumps({'def':'/generated/runs/full/routed.def'}))
        elif len(calls) == 2:
            state = json.loads((out/'qualification-streamout-state.json').read_text())
            assert state['def'] == '/generated/runs/full/qualification-absolute-pins.def'
            stage = out/'runs'/tag/'02-magic-spiceextraction'; stage.mkdir(parents=True)
            (out/'raw.spice').write_text('* fixture')
            (stage/'state_out.json').write_text(json.dumps({'spice':'/generated/runs/full/raw.spice'}))
        else:
            state = json.loads((out/'qualification-streamout-lvs-state.json').read_text())
            assert state['spice'] == '/generated/runs/full/normalized.spice'
        return {'status':'PASS', 'returncode':0}
    monkeypatch.setattr(qualifier, '_execute', execute)
    monkeypatch.setattr(qualifier, 'normalize_special_pin_origins', lambda text: (text, {}))
    def normalize(source_path, destination, *args):
        assert source_path == out/'raw.spice'
        path = out/'normalized.spice'; path.write_text('* normalized fixture')
        return {'normalized_path':str(path)}
    monkeypatch.setattr(qualifier, 'normalize_container_pnp', normalize)
    assert qualifier.main(['--composition','composition.json','--outdir',str(out)]) == 1
    result = json.loads((out/'qualification.json').read_text())
    assert len(calls) == 3
    assert result['integration']['status'] == 'PASS'
    assert result['status'] != 'PASS'  # No fabricated physical sign-off.


def test_bind_execution_translates_config_and_restores_host_bytes(workspace, qualifier, monkeypatch):
    import subprocess
    import os
    source, generated, _, _ = workspace
    out = generated/'runs/bind'; out.mkdir(parents=True)
    config = out/'config.json'
    config.write_text(json.dumps({'VERILOG_FILES':['dir::'+os.path.relpath(source/'leaf/leaf.v',out)]}))
    original = config.read_bytes()
    monkeypatch.setenv('MG_CONTAINER_TRANSPORT','bind')
    def execute(command, **kwargs):
        mapped = json.loads(config.read_text())
        assert mapped['VERILOG_FILES'] == ['/work/leaf/leaf.v']
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(subprocess,'run',execute)
    result = qualifier._execute(['docker','run',qualifier.IMAGE,'librelane','/generated/runs/bind/config.json'],out/'run.log',1)
    assert result['status'] == 'PASS'
    assert config.read_bytes() == original


def test_explicit_final_gds_authorization_does_not_expand_source_root(workspace,qualifier,monkeypatch):
    source,generated,_,_=workspace
    selected=source.parent/'explicit-run';selected.mkdir()
    gds=selected/'chip.gds';gds.write_bytes(b'fixture')
    monkeypatch.setattr(qualifier.subprocess,'run',lambda argv,**kw:SimpleNamespace(returncode=4,stdout=json.dumps({'status':'NOT RUN','job':{'id':'pending'}})))
    with pytest.raises(ValueError):qualifier.run_final_drc(gds,root=source,timeout=1)
    result=qualifier.run_final_drc(gds,root=source,timeout=1,output_root=selected)
    assert result['status']=='NOT RUN' and result['job']['id']=='pending'
