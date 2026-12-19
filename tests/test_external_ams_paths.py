"""External AMS artifacts, publication, and co-simulation paths without EDA."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def roots(tmp_path, monkeypatch):
    repo = tmp_path/'repo'; repo.mkdir()
    home = tmp_path/'home'; home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('MG_OUT', raising=False)
    return repo, home/'mg'


def canonical_project(repo):
    from mg.ams_blocks import leaf_netlists
    config = dict(schema='mg.ams/1', pdk='gf180mcuD', bits=4, clock_hz=1000000, leaves={}, rtl=[])
    for name, text in leaf_netlists().items():
        path = repo/(name+'.spice'); path.write_text(text); config['leaves'][name] = path.name
    return config


def leaf_runner():
    path = Path(__file__).resolve().parents[1]/'scripts/qualify_ams_leaves.py'
    spec = importlib.util.spec_from_file_location('external_leaf_runner', path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('override', [False, True])
def test_leaf_qualification_defaults_external_preserves_sources_and_resumes(roots, monkeypatch, override):
    import mg.pdk_profile
    from mg.ams import extracted_inputs_from_leaves
    repo, generated = roots
    if override:
        generated = generated.parent/'custom'; monkeypatch.setenv('MG_OUT',str(generated))
    module = leaf_runner(); monkeypatch.setattr(module,'ROOT',repo)
    config = canonical_project(repo)
    before = {p:p.read_bytes() for p in repo.iterdir()}
    def layout(text, **options):
        directory = Path(options['outdir'])
        assert directory.is_relative_to(generated)
        name = directory.name
        (directory/'generated_layout.gds').write_bytes(b'fixture, no physical evidence')
        (directory/(name+'.views.json')).write_text(json.dumps({'files':{'gds':'generated_layout.gds'},
            'hashes':{'gds':hashlib.sha256(b'fixture, no physical evidence').hexdigest()}}))
        return {'all_pass':True, 'macro':{'status':'PASS'}, 'gds_path':str(directory/'generated_layout.gds')}
    def pex(gds, **options):
        directory = Path(options['workdir']); directory.mkdir()
        path = directory/'full.spice'; path.write_text('.subckt leaf a b\nR1 a n 1\nC1 n b 1p\n.ends\n')
        return {'returncode':0,'pex_path':str(path),'inventory':{'has_interconnect_rc':True},'log':'fixture'}
    monkeypatch.setitem(sys.modules,'mg.pipeline',SimpleNamespace(spice_to_gds_with_checks=layout))
    monkeypatch.setitem(sys.modules,'mg.checks',SimpleNamespace(run_pex=pex))
    monkeypatch.setattr(mg.pdk_profile,'load',lambda _:SimpleNamespace(env=contextlib.nullcontext))
    result = module.qualify(['ams_dac_slice'], None)
    assert result['status'] == 'PASS'
    manifest = Path(result['leaves'][0]['manifest'])
    assert manifest.is_relative_to(generated) and manifest.is_file()
    assert manifest.parent.joinpath('generated_netlist.spice').read_text().strip() == (repo/'ams_dac_slice.spice').read_text().strip()
    inputs = extracted_inputs_from_leaves(result,root=repo)
    assert Path(inputs['ams_dac_slice']['path']).is_relative_to(generated)
    assert {p:p.read_bytes() for p in repo.iterdir()} == before


def test_generated_leaf_inputs_can_resume_without_broadening_source_paths(roots, monkeypatch):
    from mg.ams import check_project, _qualified_leaf_inputs
    import mg.ams
    repo, generated = roots
    config = canonical_project(repo); config['leaf_manifests']={}
    for name, source in config['leaves'].items():
        directory = generated/'prior'/name; directory.mkdir(parents=True)
        (directory/'dut.spice').write_bytes((repo/source).read_bytes())
        manifest = directory/(name+'.views.json')
        manifest.write_text(json.dumps({'cell':name,'pdk':'gf180mcuD','files':{'dut_spice':'dut.spice'}}))
        config['leaf_manifests'][name] = str(manifest)
    assert check_project(config,root=repo)['qualification'] == 'NOT RUN'
    monkeypatch.setattr(mg.ams,'_qualifier',lambda _:SimpleNamespace(revalidate_manifest=lambda _: {'status':'PASS'}))
    selected, checks = _qualified_leaf_inputs(config,repo)
    assert selected == config['leaf_manifests'] and len(checks) == 6
    first = next(iter(config['leaves']))
    config['leaves'][first] = config['leaf_manifests'][first]
    with pytest.raises(ValueError,match='relative'):
        check_project(config,root=repo)
    config['leaves'][first] = first+'.spice'
    config['leaf_manifests'][first] = str(repo.parent/'untrusted.views.json')
    with pytest.raises(ValueError):
        check_project(config,root=repo)


def composite_fixture(repo, generated, monkeypatch):
    import mg.pdk_profile
    import mg.composite_bundle as bundles
    import mg.macro_access
    from test_ams_composition import fixture
    generated.mkdir(parents=True)
    original = fixture(generated)
    ports = [dict(name='avdd',direction='inout',kind='power'),dict(name='vss',direction='inout',kind='ground'),
             dict(name='vref',direction='input',kind='analog'),dict(name='code0',direction='input',kind='digital')]
    config = dict(schema='mg.composition/1',pdk='gf180mcuD',name='soc',ports=ports,nets=[],
        children=[dict(original['children'][0],manifest=str(generated/'leaf/leaf.views.json'),
            connections=dict(vdd='avdd',vss='vss',vref='vref',code0='code0'))])
    run = generated/'runs/qualified'; final = run/'runs/route/final'
    for folder in ('gds','lef','pnl','nl','spef/nom'):(final/folder).mkdir(parents=True)
    (run/'config.json').write_text(json.dumps({'STD_CELL_LIBRARY':'fixture_library'}))
    gds = final/'gds/soc.gds'; gds.write_bytes(b'fixture only')
    lef = 'MACRO soc\nSIZE 20 BY 20 ;\n'
    for port in ports:
        use={'power':'POWER','ground':'GROUND'}.get(port['kind'],'SIGNAL')
        lef += f"PIN {port['name']}\nDIRECTION {port['direction'].upper()} ; USE {use} ;\nPORT LAYER Metal4 ; RECT 0 1 1 2 ; END\nEND {port['name']}\n"
    (final/'lef/soc.lef').write_text(lef+'END soc\n')
    rtl = 'module soc(avdd,vss,vref,code0);\ninout avdd,vss;\ninput vref,code0;\nleaf u0 (.vdd(avdd),.vss(vss),.vref(vref),.code0(code0));\nendmodule\n'
    (final/'pnl/soc.v').write_text(rtl); (final/'nl/soc.v').write_text(rtl)
    (final/'spef/nom/soc.spef').write_text('*fixture nominal RC')
    pdk = repo/'pdk'; lib=pdk/'libs.ref/fixture_library/spice/fixture_library.spice'
    lib.parent.mkdir(parents=True);lib.write_text('.subckt unused a b\n.ends unused\n')
    stdlef=lib.parent.parent/'lef/fixture_library.lef';stdlef.parent.mkdir();stdlef.write_text('')
    monkeypatch.setattr(mg.pdk_profile,'load',lambda _:SimpleNamespace(path=lambda:pdk))
    monkeypatch.setattr(bundles,'check_interface_geometry',lambda *a,**k:{'status':'PASS'})
    monkeypatch.setattr(mg.macro_access,'open_bottom_power_access',lambda g,n,text:(text,{'fixture':True}))
    child=generated/'leaf/leaf.views.json'
    report = dict(status='PASS',case={'config':str(run/'config.json'),'sources':[{'manifest':str(child),'sha256':bundles.digest(child)}]},
        run_tags=['route'],image='fixture',source_validation=[{'status':'PASS'}],
        evidence={'metrics':{key:0 for key in ('route__drc_errors','magic__drc_error__count','design__lvs_error__count','design__xor_difference__count')}},
        dual_drc={'metrics':{'engines':{'magic':{'violations':0},'klayout':{'violations':0}}}},
        final_gds={'path':str(gds),'sha256':bundles.digest(gds)})
    return config, report


def test_external_composite_publication_revalidation_and_tamper(roots, monkeypatch):
    from mg.composite_bundle import publish_composite,validate_composite_bundle
    repo, generated = roots
    config, report = composite_fixture(repo,generated,monkeypatch)
    destination = generated/'bundles/soc'
    manifest = publish_composite(config,report,root=repo,outdir=destination)
    assert manifest == destination/'soc.views.json'
    data = json.loads(manifest.read_text())
    assert all(not Path(value).is_absolute() for value in data['files'].values())
    assert validate_composite_bundle(manifest,root=repo)['status'] == 'PASS'
    (generated/'leaf/leaf.spice').write_text('* changed after publication')
    checked = validate_composite_bundle(manifest,root=repo)
    assert checked['status'] == 'FAIL' and any('child view hash' in issue for issue in checked['issues'])


def test_external_composite_rejects_untrusted_and_escaping_views(roots, monkeypatch):
    from mg.composite_bundle import publish_composite,validate_composite_bundle
    repo, generated = roots
    config, report = composite_fixture(repo,generated,monkeypatch)
    outside = repo.parent/'other';outside.mkdir()
    (generated/'escape').symlink_to(outside,target_is_directory=True)
    with pytest.raises(ValueError):
        publish_composite(config,report,root=repo,outdir=generated/'escape/bundle')
    manifest = publish_composite(config,report,root=repo,outdir=generated/'bundles/soc')
    data = json.loads(manifest.read_text()); data['files']['lef']='../forbidden.lef'
    manifest.write_text(json.dumps(data))
    assert validate_composite_bundle(manifest,root=repo)['status'] == 'FAIL'
    with pytest.raises(ValueError):
        validate_composite_bundle(outside/'fake.views.json',root=repo)


def mock_cosim(monkeypatch):
    import mg.ams_cosim as cosim
    from mg import analysis
    workdirs = []
    class Bench:
        def __init__(self,*a,**options):
            workdirs.append(Path(options['workdir']))
            Path(options['workdir']).mkdir(parents=True,exist_ok=True)
        def op(self):return SimpleNamespace(ok=True,value=lambda _:1.2)
        def build_deck(self,*a):return '*fixture'
    class Bridge:
        metadata={'scope':'fixture controller'}
        def __init__(self,root,outdir,**kw):
            Path(outdir).mkdir(parents=True,exist_ok=True)
        def advance(self,*a,**kw):return dict(ready=1,trial=0,done=1,busy=0,data=0)
        def close(self):pass
    def analog(*args,**options):
        Path(args[5]).mkdir(parents=True,exist_ok=True)
        return SimpleNamespace(get=lambda probe:[1.2,1.2])
    monkeypatch.setattr(analysis,'Testbench',Bench)
    monkeypatch.setattr(cosim,'SarBridge',Bridge)
    monkeypatch.setattr(cosim,'analog_netlist',lambda _:'.subckt fixture\n.ends\n')
    monkeypatch.setattr(cosim,'_analog',analog)
    monkeypatch.setattr(cosim,'_at',lambda result,probe,t:0 if probe=='cmp' else 1.2)
    return workdirs


@pytest.mark.parametrize('explicit',[False,True])
def test_cosim_external_output_with_mocked_engines(roots, monkeypatch, explicit):
    from mg.ams_cosim import qualify_conversions
    repo, generated = roots
    workdirs = mock_cosim(monkeypatch)
    out = generated/'cosim/conversions'
    result = qualify_conversions([0],root=repo,**({'outdir':out} if explicit else {}))
    if not explicit:
        out=next(generated.rglob('qualification.json')).parent
    assert result['status'] == 'PASS'
    assert json.loads((out/'qualification.json').read_text()) == result
    assert all(path.is_relative_to(out) for path in workdirs)


def test_sar_bridge_compiler_uses_external_workdir_without_broadening_sources(roots, monkeypatch):
    import mg.ams_cosim as cosim
    repo, generated = roots
    for name in ('projects/ams_mcu8/rtl/sar4.sv','projects/ams_mcu8/tb/sar_bridge.cpp'):
        path=repo/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixture')
    calls=[]
    def compile(argv,**kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0,stdout='fixture compiler',stderr='')
    monkeypatch.setattr(cosim.subprocess,'run',compile)
    monkeypatch.setattr(cosim.subprocess,'Popen',lambda *a,**k:SimpleNamespace(stdin=io.StringIO(),wait=lambda **k:None))
    out=generated/'cosim/bridge'
    bridge=cosim.SarBridge(repo,out);bridge.close()
    assert calls[0][calls[0].index('--Mdir')+1] == str(out/'obj')
    assert (out/'controller.json').is_file()


def test_interactive_cosim_external_default_with_mocked_engines(roots,monkeypatch):
    import mg.ams_cosim as cosim
    import mg.interactive_spice as engine
    repo,generated=roots
    mock_cosim(monkeypatch)
    class Session:
        def __init__(self,deck,directory,**options):
            Path(directory).mkdir(parents=True,exist_ok=True)
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def start(self,time,*a,**kw):self.time=time
        def resume(self,time):self.time=time or self.time
        def alter(self,*a):pass
        def values(self,probes):
            return {'time_s':self.time,**{p:0 if p=='cmp' else 1.2 for p in probes}}
        def save(self,*a):return SimpleNamespace(get=lambda probe:[1.2,1.2])
    monkeypatch.setattr(engine,'InteractiveSpice',Session)
    result=cosim.qualify_interactive_inputs([{'name':'zero','expected':0,'level_lsb':.5}],root=repo)
    assert result['status']=='PASS'
    report=next(generated.rglob('qualification.json'))
    assert json.loads(report.read_text())==result
    assert report.parent.joinpath('zero/result.json').is_file()


def test_generated_artifact_symlinks_and_secrets_are_rejected_before_read(roots):
    from mg.output_paths import _artifact_path
    repo,generated=roots
    generated.mkdir()
    outside=repo.parent/'outside';outside.mkdir()
    (generated/'escape').symlink_to(outside,target_is_directory=True)
    for value in [generated/'escape/file.spice',generated/'.env.json',generated/'private.key',generated/'../escape.json']:
        with pytest.raises(ValueError):
            _artifact_path(value,repository=repo,must_exist=False)
    with pytest.raises(ValueError):
        _artifact_path(outside/'file.spice',repository=repo,must_exist=False)


def test_bridge_rejects_source_symlink_before_starting_compiler(roots,monkeypatch):
    import mg.ams_cosim as cosim
    repo,generated=roots
    rtl=repo/'projects/ams_mcu8/rtl/sar4.sv';rtl.parent.mkdir(parents=True)
    external=repo.parent/'external.sv';external.write_text('fixture')
    rtl.symlink_to(external)
    monkeypatch.setattr(cosim.subprocess,'run',lambda *a,**k:pytest.fail('compiler must not start'))
    with pytest.raises(ValueError,match='outside'):
        cosim.SarBridge(repo,generated/'rejected')


def test_explicit_artifact_root_authorizes_only_the_selected_external_tree(roots,monkeypatch):
    from mg.composite_bundle import publish_composite,validate_composite_bundle
    repo,default=roots
    explicit=default.parent/'explicit-experiment'
    config,report=composite_fixture(repo,explicit,monkeypatch)
    with pytest.raises(ValueError):
        publish_composite(config,report,root=repo,outdir=explicit/'bundles/rejected')
    manifest=publish_composite(config,report,root=repo,outdir=explicit/'bundles/soc',output_root=explicit)
    assert validate_composite_bundle(manifest,root=repo,output_root=explicit)['status']=='PASS'
    with pytest.raises(ValueError):validate_composite_bundle(manifest,root=repo)


@pytest.mark.parametrize('explicit_authorization',[False,True])
def test_routed_derivation_external_paths_preserve_exact_inputs_and_provenance(roots,explicit_authorization):
    from mg.routed_sar import derive_routed_sar
    from mg.routed_mcu import derive_routed_mcu
    from test_routed_mcu import fixture
    repo,generated=roots
    inputs=repo.parent/'authorized-artifacts' if explicit_authorization else generated/'mapped'
    inputs.mkdir(parents=True)
    parent,manifest,library=fixture(inputs)
    before={p:p.read_bytes() for p in inputs.iterdir()}
    out=repo.parent/'explicit-destination'
    options={'output_root':inputs} if explicit_authorization else {}
    if explicit_authorization:
        with pytest.raises(ValueError):
            derive_routed_sar(manifest,library,root=repo,outdir=out/'rejected')
        assert not (out/'rejected').exists()
    sar=derive_routed_sar(manifest,library,root=repo,outdir=out/'sar',**options)
    mcu=derive_routed_mcu(parent,hashlib.sha256(parent.read_bytes()).hexdigest(),manifest,library,
                          root=repo,outdir=out/'mcu',**options)
    assert Path(sar['source'])==out/'sar/post_sar.sv'
    assert Path(mcu['source'])==out/'mcu/post_mcu.sv'
    assert sar['metadata']['source_pnl']==str(inputs/'adc.pnl.v')
    assert sar['metadata']['functional_library']==str(library)
    assert mcu['metadata']['source_pnl']==str(parent)
    assert sar['metadata']['preserved_standard_cell_instances']==1
    assert mcu['metadata']['preserved_parent_standard_cells']==1
    assert '.clk(clock_leaf)' in Path(mcu['source']).read_text()
    assert 'gf180mcu_as_sc_mcu7t3v3__inv_1 retained' in Path(mcu['source']).read_text()
    assert {p:p.read_bytes() for p in inputs.iterdir()}==before


@pytest.mark.parametrize('bad_input',['outside_manifest','outside_library','escaping_view','traversal_view','escaping_output','secret_library'])
def test_routed_external_paths_reject_untrusted_inputs_before_output(roots,bad_input):
    from mg.routed_sar import derive_routed_sar
    from test_routed_sar import fixture
    repo,generated=roots
    inputs=generated/'mapped';inputs.mkdir(parents=True)
    manifest,pnl,library=fixture(inputs)
    destination=generated/'derived'
    if bad_input=='outside_manifest':manifest=repo.parent/'untrusted.views.json'
    if bad_input=='outside_library':library=repo.parent/'untrusted-library.v'
    if bad_input=='secret_library':library=generated/'.env.v'
    if bad_input=='escaping_view':
        external=repo.parent/'external.pnl.v';external.write_bytes(pnl.read_bytes())
        pnl.unlink();pnl.symlink_to(external)
    if bad_input=='traversal_view':
        data=json.loads(manifest.read_text());data['files']['pnl']='../mapped/adc.pnl.v';manifest.write_text(json.dumps(data))
    if bad_input=='escaping_output':
        external=repo.parent/'elsewhere';external.mkdir()
        (generated/'escape').symlink_to(external,target_is_directory=True)
        destination=generated/'escape/derived'
    with pytest.raises(ValueError):derive_routed_sar(manifest,library,root=repo,outdir=destination)
    assert not destination.exists()


def test_external_mcu_bundle_revalidation_and_mocked_firmware_keep_provenance(roots,monkeypatch):
    import subprocess
    from mg.routed_mcu import qualify_mcu_bundle
    import mg.composite_bundle as bundles
    from test_routed_mcu import fixture
    repo,generated=roots
    inputs=generated/'mapped';inputs.mkdir(parents=True)
    parent,controller,library=fixture(inputs)
    data=json.loads(controller.read_text());data['cell']='ams_adc4';controller.write_text(json.dumps(data))
    parent.write_text(parent.read_text().replace(' adc u_adc ',' ams_adc4 u_adc '))
    manifest=inputs/'mcu.views.json'
    manifest.write_text(json.dumps({'cell':'ams_mcu8','files':{'pnl':parent.name},
        'hashes':{'pnl':hashlib.sha256(parent.read_bytes()).hexdigest()},
        'children':[{'manifest':str(controller),'sha256':hashlib.sha256(controller.read_bytes()).hexdigest()}]}))
    before={p:p.read_bytes() for p in inputs.iterdir()}
    out=generated/'firmware'
    def validate(path,**options):
        assert path==manifest and options['root']==repo
        return {'status':'PASS'}
    monkeypatch.setattr(bundles,'validate_composite_bundle',validate)
    calls=[]
    def execute(argv,**options):
        calls.append(argv)
        if argv[0]=='verilator':
            assert argv[argv.index('--Mdir')+1]==str(out/'obj')
            assert str(out/'derived/post_mcu.sv') in argv
            assert str(out/'derived/controller/post_sar.sv') in argv
            return SimpleNamespace(returncode=0,stdout='fixture compile',stderr='')
        assert argv==[str(out/'obj/Vmapped_system_tb')]
        return SimpleNamespace(returncode=0,stderr='',stdout=''.join(f'CODE {i} GPIO 0 CYCLES 0\n' for i in range(16))+'Mapped firmware16codes PASS; ideal analog loopback\n')
    monkeypatch.setattr(subprocess,'run',execute)
    result=qualify_mcu_bundle(manifest,library,root=repo,outdir=out)
    assert result['status']=='PASS' and result['code_count']==16
    assert len(calls)==2
    assert result['physical_source']['manifest']==str(manifest)
    assert result['derivation']['source_pnl']==str(parent)
    assert json.loads((out/'qualification.json').read_text())==result
    assert {p:p.read_bytes() for p in inputs.iterdir()}==before
    monkeypatch.setattr(bundles,'validate_composite_bundle',lambda *a,**k:{'status':'FAIL','issues':['stale source']})
    with pytest.raises(ValueError,match='revalidation'):
        qualify_mcu_bundle(manifest,library,root=repo,outdir=generated/'rejected-firmware')
    assert len(calls)==2 and not (generated/'rejected-firmware').exists()
