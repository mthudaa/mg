"""Macro views must describe connected physical pins, not labels alone."""
import json
from pathlib import Path
from types import SimpleNamespace

import gdstk
import pytest

from mg.outputs import write_all, validate_macro_bundle, write_lib, PortSpec
from mg.integrate import Module, write_top_verilog, write_librelane_config


class Layers:
    name = 'gf180'
    def get_glayer(self, name):
        n = int(name[3])
        return (30 + n, 10 if name.endswith('_label') else 16 if name.endswith('_pin') else 0)


def result(tmp_path):
    pins = [dict(name='vdd', net='vdd', direction='power', edge='N', layer='met5', rect=[4, 9, 6, 10]),
            dict(name='vss', net='vss', direction='ground', edge='S', layer='met5', rect=[4, 0, 6, 1]),
            dict(name='a', net='a', direction='input', edge='W', layer='met3', rect=[0, 4, 1, 5])]
    iface = dict(schema='mg.macro-interface/1', bounds=[0, 0, 10, 10], pins=pins,
                 supplies={'power': 'vdd', 'ground': 'vss'}, guardrings={'mode': 'ordinary'}, boundary_layer=[0,0])
    lib = gdstk.Library()
    cell = lib.new_cell('macro')
    cell.add(gdstk.rectangle((0, 0), (10, 10), layer=0))
    for pin in pins:
        layer, dt = Layers().get_glayer(pin['layer'])
        x0,y0,x1,y1 = pin['rect']
        cell.add(gdstk.rectangle((x0,y0),(x1,y1),layer=layer,datatype=dt))
        ll,lt = Layers().get_glayer(pin['layer']+'_label')
        cell.add(gdstk.Label(pin['name'],((x0+x1)/2,(y0+y1)/2),layer=ll,texttype=lt))
    cell.add(gdstk.rectangle((2, 2), (3, 3), layer=33))
    gds = tmp_path/'macro.gds'; lib.write_gds(str(gds))
    sch = '.subckt macro vdd vss a\n.ends macro\n'; (tmp_path/'macro.spice').write_text(sch)
    return dict(cell_name='macro', outdir=str(tmp_path), gds_path=str(gds),
                pdk='gf180mcuD', macro_config={'enabled':True}, macro_interface=iface,
                context=SimpleNamespace(top_ports=['vdd','vss','a'],macro_interface=iface,pdk=Layers()),
                original_netlist=sch,macro_netlist=sch,
                verification={'clean':True},drc={'clean':True},drc_signoff={'verdict':'PASS'},
                lvs={'match':True},pex={'pex_path':None},all_pass=True)


def test_bundle_uses_actual_pin_shapes_and_records_provenance(tmp_path):
    r=result(tmp_path); out=write_all(r,verbosity=0)
    lef=Path(out.files['lef']).read_text()
    assert 'LAYER Metal3' in lef and 'RECT 0 4 1 5' in lef
    assert 'OBS' in lef
    manifest=json.loads(Path(out.files['manifest']).read_text())
    assert manifest['schema']=='mg.views/2'
    assert manifest['pdk']=='gf180mcuD'
    assert manifest['interface']['pins']==r['macro_interface']['pins']
    assert manifest['hashes']['gds']
    assert manifest['timing']['status']=='NOT RUN'
    assert Path(out.files['librelane_config']).is_file()
    assert Path(out.files['instantiation']).is_file()
    verdict=validate_macro_bundle(r,out)
    assert verdict['interface']['status']=='PASS'
    assert verdict['integration']['status']=='NOT RUN'
    assert verdict['physical']['status']=='PARTIAL'  # extraction absent


