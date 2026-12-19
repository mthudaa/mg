"""Fixed template pins / project stripes: manifest, DEF import, preservation XOR,
TinyTapeout power-pin rule, registry. Fast; no layout run."""
import json

import gdstk
import pytest

from mg import fixed_geometry as fg
from mg import pdk_profile

SKY = pdk_profile.resolve('sky130A')
GF = pdk_profile.resolve('gf180mcuD')


def _entry(**kw):
    base = dict({'class': 'project_stripe', 'name': 'VPWR', 'layer': 'met4', 'rect': [10, 0, 11.6, 100], 'net': 'VDD'})
    base.update(kw)
    return base


def _gds(tmp_path, shapes, layer=(71, 20)):
    lib = gdstk.Library(unit=1e-6, precision=1e-9)
    cell = lib.new_cell('top')
    for (x0, y0, x1, y1), lay in shapes:
        cell.add(gdstk.rectangle((x0, y0), (x1, y1), layer=(lay or layer)[0], datatype=(lay or layer)[1]))
    path = tmp_path / 'f.gds'
    lib.write_gds(str(path))
    return path


def _manifest(*entries, **top):
    return fg.normalize({'entries': list(entries), **top}, SKY)


# ── manifest ───────────────────────────────────────────────────────────

def test_both_classes_parse_and_resolve_layers():
    m = _manifest(_entry(), _entry(**{'class': 'template_pin', 'name': 'ua0', 'net': 'ua0',
                                        'rect': [30, 0, 30.6, 5]}))
    assert [e['class'] for e in m['entries']] == ['project_stripe', 'template_pin']
    assert m['schema'] == 'mg.fixed/1' and m['pdk'] == 'sky130A'
    lay = m['entries'][0]['layer']
    assert lay['gds'] == [71, 20] and lay['name'] == 'met4'
    assert lay['glayer'] == 'met5'          # physical met4 is gLayout met5 on sky130A


def test_layer_by_gds_pair_and_gf180_names():
    m = fg.normalize({'entries': [_entry(layer=[71, 20])]}, SKY)
    assert m['entries'][0]['layer']['name'] == 'met4'
    g = fg.normalize({'entries': [_entry(layer='Metal4')]}, GF)
    assert g['entries'][0]['layer']['gds'] == [46, 0] and g['entries'][0]['layer']['glayer'] == 'met4'
    assert fg.normalize({'entries': [_entry(layer='met4')]}, GF)['entries'][0]['layer']['name'] == 'Metal4'


@pytest.mark.parametrize('bad,match', [
    (_entry(**{'class': 'wire'}), 'class must be'),
    (_entry(layer='met9'), 'unknown layer'),
    (_entry(rect=[1, 0, 1, 5]), 'x1 > x0'),
    (_entry(rect=[10.003, 0, 11.6, 100]), 'off the'),
    (_entry(name=''), 'name must be'),
    (_entry(bogus=1), 'unknown keys'),
])
def test_bad_entries_are_refused(bad, match):
    with pytest.raises(fg.FixedGeometryError, match=match):
        fg.normalize({'entries': [bad]}, SKY)


def test_duplicate_names_wrong_schema_and_foreign_pdk_refused():
    with pytest.raises(fg.FixedGeometryError, match='duplicate'):
        fg.normalize({'entries': [_entry(), _entry()]}, SKY)
    with pytest.raises(fg.FixedGeometryError, match='schema'):
        fg.normalize({'schema': 'mg.fixed/9', 'entries': [_entry()]}, SKY)
    with pytest.raises(fg.FixedGeometryError, match='never mix PDKs'):
        fg.normalize({'pdk': 'gf180mcuD', 'entries': [_entry()]}, SKY)
    with pytest.raises(fg.FixedGeometryError, match='nonempty entries'):
        fg.normalize({'entries': []}, SKY)


def test_manifest_from_json_text_list_and_file(tmp_path):
    text = json.dumps([_entry()])
    assert fg.normalize(text, SKY)['entries'][0]['name'] == 'VPWR'
    p = tmp_path / 'm.json'
    p.write_text(json.dumps({'entries': [_entry()]}))
    assert fg.normalize(str(p), SKY)['entries'][0]['rect'] == [10.0, 0.0, 11.6, 100.0]


def test_pull_takes_manifest_out_of_macro_config():
    cfg, fixed = fg.pull({'enabled': False, 'fixed_geometry': {'entries': [_entry()]}})
    assert cfg == {'enabled': False} and fixed['entries']
    assert fg.pull(None) == (None, None)
    with pytest.raises(fg.FixedGeometryError, match='both'):
        fg.pull({'fixed_geometry': {'entries': []}}, {'entries': []})


# ── DEF PINS import ────────────────────────────────────────────────────

