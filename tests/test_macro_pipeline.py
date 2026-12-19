"""Contracts spanning the real pipeline and agent forwarding seams."""
from pathlib import Path
import pytest
from mg.agent.envelope import Result
from mg.pipeline import spice_to_gds_ctx


def test_explicit_compatibility_mode_keeps_inverter_dut_and_no_macro():
    netlist = (Path(__file__).parent / 'netlists/inverter.spice').read_text()
    result = spice_to_gds_ctx(netlist, verbosity=0, macro_config={'enabled': False})
    assert result['macro_config']['enabled'] is False
    assert not result['macro_interface']
    assert result['original_netlist'] == netlist
    assert result['macro_netlist'] == netlist
    assert result['verification']['clean']


def test_explicit_macro_request_rejected_for_other_pdk():
    netlist = (Path(__file__).parent / 'netlists/sky130/inverter.spice').read_text()
    with pytest.raises(ValueError, match='gf180mcuD'):
        spice_to_gds_ctx(netlist, pdk='sky130A', verbosity=0, macro_config={'enabled': True})


def test_flow_forwards_macro_config_without_mutation(monkeypatch):
    from mg.agent.handlers import flow
    seen = {}
    config = {'guardring': 'ordinary', 'pins': {'out': {'edge': 'E'}}}
    def fake_call(tool, args, ctx, sub):
        seen[tool] = args
        return Result(tool=tool).set('PASS', 'fixture')
    monkeypatch.setattr(flow, '_call', fake_call)
    result = flow.run({'netlist': 'fixture.spice', 'recipe': 'none', 'macro_config': config}, object())
    assert seen['layout.generate']['macro_config'] is config
    assert config == {'guardring': 'ordinary', 'pins': {'out': {'edge': 'E'}}}


def test_retry_cleanup_removes_only_generated_perimeter_terminals():
    from mg.design_context import BoundingBox, DesignContext, Net
    from mg.placement_engine import clear_perimeter
    ctx = DesignContext()
    ctx.nets['a'] = Net('a', terminals=[('XM1', 'g'), ('PIN_a', 'pin'),
        ('GUARD_ground', 'tap'), ('RAIL_vss', 'tap0'), ('MACRO_vdd', 'tap')])
    ctx.macro_bbox = BoundingBox(0, 0, 10, 10)
    ctx.macro_interface = {'pins': [{'name': 'a'}]}
    clear_perimeter(ctx)
    assert ctx.nets['a'].terminals == [('XM1', 'g')]
    assert ctx.macro_bbox is None and ctx.macro_interface == {}


def test_cli_and_mcp_registry_expose_same_macro_configuration():
    from mg.agent.registry import get, mcp_tools
    for tool_name in ('layout.generate', 'flow.run'):
        tool = get(tool_name)
        assert 'macro_config' in tool.schema['properties']
    assert any('macro_config' in str(t) for t in mcp_tools())


def test_ordinary_inverter_has_connected_normalized_macro_pins():
    from mg.design_context import BoundingBox
    source = (Path(__file__).parent / 'netlists/inverter.spice').read_text()
    result = spice_to_gds_ctx(source, verbosity=0, macro_config={'guardring': 'ordinary'})
    assert result['verification']['clean']
    interface = result['macro_interface']
    assert interface['bounds'][:2] == [0, 0]
    bounds = BoundingBox(*interface['bounds'])
    assert {pin['name'] for pin in interface['pins']} == {'vdd', 'vss', 'in', 'out'}
    assert {label.text for label in result['component'].labels} == {'vdd', 'vss', 'in', 'out'}
    assert len(interface['guardrings']['rings']) == 2
    for pin in interface['pins']:
        assert bounds.contains_box(BoundingBox(*pin['rect']))
        terminal = ('PIN_' + pin['name'], 'pin')
        assert result['context'].nets[pin['name']].terminals.count(terminal) == 1
