"""Logical SPICE comes from powered RTL and device libraries, never layout."""
import pytest


def test_named_ports_reordered_by_authoritative_subcircuit_header():
    from mg.powered_spice import verilog_to_spice
    library='.subckt inv Y A VDD VSS\nXM1 Y A VSS VSS nfet_03v3 W=1u L=1u\n.ends inv\n'
    rtl='module top(vdd,vss,i,o);inout vdd,vss;input i;output o;wire n;assign n=i;inv u(.A(n),.VSS(vss),.Y(o),.VDD(vdd));endmodule'
    text,meta=verilog_to_spice(rtl,[library],top='top')
    assert 'Xu o i vdd vss inv' in text
    assert meta['instances']==1 and meta['origin']=='powered logical Verilog + schematic libraries'
    assert '.subckt top vdd vss i o' in text


def test_missing_model_or_port_is_a_failure_not_an_empty_blackbox():
    from mg.powered_spice import verilog_to_spice
    with pytest.raises(ValueError,match='definition'):
        verilog_to_spice('module t(a);input a;missing u(.A(a));endmodule',[],top='t')
    with pytest.raises(ValueError,match='ports'):
        verilog_to_spice('module t(a);input a;inv u(.A(a));endmodule',
                         ['.subckt inv A Y\n.ends inv\n'],top='t')


def test_escaped_names_vector_nodes_and_source_definition_preserved():
    from mg.powered_spice import verilog_to_spice
    rtl='module t(a,b);input [1:0] a;output b;inv \\u$1 (.A(a[1]),.Y(b));endmodule'
    text,meta=verilog_to_spice(rtl,['.subckt inv A Y\nR1 A Y 1k\n.ends inv\n'],top='t')
    assert 'Xu$1 a[1] b inv' in text
    assert '.subckt t a[1] a[0] b' in text


def test_well_pins_require_explicit_supply_aliases():
    from mg.powered_spice import verilog_to_spice
    rtl='module t(vdd,vss);inout vdd,vss;cap u(.VDD(vdd),.VSS(vss));endmodule'
    lib='.subckt cap VDD VNW VPW VSS\n.ends cap\n'
    text,meta=verilog_to_spice(rtl,[lib],top='t',pin_defaults={'cap':{'VNW':'VDD','VPW':'VSS'}})
    assert 'Xu vdd vdd vss vss cap' in text
    assert meta['explicit_well_aliases']=={'cap':{'VNW':'VDD','VPW':'VSS'}}


def test_omitted_output_is_an_explicit_private_no_connect():
    from mg.powered_spice import verilog_to_spice
    rtl='module t(a);input a;inv load(.A(a));endmodule'
    text,meta=verilog_to_spice(rtl,['.subckt inv A Y\nR1 A Y 1k\n.ends\n'],top='t',
                             port_directions={'inv':{'A':'input','Y':'output'}})
    assert 'Xload a _mbg_nc_load_Y inv' in text
    assert meta['omitted_outputs']==['load.Y']


def test_alias_for_pin_the_definition_does_not_declare_is_skipped():
    from mg.powered_spice import verilog_to_spice
    rtl='module t(vdd,vss);inout vdd,vss;endcap u(.VDD(vdd),.VSS(vss));endmodule'
    lib='.subckt endcap VDD VSS\n.ends endcap\n'
    text,meta=verilog_to_spice(rtl,[lib],top='t',pin_defaults={'endcap':{'VNW':'VDD','VPW':'VSS'}})
    assert 'Xu vdd vss endcap' in text
    assert meta['instances']==1


def test_alias_still_connects_wells_the_definition_declares():
    from mg.powered_spice import verilog_to_spice
    rtl='module t(vdd,vss);inout vdd,vss;endcap u(.VDD(vdd),.VSS(vss));endmodule'
    lib='.subckt endcap VDD VNW VPW VSS\n.ends endcap\n'
    text,_=verilog_to_spice(rtl,[lib],top='t',pin_defaults={'endcap':{'VNW':'VDD','VPW':'VSS'}})
    assert 'Xu vdd vdd vss vss endcap' in text


def test_declared_well_pin_with_unavailable_supply_still_fails():
    from mg.powered_spice import verilog_to_spice
    rtl='module t(vdd);inout vdd;endcap u(.VDD(vdd));endmodule'
    lib='.subckt endcap VDD VNW VSS\n.ends endcap\n'
    with pytest.raises(ValueError,match='well pin alias'):
        verilog_to_spice(rtl,[lib],top='t',pin_defaults={'endcap':{'VNW':'VDD','VSS':'VSS'}})