def test_same_net_pin_landing_is_accessible_and_unrelated_metal_stays_obstructed(tmp_path):
    r=result(tmp_path)
    lib=gdstk.read_gds(r['gds_path']);cell=lib.cells[0]
    # Same-net landing encloses the requested pin. A separate neighbor must
    # remain an obstruction; opening empty space would hide a real short risk.
    cell.add(gdstk.rectangle((0,3.5),(1.5,5.5),layer=33))
    cell.add(gdstk.rectangle((1.8,4),(2.2,5),layer=33))
    lib.write_gds(r['gds_path'])
    out=write_all(r,verbosity=0)
    pin=r['macro_interface']['pins'][2]
    assert pin['rect']==[0,4,1,5] # explicit pin request is unchanged
    assert pin.get('access_shapes'),'actual connected landing must be exposed'
    shapes=[gdstk.Polygon(s['polygon']) for s in pin['access_shapes']]
    assert gdstk.inside([(1.25,4.5)],shapes)==(True,)
    assert gdstk.inside([(2,4.5)],shapes)==(False,)
    lef=Path(out.files['lef']).read_text()
    assert 'POLYGON' in lef.split('  PIN a')[1].split('  END a')[0]


def test_deleted_or_displaced_gds_pin_is_not_a_valid_interface(tmp_path):
    r=result(tmp_path)
    # A label at the specified point is insufficient without the metal shape.
    lib=gdstk.read_gds(r['gds_path']); cell=lib.cells[0]
    cell.remove(*[p for p in cell.polygons if p.layer==33 and p.bounding_box()[0][0]==0])
    lib.write_gds(r['gds_path'])
    out=write_all(r,verbosity=0)
    verdict=validate_macro_bundle(r,out)
    assert verdict['interface']['status']=='FAIL'
    assert any('metal' in x.lower() for x in verdict['interface']['issues'])


def test_changed_gds_invalidates_published_bundle(tmp_path):
    r=result(tmp_path); out=write_all(r,verbosity=0)
    with open(r['gds_path'],'ab') as stream: stream.write(b'changed')
    verdict=validate_macro_bundle(r,out)
    assert verdict['interface']['status']=='FAIL'
    assert any('hash' in x.lower() for x in verdict['interface']['issues'])


def test_unknown_capacitance_is_omitted(tmp_path):
    path=write_lib('macro',[PortSpec('AVDD','power'),PortSpec('AVSS','ground'),PortSpec('a','input')],str(tmp_path))
    text=Path(path).read_text()
    assert 'capacitance :' not in text
    assert 'voltage_name : AVDD' in text
    assert 'voltage_name : AVSS' in text
    assert 'uncharacterized' in text.lower()


def module(tmp_path,cell):
    d=tmp_path/cell;d.mkdir()
    files={}
    for key,ext in [('gds','gds'),('lef','lef'),('verilog','v')]:
        p=d/f'{cell}.{ext}';p.write_text(f'MACRO {cell}\nSIZE 10 BY 20 ;\nEND {cell}\n' if key=='lef' else '')
        files[key]=p.name
    return Module(cell,str(d),files,[{'name':'vdd','direction':'power'},{'name':'vss','direction':'ground'},{'name':'a','direction':'input'}],schema='mg.views/2',pdk='gf180mcuD')


def test_new_macro_requires_explicit_supply_map(tmp_path):
    m=module(tmp_path,'one')
    with pytest.raises(ValueError,match='supply'):
        write_top_verilog('top',[m],str(tmp_path/'out'))


def test_supply_maps_match_rtl_pdn_and_nonoverlapping_placements(tmp_path):
    ms=[module(tmp_path,'one'),module(tmp_path,'two')]
    mapping={'u_one':{'vdd':'avdd','vss':'vss'},'u_two':{'vdd':'dvdd','vss':'vss'}}
    out=tmp_path/'out'
    v=Path(write_top_verilog('top',ms,str(out),supply_map=mapping)).read_text()
    assert '.vdd(avdd)' in v and '.vdd(dvdd)' in v
    cfg=json.loads(Path(write_librelane_config('top',ms,str(out),supply_map=mapping)).read_text())
    assert cfg['PDN_MACRO_CONNECTIONS']==['u_one avdd vss vdd vss','u_two dvdd vss vdd vss']
    a=cfg['MACROS']['one']['instances']['u_one']['location'];b=cfg['MACROS']['two']['instances']['u_two']['location']
    assert b[0]>=a[0]+10
    assert cfg['MACROS']['one']['gds'][0].startswith('dir::')
    assert cfg['MACROS']['one']['vh'][0].startswith('dir::')
    assert cfg['KLAYOUT_CONFLICT_RESOLUTION']=='OverwriteCell'


