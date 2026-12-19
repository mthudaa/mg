"""Public AMS stages execute real work and preserve missing qualification gates."""
import json
from pathlib import Path
import pytest

ROOT=Path(__file__).resolve().parents[1]


def test_unknown_gate_cannot_silently_succeed(tmp_path):
    from mg.ams import run_project
    cfg=json.loads((ROOT/'projects/ams_mcu8/project.json').read_text())
    with pytest.raises(ValueError,match='stage'):
        run_project(cfg,root=ROOT,outdir=ROOT/'outputs/ams_mcu8/invalid-gate',stage='typo')


def test_missing_composition_inputs_report_dependency(tmp_path):
    from mg.ams import run_project
    cfg=json.loads((ROOT/'projects/ams_mcu8/project.json').read_text())
    out=ROOT/'outputs/ams_mcu8/orchestration-test/missing'
    result=run_project(cfg,root=ROOT,outdir=out,stage='compose')
    assert result['stages']['compositions']=='NOT AVAILABLE'
    assert result['status']=='PARTIAL'
    assert 'leaf_manifests' in result['issues'][0]
    assert json.loads((out/'ams.json').read_text())==result


def test_electrical_stage_executes_and_preserves_unqualified_accuracy(monkeypatch):
    from mg.ams import run_project
    from mg.pdk_profile import load
    if not load('gf180mcuD').installed():pytest.skip('GF180 D models required')
    cfg=json.loads((ROOT/'projects/ams_mcu8/project.json').read_text())
    out=ROOT/'outputs/ams_mcu8/orchestration-test/electrical'
    r=run_project(cfg,root=ROOT,outdir=out,stage='electrical')
    assert r['electrical']['source']['loaded_dac']['status']=='PASS'
    assert r['electrical']['source']['startup']['status']=='PASS'
    assert r['electrical']['source']['samplehold']['status']=='PASS'
    assert r['electrical']['adc_accuracy']=='NOT RUN'
    assert r['stages']['electrical']=='PARTIAL' and r['status']=='PARTIAL'
    assert r['stages']['mcu']=='NOT RUN'


def test_demo_cannot_measure_a_different_configured_source(tmp_path):
    from mg.ams import check_project
    from mg.ams_blocks import leaf_netlists
    import re
    sources=leaf_netlists()
    cfg=dict(schema='mg.ams/1',pdk='gf180mcuD',bits=4,clock_hz=1000000,leaves={},rtl=[])
    for name,text in sources.items():
        p=tmp_path/(name+'.spice');p.write_text(text);cfg['leaves'][name]=p.name
    p=tmp_path/'ams_dac_slice.spice'
    p.write_text(re.sub(r'(?i)\bw=([0-9.]+)u',lambda m:f'W={float(m[1])+.01}u',p.read_text(),count=1))
    assert p.read_text()!=sources['ams_dac_slice']
    with pytest.raises(ValueError,match='canonical'):
        check_project(cfg,root=tmp_path)


def test_fresh_leaf_rc_is_source_bound_for_following_electrical_stage(tmp_path):
    from mg.ams import extracted_inputs_from_leaves
    import hashlib
    rc=tmp_path/'leaf.pex.spice';rc.write_text('.subckt leaf a b\nR1 a n 1\nC1 n b 1p\n.ends\n')
    gds=tmp_path/'leaf.gds';gds.write_bytes(b'fixture, never physical evidence')
    manifest=tmp_path/'leaf.views.json';manifest.write_text(json.dumps({'files':{'gds':gds.name},'hashes':{'gds':hashlib.sha256(gds.read_bytes()).hexdigest()}}))
    record={'status':'PASS','leaves':[{'leaf':'leaf','status':'PASS','manifest':manifest.name,
             'full_rc':{'pex_path':str(rc),'returncode':0,'inventory':{'has_interconnect_rc':True}}}]}
    inputs=extracted_inputs_from_leaves(record,root=tmp_path)
    assert inputs['leaf']['path']==rc.name
    assert inputs['leaf']['sha256']==hashlib.sha256(rc.read_bytes()).hexdigest()
    assert inputs['leaf']['gds_sha256']==hashlib.sha256(gds.read_bytes()).hexdigest()
    record['leaves'][0]['full_rc']['returncode']=1
    with pytest.raises(ValueError,match='successful'):
        extracted_inputs_from_leaves(record,root=tmp_path)


def test_firmware_stage_requires_qualified_parent():
    from mg.ams import run_project
    cfg=json.loads((ROOT/'projects/ams_mcu8/project.json').read_text())
    result=run_project(cfg,root=ROOT,outdir=ROOT/'outputs/ams_mcu8/orchestration-test/firmware-missing',stage='firmware')
    assert result['stages']['firmware']=='NOT AVAILABLE'
    assert result['status']=='PARTIAL'
    assert any('mcu_manifest' in issue for issue in result['issues'])
