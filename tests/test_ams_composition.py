"""Composition is a typed connection graph, not a transistor layout input."""
import copy
import hashlib
import json
from pathlib import Path

import pytest


def fixture(root):
    ports = [dict(name='vdd', direction='power'), dict(name='vss', direction='ground'),
             dict(name='vref', direction='input'), dict(name='code0', direction='input')]
    d = root / 'leaf'; d.mkdir()
    files = {'gds': 'leaf.gds', 'lef': 'leaf.lef', 'verilog': 'leaf.v', 'sch_spice': 'leaf.spice'}
    (d/'leaf.gds').write_bytes(b'unit-test view; never physical evidence')
    # Supply pins are Metal4 columns, which cross every same-net Metal5 strap.
    (d/'leaf.lef').write_text('MACRO leaf\n SIZE 20 BY 20 ;\n'
        ' PIN vdd\n  USE POWER ;\n  PORT\n   LAYER Metal4 ;\n   RECT 1 2 3 18 ;\n  END\n END vdd\n'
        ' PIN vss\n  USE GROUND ;\n  PORT\n   LAYER Metal4 ;\n   RECT 17 2 19 18 ;\n  END\n END vss\n'
        'END leaf\n')
    (d/'leaf.v').write_text('(* blackbox *) module leaf(vdd,vss,vref,code0); inout vdd,vss; input vref,code0; endmodule\n')
    (d/'leaf.spice').write_text('.subckt leaf vdd vss vref code0\n.ends leaf\n')
    manifest = dict(schema='mg.views/2', cell='leaf', pdk='gf180mcuD', ports=ports,
                    files=files, hashes={k: hashlib.sha256((d/v).read_bytes()).hexdigest() for k,v in files.items()},
                    interface={'pins': [dict(p, kind='analog' if p['name']=='vref' else 'digital') for p in ports]})
    (d/'leaf.views.json').write_text(json.dumps(manifest))
    children = [dict(instance=f'u{i}', manifest='leaf/leaf.views.json',
                     connections=dict(vdd='avdd', vss='vss', vref='vref', code0=f'code[{i}]'),
                     # Metal4 starts 16 um above the 15.68 um core bottom: outside the PDN-0179 danger zone.
                     placement=dict(location=[20 + 40*i, 30])) for i in range(3)]
    return dict(schema='mg.composition/1', name='soc', pdk='gf180mcuD',
                clock={'port': 'clk', 'period_ns': 1000},
                ports=[dict(name=n, direction=d, kind=k, **kw) for n,d,k,kw in [
                    ('avdd','inout','power',{}), ('dvdd','inout','power',{}), ('vss','inout','ground',{}),
                    ('clk','input','digital',{}), ('vref','input','analog',{}),
                    ('code','input','digital',{'width':3})]],
                nets=[], children=children, die_area=[0,0,300,300])


def test_three_macros_connected_and_preparation_is_not_signoff(tmp_path):
    from mg.composition import validate_composition, prepare_composition
    cfg=fixture(tmp_path)
    checked=validate_composition(cfg, root=tmp_path)
    assert len(checked['modules']) == 3
    result=prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'out')
    assert result['status']=='NOT RUN'
    rtl=Path(result['rtl']).read_text()
    assert '.vref(vref)' in rtl and '.code0(code[2])' in rtl
    assert 'input wire [2:0] code' in rtl
    ll=json.loads(Path(result['config']).read_text())
    assert len(ll['MACROS']['leaf']['instances'])==3
    assert ll['CLOCK_PORT']=='clk' and ll['CLOCK_PERIOD']==1000
    assert ll['VDD_NETS']==['dvdd','avdd']
    assert '.lib' not in str(ll['MACROS'])
    assert ll['DESIGN_REPAIR_BUFFER_INPUT_PORTS'] is False
    assert ll['DESIGN_REPAIR_BUFFER_OUTPUT_PORTS'] is False
    assert 'vref' in ll['RSZ_DONT_TOUCH_LIST']


@pytest.mark.parametrize('mutation,match', [
    (lambda c:c['children'][0].update(manifest='../x.json'),'traversal'),
    (lambda c:c['children'][0]['connections'].update(vref='clk'),'kind'),
    (lambda c:c['children'][0]['connections'].update(vdd='vref'),'power'),
    (lambda c:c['children'][0]['connections'].update(code0='code[3]'),'range'),
    (lambda c:c['children'][0]['connections'].pop('vss'),'cover'),
    (lambda c:c['children'][1].update(instance='u0'),'duplicate'),
    (lambda c:c.update(pdk='sky130A'),'gf180mcuD'),
])
def test_invalid_composition_rejected_before_outputs(tmp_path, mutation, match):
    from mg.composition import prepare_composition
    c=fixture(tmp_path); mutation(c)
    with pytest.raises(ValueError, match=match):
        prepare_composition(c, root=tmp_path, outdir=tmp_path/'out')
    assert not (tmp_path/'out').exists()


def test_changed_child_view_and_secret_symlink_rejected(tmp_path):
    from mg.composition import validate_composition
    cfg=fixture(tmp_path)
    (tmp_path/'leaf/leaf.lef').write_text('changed')
    with pytest.raises(ValueError, match='hash'):
        validate_composition(cfg, root=tmp_path)
    cfg['children'][0]['manifest']='secret.json'
    (tmp_path/'secret.json').symlink_to(tmp_path/'.env')
    with pytest.raises(ValueError, match='secret'):
        validate_composition(cfg, root=tmp_path)