DEF = """VERSION 5.8 ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( 0 0 ) ( 161000 225760 ) ;
PINS 3 ;
 - ua[0] + NET ua[0] + DIRECTION INOUT + USE SIGNAL
   + LAYER met4 ( -300 0 ) ( 300 1000 )
   + PLACED ( 118080 0 ) N ;
 - VAPWR + NET VAPWR + DIRECTION INOUT + USE POWER
   + LAYER met4 ( -900 0 ) ( 900 225760 )
   + FIXED ( 5000 0 ) N ;
 - ua[1] + NET ua[1] + DIRECTION INOUT + USE SIGNAL
   + LAYER met4 ( 0 -300 ) ( 1000 300 )
   + PLACED ( 20000 30000 ) W ;
END PINS
END DESIGN
"""


def test_def_pins_import(tmp_path):
    p = tmp_path / 't.def'
    p.write_text(DEF)
    pins = fg.parse_def_pins(DEF)
    by = {x['name']: x for x in pins}
    assert by['ua[0]']['rect'] == [117.78, 0.0, 118.38, 1.0]
    assert by['VAPWR']['rect'] == [4.1, 0.0, 5.9, 225.76] and by['VAPWR']['use'] == 'POWER'
    # W orientation turns (x, y) into (-y, x): the pin lies vertical
    assert by['ua[1]']['rect'] == [19.7, 30.0, 20.3, 31.0]
    m = fg.manifest_from_def(p, SKY, project_stripes=[_entry(name='stripe0', rect=[50, 0, 51.6, 225.76])])
    classes = {e['name']: e['class'] for e in m['entries']}
    assert classes == {'ua[0]': 'template_pin', 'VAPWR': 'template_pin', 'ua[1]': 'template_pin',
                       'stripe0': 'project_stripe'}
    assert [e for e in m['entries'] if e['name'] == 'VAPWR'][0]['supply'] is True


def test_def_without_pins_or_placement_is_refused():
    with pytest.raises(fg.FixedGeometryError, match='no PINS'):
        fg.parse_def_pins('UNITS DISTANCE MICRONS 1000 ;\nEND DESIGN\n')
    with pytest.raises(fg.FixedGeometryError, match='no placement'):
        fg.parse_def_pins('PINS 1 ;\n - a + NET a + LAYER met4 ( 0 0 ) ( 1 1 ) ;\nEND PINS\n')


def test_manifest_from_reference_gds(tmp_path):
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None), ([30, 0, 31.6, 100], None), ([200, 0, 201, 5], None)])
    m = fg.manifest_from_gds(path, SKY, layer='met4', region=[0, -1, 100, 101], net='VDD')
    assert [e['rect'] for e in m['entries']] == [[10.0, 0.0, 11.6, 100.0], [30.0, 0.0, 31.6, 100.0]]
    assert fg.evaluate(m, path)['status'] == 'PASS'      # a manifest built from a GDS matches it
    with pytest.raises(fg.FixedGeometryError, match='no met4'):
        fg.manifest_from_gds(path, SKY, layer='met4', region=[500, 0, 600, 10])


# ── preservation ───────────────────────────────────────────────────────

def _two(**kw):
    return _manifest(_entry(), _entry(name='VGND', rect=[30, 0, 31.6, 100], net='VSS'),
                     _entry(**{'class': 'template_pin', 'name': 'ua0', 'net': 'ua0', 'rect': [50, 0, 50.6, 5]}),
                     **kw)


def test_identical_geometry_passes_with_per_class_counts(tmp_path):
    m = _two()
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)])
    res = fg.evaluate(m, path)
    assert res['status'] == 'PASS' and not res['issues']
    assert res['fixed_geometry'] == {'template_pin': 1, 'project_stripe': 2}


def test_stripe_moved_by_a_tenth_fails_naming_the_class(tmp_path):
    m = _two()
    path = _gds(tmp_path, [([10.1, 0, 11.7, 100], None), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)])
    res = fg.evaluate(m, path)
    assert res['status'] == 'FAIL'
    [issue] = res['issues']
    assert issue['code'] == 'FIXED_GEOMETRY_CHANGED' and issue['classes'] == ['project_stripe']
    assert 'project_stripe VPWR' in issue['message'] and issue['counts']['project_stripe']['ok'] == 1
    assert res['changed'][0]['missing_um2'] == pytest.approx(10.0, abs=0.01)   # 0.1 x 100
    assert res['changed'][0]['extra_um2'] == pytest.approx(10.0, abs=0.01)
    assert issue['bboxes']


def test_template_pin_moved_names_template_pin(tmp_path):
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None), ([30, 0, 31.6, 100], None), ([50.1, 0, 50.7, 5], None)])
    res = fg.evaluate(_two(), path)
    assert res['issues'][0]['classes'] == ['template_pin']


def test_missing_shrunk_wrong_layer_and_widened_shapes_fail(tmp_path):
    m = _two()
    for shapes in (
            [([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)],                                     # stripe missing
            [([10, 0, 11.6, 99], None), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)],          # shrunk
            [([10, 0, 11.6, 100], (70, 20)), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)],     # wrong layer
            [([10, 0, 11.8, 100], None), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)]):        # widened
        assert fg.evaluate(m, _gds(tmp_path, shapes))['status'] == 'FAIL'


