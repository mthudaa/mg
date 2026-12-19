"""Converter accuracy must not hide missing codes or fitted gain errors."""
import math
import pytest


def test_dac_ideal_and_no_gain_fitting():
    from mg.converters import dac_metrics
    r=dac_metrics(range(16), [k*1.2/16 for k in range(16)], vref=1.2)
    assert r['status']=='PASS' and r['max_abs_inl_lsb']<1e-12
    bad=dac_metrics(range(16), [k*1.2/16*.9 for k in range(16)], vref=1.2)
    assert bad['status']=='FAIL' and bad['max_abs_inl_lsb']>1


def test_dac_missing_nonmonotonic_and_wrong_reference():
    from mg.converters import dac_metrics
    assert dac_metrics(range(15), [k*.075 for k in range(15)], vref=1.2)['status']=='FAIL'
    v=[k*.075 for k in range(16)]; v[5]=v[4]-.01
    assert not dac_metrics(range(16),v,vref=1.2)['monotonic']
    with pytest.raises(ValueError): dac_metrics(range(16),v,vref=0)


def test_adc_transitions_and_clipping_are_explicit():
    from mg.converters import adc_metrics
    vin=[k*1.2/320 for k in range(321)]
    codes=[min(15, math.floor(v/(1.2/16)+1e-10)) for v in vin]
    r=adc_metrics(vin,codes,vref=1.2)
    assert r['status']=='PASS' and r['missing_codes']==[]
    assert len(r['transitions_v'])==15
    assert r['max_abs_inl_lsb']<.051
    codes=[c if c!=7 else 8 for c in codes]
    r=adc_metrics(vin,codes,vref=1.2)
    assert r['status']=='FAIL' and 7 in r['missing_codes']


def test_adc_sparse_sweep_does_not_prove_accuracy():
    from mg.converters import adc_metrics
    r=adc_metrics([(i+.5)*.075 for i in range(16)],range(16),vref=1.2)
    assert r['status']=='PARTIAL' and r['resolution_lsb']>=1


@pytest.mark.parametrize('values', [[0,float('nan')],[0,float('inf')]])
def test_nonfinite_data_rejected(values):
    from mg.converters import adc_metrics
    with pytest.raises(ValueError): adc_metrics(values,[0,1],vref=1.2)


def test_adc_noninteger_invalid_and_reverse_input_rejected():
    from mg.converters import adc_metrics
    for vin,codes in [([0,1],[0,.5]),([0,1],[0,16]),([1,0],[15,0])]:
        with pytest.raises(ValueError): adc_metrics(vin,codes,vref=1.2)


def test_settling_cannot_pass_from_one_lucky_crossing():
    from mg.converters import settling_metrics
    r=settling_metrics([0,1,2,3,4],[0,1,.7,1,1],target=1,tolerance=.05,deadline=2)
    assert r['status']=='FAIL' and r['settling_s']==3
    assert settling_metrics([0,1,2],[0,.5,.7],target=1,tolerance=.05,deadline=2)['status']=='FAIL'


def test_dynamic_transition_intervals_bound_inl_and_dnl_without_fitting():
    from mg.converters import transition_interval_metrics
    r=transition_interval_metrics([(k-.125,k+.125) for k in range(1,16)])
    assert r['status']=='PASS' and r['max_abs_inl_bound_lsb']==.125
    assert r['max_abs_dnl_bound_lsb']==.25
    bad=[(k-.125,k+.125) for k in range(1,16)];bad[7]=(8.6,8.8)
    assert transition_interval_metrics(bad)['status']=='FAIL'
    with pytest.raises(ValueError):transition_interval_metrics(bad[:-1])