def test_explicit_standard_cell_library_is_preserved_in_recipe(tmp_path):
    from mg.composition import prepare_composition
    c=fixture(tmp_path);c['std_cell_library']='gf180mcu_as_sc_mcu7t3v3'
    # The site of this extension library is not tabulated: the PDN cannot be
    # predicted without an explicit core area, so preparation refuses to guess.
    with pytest.raises(ValueError,match='core_area'):
        prepare_composition(c,root=tmp_path,outdir=tmp_path/'unpredictable')
    assert not (tmp_path/'unpredictable').exists()
    c['core_area']=[6.72,15.68,293.44,284.0]
    r=prepare_composition(c,root=tmp_path,outdir=tmp_path/'out')
    ll=json.loads(Path(r['config']).read_text())
    assert ll['CORE_AREA']==c['core_area']
    assert ll['STD_CELL_LIBRARY']==c['std_cell_library']
    assert c['std_cell_library'] in str(ll['LIB'])
    assert ll['TIMING_VIOLATION_CORNERS']==['nom_tt_025C_3v30']
    assert any('dyn_' in n for n in ll['EXTRA_EXCLUDED_CELLS'])


def test_nested_macro_power_bridge_is_explicit_and_packaged(tmp_path):
    from mg.composition import prepare_composition
    cfg=fixture(tmp_path);cfg['macro_power_bridges']=True
    r=prepare_composition(cfg,root=tmp_path,outdir=tmp_path/'run')
    ll=json.loads(Path(r['config']).read_text())
    script=tmp_path/'run'/ll['PDN_CFG'].removeprefix('dir::')
    text=script.read_text()
    assert 'source $::env(SCRIPTS_DIR)/openroad/common/pdn_cfg.tcl' in text
    assert 'add_pdn_stripe' not in text
    bridge=(tmp_path/'run/edge_bridge.py').read_text()
    assert 'def edge_extension' in bridge and 'check_power_grid' in bridge
    cfg['macro_power_bridges']='yes'
    with pytest.raises(ValueError,match='boolean'):
        prepare_composition(cfg,root=tmp_path,outdir=tmp_path/'invalid')


def test_analog_reference_can_request_wider_routing(tmp_path):
    from mg.composition import prepare_composition
    cfg=fixture(tmp_path);cfg['analog_routes']={'vref':{'width_um':2,'spacing_um':1}}
    r=prepare_composition(cfg,root=tmp_path,outdir=tmp_path/'run')
    ll=json.loads(Path(r['config']).read_text())
    assert ll['DRT_ASSIGN_NDR']['^vref$']=='mg_analog_0'
    assert ll['NON_DEFAULT_RULES']['mg_analog_0']['width'][:2]==['Metal1','2.0']
    cfg['analog_routes']={'code':{'width_um':2,'spacing_um':1}}
    with pytest.raises(ValueError,match='analog net'):
        prepare_composition(cfg,root=tmp_path,outdir=tmp_path/'invalid')


def test_top_input_bus_and_child_output_cannot_drive_same_bit(tmp_path):
    from mg.composition import validate_composition
    cfg=fixture(tmp_path)
    (tmp_path/'rogue.sv').write_text("module rogue(output driven); assign driven=1'b0; endmodule\n")
    cfg['children'].append(dict(instance='rogue',rtl=dict(module='rogue',sources=['rogue.sv'],
         ports=[dict(name='driven',kind='digital',direction='output')]),connections={'driven':'code[0]'}))
    with pytest.raises(ValueError,match='multiple drivers'):
        validate_composition(cfg,root=tmp_path)


def test_clock_tree_avoids_hard_macro_obstructions(tmp_path):
    from mg.composition import prepare_composition
    cfg=fixture(tmp_path)
    cfg['clock']={'port':'clk','period_ns':1000}
    r=prepare_composition(cfg,root=tmp_path,outdir=tmp_path/'run')
    assert json.loads(Path(r['config']).read_text())['CTS_OBSTRUCTION_AWARE'] is True


def test_explicit_external_output_preserves_source_boundary(tmp_path):
    from mg.composition import prepare_composition
    root = tmp_path/'source'; root.mkdir()
    cfg = fixture(root)
    out = tmp_path/'generated/composition'
    result = prepare_composition(cfg, root=root, outdir=out)
    assert Path(result['config']) == out/'config.json'
    assert (out/'soc.v').is_file()
    cfg['children'][0]['manifest'] = '../generated/composition/config.json'
    with pytest.raises(ValueError, match='traversal'):
        prepare_composition(cfg, root=root, outdir=tmp_path/'unused')
    assert not (tmp_path/'unused').exists()


def test_generated_macro_manifest_is_trusted_without_expanding_rtl_inputs(tmp_path, monkeypatch):
    from mg.composition import prepare_composition, local_path
    source = tmp_path/'source'; source.mkdir()
    generated = tmp_path/'generated'; generated.mkdir()
    monkeypatch.setenv('MG_OUT', str(generated))
    cfg = fixture(generated)
    for child in cfg['children']:
        child['manifest'] = str(generated/'leaf/leaf.views.json')
    out = generated/'runs/assembly'
    result = prepare_composition(cfg, root=source, outdir=out)
    assert Path(result['config']).is_file()
    assert result['sources'][0]['manifest'] == str(generated/'leaf/leaf.views.json')
    with pytest.raises(ValueError, match='relative'):
        local_path(source, str(generated/'leaf/leaf.v'))
    outside = tmp_path/'outside'; outside.mkdir()
    (generated/'escape').symlink_to(outside, target_is_directory=True)
    cfg['children'][0]['manifest'] = str(generated/'escape/leaf.views.json')
    with pytest.raises(ValueError, match='outside|escape'):
        prepare_composition(cfg, root=source, outdir=generated/'unused')
