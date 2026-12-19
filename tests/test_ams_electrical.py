"""Loaded system measurements and startup/acquisition use PDK transistors."""
from pathlib import Path
import shutil
import pytest
from mg.pdk_profile import load

ROOT=Path(__file__).resolve().parents[1]
pytestmark=pytest.mark.skipif(not shutil.which('ngspice') or not load('gf180mcuD').installed(),reason='ngspice/GF180MCU D required')


def test_dac_measured_against_real_loaded_reference():
    from mg.ams_electrical import measure_loaded_dac
    r=measure_loaded_dac(ROOT/'outputs/ams_mcu8/electrical-source/loaded-dac')
    assert r['status']=='PASS',r
    assert r['metrics']['missing_codes']==[]
    assert 1.14<=min(r['references_v'])<=max(r['references_v'])<=1.26


def test_self_biased_reference_starts_and_survives_load_step():
    from mg.ams_electrical import measure_reference_startup
    r=measure_reference_startup(ROOT/'outputs/ams_mcu8/electrical-source/startup')
    assert r['status']=='PASS',r
    assert r['startup_s']<=.005


def test_hold_acquires_in_32us_and_retains_for_conversion():
    from mg.ams_electrical import measure_samplehold
    r=measure_samplehold(ROOT/'outputs/ams_mcu8/electrical-source/samplehold')
    assert r['status']=='PASS',r
    assert max(x['acquisition_error_v'] for x in r['cases'])<1.2/128