def test_attached_routing_allowed_only_when_declared(tmp_path):
    shapes = [([10, 0, 11.6, 100], None), ([11.6, 40, 20, 41], None)]      # a trace joining the stripe
    strict = _manifest(_entry())
    assert fg.evaluate(strict, _gds(tmp_path, shapes))['status'] == 'FAIL'
    loose = _manifest(_entry(allow_attach=True))
    assert fg.evaluate(loose, _gds(tmp_path, shapes))['status'] == 'PASS'


def test_neighbouring_fixed_shapes_are_not_each_others_extra(tmp_path):
    m = _manifest(_entry(rect=[10, 0, 11.6, 100]), _entry(name='B', rect=[11.6, 0, 13, 100]))
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None), ([11.6, 0, 13, 100], None)])
    assert fg.evaluate(m, path)['status'] == 'PASS'


# ── TinyTapeout power-pin rule ─────────────────────────────────────────

def test_tt_power_pin_rule_cases(tmp_path):
    ok = _manifest(_entry(rect=[10, 0, 11.6, 100]), span_y=[0, 100])
    assert fg.tt_power_violations(ok) == []

    def bad(**kw):
        return fg.tt_power_violations(_manifest(_entry(**kw), span_y=[0, 100]))

    assert 'physical met4' in bad(layer='met3')[0]['reasons'][0]
    assert 'physical met4' in bad(layer='met2')[0]['reasons'][0]
    assert any('not vertical' in r for r in bad(rect=[10, 0, 110, 1.6])[0]['reasons'])
    assert any('1.2' in r for r in bad(rect=[10, 0, 11, 100])[0]['reasons'])
    assert any('declared margins' in r for r in bad(rect=[10, 5, 11.6, 100])[0]['reasons'])
    assert any('declared margins' in r for r in bad(rect=[10, 0, 11.6, 90])[0]['reasons'])
    assert fg.tt_power_violations(_manifest(_entry(layer='met3', net='sig'), span_y=[0, 100])) == []   # not a supply
    assert fg.tt_power_violations(_manifest(_entry(layer='met3', net='sig', supply=True))) != []        # declared supply
    # a template pin that carries a supply is held to the same rule
    pin = _entry(**{'class': 'template_pin', 'rect': [10, 0, 10.8, 100]})
    assert fg.tt_power_violations(_manifest(pin))[0]['class'] == 'template_pin'


def test_tt_rule_only_evaluated_when_requested(tmp_path):
    m = _manifest(_entry(layer='met3', rect=[10, 0, 11, 100]))
    path = _gds(tmp_path, [([10, 0, 11, 100], (70, 20))])
    assert fg.evaluate(m, path)['status'] == 'PASS'
    res = fg.evaluate(m, path, tt=True)
    assert res['status'] == 'FAIL' and res['issues'][0]['code'] == 'TT_POWER_PIN'


def test_gf180_metal4_supply_passes_tt_rule():
    m = fg.normalize({'entries': [_entry(layer='Metal4', rect=[10, 0, 11.6, 100])], 'span_y': [0, 100]}, GF)
    assert fg.tt_power_violations(m) == []
    m = fg.normalize({'entries': [_entry(layer='Metal3', rect=[10, 0, 11.6, 100])]}, GF)
    assert fg.tt_power_violations(m)


# ── registry / handler glue ────────────────────────────────────────────

def test_registry_carries_fixed_geometry_on_three_tools():
    from mg.agent import registry
    for tid in ('layout.generate', 'flow.run', 'macro.harden'):
        props = registry.get(tid).schema['properties']
        assert 'fixed_geometry' in props and 'tt_power_pins' in props, tid
    assert 'fixed_geometry' not in registry.get('layout.optimize').schema['properties']


@pytest.mark.parametrize('tool_id', ['layout.generate', 'flow.run'])
def test_bad_manifest_is_a_usage_error_before_any_run(tool_id, tmp_path, monkeypatch):
    from mg.agent import cli, registry
    monkeypatch.setenv('MG_OUT', str(tmp_path))
    r = cli.execute(registry.get(tool_id), {'netlist': 'tests/netlists/sky130/ota_5t.spice', 'pdk': 'sky130A',
                                            'fixed_geometry': {'entries': [_entry(layer='met9')]}})
    assert r.status == 'NOT RUN' and r.error['code'] == 'USAGE' and 'unknown layer' in r.error['message']
    assert not list(tmp_path.rglob('*.json'))


def test_flow_rejects_fixed_geometry_with_placement_optimization(tmp_path, monkeypatch):
    from mg.agent import cli, registry
    monkeypatch.setenv('MG_OUT', str(tmp_path))
    r = cli.execute(registry.get('flow.run'), {
        'netlist': 'tests/netlists/ota_5t.spice', 'pdk': 'gf180mcuD', 'recipe': 'none',
        'fixed_geometry': {'entries': [_entry(layer='Metal4')]},
        'placement_optimization': {'objective': 'area'}}, inline=True)
    assert r.status in ('NOT RUN', 'FAIL') and 'placement optimization' in json.dumps(r.to_dict())


