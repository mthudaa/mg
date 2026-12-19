"""Routed parasitics retain SI units, endpoints and physical coupling."""
import pytest

COUPON='''*SPEF "IEEE 1481-1999"
*DESIGN "coupon"
*C_UNIT 1 PF
*R_UNIT 1 KOHM
*NAME_MAP
*1 net
*2 receiver
*D_NET *1 10
*CONN
*P source I
*I *2:A I *D inv
*CAP
1 *2:A 10
*RES
1 source *2:A 1
*END
'''


def test_si_units_and_endpoint_binding():
    from mg.spef import parse_spef,emit_network
    network=parse_spef(COUPON)
    assert network['nets']['net']['res']==[('source','receiver:A',1000)]
    assert network['nets']['net']['caps']==[('receiver:A',None,1e-11)]
    lines,nodes=emit_network(network,['net'],{'source':'vin','receiver:A':'vout'})
    assert any('vin vout 1000' in row for row in lines)
    assert any('vout vss 1e-11' in row for row in lines)


@pytest.mark.parametrize('change,match',[
    (lambda s:s.replace('1 KOHM','1 BANANAS'),'units'),
    (lambda s:s.replace('*2:A','*99:A'),'name map'),
    (lambda s:s.replace('source *2:A 1','source *2:A -1'),'resistance'),
    (lambda s:s.replace('source *2:A 1','source other 1'),'disconnected'),
])
def test_invalid_extraction_is_explicit_failure(change,match):
    from mg.spef import parse_spef
    with pytest.raises(ValueError,match=match):parse_spef(change(COUPON))


def test_unresolved_coupling_rejected_and_mirror_not_doubled():
    from mg.spef import parse_spef,emit_network
    text=COUPON.replace('1 *2:A 10','1 *2:A 10\n2 *2:A aggressor 2')
    network=parse_spef(text)
    with pytest.raises(ValueError,match='aggressor'):emit_network(network,['net'],{'source':'vin'})
    lines,_=emit_network(network,['net'],{'source':'vin','aggressor':'drive'})
    assert sum('drive' in row for row in lines)==1
    network['nets']['net']['caps'].append(('aggressor','receiver:A',2e-12))
    lines,_=emit_network(network,['net'],{'source':'vin','aggressor':'drive'})
    assert sum('drive' in row for row in lines)==1
    network['nets']['net']['caps'][-1]=('aggressor','receiver:A',3e-12)
    with pytest.raises(ValueError,match='mirrored'):emit_network(network,['net'],{'source':'vin','aggressor':'drive'})


def test_routed_composite_rejects_stale_source(tmp_path):
    import json
    from mg.routed_analog import stitch_passive_composite
    manifest=tmp_path/'views.json'
    (tmp_path/'x.spef').write_text(COUPON)
    manifest.write_text(json.dumps(dict(kind='composite',pdk='gf180mcuD',files={'spef':'x.spef'},hashes={'spef':'wrong'})))
    with pytest.raises(ValueError,match='hash mismatch'):
        stitch_passive_composite(manifest,root=tmp_path)


def test_stitched_passive_ports_follow_spef_endpoints(tmp_path):
    import hashlib,json
    from mg.routed_analog import stitch_passive_composite
    sch='''.subckt leaf a b
R1 a b 1k
.ends leaf
.subckt block source receiver vss
Xu_leaf source receiver leaf
.ends block
'''
    spef=COUPON.replace('"coupon"','"block"').replace('*2 receiver','*2 u_leaf').replace('*I *2:A I *D inv','*I *2:a I *D leaf').replace('*2:A','*2:a')
    # Include the leaf's second terminal in its own routed output net.
    spef+='''*D_NET receiver 0
*CONN
*P receiver O
*I u_leaf:b O *D leaf
*RES
1 receiver u_leaf:b 0.01
*END
'''
    (tmp_path/'sch.spice').write_text(sch);(tmp_path/'nets.spef').write_text(spef)
    manifest=tmp_path/'views.json'
    manifest.write_text(json.dumps(dict(kind='composite',pdk='gf180mcuD',cell='block',
        files={'spef':'nets.spef','sch_spice':'sch.spice'},hashes={k:hashlib.sha256(v.encode()).hexdigest() for k,v in [('spef',spef),('sch_spice',sch)]})))
    text,r=stitch_passive_composite(manifest,root=tmp_path)
    assert r['resistors']==2 and r['capacitors']==1
    assert 'Xu_leaf source receiver leaf' not in text
    assert 'source' in text and 'receiver' in text


def test_orphan_capacitor_cannot_create_floating_rc_node():
    from mg.spef import parse_spef
    with pytest.raises(ValueError,match='floating capacitor'):
        parse_spef(COUPON.replace('1 *2:A 10','1 orphan 10'))
