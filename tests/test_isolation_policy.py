"""Isolation is an explicit circuit policy, independent of placement retries."""
from types import SimpleNamespace

import pytest

from mg.design_context import DesignContext, Device, MatchingGroup
from mg.placement_engine import PlacementConfig


def test_default_and_ordinary_compatibility():
    from mg.isolation_policy import resolve_isolation
    assert resolve_isolation().mode == 'auto'
    assert resolve_isolation().macro.guardring == 'ordinary'
    assert resolve_isolation('auto').macro.guardring == 'ordinary'
    assert resolve_isolation(macro_config={'guardring': 'ordinary'}).mode == 'auto'
    assert resolve_isolation(macro_config={'enabled': False}).mode == 'auto'


def test_conflicting_explicit_choices_are_rejected():
    from mg.isolation_policy import resolve_isolation
    with pytest.raises(ValueError, match='conflict'):
        resolve_isolation('auto', {'guardring': 'dnwell'})
    with pytest.raises(ValueError, match='conflict'):
        resolve_isolation('auto', placement_config=PlacementConfig(with_dnwell=True))
    with pytest.raises(ValueError, match='conflict'):
        resolve_isolation('dnwell', placement_config=PlacementConfig(with_dnwell=False))
    with pytest.raises(ValueError, match='isolation'):
        resolve_isolation('none')


def test_resolver_preserves_caller_objects_and_infers_legacy_flags():
    from mg.isolation_policy import resolve_isolation
    macro = {'pins': {'out': {'edge': 'E'}}}
    pcfg = PlacementConfig()
    result = resolve_isolation('auto', macro, pcfg)
    assert macro == {'pins': {'out': {'edge': 'E'}}}
    assert not pcfg.with_dnwell
    assert result.macro.guardring == 'ordinary'
    assert resolve_isolation(placement_config=PlacementConfig(with_dnwell=False)).mode == 'auto'


def test_device_policy_keeps_intrinsic_requirements_separate_from_matching():
    from mg.isolation_policy import prepare_device_isolation
    ctx = DesignContext()
    for name, body in [('XM1', 'vb'), ('XM2', 'vss'), ('XM3', 'vss')]:
        dev = Device(name, 'nfet_03v3', 'nmos', terminals={'body': body},
                     needs_dnwell=body == 'vb')
        ctx.devices[name] = dev
    ctx.matching_groups['pair'] = MatchingGroup('pair', 'diff_pair', ['XM1', 'XM2'])
    cfg = PlacementConfig()
    cfg.isolation_mode = 'auto'
    prepare_device_isolation(ctx, cfg)
    assert cfg.resolved_dnwell_devices == {'XM1', 'XM2'}
    assert cfg.isolation_reasons['XM2'] == 'matching group pair'
    assert not ctx.devices['XM2'].needs_dnwell
    cfg.isolation_mode = 'dnwell'
    prepare_device_isolation(ctx, cfg)
    assert cfg.resolved_dnwell_devices == {'XM1', 'XM2', 'XM3'}


def test_registry_exposes_isolation_on_both_surfaces():
    from mg.agent.registry import get, mcp_tools
    expected = ['dnwell', 'unified_dnwell', 'auto']
    mcp_by_name = {tool['name']: tool['inputSchema'] for tool in mcp_tools()}
    for name in ('layout.generate', 'layout.plan', 'layout.optimize', 'flow.run'):
        assert get(name).schema['properties']['isolation']['enum'] == expected
        assert mcp_by_name[name.replace('.', '_')]['properties']['isolation']['enum'] == expected


def test_unified_isolation_accepts_legacy_dnwell_guardring():
    from mg.isolation_policy import resolve_isolation

    result = resolve_isolation('unified_dnwell', {'guardring': 'dnwell'})
    assert result.mode == 'unified_dnwell'
    assert result.macro.guardring == 'dnwell'
    with pytest.raises(ValueError, match='conflict'):
        resolve_isolation('unified_dnwell', {'guardring': 'ordinary'})


def test_intrinsic_device_requirement_is_preserved_in_auto_mode():
    from mg.isolation_policy import prepare_device_isolation
    ctx = DesignContext()
    ctx.devices['a'] = Device('a', 'nfet_03v3', 'nmos', terminals={'body': 'vss'}, needs_dnwell=True)
    cfg = PlacementConfig()
    prepare_device_isolation(ctx, cfg)
    assert cfg.resolved_dnwell_devices == {'a'}


