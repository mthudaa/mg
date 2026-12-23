"""Macro requirements cannot be lost across production refinement hooks."""
from pathlib import Path
from unittest.mock import Mock

import pytest


def test_macro_config_is_available_from_public_package():
    from mg import MacroConfig
    assert MacroConfig().guardring == 'ordinary'


def test_runtime_layout_stays_in_explicit_iteration_directory(monkeypatch, tmp_path):
    from mg import pipeline
    from mg.flow import DesignPoint
    from mg.flow_runtime import make_hooks
    seen = {}
    def fake_pipeline(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError('stop after observing destination')
    monkeypatch.setattr(pipeline, 'spice_to_gds_with_checks', fake_pipeline)
    hooks = make_hooks(cell='a', out_node='y', in_node='a', supplies={'vdd': 3.3, 'vss': 0}, outdir=str(tmp_path))
    hooks.build_layout(DesignPoint(netlist='fixture', note='first'))
    assert Path(seen['outdir']) == tmp_path / 'iterations' / 'first'


@pytest.mark.parametrize('kwargs', [{'write_views': False}, {'add_labels': False}])
def test_incomplete_macro_request_rejected_before_layout(monkeypatch, tmp_path, kwargs):
    from mg import pipeline
    layout = Mock(side_effect=AssertionError('layout must not run'))
    monkeypatch.setattr(pipeline, 'spice_to_gds_ctx', layout)
    netlist = (Path(__file__).parent/'netlists/inverter.spice').read_text()
    with pytest.raises(ValueError, match='macro generation requires'):
        pipeline.spice_to_gds_with_checks(netlist, outdir=str(tmp_path), **kwargs)
    layout.assert_not_called()


def test_runtime_retains_physical_verdict_when_macro_export_fails(monkeypatch, tmp_path):
    from mg import pipeline
    from mg.flow import DesignPoint, Outcome
    from mg.flow_runtime import make_hooks
    def fake_pipeline(*args, **kwargs):
        return dict(drc={'clean':True}, drc_signoff={'verdict':'PASS'},
                    lvs={'match':True}, macro_config={'enabled':True},
                    macro={'status':'FAIL','issues':['missing pin']})
    monkeypatch.setattr(pipeline, 'spice_to_gds_with_checks', fake_pipeline)
    hooks = make_hooks(cell='a', out_node='y', in_node='a',
                       supplies={'vdd':3.3,'vss':0}, outdir=str(tmp_path))
    result = hooks.build_layout(DesignPoint(netlist='fixture'))
    assert not result.ok
    assert result.drc == Outcome.PASS and result.lvs == Outcome.PASS
    assert 'macro' in result.message.lower()


@pytest.mark.parametrize('name', ['../../escape', '/outside', 'bad-name', 'module'])
def test_unsafe_macro_cell_rejected_before_filesystem_operations(tmp_path, name):
    from mg.pipeline import spice_to_gds_with_checks
    with pytest.raises(ValueError, match='identifier'):
        spice_to_gds_with_checks(f'.subckt {name} vdd vss\n.ends\n',
                                outdir=str(tmp_path/'must-not-exist'), pdk='gf180mcuD')
    assert not (tmp_path/'must-not-exist').exists()


def test_pex_hook_drives_wrapper_only_supply_at_declared_pdk_voltage(monkeypatch, tmp_path):
    from mg.flow_runtime import make_hooks
    from mg import flow_runtime
    from mg.flow import DesignPoint, LayoutResult
    pex = tmp_path/'rc.pex.spice'
    pex.write_text('.subckt rc vin vout vss vdd\n.ends rc\n')
    seen = {}
    def simulate(*args, **kwargs):
        seen.update(kwargs)
        return {'current_a':0}
    monkeypatch.setattr(flow_runtime, 'simulate_netlist', simulate)
    hooks=make_hooks(cell='rc',in_node='vin',out_node='vout',supplies={'vss':0},outdir=str(tmp_path))
    layout=LayoutResult(pex_netlist=str(pex),raw={'pdk':'gf180mcuD',
        'macro_config':{'supplies':{'power':'vdd','ground':'vss'}},
        'macro_wrapper':{'added_supply_ports':['vdd']}})
    hooks.simulate_pex(DesignPoint(),layout)
    assert seen['supplies']=={'vss':0,'vdd':3.3}


def test_macro_exports_have_declared_nonfabrication_outline():
    from mg.pipeline import spice_to_gds_ctx
    source=(Path(__file__).parent/'netlists/inverter.spice').read_text()
    r=spice_to_gds_ctx(source,macro_config={'guardring':'ordinary'},verbosity=0)
    layer=tuple(r['macro_interface']['boundary_layer'])
    polygons=r['component'].get_polygons(by_spec=True)[layer]
    assert len(polygons)==1
    assert polygons[0].min(axis=0).tolist()==[0,0]
    assert polygons[0].max(axis=0).tolist()==r['macro_interface']['bounds'][2:]


def test_wrapper_only_supply_cannot_bypass_keyword_validation():
    from mg.macro import MacroConfig, resolve_interface
    with pytest.raises(ValueError, match='identifier'):
        resolve_interface('.subckt rc vin vout vss\n.ends\n',
                          MacroConfig.from_dict({'supplies':{'power':'module','ground':'vss'}}))


def test_reported_automatic_dnw_outline_can_be_reused_exactly():
    from mg.pipeline import spice_to_gds_ctx
    source=(Path(__file__).parent/'netlists/inverter.spice').read_text()
    automatic=spice_to_gds_ctx(source,verbosity=0)
    outline=automatic['macro_interface']['bounds'][2:]
    fixed=spice_to_gds_ctx(source,macro_config={'outline':outline},verbosity=0)
    assert fixed['macro_interface']['bounds'][2:]==pytest.approx(outline)


def test_generated_signals_from_distinct_instances_cannot_silently_alias(tmp_path):
    from mg.integrate import Module, write_top_verilog
    def module(instance, signal):
        return Module('cell_'+instance, str(tmp_path), ports=[
            {'name':'vdd','direction':'power'}, {'name':'vss','direction':'ground'},
            {'name':signal,'direction':'inout'}],schema='mg.views/2',instance=instance)
    modules=[module('u0','a_b'),module('u0_a','b')]
    mappings={'u0':{'vdd':'avdd0','vss':'vss'},'u0_a':{'vdd':'avdd1','vss':'vss'}}
    with pytest.raises(ValueError,match='signal.*colli'):
        write_top_verilog('top',modules,str(tmp_path),supply_map=mappings)
