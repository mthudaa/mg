"""TinyTapeout routing preset: per-PDK layer lists, Metal5 preflight, GDS scan.

sky130A policy is written in gLayout layer names (glayer met2 = physical met1),
so a TT user typing physical names routes one level too low. These tests pin
the preset and the physical-name reporting that makes the shift visible.
"""
import pytest

from mg import pdk_profile
from mg.router import RouterConfig

TT_SKY = dict(device_connection_layers=['met1', 'met2'], routing_layers=['met2', 'met3', 'met4', 'met5'],
              access_layer='met3', supply_rail_layer='met5')
TT_GF = dict(device_connection_layers=['met1', 'met2'], routing_layers=['met2', 'met3', 'met4'],
             access_layer='met3', supply_rail_layer='met4')


def _policy(cfg):
    return {k: getattr(cfg, k) for k in TT_SKY}


def test_preset_resolution_sky130A_exact_layers():
    prof = pdk_profile.resolve('sky130A')
    cfg = RouterConfig.for_profile(prof, preset='tinytapeout')
    assert _policy(cfg) == TT_SKY
    assert cfg.preset == 'tinytapeout'
    # glayer met5 is PHYSICAL met4: the rails the TT power pins need
    assert prof.physical_layer(cfg.supply_rail_layer) == 'met4'
    assert [prof.physical_layer(g) for g in cfg.routing_layers] == ['met1', 'met2', 'met3', 'met4']


def test_preset_resolution_gf180_metal1_to_metal4_only():
    prof = pdk_profile.resolve('gf180mcuD')
    cfg = RouterConfig.for_profile(prof, preset='tinytapeout')
    assert _policy(cfg) == TT_GF
    assert [prof.physical_metal_name(g) for g in cfg.routing_layers] == ['Metal2', 'Metal3', 'Metal4']
    assert prof.physical_metal_name(cfg.supply_rail_layer) == 'Metal4'


def test_preset_overrides_still_win_and_unknown_preset_refused():
    prof = pdk_profile.resolve('gf180mcuD')
    cfg = RouterConfig.for_profile(prof, preset='tinytapeout', routing_layers=['met2', 'met3'])
    assert cfg.routing_layers == ['met2', 'met3'] and cfg.supply_rail_layer == 'met4'
    with pytest.raises(ValueError, match='unknown routing preset'):
        RouterConfig.for_profile(prof, preset='nope')


@pytest.mark.parametrize('pdk,bad', [
    ('gf180mcuD', {'supply_rail_layer': 'met5'}),
    ('gf180mcuD', {'routing_layers': ['met2', 'met3', 'met4', 'met5']}),
    ('gf180mcuD', {'device_connection_layers': ['met1', 'met2', 'met3', 'met4', 'met5']}),
])
def test_preflight_refuses_metal5_override_gf180(pdk, bad, monkeypatch):
    _refuses(pdk, bad)


def test_preflight_sky130A_physical_met5_is_unreachable_by_glayer():
    # glayer met6 does not exist; every legal glayer maps to physical <= met4
    prof = pdk_profile.resolve('sky130A')
    cfg = RouterConfig.for_profile(prof, preset='tinytapeout')
    from mg.routing_policy import preset_violations
    assert preset_violations(prof, cfg.layer_policy()) == []
    assert {prof.physical_layer(g) for g in ['met1', 'met2', 'met3', 'met4', 'met5']} \
        == {'li1', 'met1', 'met2', 'met3', 'met4'}


def test_preflight_refuses_sky130A_override_that_names_physical_met5(monkeypatch):
    """A profile whose map reaches physical met5 must be refused (synthetic)."""
    from mg.routing_policy import preset_violations
    prof = pdk_profile.resolve('sky130A')
    policy = {'routing_layers': ['met2', 'met3', 'met4', 'met5'], 'supply_rail_layer': 'met5',
              'device_connection_layers': ['met1', 'met2'], 'access_layer': 'met3'}

    class Shifted:      # same profile, one glayer shifted onto physical met5
        forbidden_metal5 = staticmethod(prof.forbidden_metal5)
        physical_layer = staticmethod(lambda g: 'met5' if g == 'met5' else prof.physical_layer(g))
        physical_metal_name = staticmethod(lambda g: 'met5' if g == 'met5' else prof.physical_metal_name(g))
    bad = preset_violations(Shifted, policy)
    assert bad and 'met5' in bad[0]


