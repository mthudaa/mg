"""Mapped firmware checks must retain the implemented standard-cell logic."""
import hashlib
import json
from pathlib import Path
import pytest
from test_routed_sar import fixture as sar_fixture


def fixture(root):
    manifest,_,lib=sar_fixture(root)
    ports={'ain':'ain','avdd':'avdd','busy':'adc_busy','clk':'clock_leaf','data0':'adc_data0','data1':'adc_data1','data2':'adc_data2','data3':'adc_data3','done':'adc_done','dvdd':'dvdd','ready':'adc_ready','rst_n':'rst_n','start':'adc_start','vref':'vref','vss':'vss'}
    text='module ams_mcu8(clk,rst_n,ain,dac_out,vref,avdd,dvdd,vss);\n'
    text+=' input clk;\n input rst_n;\n input ain;\n output dac_out;\n output vref;\n'
    text+=' inout avdd;\n inout dvdd;\n inout vss;\n'
    text+=' wire adc_start;\n wire adc_ready;\n wire adc_busy;\n wire adc_done;\n'
    text+=' adc u_adc ('+', '.join(f'.{p}({n})' for p,n in ports.items())+');\n'
    text+=' ams_dac4 u_dac (.code0(dac_data0), .code1(dac_data1), .code2(dac_data2), .code3(dac_data3), .out(dac_out));\n ams_reference u_reference (.vref(vref));\n'
    text+=' gf180mcu_as_sc_mcu7t3v3__inv_1 retained (.A(clk), .Y(clock_leaf));\nendmodule\n'
    pnl=root/'parent.pnl.v';pnl.write_text(text)
    return pnl,manifest,lib


def test_mapped_mcu_preserves_actual_clock_and_digital_instances(tmp_path):
    from mg.routed_mcu import derive_routed_mcu
    pnl,manifest,lib=fixture(tmp_path)
    r=derive_routed_mcu(pnl,hashlib.sha256(pnl.read_bytes()).hexdigest(),manifest,lib,root=tmp_path,outdir=tmp_path/'derived')
    text=Path(r['source']).read_text()
    assert 'gf180mcu_as_sc_mcu7t3v3__inv_1 retained (.A(clk), .Y(clock_leaf));' in text
    assert 'post_sar u_adc' in text and '.clk(clock_leaf)' in text
    assert 'ams_dac4 u_dac' not in text and 'ams_reference u_reference' not in text
    assert r['metadata']['preserved_parent_standard_cells']==1
    assert r['metadata']['physical_status']=='NOT RUN'
    assert r['metadata']['timing']=='zero-delay functional GLS; no SDF'


def test_mapped_mcu_rejects_stale_pnl_and_missing_analog_macro(tmp_path):
    from mg.routed_mcu import derive_routed_mcu
    pnl,manifest,lib=fixture(tmp_path)
    with pytest.raises(ValueError,match='hash'):
        derive_routed_mcu(pnl,'0'*64,manifest,lib,root=tmp_path,outdir=tmp_path/'derived')
    pnl.write_text(pnl.read_text().replace('u_reference','different'))
    with pytest.raises(ValueError,match='boundary'):
        derive_routed_mcu(pnl,hashlib.sha256(pnl.read_bytes()).hexdigest(),manifest,lib,root=tmp_path,outdir=tmp_path/'derived')


def test_mapped_firmware_all_codes_when_supplied():
    import os
    source=os.environ.get('MG_AMS_MCU_PNL')
    if not source:pytest.skip('supply actual mapped parent powered netlist')
    from mg.routed_mcu import qualify_mapped_firmware
    root=Path(__file__).resolve().parents[1];pnl=root/source
    result=qualify_mapped_firmware(pnl,hashlib.sha256(pnl.read_bytes()).hexdigest(),
        root/os.environ['MG_AMS_CONTROLLER_MANIFEST'],root/os.environ['MG_AMS_CONTROLLER_LIBRARY'],
        root=root,outdir=root/'outputs/ams_mcu8/mapped-system')
    assert result['status']=='PASS' and result['code_count']==16
    assert result['scope']=='mapped MCU and mapped SAR; ideal analog loopback; zero-delay GLS'


def test_firmware_entry_rejects_non_mcu_bundle(tmp_path):
    from mg.routed_mcu import qualify_mcu_bundle
    manifest,_,lib=sar_fixture(tmp_path)
    with pytest.raises(ValueError,match='MCU'):
        qualify_mcu_bundle(manifest,lib,root=tmp_path,outdir=tmp_path/'firmware')


def test_loopback_observes_actual_dac_pin_mapping(tmp_path):
    from mg.routed_mcu import derive_routed_mcu
    pnl,manifest,lib=fixture(tmp_path)
    text=pnl.read_text().replace('ams_dac4 u_dac (.code0(dac_data0), .code1(dac_data1), .code2(dac_data2), .code3(dac_data3), .out(dac_out));',"ams_dac4 u_dac (.code0(dac_data1), .code1(dac_data0), .code2(1'b0), .code3(dac_data3), .out(dac_out));")
    pnl.write_text(text)
    result=derive_routed_mcu(pnl,hashlib.sha256(pnl.read_bytes()).hexdigest(),manifest,lib,root=tmp_path,outdir=tmp_path/'derived')
    assert "assign dac_code={dac_data3,1'b0,dac_data0,dac_data1};" in Path(result['source']).read_text()
