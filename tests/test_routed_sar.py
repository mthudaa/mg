"""Preserve mapped logic when exposing the real analog feedback boundary."""
import hashlib,json
from pathlib import Path
import pytest


def fixture(tmp_path):
    text='module adc(clk, rst_n, start, busy, done, ready, data0, data1, data2, data3, avdd, dvdd, vss, ain, vref);\n'
    for n in ('clk','rst_n','start','ain','vref'):text+=f' input {n};\n'
    for n in ('busy','done','ready','data0','data1','data2','data3'):text+=f' output {n};\n'
    for n in ('avdd','dvdd','vss'):text+=f' inout {n};\n'
    text+=' wire cmp;\n wire sample;\n wire trial0, trial1, trial2, trial3;\n'
    text+=' ams_comparator u_cmp (.out(cmp));\n ams_samplehold u_hold (.sample(sample));\n'
    for i in range(4):text+=f' ams_dac_slice u_slice{i} (.code(trial{i}));\n'
    text+=' gf180mcu_as_sc_mcu7t3v3__inv_1 logic1 (.A(clk), .Y(busy));\nendmodule\n'
    pnl=tmp_path/'adc.pnl.v';pnl.write_text(text)
    data=dict(cell='adc',pdk='gf180mcuD',kind='composite',files={'pnl':pnl.name},hashes={'pnl':hashlib.sha256(pnl.read_bytes()).hexdigest()})
    manifest=tmp_path/'adc.views.json';manifest.write_text(json.dumps(data))
    lib=tmp_path/'library.v';lib.write_text('module gf180mcu_as_sc_mcu7t3v3__inv_1 (input A, output Y); assign Y=~A; endmodule\n')
    return manifest,pnl,lib


def test_derived_controller_preserves_exact_mapped_instances(tmp_path):
    from mg.routed_sar import derive_routed_sar
    manifest,pnl,lib=fixture(tmp_path)
    r=derive_routed_sar(manifest,lib,root=tmp_path,outdir=tmp_path/'derived')
    text=Path(r['source']).read_text()
    assert 'gf180mcu_as_sc_mcu7t3v3__inv_1 logic1 (.A(clk), .Y(busy));' in text
    assert 'ams_comparator u_cmp' not in text
    assert r['metadata']['preserved_standard_cell_instances']==1
    assert len(r['metadata']['removed_analog_instances'])==6
    assert r['metadata']['timing']=='zero-delay functional GLS; no SDF'


def test_derive_rejects_stale_or_changed_boundary(tmp_path):
    from mg.routed_sar import derive_routed_sar
    manifest,pnl,lib=fixture(tmp_path)
    pnl.write_text(pnl.read_text().replace('.out(cmp)', '.out(other)'))
    with pytest.raises(ValueError,match='hash'):
        derive_routed_sar(manifest,lib,root=tmp_path,outdir=tmp_path/'derived')
    d=json.loads(manifest.read_text());d['hashes']['pnl']=hashlib.sha256(pnl.read_bytes()).hexdigest();manifest.write_text(json.dumps(d))
    with pytest.raises(ValueError,match='boundary'):
        derive_routed_sar(manifest,lib,root=tmp_path,outdir=tmp_path/'derived')


def test_exact_mapped_controller_all_codes_when_supplied(tmp_path):
    import os
    manifest=os.environ.get('MG_AMS_CONTROLLER_MANIFEST')
    library=os.environ.get('MG_AMS_CONTROLLER_LIBRARY')
    if not manifest or not library:pytest.skip('supply qualified mapped controller manifest and functional library')
    from mg.ams_cosim import SarBridge
    root=Path(__file__).resolve().parents[1]
    # Build artifacts are local experiment evidence, never pytest's outside-root temp.
    out=root/'outputs/ams_mcu8/controller-production-test'
    bridge=SarBridge(root,out,controller_manifest=root/manifest,functional_library=root/library)
    try:
        state=bridge.advance(4,reset=0)
        assert not state['ready'] and not state['done']
        state=bridge.advance(10005)
        assert state['ready'] and not state['busy']
        for code in range(16):
            state=bridge.advance(1,start=1)
            assert state['sample'] and state['busy'] and not state['done']
            samples=1
            for elapsed in range(1,641):
                state=bridge.advance(1,cmp=int(code>=state['trial']),start=int(code==7 and elapsed==100))
                samples+=state['sample']
                if state['done']:break
            assert state['data']==code and elapsed==584 and samples==32
            state=bridge.advance(3)
            assert state['done'] and state['data']==code and not state['busy']
    finally:bridge.close()


def test_empty_required_input_is_not_a_connection(tmp_path):
    from mg.routed_sar import derive_routed_sar
    manifest,pnl,lib=fixture(tmp_path)
    pnl.write_text(pnl.read_text().replace('.A(clk)', '.A()'))
    d=json.loads(manifest.read_text());d['hashes']['pnl']=hashlib.sha256(pnl.read_bytes()).hexdigest();manifest.write_text(json.dumps(d))
    with pytest.raises(ValueError,match='unconnected'):
        derive_routed_sar(manifest,lib,root=tmp_path,outdir=tmp_path/'derived')