def test_apply_fixed_check_records_counts_and_fails(tmp_path):
    from mg.agent.envelope import Result
    from mg.agent.handlers.layout import apply_fixed_check
    m = _two()
    ok = Result(tool='layout.generate', status='PASS', summary='x')
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)])
    apply_fixed_check(ok, fg.evaluate(m, path))
    assert ok.status == 'PASS' and ok.metrics['fixed_geometry'] == {'template_pin': 1, 'project_stripe': 2}
    bad = Result(tool='layout.generate', status='PASS', summary='x')
    path = _gds(tmp_path, [([10.1, 0, 11.7, 100], None), ([30, 0, 31.6, 100], None), ([50, 0, 50.6, 5], None)])
    apply_fixed_check(bad, fg.evaluate(m, path))
    assert bad.status == 'FAIL' and 'FIXED_GEOMETRY_CHANGED' in [i['code'] for i in bad.issues]
    assert 'FIXED_GEOMETRY_CHANGED' in bad.summary


# ── router / pipeline glue ─────────────────────────────────────────────

class _Rules:
    metals = ['met1', 'met2', 'met3', 'met4', 'met5']


class _Ctx:
    def __init__(self, obstacles=(), nets=('VDD', 'VSS')):
        self.rules = _Rules()
        self.obstacles = list(obstacles)
        self.nets = {n: object() for n in nets}

    def add_obstacle(self, o):
        self.obstacles.append(o)


def test_register_obstacles_net_owned_with_frame_offset():
    from mg.design_context import BoundingBox, Obstacle
    ctx = _Ctx()
    m = _manifest(_entry(), _entry(name='blk', rect=[30, 0, 31.6, 50], net=None))
    assert fg.register_obstacles(ctx, m, (2.0, 3.0)) == 2
    a, b = ctx.obstacles
    assert (a.layer, a.net, a.kind, a.owner) == ('met5', 'VDD', 'fixed_geometry', 'FIXED_VPWR')   # glayer of physical met4
    assert (a.bbox.xmin, a.bbox.ymin, a.bbox.xmax, a.bbox.ymax) == (12.0, 3.0, 13.6, 103.0)
    assert b.net is None                                                                       # blockage for every net


def test_fixed_shape_overlapping_foreign_metal_is_refused():
    from mg.design_context import BoundingBox, Obstacle
    foreign = Obstacle(layer='met5', bbox=BoundingBox(5, 40, 20, 42), owner='RAIL_VSS', net='VSS')
    with pytest.raises(fg.FixedGeometryError, match='RAIL_VSS'):
        fg.register_obstacles(_Ctx([foreign]), _manifest(_entry()))
    same = Obstacle(layer='met5', bbox=BoundingBox(5, 40, 20, 42), owner='RAIL_VDD', net='VDD')
    assert fg.register_obstacles(_Ctx([same]), _manifest(_entry())) == 1          # same net may touch
    other_layer = Obstacle(layer='met4', bbox=BoundingBox(5, 40, 20, 42), owner='X', net='VSS')
    assert fg.register_obstacles(_Ctx([other_layer]), _manifest(_entry())) == 1


def test_draw_puts_exact_rectangles_on_the_gds_layer(tmp_path):
    import gdsfactory as gf
    top = gf.Component('t')
    m = _two()
    assert fg.draw(top, m) == 3
    top.write_gds(str(tmp_path / 'd.gds'))
    assert fg.evaluate(m, tmp_path / 'd.gds')['status'] == 'PASS'


needs_sky = pytest.mark.skipif(not SKY.installed(), reason='sky130A PDK required')


@needs_sky
def test_sky130_layout_preserves_manifest_and_flags_a_moved_stripe(tmp_path):
    """End to end on the 5T OTA: stripes and pins survive placement, routing,
    sign-off; the same GDS with one stripe moved by 0.1 um fails."""
    from pathlib import Path
    import shutil
    from mg.pipeline import spice_to_gds_with_checks
    from mg.router import RouterConfig
    if not (shutil.which('magic') and shutil.which('netgen')):
        pytest.skip('Magic and netgen required')
    text = (Path(__file__).resolve().parents[1] / 'tests/netlists/sky130/ota_5t.spice').read_text()
    manifest = {'span_y': [-3.2, 36.8], 'entries': [
        _entry(name='s_vdd', rect=[14, -3.2, 15.6, 36.8]),
        _entry(name='s_vss', rect=[-15.6, -3.2, -14, 36.8], net='VSS'),
        _entry(**{'class': 'template_pin', 'name': 'ua0', 'net': 'ua0', 'rect': [-4.4, 37.4, -3.8, 38.4]})]}
    r = spice_to_gds_with_checks(text, pdk='sky130A', outdir=str(tmp_path),
                                 router_config=RouterConfig.for_profile(SKY, preset='tinytapeout'),
                                 fixed_geometry=manifest, write_views=False)
    chk = r['fixed_geometry_check']
    assert chk['status'] == 'PASS' and chk['tt_checked'] and chk['fixed_geometry'] == {'template_pin': 1, 'project_stripe': 2}
    assert r['all_pass']
    assert sorted((n['name'], n['net'], n['connected_to_rail'], n['labelled']) for n in chk['nets']) == [
        ('s_vdd', 'VDD', True, True), ('s_vss', 'VSS', True, True)]    # on their nets, not floating
    lib = gdstk.read_gds(r['gds_path'])
    for cell in lib.cells:
        for p in cell.polygons:
            if (p.layer, p.datatype) == (71, 20) and abs(p.bounding_box()[0][0] - 14.0) < 1e-6:
                p.translate(0.1, 0)
    moved = tmp_path / 'moved.gds'
    lib.write_gds(str(moved))
    bad = fg.evaluate(r['fixed_geometry'], moved, tt=True)
    changed = [i for i in bad['issues'] if i['code'] == 'FIXED_GEOMETRY_CHANGED']
    assert bad['status'] == 'FAIL' and changed[0]['classes'] == ['project_stripe']
    assert 'FIXED_GEOMETRY_NOT_ON_NET' in {i['code'] for i in bad['issues']}     # the moved stripe also lost its strap


