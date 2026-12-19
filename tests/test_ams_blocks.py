"""Transistor-level checks for AMS leaves; no behavioral converter models."""
import json
import os
import shutil
from pathlib import Path

import pytest
from mg.pdk_profile import load

ROOT=Path(__file__).resolve().parents[1]
READY=bool(shutil.which('ngspice')) and load('gf180mcuD').installed()


def extracted():
    if not os.environ.get('MG_AMS_EXTRACTED_DIR'):return None
    from mg.ams_blocks import leaf_netlists
    directory=ROOT/os.environ['MG_AMS_EXTRACTED_DIR']
    values={}
    for name in leaf_netlists():
        p=directory/name/'full_rc_toplabels'/f'{name}.pex.spice'
        assert p.is_file(),f'extracted qualification requires {p}'
        values[name]=p.read_text()
    return values


def test_ams_leaf_netlists_have_no_floating_bias_or_illegal_devices():
    from mg.ams_blocks import leaf_netlists
    from mg.netlist_check import check_netlist
    for name,text in leaf_netlists().items():
        result=check_netlist(text,load('gf180mcuD'))
        errors=[i for i in result['issues'] if i['severity']=='error']
        assert not errors, (name, errors)


@pytest.mark.skipif(not READY,reason='ngspice and gf180mcuD required')
def test_r2r_dac_all_codes_with_real_switches_and_declared_load():
    from mg.ams_blocks import dac_netlist
    from mg.analysis import Testbench as TB
    from mg.converters import dac_metrics
    work=ROOT/'outputs/ams_mcu8/electrical/dac'
    # A static sweep uses independent sources for digital controls; reference
    # is an ideal stimulus only at this leaf gate, not system qualification.
    values=[]
    for k in range(16):
        tb=TB(dac_netlist(extracted()), 'ams_dac4', pdk='gf180mcuD', supplies={'vdd':3.3,'vss':0},
              sources={'vref':1.2, **{f'code{i}':3.3*((k>>i)&1) for i in range(4)}},
              probes=['out'],extra_lines=['Rload out 0 1Meg','Cload out 0 1p'],workdir=str(work/str(k)))
        r=tb.op(); assert r.ok,r.stderr+r.stdout[-1200:]
        values.append(r.value('out'))
    m=dac_metrics(range(16),values,vref=1.2)
    work.mkdir(parents=True,exist_ok=True)
    (work/'metrics.json').write_text(json.dumps(dict(m,voltages_v=values),indent=2)+'\n')
    assert m['status']=='PASS',m


@pytest.mark.skipif(not READY,reason='ngspice and gf180mcuD required')
def test_comparator_covers_reference_input_common_mode():
    from mg.ams_blocks import leaf_netlists
    from mg.analysis import Testbench as TB
    records=[]
    for common in (.025,.3,.6,.9,1.175):
        for sign in (-1,1):
            tb=TB((extracted() or leaf_netlists())['ams_comparator'], 'ams_comparator',pdk='gf180mcuD',
                  supplies={'vdd':3.3,'vss':0},sources={'inp':common+sign*.01875/2,'inn':common-sign*.01875/2},
                  probes=['out'],workdir=str(ROOT/f'outputs/ams_mcu8/electrical/comparator/{common}-{sign}'))
            r=tb.op(); assert r.ok,r.stderr+r.stdout[-1000:]
            out=r.value('out');records.append(dict(common=common,sign=sign,out=out))
            assert out>2.7 if sign==1 else out<.6,records[-1]
    p=ROOT/'outputs/ams_mcu8/electrical/comparator/metrics.json'
    p.write_text(json.dumps(records,indent=2)+'\n')


@pytest.mark.skipif(not READY,reason='ngspice and gf180mcuD required')
def test_reference_is_internally_biased_and_buffer_drives_both_dacs():
    from mg.ams_blocks import reference_netlist
    from mg.analysis import Testbench as TB
    tb=TB(reference_netlist(extracted()), 'ams_reference',pdk='gf180mcuD',supplies={'vdd':3.3,'vss':0},
          probes=['vref'],extra_lines=['Rload vref 0 5k','Cload vref 0 10p'],
          workdir=str(ROOT/'outputs/ams_mcu8/electrical/reference'))
    r=tb.op();assert r.ok,r.stderr+r.stdout[-1200:]
    assert 1.14<=r.value('vref')<=1.26,r.value('vref')
