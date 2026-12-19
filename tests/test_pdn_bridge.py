"""Power bridges stay at macro edges and preserve interior device metal (both PDKs)."""
import pytest

PDKS = ['gf180mcuD', 'sky130A']


@pytest.fixture(params=PDKS)
def pdk(request):
    """Run with the PDN layers and constants of one PDK; the pure geometry below must not depend on them."""
    from mg.composition import pdn_context
    with pdn_context(request.param):
        yield request.param


def test_extension_reaches_real_same_net_rail_without_entering_core(pdk):
    from mg.pdn_bridge import edge_extension
    rect,center=edge_extension((38.52,35.38,40.12,784.3),[(0,27.48,2800,29.08)],origin_y=20)
    assert rect==pytest.approx((38.52,27.48,40.12,36.38))
    assert center==pytest.approx((39.32,28.28))
    assert rect[3]<62.78 # actual ADC MIM bottom plate lower edge


def test_no_rail_or_interior_pin_cannot_be_faked_connected(pdk):
    from mg.pdn_bridge import edge_extension
    with pytest.raises(ValueError,match='rail'):
        edge_extension((38.52,35.38,40.12,784.3),[(100,27.48,200,29.08)],origin_y=20)
    with pytest.raises(ValueError,match='edge'):
        edge_extension((38.52,70,40.12,784.3),[(0,27.48,2800,29.08)],origin_y=20)


def test_failed_bridge_does_not_continue_routing(tmp_path,monkeypatch,pdk):
    import importlib.util,json
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    spec=importlib.util.spec_from_file_location('edge_runner_test',root/'scripts/qualify_macro_integration.py')
    runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
    monkeypatch.setattr(runner,'REPO',tmp_path)
    out=tmp_path/'flow';out.mkdir();calls=[]
    def execute(command,log,timeout):
        calls.append(command)
        if len(calls)==1:
            stage=out/'runs/qualification-pdn/21-openroad-generatepdn';stage.mkdir(parents=True)
            (stage/'state_out.json').write_text(json.dumps({'odb':'/work/flow/source.odb','def':'/work/flow/source.def'}))
            (out/'source.odb').write_bytes(b'fixture')
            return {'status':'PASS'}
        return {'status':'FAIL'}
    monkeypatch.setattr(runner,'_execute',execute)
    command=['docker','run',runner.IMAGE,'librelane','--run-tag','qualification','--to','OpenROAD.IRDropReport','/work/flow/config.json']
    result=runner.route_with_edge_bridges(command,out,'qualification',{'pdk':pdk,'children':[{'instance':'u_adc','manifest':'x.json'}]},60)
    assert result['status']=='FAIL' and len(calls)==2
    assert calls[0][calls[0].index('--to')+1]=='OpenROAD.GeneratePDN'


def test_resumed_state_uses_fresh_checked_power_metrics(tmp_path,monkeypatch,pdk):
    import importlib.util,json
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    spec=importlib.util.spec_from_file_location('edge_runner_metrics',root/'scripts/qualify_macro_integration.py')
    runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
    monkeypatch.setattr(runner,'REPO',tmp_path)
    out=tmp_path/'flow';out.mkdir();calls=[]
    stale={'design__power_grid_violation__count':17,'design__power_grid_violation__count__net:avdd':17}
    def execute(command,log,timeout):
        calls.append(command)
        if len(calls)==1:
            stage=out/'runs/qualification-pdn/21-openroad-generatepdn';stage.mkdir(parents=True)
            (stage/'state_out.json').write_text(json.dumps({'odb':'/work/flow/source.odb','def':'/work/flow/source.def','metrics':stale}))
            (out/'source.odb').write_bytes(b'fixture')
        elif len(calls)==2:
            (out/'edge-bridge-report.json').write_text(json.dumps({'status':'PASS','checked_nets':['avdd'],'failures':[]}))
        else:
            state=json.loads((out/'edge-bridge-state.json').read_text())
            assert state['metrics']['design__power_grid_violation__count']==0
            assert state['metrics']['design__power_grid_violation__count__net:avdd']==0
        return {'status':'PASS'}
    monkeypatch.setattr(runner,'_execute',execute)
    command=['docker','run',runner.IMAGE,'librelane','--run-tag','qualification','--to','OpenROAD.IRDropReport','/work/flow/config.json']
    r=runner.route_with_edge_bridges(command,out,'qualification',{'pdk':pdk,'children':[{'instance':'u_adc','manifest':'x.json'}]},60)
    assert r['status']=='PASS' and len(calls)==3
    assert r['power_bridge']['previous_power_metrics']==stale


def test_phase_alignment_and_cross_supply_overlap_regression(pdk):
    from mg.pdn_bridge import phase_aligned_location,power_conflict
    assert phase_aligned_location([20,20],phase=0)==[24,24]
    assert phase_aligned_location([844,20],phase=6.6)==[846.6,30.6]
    bridge=(851.92,27.48,853.52,36.38)
    obstacle={'net':'dvdd','rect':(851.92,32.88,853.52,33.82)}
    assert power_conflict(bridge,'avdd',[obstacle])==obstacle
    assert power_conflict(bridge,'dvdd',[obstacle]) is None
    aligned=(858.52,39.48,860.12,46.98)
    assert power_conflict(aligned,'avdd',[obstacle]) is None


