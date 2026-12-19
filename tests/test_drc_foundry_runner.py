"""Installed split foundry decks use their official runner, with honest reports."""
from pathlib import Path
from types import SimpleNamespace
import pytest
from mg import drc


def setup(tmp_path, monkeypatch):
    monkeypatch.delenv('MG_KLAYOUT_DECK', raising=False)
    pdk = tmp_path/'pdk'
    runner = pdk/'libs.tech/klayout/drc/run_drc.py'
    runner.parent.mkdir(parents=True)
    runner.write_text('# official runner fixture')
    tables=runner.parent/'rule_decks'; tables.mkdir()
    for t in ('main', 'tail', 'layers_def', 'metal1', 'mim', 'dummy_exclude', 'density', 'antenna'):
        (tables/f'{t}.drc').write_text('# rule')
    monkeypatch.setattr(drc._config, 'pdk_config', lambda: SimpleNamespace(path=pdk,pdk='gf180mcuD'))
    monkeypatch.setattr(drc._config, 'resolve_klayout', lambda: SimpleNamespace(ok=True,path='/pinned/klayout',version=(0,30,9),version_string='0.30.9'))
    gds=tmp_path/'input unsafe ; name.gds'; gds.write_bytes(b'gds')
    return runner,gds


@pytest.mark.parametrize('kind,expected', [('clean',drc.DRCStatus.CLEAN),('violations',drc.DRCStatus.FAIL),('missing',drc.DRCStatus.ERROR),('malformed',drc.DRCStatus.ERROR),('exit_error',drc.DRCStatus.ERROR)])
def test_runner_reports_and_hash(tmp_path,monkeypatch,kind,expected):
    runner,gds=setup(tmp_path,monkeypatch)
    def run(tool,argv,**kw):
        assert str(runner) in argv
        assert '--variant=D' in argv and '--mp=1' in argv and '--thr=1' in argv
        assert '--table=metal1' in argv and '--table=mim' in argv
        assert '--table=dummy_exclude' not in argv
        dest=Path(next(a.split('=',1)[1] for a in argv if a.startswith('--run_dir=')))
        assert ';' not in str(dest)
        if kind!='missing':
            contents='<report-database><top-cell>dut</top-cell><items>'
            if kind=='violations': contents+='<item><category>MIM.1</category></item>'
            contents+='</items></report-database>'
            (dest/'input_metal1.lyrdb').write_text('bad' if kind=='malformed' else contents)
        return {'status':'PASS','returncode':1 if kind in ('violations','exit_error') else 0}
    monkeypatch.setattr('mg.checks.run_tool',run)
    result=drc.KLayoutDRC().run(str(gds),'dut',str(tmp_path/'outputs'))
    assert result.status==expected,result.as_dict()
    assert result.gds_sha256==drc._digest(gds)
    if kind=='violations': assert result.rules=={'MIM.1':1}


def test_invalid_explicit_override_does_not_fall_back(tmp_path,monkeypatch):
    setup(tmp_path,monkeypatch)
    monkeypatch.setenv('MG_KLAYOUT_DECK',str(tmp_path/'missing.drc'))
    assert drc.KLayoutDRC().available()[0] is False


@pytest.mark.parametrize('cell', ['dut;touch file', 'dut$(id)', 'dut with space'])
def test_unsafe_topcell_is_rejected_before_runner(tmp_path, monkeypatch, cell):
    runner, gds = setup(tmp_path, monkeypatch)
    monkeypatch.setattr('mg.checks.run_tool', lambda *a, **k: pytest.fail('must not launch'))
    result = drc.KLayoutDRC().run(str(gds), cell, str(tmp_path/'drc'))
    assert result.status == drc.DRCStatus.ERROR


def test_timeout_is_not_a_clean_run(tmp_path, monkeypatch):
    runner, gds = setup(tmp_path, monkeypatch)
    monkeypatch.setattr('mg.checks.run_tool', lambda *a, **k: {'status': 'TIMEOUT', 'message':'timed out'})
    result = drc.KLayoutDRC().run(str(gds), 'dut', str(tmp_path/'drc'))
    assert result.status == drc.DRCStatus.ERROR
    assert 'timed out' in result.message


def test_pinned_shim_preserves_arguments_and_only_fixes_combined_table(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys
    runner,gds=setup(tmp_path,monkeypatch)
    pinned=tmp_path/'pinned tool'
    captured=tmp_path/'args.json'
    pinned.write_text('#!'+sys.executable+'\nimport json,sys\nfrom pathlib import Path\nPath('+repr(str(captured))+').write_text(json.dumps(sys.argv[1:]))\n')
    pinned.chmod(0o700)
    monkeypatch.setattr(drc._config,'resolve_klayout',lambda: SimpleNamespace(ok=True,path=str(pinned),version=(0,30,9),version_string='0.30.9'))
    def run(tool,argv,**kw):
        shim=Path(kw['env']['PATH'].split(':')[0])/'klayout'
        for original,expected in [(['-v'],['-v']),(['-r','/safe/main.drc','a b'],['-r','/safe/main.drc','a b','-rd','table_name=main']),(['-r','/safe/density.drc'],['-r','/safe/density.drc'])]:
            subprocess.run([str(shim),*original],check=True)
            assert json.loads(captured.read_text())==expected
        return {'status':'TIMEOUT'}
    monkeypatch.setattr('mg.checks.run_tool',run)
    assert drc.KLayoutDRC().run(str(gds),'dut',str(tmp_path/'drc')).status==drc.DRCStatus.ERROR