def _refuses(pdk, override):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import resolve_router_config
    with pytest.raises(UsageError, match='Metal5|met5'):
        resolve_router_config({'pdk': pdk, 'router': {'preset': 'tinytapeout', **override}})


def test_resolve_router_config_accepts_string_and_object_forms():
    from mg.agent.handlers import resolve_router_config
    a = resolve_router_config({'pdk': 'sky130A', 'router': 'tinytapeout'})
    b = resolve_router_config({'pdk': 'sky130A', 'router': {'preset': 'tinytapeout'}})
    assert a == b
    for k, v in TT_SKY.items():
        assert a[k] == v
    assert a['preset'] == 'tinytapeout'
    g = resolve_router_config({'pdk': 'gf180mcuD', 'router': 'tinytapeout'})
    for k, v in TT_GF.items():
        assert g[k] == v


def test_no_preset_defaults_unchanged():
    from mg.agent.handlers import resolve_router_config
    g = resolve_router_config({'pdk': 'gf180mcuD'})
    assert g['routing_layers'] == ['met2', 'met3', 'met4', 'met5'] and g['supply_rail_layer'] == 'met5'
    assert 'preset' not in g
    s = resolve_router_config({'pdk': 'sky130A'})
    for k, v in TT_SKY.items():
        assert s[k] == v                       # sky130A's own default, written out
    assert 'preset' not in s
    assert 'preset' not in RouterConfig().layer_policy()
    assert RouterConfig().preset is None


def test_unknown_router_string_is_a_usage_error():
    from mg.agent.cli import UsageError
    from mg.agent.handlers import resolve_router_config
    with pytest.raises(UsageError, match='unknown routing preset'):
        resolve_router_config({'pdk': 'sky130A', 'router': 'wide-open'})


def _gds(tmp_path, shapes, name='x.gds'):
    import gdstk
    lib = gdstk.Library()
    top = lib.new_cell('TOP')
    sub = lib.new_cell('SUB')
    for (layer, dt), box in shapes.items():
        (sub if layer in (72, 81) else top).add(gdstk.rectangle(box[:2], box[2:], layer=layer, datatype=dt))
    top.add(gdstk.Reference(sub))
    p = tmp_path / name
    lib.write_gds(str(p))
    return p


def test_gds_scan_sky130A_72_20(tmp_path):
    from mg.routing_policy import scan_forbidden_metal
    prof = pdk_profile.resolve('sky130A')
    clean = _gds(tmp_path, {(71, 20): (0, 0, 5, 1.2)}, 'clean.gds')
    r = scan_forbidden_metal(clean, prof)
    assert r['shapes'] == 0 and r['bboxes'] == []
    dirty = _gds(tmp_path, {(71, 20): (0, 0, 5, 1.2), (72, 20): (1, 2, 4, 6)}, 'dirty.gds')
    r = scan_forbidden_metal(dirty, prof)
    assert r['shapes'] == 1 and r['bboxes'][0] == [1.0, 2.0, 4.0, 6.0]
    assert r['by_datatype'] == {'20': 1} and r['gds_layer'] == 72
    # any datatype counts: a 72/16 pin shape on Metal5 is forbidden geometry
    pin = _gds(tmp_path, {(72, 16): (0, 0, 1, 1)}, 'pin.gds')
    r = scan_forbidden_metal(pin, prof)
    assert r['shapes'] == 1 and r['by_datatype'] == {'16': 1}


def test_gds_scan_gf180_metal5_81_0(tmp_path):
    from mg.routing_policy import scan_forbidden_metal
    prof = pdk_profile.resolve('gf180mcuD')
    assert scan_forbidden_metal(_gds(tmp_path, {(46, 0): (0, 0, 5, 1)}, 'm4.gds'), prof)['shapes'] == 0
    r = scan_forbidden_metal(_gds(tmp_path, {(81, 0): (0, 0, 7, 3), (46, 0): (0, 0, 5, 1)}, 'm5.gds'), prof)
    assert r['shapes'] == 1 and r['bboxes'] == [[0.0, 0.0, 7.0, 3.0]] and r['layer'] == 'Metal5'
    r = scan_forbidden_metal(_gds(tmp_path, {(81, 4): (0, 0, 2, 2)}, 'm5_dummy.gds'), prof)
    assert r['shapes'] == 1 and r['by_datatype'] == {'4': 1}