def test_different_substrate_ground_and_missing_lef_rejected(tmp_path):
    ms=[module(tmp_path,'one'),module(tmp_path,'two')]
    mapping={'u_one':{'vdd':'avdd','vss':'vss'},'u_two':{'vdd':'dvdd','vss':'other'}}
    with pytest.raises(ValueError,match='common'):
        write_librelane_config('top',ms,str(tmp_path/'out'),supply_map=mapping)
    ms[0].files['lef']=None
    with pytest.raises(ValueError,match='lef|LEF'):
        write_librelane_config('top',ms,str(tmp_path/'out'),supply_map={k:{**v,'vss':'vss'} for k,v in mapping.items()})


def test_placement_transform_and_overlap_validation(tmp_path):
    ms=[module(tmp_path,'one'),module(tmp_path,'two')]
    mapping={'u_one':{'vdd':'avdd','vss':'vss'},'u_two':{'vdd':'dvdd','vss':'vss'}}
    placements={'u_one':{'location':[0,0],'orientation':'S'},'u_two':{'location':[30,0],'orientation':'FN'}}
    cfg=json.loads(Path(write_librelane_config('top',ms,str(tmp_path/'out'),supply_map=mapping,placements=placements)).read_text())
    assert cfg['MACROS']['one']['instances']['u_one']['orientation']=='S'
    placements['u_two']['location']=[1,1]
    with pytest.raises(ValueError,match='overlap'):
        write_librelane_config('top',ms,str(tmp_path/'out'),supply_map=mapping,placements=placements)


def test_signoff_must_match_delivered_gds_and_missing_exports_fail(tmp_path):
    import hashlib
    r=result(tmp_path)
    for key,name in [('pex_spice','macro.pex.spice'),('drc_report','macro.magic.drc.rpt'),('lvs_report','macro.lvs.out')]:
        (tmp_path/name).write_text('supporting artifact')
    r['pex']['pex_path']=str(tmp_path/'macro.pex.spice')
    r['drc_signoff']['gds_sha256']=hashlib.sha256(Path(r['gds_path']).read_bytes()).hexdigest()
    out=write_all(r,verbosity=0)
    assert validate_macro_bundle(r,out)['status']=='PASS'
    r['drc_signoff']['gds_sha256']='different'
    assert validate_macro_bundle(r,out)['status']=='FAIL'
    assert validate_macro_bundle(r,None)['status']=='FAIL'


def test_repeated_macro_instances_preserve_separate_supply_mapping(tmp_path):
    one=module(tmp_path,'one')
    two=Module(one.cell,one.directory,one.files,one.ports,schema=one.schema,pdk=one.pdk,instance='u_second')
    mapping={'u_one':{'vdd':'avdd','vss':'vss'},'u_second':{'vdd':'dvdd','vss':'vss'}}
    cfg=json.loads(Path(write_librelane_config('top',[one,two],str(tmp_path/'out'),supply_map=mapping)).read_text())
    assert len(cfg['MACROS'])==1
    assert set(cfg['MACROS']['one']['instances'])=={'u_one','u_second'}


def test_manifest_view_cannot_escape_module_directory(tmp_path):
    m=module(tmp_path,'one'); (tmp_path/'outside.lef').write_text('outside')
    m.files['lef']='../outside.lef'
    with pytest.raises(ValueError,match='escapes'):
        m.path('lef')