# ── macro.harden post-check ────────────────────────────────────────────

class _RunCtx:
    def __init__(self, d):
        self.run_dir = d

    def path(self, name):
        return self.run_dir / name


def _fake_flow(monkeypatch, tmp_path, gds):
    """macro.harden with the container flow replaced by a recorded qualification."""
    import subprocess
    from types import SimpleNamespace

    def fake_run(command, **kw):
        out = tmp_path / 'qualification.json'
        out.write_text(json.dumps({'status': 'PASS', 'final_gds': {'path': str(gds)}}))
        return SimpleNamespace(stdout='', stderr='', returncode=0)

    monkeypatch.setattr(subprocess, 'run', fake_run)


COMPOSITION = 'outputs/sky130-port/librelane/cases/sky130-native-a/normal-composition.json'


@pytest.fixture
def harden_args():
    from pathlib import Path
    if not (Path(__file__).resolve().parents[1] / COMPOSITION).is_file():
        pytest.skip('sky130 composition fixture not present')
    return {'config': COMPOSITION}


@pytest.mark.parametrize('shift,status,code', [(0.0, 'PASS', None), (0.1, 'FAIL', 'FIXED_GEOMETRY_CHANGED')])
def test_harden_compares_final_gds_with_manifest(tmp_path, monkeypatch, harden_args, shift, status, code):
    from mg.agent.handlers import ams
    gds = _gds(tmp_path, [([10.72 + shift, 10.64, 12.32 + shift, 228.72], (71, 20))])
    _fake_flow(monkeypatch, tmp_path, gds)
    entry = {'class': 'project_stripe', 'name': 's0', 'layer': 'met4', 'rect': [10.72, 10.64, 12.32, 228.72]}
    r = ams.harden({**harden_args, 'fixed_geometry': {'entries': [entry]}}, _RunCtx(tmp_path))
    assert r.status == status
    assert r.metrics['fixed_geometry'] == {'template_pin': 0, 'project_stripe': 1 if status == 'PASS' else 0}
    assert [i['code'] for i in r.issues] == ([code] if code else [])


def test_harden_without_final_gds_is_not_a_pass(tmp_path, monkeypatch, harden_args):
    import subprocess
    from types import SimpleNamespace
    from mg.agent.handlers import ams

    def fake_run(command, **kw):
        (tmp_path / 'qualification.json').write_text(json.dumps({'status': 'PASS'}))
        return SimpleNamespace(stdout='', stderr='', returncode=0)

    monkeypatch.setattr(subprocess, 'run', fake_run)
    entry = {'class': 'project_stripe', 'name': 's0', 'layer': 'met4', 'rect': [10.72, 10.64, 12.32, 228.72]}
    r = ams.harden({**harden_args, 'fixed_geometry': {'entries': [entry]}}, _RunCtx(tmp_path))
    assert r.status == 'FAIL' and r.issues[0]['code'] == 'FIXED_GEOMETRY_NOT_RUN'


@needs_sky
def test_manifest_inside_macro_config_reaches_the_pipeline():
    from pathlib import Path
    from mg.pipeline import spice_to_gds_ctx
    text = (Path(__file__).resolve().parents[1] / 'tests/netlists/sky130/ota_5t.spice').read_text()
    with SKY.env():
        res = spice_to_gds_ctx(text, pdk='sky130A', verify=False,
                               macro_config={'enabled': False, 'fixed_geometry': {'entries': [
                                   _entry(name='s0', rect=[14, -3.2, 15.6, 36.8])]}})
    assert res['fixed_geometry']['entries'][0]['name'] == 's0'
    assert res['context'].metrics['fixed_geometry'] == 1
    assert any(o.kind == 'fixed_geometry' for o in res['context'].obstacles)


# ── profile / composite_bundle contract ────────────────────────────────

