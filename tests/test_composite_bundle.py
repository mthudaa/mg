"""A completed composition needs real views and independently checked reports."""
import pytest


def test_parse_multilayer_power_and_scalar_signal_lef():
    from mg.composite_bundle import lef_interface
    text='''MACRO x
SIZE 10 BY 20 ;
PIN avdd
DIRECTION INOUT ; USE POWER ;
PORT LAYER Metal4 ; RECT 0 1 1 19 ; END
PORT LAYER Metal5 ; RECT 0 18 10 19 ; END
END avdd
PIN signal
DIRECTION INPUT ; USE SIGNAL ;
PORT LAYER Metal3 ; RECT 0 5 1 6 ; END
END signal
END x'''
    result=lef_interface(text)
    assert result['bounds']==[0,0,10,20]
    assert len(result['pins'][0]['shapes'])==2
    assert result['pins'][0]['kind']=='power'
    assert result['pins'][1]['direction']=='input'


def test_failed_or_missing_physical_evidence_cannot_publish(tmp_path):
    from mg.composite_bundle import publish_composite
    with pytest.raises(ValueError,match='qualification'):
        publish_composite({}, {'status':'FAIL'},root=tmp_path,outdir=tmp_path/'bundle')
    with pytest.raises(ValueError,match='evidence'):
        publish_composite({}, {'status':'PASS'},root=tmp_path,outdir=tmp_path/'bundle')
    assert not (tmp_path/'bundle').exists()


def test_postroute_analog_connection_cannot_be_digitized_by_a_buffer():
    from mg.composite_bundle import audit_analog_policy
    policy={'top':'t','connections':[dict(instance='u_ref',model='ref',pin='out',net='vref')]}
    good='.subckt ref vdd out\n.ends\n.subckt t vdd vref\nXu_ref vdd vref ref\n.ends\n'
    assert audit_analog_policy(good,policy)['status']=='PASS'
    bad=good.replace('Xu_ref vdd vref ref','Xu_ref vdd buffered_input ref\nXbuffer buffered_input vref digital_buf')
    with pytest.raises(ValueError,match='analog/power connectivity'):
        audit_analog_policy(bad,policy)


def test_composite_pin_geometry_must_cover_actual_gds(tmp_path):
    import gdstk
    from mg.composite_bundle import check_interface_geometry
    lib=gdstk.Library();cell=lib.new_cell('macro')
    cell.add(gdstk.rectangle((0,0),(2,2),layer=42,datatype=0))
    path=tmp_path/'macro.gds';lib.write_gds(path)
    interface=dict(bounds=[0,0,10,10],pins=[dict(name='out',shapes=[dict(layer='Metal4',rect=[0,0,1,1])])])
    assert check_interface_geometry(path,'macro',interface,{'Metal4':(42,0)})['status']=='PASS'
    interface['pins'][0]['shapes'][0]['layer']='met4'
    layers={'Metal4':(42,0),'met4':(42,0)}
    interface['pins'][0]['shapes'][0]['rect']=[1,1,3,3]
    with pytest.raises(ValueError,match='out.*uncovered'):
        check_interface_geometry(path,'macro',interface,layers)
    interface['pins'][0]['shapes'][0]['rect']=[-1,0,1,1]
    with pytest.raises(ValueError,match='outside'):
        check_interface_geometry(path,'macro',interface,layers)


def test_physical_report_must_bind_current_gds_even_if_manifest_rehashed(tmp_path,monkeypatch):
    import hashlib,json
    from mg.composite_bundle import validate_composite_bundle
    # Hash-valid local views cannot turn an old physical report into new evidence.
    files={k:k+'.dat' for k in ('gds','lef','verilog','sch_spice','pnl','spef','qualification','analog_policy')}
    for key,name in files.items():(tmp_path/name).write_text('{}' if key in ('qualification','analog_policy') else 'view')
    (tmp_path/files['qualification']).write_text(json.dumps({'final_gds':{'sha256':'older-design'}}))
    manifest=dict(kind='composite',pdk='gf180mcuD',cell='x',files=files,
                  hashes={k:hashlib.sha256((tmp_path/v).read_bytes()).hexdigest() for k,v in files.items()},
                  provenance={'verified_gds_sha256':'older-design'},children=[])
    path=tmp_path/'x.views.json';path.write_text(json.dumps(manifest))
    monkeypatch.setattr('mg.composite_bundle.check_interface_geometry',lambda *a:None)
    monkeypatch.setattr('mg.composite_bundle.lef_interface',lambda *a:{})
    monkeypatch.setattr('mg.composite_bundle._physical_evidence',lambda *a:None)
    monkeypatch.setattr('mg.composite_bundle.audit_analog_policy',lambda *a:None)
    result=validate_composite_bundle(path,root=tmp_path)
    assert result['status']=='FAIL'
    assert any('GDS' in issue and 'evidence' in issue for issue in result['issues'])


