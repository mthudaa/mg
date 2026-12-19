"""SAR decisions must come from analog simulation rather than an ideal ADC."""
from pathlib import Path
import shutil
import pytest

ROOT=Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not shutil.which('verilator') or not shutil.which('ngspice'),reason='Verilator and ngspice required')
def test_real_sar_rtl_with_spice_comparator_and_continuous_replay():
    from mg.ams_cosim import qualify_conversions
    result=qualify_conversions([0,7,15],root=ROOT,outdir=ROOT/'outputs/ams_mcu8/cosim/schematic-smoke')
    assert result['status']=='PASS',result
    assert result['scope']=='schematic analog + actual SAR RTL'
    assert all(x['continuous_replay_matches'] for x in result['conversions'])
    assert all(x['latency_us']<=640 for x in result['conversions'])


@pytest.mark.skipif(not shutil.which('verilator') or not shutil.which('ngspice') or not shutil.which('xvfb-run'),reason='Verilator/ngspice/Xvfb required')
def test_interactive_sar_uses_measured_comparator_and_preserves_trace():
    from mg.ams_cosim import qualify_interactive_inputs
    cases=[{'name':'transition1-low','expected':0,'level_lsb':.75},
           {'name':'transition1-high','expected':1,'level_lsb':1.25}]
    r=qualify_interactive_inputs(cases,root=ROOT,outdir=ROOT/'outputs/ams_mcu8/cosim/interactive-schematic')
    assert r['status']=='PASS',r
    assert all(c['continuous_replay_matches'] for c in r['conversions'])
    assert all(c['analog_solver_runs']==1 for c in r['conversions'])


def test_solver_selection_is_explicit_and_validated(tmp_path):
    from mg.ams_cosim import _solver_options
    assert _solver_options('sparse')=='.options sparse reltol=1e-5'
    assert _solver_options('klu')=='.options klu reltol=1e-5'
    import pytest
    with pytest.raises(ValueError,match='solver'):_solver_options('klu; quit')