def test_gds_scan_counts_per_datatype_and_ignores_labels(tmp_path):
    import gdstk
    from mg.routing_policy import scan_forbidden_metal
    prof = pdk_profile.resolve('gf180mcuD')
    lib = gdstk.Library()
    top = lib.new_cell('TOP')
    for dt in (0, 0, 4, 10):
        top.add(gdstk.rectangle((0, 0), (1, 1), layer=81, datatype=dt))
    top.add(gdstk.Label('VDD', (0, 0), layer=81, texttype=10))
    p = tmp_path / 'multi.gds'
    lib.write_gds(str(p))
    r = scan_forbidden_metal(p, prof)
    assert r['shapes'] == 4 and r['by_datatype'] == {'0': 2, '4': 1, '10': 1}


def test_gds_scan_reports_a_few_bboxes_only(tmp_path):
    from mg.routing_policy import scan_forbidden_metal
    prof = pdk_profile.resolve('sky130A')
    boxes = {(72, 20): (0, 0, 1, 1)}
    import gdstk
    lib = gdstk.Library()
    top = lib.new_cell('TOP')
    for i in range(9):
        top.add(gdstk.rectangle((3 * i, 0), (3 * i + 1, 1), layer=72, datatype=20))
    p = tmp_path / 'many.gds'
    lib.write_gds(str(p))
    r = scan_forbidden_metal(p, prof)
    assert r['shapes'] == 9 and len(r['bboxes']) == 5


def test_physical_policy_reporting_makes_the_glayer_shift_visible():
    from mg.routing_policy import physical_policy
    sky = pdk_profile.resolve('sky130A')
    out = physical_policy(sky, RouterConfig.for_profile(sky, preset='tinytapeout').layer_policy())
    assert out['routing_layers_physical'] == ['met1', 'met2', 'met3', 'met4']
    assert out['supply_rail_layer_physical'] == 'met4'
    assert out['access_layer_physical'] == 'met2'
    assert out['device_connection_layers_physical'] == ['li1', 'met1']
    gf = pdk_profile.resolve('gf180mcuD')
    out = physical_policy(gf, RouterConfig().layer_policy())
    assert out['routing_layers_physical'] == ['Metal2', 'Metal3', 'Metal4', 'Metal5']
    assert out['supply_rail_layer_physical'] == 'Metal5'


def test_postcheck_issue_and_pass_metrics(tmp_path):
    from mg.agent.envelope import Result
    from mg.agent.handlers.layout import apply_metal5_check
    prof = pdk_profile.resolve('sky130A')
    ok = Result(tool='layout.generate', status='PASS', summary='x')
    apply_metal5_check(ok, prof, _gds(tmp_path, {(71, 20): (0, 0, 5, 1.2)}, 'ok.gds'))
    assert ok.status == 'PASS' and ok.metrics['metal5_shapes'] == 0
    bad = Result(tool='layout.generate', status='PASS', summary='x')
    apply_metal5_check(bad, prof, _gds(tmp_path, {(72, 20): (0, 0, 5, 1.2)}, 'bad.gds'))
    assert bad.status == 'FAIL' and bad.metrics['metal5_shapes'] == 1
    nondraw = Result(tool='layout.generate', status='PASS', summary='x')
    apply_metal5_check(nondraw, prof, _gds(tmp_path, {(72, 16): (0, 0, 5, 1.2)}, 'nd.gds'))
    assert nondraw.status == 'FAIL' and nondraw.metrics['metal5_check']['by_datatype'] == {'16': 1}
    assert [i['code'] for i in bad.issues] == ['NO_METAL5'] and bad.issues[0]['severity'] == 'error'


def test_registry_documents_preset_and_flag():
    from mg.agent import registry
    for tid in ('layout.generate', 'layout.optimize', 'flow.run'):
        schema = registry.get(tid).schema['properties']
        assert 'tinytapeout' in schema['router']['description']
        assert 'string' in schema['router']['type']
        assert schema['forbid_metal5']['type'] == 'boolean'


@pytest.mark.parametrize('tool_id', ['layout.generate', 'flow.run'])
def test_execute_refuses_before_any_run_dir(tool_id, tmp_path, monkeypatch):
    """The refusal is a USAGE envelope from execute(): no job, no run directory."""
    from mg.agent import cli, registry
    monkeypatch.setenv('MG_OUT', str(tmp_path))
    r = cli.execute(registry.get(tool_id), {
        'netlist': 'tests/netlists/ota_5t.spice', 'pdk': 'gf180mcuD',
        'router': {'preset': 'tinytapeout', 'supply_rail_layer': 'met5'}})
    assert r.status == 'NOT RUN' and r.error['code'] == 'USAGE'
    assert not list(tmp_path.rglob('*.json'))