def test_child_sources_cannot_be_missing_changed_or_stale(tmp_path):
    import json,hashlib
    from mg.composite_bundle import check_child_sources
    with pytest.raises(ValueError,match='missing|exist'):
        check_child_sources([{'manifest':'missing.json','sha256':'0'*64}],root=tmp_path)
    child=tmp_path/'child.json';child.write_text('{}')
    with pytest.raises(ValueError,match='hash'):
        check_child_sources([{'manifest':'child.json','sha256':'0'*64}],root=tmp_path)
    files={k:k+'.dat' for k in ('gds','lef','verilog','sch_spice')}
    for p in files.values():(tmp_path/p).write_text('original')
    child.write_text(json.dumps({'files':files,'hashes':{k:hashlib.sha256(b'original').hexdigest() for k in files}}))
    sources=[{'manifest':'child.json','sha256':hashlib.sha256(child.read_bytes()).hexdigest()}]
    check_child_sources(sources,root=tmp_path)
    (tmp_path/files['gds']).write_text('new metal')
    with pytest.raises(ValueError,match='view hash'):
        check_child_sources(sources,root=tmp_path)


def test_large_pin_interfaces_do_not_rescan_every_polygon_for_every_pin(tmp_path,monkeypatch):
    import gdstk
    from mg.composite_bundle import check_interface_geometry
    lib=gdstk.Library();cell=lib.new_cell('many_pins')
    for i in range(100):cell.add(gdstk.rectangle((i*2,0),(i*2+1,20),layer=46))
    gds=tmp_path/'many.gds';lib.write_gds(gds)
    interface={'bounds':[0,0,200,20],'pins':[{'name':f'p{i}','shapes':[{'layer':'met4','rect':[i*2,0,i*2+1,20]}]} for i in range(100)]}
    original=gdstk.boolean;polygon_work=[]
    def measured(a,b,*args,**kwargs):
        polygon_work.append(len(a)+len(b));return original(a,b,*args,**kwargs)
    monkeypatch.setattr(gdstk,'boolean',measured)
    assert check_interface_geometry(gds,'many_pins',interface,layers={'met4':(46,0)})['status']=='PASS'
    # Count real polygon inputs to expensive boolean operations: work must scale
    # with interface+layout size, rather than their product.
    assert sum(polygon_work)<=4*200


def test_outline_check_retains_zero_tolerance_for_small_escapes(tmp_path):
    import gdstk
    from mg.composite_bundle import check_interface_geometry
    lib=gdstk.Library();c=lib.new_cell('edge');c.add(gdstk.rectangle((-.001,0),(1,1),layer=46));p=tmp_path/'edge.gds';lib.write_gds(p)
    interface={'bounds':[0,0,1,1],'pins':[{'name':'edge','shapes':[{'layer':'met4','rect':[-.001,0,.001,.001]}]}]}
    with pytest.raises(ValueError,match='outside'):
        check_interface_geometry(p,'edge',interface,layers={'met4':(46,0)})


def test_coverage_tolerance_remains_per_shape_after_batching(tmp_path):
    import gdstk
    from mg.composite_bundle import check_interface_geometry
    lib=gdstk.Library();c=lib.new_cell('tolerance');pins=[]
    for i in (0,2):
        c.add(gdstk.rectangle((i,.001),(i+1,1),layer=46),gdstk.rectangle((i+.001,0),(i+1,.001),layer=46))
        pins.append({'name':f'p{i}','shapes':[{'layer':'met4','rect':[i,0,i+1,1]}]})
    p=tmp_path/'tolerance.gds';lib.write_gds(p)
    assert check_interface_geometry(p,'tolerance',{'bounds':[0,0,3,1],'pins':pins},layers={'met4':(46,0)})['status']=='PASS'