@pytest.mark.parametrize('name', ['gf180mcuD', 'sky130A'])
def test_unmapped_metals_load_the_way_composite_bundle_reads_them(name):
    """composite_bundle.check_interface_geometry reads ``glayer`` and ``gds`` of every
    unmapped metal; the reserved-Metal5 scan takes its layer from the routing preset."""
    prof = pdk_profile.by_name(name)
    for lef, v in prof.integration.get('pdn_layers', {}).get('unmapped_metals', {}).items():
        assert isinstance(v['glayer'], str) and len(tuple(v['gds'])) == 2, (name, lef)
    unmapped = prof.integration.get('pdn_layers', {}).get('unmapped_metals', {})
    if name == 'sky130A':
        assert tuple(unmapped['met5']['gds']) == (72, 20)
    ban = prof.forbidden_metal5()
    assert int(ban['gds_layer']) == (72 if name == 'sky130A' else 81)


def test_metal5_scan_counts_every_datatype_on_layer_72(tmp_path):
    from mg.routing_policy import scan_forbidden_metal
    path = _gds(tmp_path, [([0, 0, 1, 1], (72, 20)), ([2, 0, 3, 1], (72, 16)), ([4, 0, 5, 1], (72, 5))])
    r = scan_forbidden_metal(path, SKY)
    assert r['shapes'] == 3 and r['gds_layer'] == 72


# ── net-carrying shapes are electrically part of their net ─────────────

RAILS = {'rails': [{'net': 'VDD', 'layer': 'met5', 'y': 35.0, 'x0': -12.0, 'x1': 12.0, 'width': 2.0},
                   {'net': 'VSS', 'layer': 'met5', 'y': -2.0, 'x0': -12.0, 'x1': 12.0, 'width': 2.0}]}


def _planned(*entries, ctx=None, rails=RAILS, offset=(0.0, 0.0)):
    m = _manifest(*entries)
    ctx = ctx or _Ctx()
    fg.plan_connections(ctx, m, rails, offset)
    return m, ctx


def test_side_by_side_stripe_gets_a_strap_to_its_rail():
    m, ctx = _planned(_entry(rect=[14, -3, 15.6, 37], net='VDD'))
    [c] = m['connections']
    assert c['strap'] == [12.0, 34.0, 14.0, 36.0] and c['rail'] == [-12.0, 34.0, 12.0, 36.0] and c['net'] == 'VDD'
    assert any(o.owner == 'FIXED_STRAP_VPWR' and o.net == 'VDD' for o in ctx.obstacles)


def test_overlapping_rail_needs_no_strap_and_stacked_stripe_gets_a_vertical_one():
    m, _ = _planned(_entry(rect=[11, 30, 12.6, 40], net='VDD'))
    assert m['connections'][0]['strap'] is None
    m, _ = _planned(_entry(rect=[0, 38, 1.6, 50], net='VDD'))
    assert m['connections'][0]['strap'] == [0.0, 36.0, 1.6, 38.0]


def test_floating_supply_shapes_are_refused():
    with pytest.raises(fg.FixedGeometryError, match='not a net of the design'):
        _planned(_entry(net='vccd1'))
    with pytest.raises(fg.FixedGeometryError, match='no VSS rail on its layer'):
        _planned(_entry(net='VSS'), rails={'rails': [RAILS['rails'][0]]})
    with pytest.raises(fg.FixedGeometryError, match='shares no x or y extent'):
        _planned(_entry(rect=[40, 60, 41.6, 80], net='VDD'))
    with pytest.raises(fg.FixedGeometryError, match='no VDD rail'):
        _planned(_entry(layer='met3', net='VDD'))          # supply shape not on the rail layer


def test_netless_entries_and_signal_template_pins_stay_blockages():
    m, _ = _planned(_entry(net=None), _entry(**{'class': 'template_pin', 'name': 'ua0', 'net': 'ua0',
                                                  'rect': [30, 0, 30.6, 5]}))
    assert m['connections'] == []


def test_strap_across_foreign_metal_is_refused():
    from mg.design_context import BoundingBox, Obstacle
    foreign = Obstacle(layer='met5', bbox=BoundingBox(12.2, 33, 13.5, 37), owner='X', net='SIG')
    with pytest.raises(fg.FixedGeometryError, match='overlaps X'):
        _planned(_entry(rect=[14, -3, 15.6, 37], net='VDD'), ctx=_Ctx([foreign]))


def test_net_check_needs_geometric_join_and_label(tmp_path):
    import gdsfactory as gf

    class P:
        @staticmethod
        def get_glayer(name):
            return (71, 5)

    m, _ = _planned(_entry(rect=[14, -3, 15.6, 37], net='VDD'))
    top = gf.Component('t')
    top.add_polygon([(-12, 34), (12, 34), (12, 36), (-12, 36)], layer=(71, 20))      # the rail
    fg.draw(top, m, P)
    top.write_gds(str(tmp_path / 'ok.gds'))
    res = fg.evaluate(m, tmp_path / 'ok.gds')
    assert res['status'] == 'PASS' and res['nets'] == [
        {'name': 'VPWR', 'class': 'project_stripe', 'net': 'VDD', 'strap': [12.0, 34.0, 14.0, 36.0],
         'connected_to_rail': True, 'labelled': True}]
    # strap missing: the stripe floats, label or not
    lib = gdstk.read_gds(str(tmp_path / 'ok.gds'))
    for cell in lib.cells:
        cell.remove(*[p for p in cell.polygons if p.bounding_box()[0][0] == 12.0 and p.bounding_box()[1][0] == 14.0])
    lib.write_gds(str(tmp_path / 'open.gds'))
    bad = fg.evaluate(m, tmp_path / 'open.gds')
    assert bad['status'] == 'FAIL' and bad['issues'][0]['code'] == 'FIXED_GEOMETRY_NOT_ON_NET'
    # label missing
    lib = gdstk.read_gds(str(tmp_path / 'ok.gds'))
    for cell in lib.cells:
        cell.remove(*cell.labels)
    lib.write_gds(str(tmp_path / 'nolabel.gds'))
    assert 'no net label' in fg.evaluate(m, tmp_path / 'nolabel.gds')['issues'][0]['message']