def test_qualification_prepares_explicit_two_domain_case_and_rejects_traversal(tmp_path):
    import importlib.util
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification',script)
    qualification=importlib.util.module_from_spec(spec);spec.loader.exec_module(qualification)
    r=result(tmp_path);out=write_all(r,verbosity=0)
    case=qualification.prepare_case([Path(out.files['manifest'])],tmp_path/'qualify',tmp_path)
    cfg=json.loads(Path(case['config']).read_text())
    assert cfg['VDD_NETS']==['avdd_0','avdd_1']
    assert cfg['GND_NETS']==['vss','vss']
    assert len(cfg['MACROS']['macro']['instances'])==2
    assert case['sources'][0]['status']!='PASS'
    with pytest.raises(ValueError,match='outside|traversal'):
        qualification.inside_root(tmp_path,'../outside')


def test_qualification_accepts_three_macro_instances(tmp_path):
    import importlib.util
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification_many',script)
    q=importlib.util.module_from_spec(spec);spec.loader.exec_module(q)
    out=write_all(result(tmp_path),verbosity=0)
    case=q.prepare_case([Path(out.files['manifest'])]*3,tmp_path/'many',tmp_path)
    cfg=json.loads(Path(case['config']).read_text())
    assert len(cfg['MACROS']['macro']['instances'])==3
    assert cfg['VDD_NETS']==['avdd_0','avdd_1','avdd_2']


def test_signoff_accepts_documented_16_digit_hash_with_full_verification_provenance(tmp_path):
    import hashlib
    r=result(tmp_path)
    for name in ['macro.pex.spice','macro.magic.drc.rpt','macro.lvs.out']:
        (tmp_path/name).write_text('supporting artifact')
    r['pex']['pex_path']=str(tmp_path/'macro.pex.spice')
    digest=hashlib.sha256(Path(r['gds_path']).read_bytes()).hexdigest()
    r['verified_gds_sha256']=digest
    r['drc_signoff']['gds_sha256']=digest[:16]
    out=write_all(r,verbosity=0)
    assert validate_macro_bundle(r,out)['status']=='PASS'
    r['verified_gds_sha256']='0'*64
    assert validate_macro_bundle(r,out)['status']=='FAIL'


def test_each_supply_pin_must_remain_distinct_from_common_ground(tmp_path):
    m=module(tmp_path,'one');m.ports.append({'name':'vdda','direction':'power'})
    with pytest.raises(ValueError,match='different'):
        write_librelane_config('top',[m],str(tmp_path/'out'),supply_map={'u_one':{'vdd':'avdd','vdda':'vss','vss':'vss'}})


def test_optional_verification_transforms_are_archived_with_hashes(tmp_path):
    r=result(tmp_path)
    source=tmp_path/'raw.spice';source.write_text('raw extraction')
    manifest=tmp_path/'normalization.json';manifest.write_text('{}')
    r['pex']['pnp_normalization']={'count':1,'raw_path':str(source),'manifest':str(manifest)}
    r['lvs']['log']='large private tool transcript should stay in its report'
    out=write_all(r,verbosity=0)
    assert Path(out.files['pex_raw_spice']).read_text()=='raw extraction'
    assert Path(out.files['pex_normalization_manifest']).read_text()=='{}'
    data=json.loads(Path(out.files['manifest']).read_text())
    assert 'pex_raw_spice' in data['hashes']
    assert 'log' not in data['provenance']['lvs']


def test_macro_requires_a_pr_boundary_for_magic_streamout(tmp_path):
    r=result(tmp_path)
    library=gdstk.read_gds(r['gds_path']);cell=library.cells[0]
    cell.remove(*[p for p in cell.polygons if p.layer==0])
    library.write_gds(r['gds_path'])
    out=write_all(r,verbosity=0)
    verdict=validate_macro_bundle(r,out)
    assert verdict['interface']['status']=='FAIL'
    assert any('boundary' in issue.lower() for issue in verdict['issues'])


def test_supply_mapping_cannot_alias_generated_signal_or_instance_namespace(tmp_path):
    m=module(tmp_path,'one')
    for target in ['one_a','u_one']:
        with pytest.raises(ValueError,match='collid|namespace'):
            write_top_verilog('top',[m],str(tmp_path/'out'),supply_map={'u_one':{'vdd':target,'vss':'vss'}})


