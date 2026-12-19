"""A long checker must receive the caller's budget and finish before publishing (and the PDK it signs off)."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import pytest


def runner():
    path=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('budget_runner',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def test_final_drc_uses_requested_budget_and_retains_running_status(tmp_path,monkeypatch):
    module=runner();(tmp_path/'chip.gds').write_bytes(b'input')
    calls=[]
    def command(argv,**kwargs):
        calls.append((argv,kwargs))
        return SimpleNamespace(returncode=4,stdout=json.dumps({'status':'NOT RUN','job':{'id':'still-running'}}))
    monkeypatch.delenv('MG_KLAYOUT_TIMEOUT',raising=False)
    monkeypatch.setattr(module.subprocess,'run',command)
    result=module.run_final_drc(tmp_path/'chip.gds',root=tmp_path,timeout=1800)
    argv,options=calls[0]
    assert argv[argv.index('--wait-s')+1]=='1800'
    assert int(options['env']['MG_KLAYOUT_TIMEOUT'])>=1800
    assert options['timeout']>1800
    assert result['status']=='NOT RUN' and result['job']['id']=='still-running'


def test_failed_checker_process_cannot_report_pass(tmp_path,monkeypatch):
    module=runner();(tmp_path/'chip.gds').write_bytes(b'input')
    monkeypatch.setattr(module.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout=json.dumps({'status':'PASS'})))
    with pytest.raises(ValueError,match='exit'):
        module.run_final_drc(tmp_path/'chip.gds',root=tmp_path,timeout=1800)


@pytest.mark.parametrize('pdk',['gf180mcuD','sky130A'])
def test_final_drc_runs_the_deck_of_the_selected_pdk(tmp_path,monkeypatch,pdk):
    module=runner();(tmp_path/'chip.gds').write_bytes(b'input')
    calls=[]
    def command(argv,**kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0,stdout=json.dumps({'status':'PASS'}))
    monkeypatch.setattr(module.subprocess,'run',command)
    kwargs={} if pdk=='gf180mcuD' else {'pdk':pdk}
    assert module.run_final_drc(tmp_path/'chip.gds',root=tmp_path,timeout=60,**kwargs)['status']=='PASS'
    argv=calls[0];assert argv[argv.index('--pdk')+1]==pdk