# ── fix round 2 ────────────────────────────────────────────────────────

def _joined_gds(tmp_path, name, extra=(), stripe=(14, -3, 15.6, 37)):
    """Rail + strap + stripe + net label of a planned connection, plus ``extra`` rectangles."""
    import gdsfactory as gf

    class P:
        @staticmethod
        def get_glayer(n):
            return (71, 5)

    m, _ = _planned(_entry(rect=[14, -3, 15.6, 37], net='VDD'))
    top = gf.Component(name)
    top.add_polygon([(-12, 34), (12, 34), (12, 36), (-12, 36)], layer=(71, 20))
    fg.draw(top, m, P)
    for r in extra:
        top.add_polygon([(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])], layer=(71, 20))
    top.write_gds(str(tmp_path / f'{name}.gds'))
    return m, tmp_path / f'{name}.gds'


def test_connected_stripe_with_only_its_strap_and_rail_passes(tmp_path):
    m, path = _joined_gds(tmp_path, 'ok')
    res = fg.evaluate(m, path)
    assert res['status'] == 'PASS' and res['net_verification'] == 'checked'


def test_wire_attached_to_the_rail_elsewhere_is_not_the_stripes_extra(tmp_path):
    m, path = _joined_gds(tmp_path, 'railwire', extra=[(-12, 36, -10, 50)])       # router metal on the rail
    assert fg.evaluate(m, path)['status'] == 'PASS'


@pytest.mark.parametrize('label,extra', [
    ('widened', [(15.6, -3, 18.0, 37)]),                 # 1.6 -> 4.0 um wide
    ('extended', [(14, 37, 15.6, 42)]),                  # 5 um longer
    ('trace', [(15.6, 10, 40.6, 11.6)]),                 # 25 um foreign trace attached
    ('wide_strap', [(12.0, 33, 14.0, 34)]),              # strap thickened
])
def test_connected_stripe_with_extra_metal_fails(tmp_path, label, extra):
    m, path = _joined_gds(tmp_path, label, extra=extra)
    res = fg.evaluate(m, path)
    codes = [i['code'] for i in res['issues']]
    assert res['status'] == 'FAIL' and 'FIXED_GEOMETRY_CHANGED' in codes, (label, codes)
    assert res['changed'][0]['class'] == 'project_stripe' and res['changed'][0]['extra_um2'] > 0.1


def test_allow_attach_still_lets_a_declared_attachment_pass(tmp_path):
    m = _manifest(_entry(allow_attach=True))
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None), ([11.6, 40, 20, 41], None)])
    assert fg.evaluate(m, path)['status'] == 'PASS'


def test_net_verification_is_reported_honestly(tmp_path):
    m = _manifest(_entry(net='VDD'))                      # net-carrying, but no connection plan
    path = _gds(tmp_path, [([10, 0, 11.6, 100], None)])
    res = fg.evaluate(m, path)
    assert res['status'] == 'PASS' and res['net_verification'].startswith('NOT RUN') and res['nets'] == []
    assert fg.evaluate(_manifest(_entry(net=None)), path)['net_verification'] == 'n/a'
    from mg.agent.envelope import Result
    from mg.agent.handlers.layout import apply_fixed_check
    r = Result(tool='t', status='PASS', summary='x')
    apply_fixed_check(r, res)
    assert r.metrics['fixed_geometry_net_verification'].startswith('NOT RUN')
    assert r.issues[0]['code'] == 'FIXED_GEOMETRY_NETS_NOT_VERIFIED' and r.issues[0]['severity'] == 'warning'
    assert r.status == 'PASS'


def test_supply_flag_needs_a_net_and_tt_analog_names_are_supplies():
    with pytest.raises(fg.FixedGeometryError, match='must name its net'):
        fg.normalize({'entries': [_entry(net=None, supply=True)]}, SKY)
    for net in ('VAPWR', 'VDPWR', 'VGND', 'vccd1'):
        m = _manifest(_entry(net=net, layer='met3'))
        assert fg.tt_power_violations(m), net              # recognised as supply, so the layer rule fires


