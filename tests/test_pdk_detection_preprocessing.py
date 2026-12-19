"""PDK detection must not place large extracted networks as a side effect."""
import pytest

from mg import pdk_profile, spice_parser


@pytest.mark.parametrize('model,requested,expected', [
    ('sky130_fd_pr__nfet_01v8', 'sky130A', 'sky130A'),
    ('nfet_03v3', 'gf180mcuD', 'gf180mcuD'),
])
def test_family_detection_does_not_invoke_placement(monkeypatch, model, requested, expected):
    def misplaced(_):
        raise AssertionError('PDK detection attempted layout placement')
    monkeypatch.setattr(spice_parser, '_assign_initial_placement', misplaced)
    text = f'.subckt extracted vdd vss out\nM1 out vdd vss vss {model} W=1 L=1\n'
    text += ''.join(f'R{i} out n{i} 1\nC{i} n{i} vss 1f\n' for i in range(1000))
    text += '.ends\n'
    assert pdk_profile.for_netlist(text, requested).name == expected


def test_detection_still_rejects_other_family(monkeypatch):
    monkeypatch.setattr(spice_parser, '_assign_initial_placement', lambda _: pytest.fail('placement called'))
    with pytest.raises(pdk_profile.ProfileError, match='belong to'):
        pdk_profile.for_netlist('.subckt a d g s b\nM1 d g s b nfet_03v3 W=1 L=1\n.ends', 'sky130A')


def test_parser_default_keeps_initial_placement():
    parsed = spice_parser.parse_netlist_with_pdk('.subckt a d g s b\nM1 d g s b nfet_03v3 W=1 L=1\n.ends')
    device = next(c for c in parsed['components'] if c['type'] == 'device')
    assert 'position' in device


@pytest.mark.parametrize('directive', ['.include sky130.lib.spice', '.lib sky130.lib.spice tt'])
def test_explicit_library_precedence_preserved(directive):
    text = f'{directive}\n.subckt a d g s b\nM1 d g s b nfet_03v3 W=1 L=1\n.ends'
    assert pdk_profile.for_netlist(text, 'sky130A').name == 'sky130A'
    with pytest.raises(pdk_profile.ProfileError, match='belong to'):
        pdk_profile.for_netlist(text, 'gf180mcuD')


def test_metadata_only_mode_preserves_mixed_model_detection():
    text = ('.subckt a d g s b\nM1 d g s b sky130_fd_pr__nfet_01v8 W=1 L=1\n'
            'M2 d g s b nfet_03v3 W=1 L=1\n.ends')
    original = spice_parser.parse_netlist_with_pdk(text)
    metadata_only = spice_parser.parse_netlist_with_pdk(text, assign_placement=False)
    assert original['metadata'] == metadata_only['metadata']
    with pytest.raises(pdk_profile.ProfileError, match='belong to'):
        pdk_profile.for_netlist(text, 'gf180mcuD')
