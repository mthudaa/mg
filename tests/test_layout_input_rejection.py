"""Layout preflight must reject inputs the device generator cannot preserve."""
import pytest
from mg.netlist_check import check_netlist
from mg import netlist_check, pdk_profile


def circuit(body, header=''):
    return f'.subckt inv VDD VSS A Y {header}\n{body}\n.ends'


def mos(prefix='XM', extra=''):
    return f'{prefix}1 Y A VSS VSS nfet_03v3 W=1u L=0.5u {extra}'


@pytest.mark.parametrize('text,code', [
    (circuit(mos(extra='nf={N}')), 'PARAM_UNRESOLVED'),
    (circuit(mos(extra='m=scale')), 'PARAM_UNRESOLVED'),
    (circuit(mos(), 'params: width=1u'), 'PARAM_UNSUPPORTED'),
    (circuit(mos()+'\n.param unused=1'), 'PARAM_UNSUPPORTED'),
    (circuit('X1 A Y child')+'\n.subckt child A Y\n.ends', 'MULTIPLE_SUBCKT'),
    (circuit('XM1 Y A VSS VSS nfet_06v0 W=1u L=0.5u'), 'LAYOUT_UNSUPPORTED'),
    (circuit('XC1 Y VSS cap_mim_2f0_m2m3_noshield c_width=5u c_length=5u\nXC2 A VSS cap_mim_2f0_m4m5_noshield c_width=5u c_length=5u'), 'MIM_MIXED_STACKS'),
    (circuit('XC1 Y VSS cap_mim_2f0_m2m3_noshield c_width=5u c_length=5u\nXC2 A VSS cap_mim_1f0_m2m3_noshield c_width=5u c_length=5u'), 'MIM_MIXED_DENSITY'),
    (circuit('XC1 Y VSS cap_mim_2f0_m2m3_noshield c_width=101u c_length=101u'), 'MIM_SIZE'),
    (circuit('XC1 Y VSS cap_mim_2f0_m2m3_noshield c_width=4u c_length=4u'), 'MIM_SIZE'),
    (circuit(mos()+'\nV1 A VSS 1'), 'UNSUPPORTED_ELEMENT'),
])
def test_layout_rejects_before_generation(text, code):
    with pytest.raises(ValueError, match=code):
        netlist_check.validate_layout_netlist(text, pdk_profile.load('gf180mcuD'))


@pytest.mark.parametrize('prefix', ['M', 'XM'])
def test_literal_mos_and_spaced_assignments(prefix):
    text = circuit(mos(prefix).replace('W=1u L=0.5u', 'W = 1u L = 0.5u'))
    result = netlist_check.validate_layout_netlist(text, pdk_profile.load('gf180mcuD'))
    assert result['devices'][0]['params']['w'] == '1u'


def test_simulation_only_model_stays_available_to_static_checker():
    result = check_netlist(circuit('XM1 Y A VSS VSS nfet_06v0 W=1u L=0.5u'), pdk_profile.load('gf180mcuD'))
    assert not any(i['severity'] == 'error' for i in result['issues'])


def test_m2m3_mim_is_accepted_by_the_layout_preflight():
    text = circuit('XC1 Y VSS cap_mim_2f0_m2m3_noshield c_width=5u c_length=5u')
    result = netlist_check.validate_layout_netlist(text, pdk_profile.load('gf180mcuD'))
    assert result['metrics']['layout_supported']
    assert not any(i['code'].startswith('MIM_') for i in result['issues'])


def test_mixed_stacks_still_simulate():
    # simulation has no such restriction: only the layout preflight rejects the mix
    text = circuit('XC1 Y VSS cap_mim_2f0_m2m3_noshield c_width=5u c_length=5u\nXC2 A VSS cap_mim_2f0_m4m5_noshield c_width=5u c_length=5u')
    result = check_netlist(text, pdk_profile.load('gf180mcuD'))
    assert not any(i['severity'] == 'error' for i in result['issues'])
    assert any(i['code'] == 'MIM_MIXED_STACKS' for i in result['issues'])


def test_complexity_warning_is_not_layout_rejection():
    text = circuit('\n'.join(mos().replace('XM1 ', f'XM{i} ') for i in range(13)))
    result = netlist_check.validate_layout_netlist(text, pdk_profile.load('gf180mcuD'))
    assert any(i['code'] == 'ABOVE_TESTED_CEILING' for i in result['issues'])