def test_quarter_turn_orientations_are_accepted_and_unknown_ones_refused(tmp_path):
    # Quarter turns are qualified since the PDN generalisation (tests/test_pdn_integrate_orientations.py, native cases quarter*).
    m=module(tmp_path,'one');mapping={'u_one':{'vdd':'avdd','vss':'vss'}}
    path=write_librelane_config('top',[m],str(tmp_path/'out'),supply_map=mapping,
                                placements={'u_one':{'location':[0,0],'orientation':'E'}})
    assert json.loads(Path(path).read_text())['MACROS']['one']['instances']['u_one']['orientation']=='E'
    with pytest.raises(ValueError,match='orientation'):
        write_librelane_config('top',[m],str(tmp_path/'out2'),supply_map=mapping,
                              placements={'u_one':{'location':[0,0],'orientation':'R45'}})


def test_def_power_pin_origin_normalization_preserves_exact_global_shapes():
    import importlib.util
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification',script)
    qualification=importlib.util.module_from_spec(spec);spec.loader.exec_module(qualification)
    source='VERSION 5.8 ;\nPINS 2 ;\n- vss + NET vss + SPECIAL + PORT\n + LAYER Metal5 ( -5 -1 ) ( 5 1 )\n + FIXED ( 15 9 ) N ;\n- a + NET a + PORT\n + LAYER Metal3 ( -1 -1 ) ( 1 1 )\n + FIXED ( 7 8 ) N ;\nEND PINS\nEND DESIGN\n'
    text,evidence=qualification.normalize_special_pin_origins(source)
    assert '+ LAYER Metal5 ( 10 8 ) ( 20 10 )' in text
    assert '+ FIXED ( 0 0 ) N' in text
    assert '+ FIXED ( 7 8 ) N' in text
    assert evidence['special_pins']==1
    assert evidence['global_geometry_sha256_before']==evidence['global_geometry_sha256_after']


def test_manifest_revalidation_is_atomic_for_concurrent_readers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    r=result(tmp_path);out=write_all(r,verbosity=0)
    def write_many():
        for _ in range(15):validate_macro_bundle(r,out)
    def read_many():
        for _ in range(150):assert json.loads(Path(out.files['manifest']).read_text())['cell']=='macro'
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures=[executor.submit(fn) for fn in [write_many,read_many,write_many,read_many]]
        for future in futures:future.result()


def test_qualification_requires_explicit_final_xor_ignoring_route_history():
    import importlib.util
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification',script)
    qualification=importlib.util.module_from_spec(spec);spec.loader.exec_module(qualification)
    metrics={'route__drc_errors':0,'route__drc_errors__iter:0':6,'magic__drc_error__count':0,
             'design__lvs_error__count':0,'design__power_grid_violation__count':0,'design__xor_difference__count':0}
    r={'integration':{'status':'PASS'},'dual_drc':{'status':'PASS'},'source_validation':[{'status':'PASS'}],
       'evidence':{'metrics':metrics}}
    assert qualification.qualification_status(r)=='PASS'
    del metrics['design__xor_difference__count']
    assert qualification.qualification_status(r)=='PARTIAL'
    metrics['design__xor_difference__count']=1
    assert qualification.qualification_status(r)=='FAIL'