def test_mcu_builder_aligns_supply_phases_and_preserves_macro_gap(tmp_path):
    from mg.ams import mcu_composition
    import json
    manifests={}
    for name in ('adc','dac','reference'):
        p=tmp_path/(name+'.json');p.write_text(json.dumps({'interface':{'bounds':[0,0,800,800]}}));manifests[name]=p.name
    cfg=mcu_composition(manifests,root=tmp_path)
    children=[c for c in cfg['children'] if 'manifest' in c]
    assert [c['placement']['location'] for c in children]==[[24,48],[846.6,54.6],[1674.6,54.6]]


def test_opposite_supply_shared_edge_is_a_short(pdk):
    from mg.pdn_bridge import power_conflict
    obstacle={'net':'dvdd','rect':(1,0,2,10)}
    assert power_conflict((0,0,1,10),'avdd',[obstacle])==obstacle
    assert power_conflict((0,0,.99,10),'avdd',[obstacle]) is None


def test_extension_reaches_a_rail_in_the_top_edge_band_for_rotated_macros(pdk):
    from mg.pdn_bridge import edge_extension
    # macro spans y 20..120; the column ends 8 um below the top; same-net rail at y 112..113.6
    rect,center=edge_extension((38.52,60.0,40.12,110.0),[(0,112.0,2800,113.6)],origin_y=20,top_y=120.0)
    assert rect==pytest.approx((38.52,109.0,40.12,113.6))
    assert center==pytest.approx((39.32,112.8))
    assert rect[3]<=120.0   # stays inside the macro's edge band


def test_top_edge_extension_still_refuses_interior_pins_and_missing_rails(pdk):
    from mg.pdn_bridge import edge_extension
    with pytest.raises(ValueError,match='edge'):
        edge_extension((38.52,60.0,40.12,90.0),[(0,112.0,2800,113.6)],origin_y=20,top_y=120.0)
    with pytest.raises(ValueError,match='rail'):
        edge_extension((38.52,60.0,40.12,110.0),[(100,112.0,200,113.6)],origin_y=20,top_y=120.0)
    with pytest.raises(ValueError,match='exceeds'):
        edge_extension((38.52,60.0,40.12,110.0),[(0,118.0,2800,119.6)],origin_y=20,top_y=120.0,edge_um=10)
    # without top_y (the legacy call) a column ending near the top is still not a bottom-edge column
    with pytest.raises(ValueError,match='edge'):
        edge_extension((38.52,60.0,40.12,110.0),[(0,112.0,2800,113.6)],origin_y=20)


def test_a_column_spanning_the_macro_prefers_the_bottom_then_falls_back_to_the_top(pdk):
    from mg.pdn_bridge import edge_extension
    column=(38.52,36.38,40.12,110.0)
    both=[(0,27.0,2800,28.6),(0,112.0,2800,113.6)]
    rect,_=edge_extension(column,both,origin_y=20,top_y=120.0)
    assert rect[1]==pytest.approx(27.0)                                        # bottom rail wins (legacy behaviour)
    rect,_=edge_extension(column,both[1:],origin_y=20,top_y=120.0)
    assert rect[3]==pytest.approx(113.6)                                       # only a top rail exists


@pytest.mark.parametrize('orient,expected',[('R0',[51.575,66.42,53.815,146.64]),('R180',[106.455,65.72,108.695,145.94]),
                                            ('MY',[106.455,66.42,108.695,146.64]),('MX',[51.575,65.72,53.815,145.94])])
def test_odb_orientation_places_master_geometry_like_the_composition_model(orient,expected,pdk):
    from mg.pdn_bridge import placed_master_rect
    got=placed_master_rect([1.575,1.745,3.815,81.965],60.27,83.01,orient,(50.0,64.675))
    assert got==pytest.approx(expected)
    with pytest.raises(ValueError,match='orientation'):
        placed_master_rect([1,1,2,2],10,10,'R45',(0,0))


def test_the_technology_is_selected_by_the_profile_and_restored_afterwards():
    from mg import composition as comp, pdn_bridge as B
    gf180 = B.active_settings()
    assert gf180['pin_layer'] == 'Metal4' and gf180['strap_layer'] == 'Metal5' and gf180['lower_layer'] == 'Metal3'
    with comp.pdn_context('sky130A'):
        sky = B.active_settings()
        assert (sky['pin_layer'], sky['strap_layer'], sky['lower_layer']) == ('met4', 'met5', 'met3')
        assert (sky['pin_cut'], sky['lower_cut'], sky['via_prefix']) == ('via4', 'via3', 'via5_6_')
        assert sky['bridge_via_keepout_um'] >= 0.8
    assert B.active_settings() == gf180
    with pytest.raises(ValueError, match='unknown PDN settings'):
        B.configure({'pin_layers': 'x'})
    assert B.active_settings() == gf180


def test_gf180_profile_settings_equal_the_calibrated_module_constants():
    from mg import composition as comp, pdn_bridge as B
    assert comp.pdn_settings('gf180mcuD') == dict(B._DEFAULTS, obstruction_spacing_um=(0.23, 0.29))
    assert (B.MIN_CONTACT_UM, B.MACRO_GRID_MIN_OVERLAP_UM, B.OBSTRUCTION_EXTRA_UM) == (0.8, 0.165, 0.6)
    assert (B.BRIDGE_SPACING_UM, B.BRIDGE_VIA_KEEPOUT_UM, B.VIA3_PITCH_UM, B.M3_OVERLAP_UM) == (0.5, 0.6, 0.65, 2.0)