def test_harden_refuses_net_carrying_supply_shapes(tmp_path, monkeypatch, harden_args):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import ams
    gds = _gds(tmp_path, [([10.72, 10.64, 12.32, 228.72], (71, 20))])
    _fake_flow(monkeypatch, tmp_path, gds)
    entry = {'class': 'project_stripe', 'name': 's0', 'layer': 'met4', 'rect': [10.72, 10.64, 12.32, 228.72],
             'net': 'VDD'}
    with pytest.raises(UsageError, match='cannot be verified on their net'):
        ams.harden({**harden_args, 'fixed_geometry': {'entries': [entry]}}, _RunCtx(tmp_path))
    # a signal template pin (not on a supply) is preserved-only and allowed
    pin = {'class': 'template_pin', 'name': 'ua0', 'layer': 'met4', 'rect': [10.72, 10.64, 12.32, 228.72], 'net': 'ua0'}
    r = ams.harden({**harden_args, 'fixed_geometry': {'entries': [pin]}}, _RunCtx(tmp_path))
    assert r.status == 'PASS'


def test_harden_refuses_tt_power_pins_instead_of_a_vacuous_check(tmp_path, monkeypatch, harden_args):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import ams
    gds = _gds(tmp_path, [([10.72, 10.64, 12.32, 228.72], (71, 20))])
    _fake_flow(monkeypatch, tmp_path, gds)
    pin = {'class': 'template_pin', 'name': 'ua0', 'layer': 'met4', 'rect': [10.72, 10.64, 12.32, 228.72],
           'net': 'ua0'}
    with pytest.raises(UsageError, match='tt_power_pins is not supported by macro.harden'):
        ams.harden({**harden_args, 'fixed_geometry': {'entries': [pin]}, 'tt_power_pins': True},
                   _RunCtx(tmp_path))
    with pytest.raises(UsageError, match='tt_power_pins is not supported by macro.harden'):
        ams.harden({**harden_args, 'fixed_geometry': {'entries': [pin], 'tt_power_pins': True}},
                   _RunCtx(tmp_path))


def test_tt_rule_with_no_supply_shape_is_not_run_never_checked():
    pin = _manifest(_entry(**{'class': 'template_pin', 'name': 'ua0', 'net': 'ua0', 'rect': [30, 0, 30.6, 5]}))
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        gds = _gds(Path(d), [([30, 0, 30.6, 5], (71, 20))])
        res = fg.evaluate(pin, gds, tt=True)
        ok = fg.evaluate(_manifest(_entry()), _gds(Path(d), [([10, 0, 11.6, 100], (71, 20))]), tt=True)
    assert res['tt_checked'] is False and res['tt_checked_entries'] == 0
    nr = [i for i in res['issues'] if i['code'] == 'TT_POWER_PIN_NOT_RUN']
    assert nr and nr[0]['severity'] == 'warning' and res['status'] == 'PASS'   # not a failure, not a check
    assert ok['tt_checked'] is True and ok['tt_checked_entries'] == 1
    assert not [i for i in ok['issues'] if i['code'] == 'TT_POWER_PIN_NOT_RUN']


def test_layout_path_reports_tt_not_run_as_warning_and_zero_entries(tmp_path):
    from mg.agent.envelope import Result
    from mg.agent.handlers.layout import apply_fixed_check
    pin = _manifest(_entry(**{'class': 'template_pin', 'name': 'ua0', 'net': 'ua0', 'rect': [30, 0, 30.6, 5]}))
    res = fg.evaluate(pin, _gds(tmp_path, [([30, 0, 30.6, 5], (71, 20))]), tt=True)
    r = Result(tool='layout.generate')
    r.set('PASS', 'ok')
    apply_fixed_check(r, res)
    chk = r.metrics['fixed_geometry_check']
    assert chk['tt_checked'] is False and chk['tt_checked_entries'] == 0
    assert r.status == 'PASS'
    assert [i for i in r.issues if i['code'] == 'TT_POWER_PIN_NOT_RUN' and i['severity'] == 'warning']


def test_cli_check_with_net_verification_not_run_is_partial_and_exits_nonzero(tmp_path, capsys):
    man = tmp_path / 'm.json'
    man.write_text(json.dumps({'entries': [_entry()]}))
    gds = _gds(tmp_path, [([10, 0, 11.6, 100], (71, 20))])
    with pytest.raises(SystemExit) as e:
        fg.main(['check', str(man), str(gds), '--pdk', 'sky130A'])
    out = capsys.readouterr()
    assert e.value.code == 1
    assert json.loads(out.out)['status'] == 'PARTIAL' and 'NOT RUN' in out.err


def test_harden_without_manifest_skips_all_fixed_geometry_work(tmp_path, monkeypatch, harden_args):
    from mg.agent.handlers import ams, layout
    gds = _gds(tmp_path, [([10.72, 10.64, 12.32, 228.72], (71, 20))])
    _fake_flow(monkeypatch, tmp_path, gds)

    def boom(*a, **k):
        raise AssertionError('no manifest: the fixed-geometry path must not run')

    monkeypatch.setattr(layout, 'resolve_fixed_geometry', boom)
    r = ams.harden(dict(harden_args), _RunCtx(tmp_path))
    assert r.status == 'PASS' and 'fixed_geometry' not in r.metrics