def test_qualification_metrics_do_not_backfill_from_unrelated_old_runs(tmp_path):
    import importlib.util
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification',script)
    qualification=importlib.util.module_from_spec(spec);spec.loader.exec_module(qualification)
    old=tmp_path/'runs/old-pass/99-lvs';old.mkdir(parents=True)
    (old/'state_out.json').write_text(json.dumps({'metrics':{'design__lvs_error__count':0,'design__xor_difference__count':0}}))
    current=tmp_path/'runs/current/01-route';current.mkdir(parents=True)
    (current/'state_out.json').write_text(json.dumps({'metrics':{'route__drc_errors':0,'magic__drc_error__count':0,'design__power_grid_violation__count':0}}))
    evidence=qualification._metrics_evidence(tmp_path,['current'])
    assert 'design__lvs_error__count' not in evidence['metrics']
    assert 'design__xor_difference__count' not in evidence['metrics']
    assert evidence['metric_sources']['route__drc_errors']=='runs/current/01-route/state_out.json'
    r={'integration':{'status':'PASS'},'dual_drc':{'status':'PASS'},'source_validation':[{'status':'PASS'}],'evidence':evidence}
    assert qualification.qualification_status(r)=='PARTIAL'


def test_qualification_accepts_explicit_connected_rtl_and_supply_mapping(tmp_path):
    import importlib.util
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification',script)
    qualification=importlib.util.module_from_spec(spec);spec.loader.exec_module(qualification)
    r=result(tmp_path);out=write_all(r,verbosity=0)
    rtl=tmp_path/'connected.v';text='module connected(input vdd, input vss); wire bias; macro u_macro_0(.vdd(vdd),.vss(vss),.a(bias)); macro u_macro_1(.vdd(vdd),.vss(vss),.a(bias)); endmodule\n';rtl.write_text(text)
    mapping={f'u_macro_{i}':{'vdd':'vdd','vss':'vss'} for i in range(2)}
    case=qualification.prepare_case([Path(out.files['manifest'])],tmp_path/'case',tmp_path,
                                    top_verilog=rtl,supply_map=mapping)
    assert Path(case['rtl']).read_text()==text
    assert rtl.read_text()==text
    cfg=json.loads(Path(case['config']).read_text())
    assert cfg['DESIGN_NAME']=='connected' and cfg['VDD_NETS']==['vdd']
    assert cfg['VERILOG_FILES']==['dir::connected.v']
    assert case['rtl_source_sha256']
    with pytest.raises(ValueError,match='supply'):
        qualification.prepare_case([Path(out.files['manifest'])],tmp_path/'bad',tmp_path,top_verilog=rtl)


def test_container_magic_and_pnp_adapters_preserve_pdk_and_raw_deck(tmp_path):
    import importlib.util
    from mg.magic_compat import _OLD_RULE
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('qualification',script)
    qualification=importlib.util.module_from_spec(spec);spec.loader.exec_module(qualification)
    pdk=tmp_path/'pdk';magic=pdk/'libs.tech/magic';magic.mkdir(parents=True)
    tech=_OLD_RULE+'\ndevice msubcircuit pnp_05p00x05p00 pnp *pdiff pwell,space/w error a1>24.0 a1<26.0\n'
    (magic/'gf180mcuD.tech').write_text(tech);(magic/'gf180mcuD.magicrc').write_text('# original rc\n')
    models=pdk/'libs.tech/ngspice';models.mkdir();(models/'sm141064.ngspice').write_text('.subckt pnp_05p00x05p00 c b e\n.ends\n')
    out=tmp_path/'out';out.mkdir()
    record=qualification.prepare_container_magic(out,pdk,tmp_path)
    assert (magic/'gf180mcuD.tech').read_text()==tech
    rc=Path(record['rcfile']).read_text()
    assert '/pdk/gf180mcuD/libs.tech/magic/gf180mcuD.magicrc' in rc
    assert '/work/out/magic_compat/gf180mcuD.tech' in rc
    raw=out/'raw.spice';original='X1 emitter base collector pnp_05p00x05p00\nX2 a b c unknown_pnp\n';raw.write_text(original)
    normalized=qualification.normalize_container_pnp(raw,out,pdk,'case')
    assert normalized['count']==1
    assert raw.read_text()==original
    text=Path(normalized['normalized_path']).read_text()
    assert 'X1 collector base emitter pnp_05p00x05p00' in text
    assert 'X2 a b c unknown_pnp' in text
    assert normalized['raw_sha256'] and normalized['source_sha256']