def test_legacy_deepwell_request_rejected_for_sky130_before_layout():
    from mg.pipeline import spice_to_gds_ctx
    source = '.subckt a d g s b\nXM1 d g s b sky130_fd_pr__nfet_01v8 W=2u L=1u\n.ends\n'
    with pytest.raises(ValueError, match='qualified only for gf180mcuD'):
        spice_to_gds_ctx(source, pdk='sky130A', placement_config=PlacementConfig(with_dnwell=True))


@pytest.mark.parametrize('mode,has_dnwell', [('auto', False), ('dnwell', True)])
def test_inverter_actual_geometry_matches_policy(mode, has_dnwell):
    from pathlib import Path
    from mg.pipeline import spice_to_gds_ctx
    from glayout import gf180
    source = (Path(__file__).parent / 'netlists/inverter.spice').read_text()
    result = spice_to_gds_ctx(source, verbosity=0, isolation=mode)
    assert bool(result['component'].get_polygons(by_spec=True).get(gf180.get_glayer('dnwell'))) == has_dnwell
    assert result['isolation']['contains_dnwell'] == has_dnwell
    assert result['isolation']['effective'] == ('dnwell' if has_dnwell else 'substrate')
    assert result['verification']['clean']


def test_auto_preserves_required_body_bias_and_caller_configuration():
    from pathlib import Path
    from mg.pipeline import spice_to_gds_ctx
    source = (Path(__file__).parent / 'netlists/ota_bb.spice').read_text()
    cfg = PlacementConfig()
    result = spice_to_gds_ctx(source, verbosity=0, isolation='auto', placement_config=cfg)
    assert result['isolation']['effective'] == 'selective'
    assert result['isolation']['contains_dnwell']
    assert result['context'].devices['XM1'].terminals['body'] == 'vbb'
    assert cfg.isolation_mode is None and cfg.resolved_dnwell_devices is None


def test_flow_forwards_isolation(monkeypatch):
    from mg.agent.handlers import flow
    from mg.agent.envelope import Result
    calls = {}
    def call(tool, args, ctx, sub):
        calls[tool] = args
        return Result(tool=tool).set('PASS', 'fixture')
    monkeypatch.setattr(flow, '_call', call)
    flow.run({'netlist': 'fixture.spice', 'isolation': 'auto'}, object())
    assert calls['layout.generate']['isolation'] == 'auto'


def test_matching_propagation_is_transitive_and_rejects_unknown_overrides():
    from mg.isolation_policy import prepare_device_isolation
    ctx = DesignContext()
    for name, body in [('a', 'vb'), ('b', 'vss'), ('c', 'vss')]:
        ctx.devices[name] = Device(name, 'nfet_03v3', 'nmos', terminals={'body': body})
    ctx.matching_groups['bc'] = MatchingGroup('bc', 'generic', ['b', 'c'])
    ctx.matching_groups['ab'] = MatchingGroup('ab', 'generic', ['a', 'b'])
    cfg = PlacementConfig()
    prepare_device_isolation(ctx, cfg)
    assert cfg.resolved_dnwell_devices == {'a', 'b', 'c'}
    with pytest.raises(ValueError, match='not an NMOS'):
        prepare_device_isolation(ctx, PlacementConfig(dnwell_devices=['typo']))


@pytest.mark.parametrize('value', [False, [], 'ordinary'])
def test_invalid_macro_object_is_not_silently_defaulted(value):
    from mg.isolation_policy import resolve_isolation
    with pytest.raises(ValueError, match='object'):
        resolve_isolation(macro_config=value)


def test_explicit_substrate_supply_overrides_name_based_ground_aliases():
    from mg.isolation_policy import prepare_device_isolation
    ctx = DesignContext()
    ctx.ground_nets.update({'vss', 'substrate'})
    ctx.devices['M1'] = Device('M1', 'nfet_03v3', 'nmos', terminals={'body': 'vss'})
    ctx.devices['M2'] = Device('M2', 'nfet_03v3', 'nmos', terminals={'body': 'substrate'})
    cfg = PlacementConfig()
    cfg.substrate_ground = 'substrate'
    prepare_device_isolation(ctx, cfg)
    assert cfg.resolved_dnwell_devices == {'M1'}
