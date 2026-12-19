"""With macro_power_bridges the prediction is exact about what the bridge stage will do.

Every supply pin is `direct` (a same-net Metal5 strap already overlaps it), `bridged`
(the bridge stage extends a tall edge column to a same-net rail) or `unreachable`
(neither); the last group raises before any flow starts.

Every geometry test runs for both PDKs: the LEF texts below are written with the GF180 layer names
(Metal3/4/5) and translated to the active PDK's layer names, and the model runs with that PDK's
integration constants (min contact, fence spacing, via keep-out) inside `composition.pdn_context`.
"""
import json

import pytest

from mg import composition as comp
from mg import pdn_bridge as B
from mg.pdn_bridge import PowerReachError, PdnGrid, bridge_options, core_area, parse_lef, plan_supply

PDKS = ['gf180mcuD', 'sky130A']


@pytest.fixture(params=PDKS, autouse=True)
def pdk(request):
    """Run the test with the PDN layers and constants of one PDK."""
    with comp.pdn_context(request.param):
        yield request.param


def layers():
    """Active PDN layer names: pin (Metal4 on GF180), strap (Metal5), lower (Metal3)."""
    a = B.active_settings()
    return a['pin_layer'], a['strap_layer'], a['lower_layer']


def translate(lef_text):
    """GF180-named LEF text -> the active PDK's layer names."""
    pin, strap, lower = layers()
    return lef_text.replace('Metal4', '\0').replace('Metal5', '\1').replace('Metal3', '\2') \
        .replace('\0', pin).replace('\1', strap).replace('\2', lower)

# 8 um VDD column 8 um above the macro bottom, tall VSS column on the east edge (the native bridge fixture).
SHORT_LEF = """MACRO short
  SIZE 60.27 BY 83.01 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.695 8 3.695 16 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 56.505 0.605 58.505 79.625 ;
    END
  END vss
  OBS
    LAYER Metal4 ;
      RECT 7.635 4.165 41.225 81.255 ;
  END
END short
"""
BRIDGES = {'min_column_um': 6.0, 'edge_um': 25.0}


def grid(site=(0.56, 3.92)):
    return PdnGrid(core_area([0, 0, 400, 240], site), ['avdd_0', 'avdd_1'], 'vss',
                   hpitch=12, hoffset=6, vpitch=12, voffset=6)


def short(orientation='N', x=55.25, y=76.075, net='avdd_0', lef=SHORT_LEF):
    return dict(name='u0', lef=parse_lef(translate(lef)), location=[x, y], orientation=orientation, nets={'vdd': net, 'vss': 'vss'})


def groups_of(instance, bridges=BRIDGES):
    return {k: {(i['pin']) for i in v} for k, v in plan_supply(grid(), [instance], bridges=bridges).items()}


def test_short_column_is_bridged_to_a_same_net_rail_and_vss_stays_direct():
    g = plan_supply(grid(), [short()], bridges=BRIDGES)
    assert [i['pin'] for i in g['direct']] == ['vss'] and [i['pin'] for i in g['bridged']] == ['vdd']
    assert not g['unreachable'] and not g['unmodelled']
    bridge = g['bridged'][0]['bridges'][0]
    rails = [s for n, s in grid().straps(layers()[1], 'avdd_0')]
    # the extension ends on a real avdd_0 strap and starts at the column, below it (bottom-edge bridge)
    rail = next(r for r in rails if r[1] <= bridge['via_xy_um'][1] <= r[3])
    assert rail[1] >= 76.075 and bridge['rect_um'][3] == pytest.approx(76.075 + 8 + 1)
    assert bridge['rect_um'][1] == pytest.approx(rail[1])


@pytest.mark.parametrize('orientation,edge,x,y', [('N', 'bottom', 55.25, 76.075), ('FN', 'bottom', 48.5, 76.075),
                                                   ('S', 'top', 48.5, 76.275), ('FS', 'top', 55.25, 76.275)])
def test_bridge_end_follows_the_orientation(orientation, edge, x, y):
    plan = plan_supply(grid(), [short(orientation, x=x, y=y)], bridges=BRIDGES)
    assert [i['pin'] for i in plan['bridged']] == ['vdd'] and not plan['unreachable']
    rect = plan['bridged'][0]['bridges'][0]['rect_um']
    if edge == 'bottom':                                     # N/FN: column near the bottom, rail below it
        assert y <= rect[1] and rect[3] <= y + 83.01 / 2
    else:                                                    # S/FS: column near the top, rail above it
        assert y + 83.01 / 2 <= rect[1] and rect[3] <= y + 83.01


def test_without_the_bridge_stage_the_same_pin_is_unreachable_and_raises():
    inst = short()
    g = plan_supply(grid(), [inst], bridges=None)
    assert [i['pin'] for i in g['unreachable']] == ['vdd'] and not g['bridged']
    with pytest.raises(PowerReachError, match=r'u0/vdd'):
        B.check_supply_plan(grid(), [inst], bridges=None)


def test_a_column_below_the_minimum_height_cannot_be_bridged():
    g = plan_supply(grid(), [short()], bridges={'min_column_um': 20.0, 'edge_um': 25.0})
    assert [i['pin'] for i in g['unreachable']] == ['vdd']
    assert f'no {layers()[0]} supply column taller than 20 um' in g['unreachable'][0]['reason']
    with pytest.raises(PowerReachError, match='cannot be bridged'):
        B.check_supply_plan(grid(), [short()], bridges={'min_column_um': 20.0, 'edge_um': 25.0})


def test_straps_inside_the_macro_obstruction_do_not_exist_so_they_cannot_block_an_extension():
    # The vss Metal4 strap at x 52.02 would touch a column at x 52.02 - 2.7 + 1.7 .. 3.7 (it did before the PDN obstruction), but MG fences every
    # macro with a Metal4 PDN obstruction (halo + 0.6 um around its Metal4 extent), which removes the strap there: the pin is bridged.
    g = plan_supply(grid(), [short(x=52.02 - 2.7, y=76.075)], bridges=BRIDGES)
    assert not [i for i in g['unreachable'] if i['pin'] == 'vdd']
    # a strap OUTSIDE the obstruction still blocks (single selection rule, explicit obstacle list)
    rails = [(0, 79.0, 400, 80.6)]
    blocked, reasons = bridge_options([(46.0, 83.0, 48.0, 91.0)], 'a', rails, [dict(net='vss', kind='pdn', rect=[45.5, 79.0, 49.0, 81.0])],
                                      origin_y=76.0, top_y=159.0, min_column_um=6, edge_um=25)
    assert not blocked and any(f'touches vss {layers()[0]}' in r for r in reasons)
    assert groups_of(short(x=55.25))['bridged'] == {'vdd'}


def test_a_rail_must_lie_between_the_macro_edge_and_the_column():
    # Column 8 um above the bottom: a rail 1.6 um high needs s in [y, y+6.4]. At some phases none fits and no strap overlaps.
    flat = set()
    for k in range(240):
        flat |= {name for name, pins in groups_of(short(y=76.0 + k * 0.05)).items() if 'vdd' in pins}
    assert flat == {'direct', 'bridged', 'unreachable'}      # all three outcomes occur within one pitch


# Macro Metal5 shapes are modelled since the PDN generalisation: see tests/test_pdn_bands_layers.py.


def test_bridge_options_is_the_single_selection_rule():
    rails = [(0, 79.0, 400, 80.6)]
    column = (46.0, 83.0, 48.0, 91.0)
    ok, reasons = bridge_options([column], 'a', rails, [], origin_y=76.0, top_y=159.0, min_column_um=6, edge_um=25)
    assert ok[0]['rect_um'] == pytest.approx([46.0, 79.0, 48.0, 84.0]) and not reasons
    blocked, reasons = bridge_options([column], 'a', rails, [dict(net='b', rect=[47.5, 80, 49, 82])],
                                      origin_y=76.0, top_y=159.0, min_column_um=6, edge_um=25)
    assert not blocked and f'touches b {layers()[0]}' in reasons[0]
    near, _ = bridge_options([column], 'a', rails, [dict(net='a', rect=[47.5, 80, 49, 82])],
                             origin_y=76.0, top_y=159.0, min_column_um=6, edge_um=25)
    assert near                                              # same net never conflicts
    none, reasons = bridge_options([column], 'a', rails, [], origin_y=76.0, top_y=159.0, min_column_um=9, edge_um=25)
    assert not none and 'taller than 9 um' in reasons[0]
    assert reasons[0].startswith(f'no {layers()[0]} supply column')


def test_bridged_obstacles_use_only_surviving_strap_pieces_and_macro_pins():
    obstacles = B.power_obstacles(grid(), [short()])
    macro_pin = [o for o in obstacles if o['net'] == 'vss' and abs(o['rect'][0] - (55.25 + 56.505)) < 1e-6]
    assert macro_pin
    inside = [o for o in obstacles if o["rect"][0] > 55.25 + 7 and o["rect"][2] < 55.25 + 41 and 76.075 + 5 < o['rect'][1] < 76.075 + 80
              and o['rect'][3] < 76.075 + 80]
    assert not inside, 'PDN straps run through the macro Metal4 obstruction'


# --- composition level -------------------------------------------------------------------------

def _bridged_location(orientation, x0, y0, net):
    """First location (scanning one strap pitch in y, then in x) at which the short macro has vss direct and vdd bridged."""
    for kx in range(48):
        x = round(x0 + kx * 0.25, 3)
        for ky in range(int(12 / 0.05) + 1):
            y = round(y0 + ky * 0.05, 3)
            g = {k: {i['pin'] for i in v} for k, v in
                 plan_supply(grid(comp.SITE_UM['sky130_fd_sc_hd']), [short(orientation, x=x, y=y, net=net)], bridges=BRIDGES).items()}
            if g['direct'] == {'vss'} and g['bridged'] == {'vdd'} and not g['unreachable']:
                return [x, y]
    raise AssertionError('no bridged location within one strap pitch for the active PDK constants')


def placements(second_orientation='N'):
    """Two `short` macros placed so that each has vss direct and vdd bridged: the calibrated GF180 positions, or positions found
    with the active PDK's constants (the GF180 ones are tuned to that PDN's contact minimum and via keep-out)."""
    if layers()[0] == 'Metal4':
        return [dict(location=[55.25, 76.075]), dict(location=[216.5, 82.675], orientation=second_orientation) if second_orientation != 'N'
                else dict(location=[216.5, 82.675])]
    second = dict(location=_bridged_location(second_orientation, 216.5, 76.0, 'avdd_1'))
    if second_orientation != 'N':
        second['orientation'] = second_orientation
    return [dict(location=_bridged_location('N', 55.25, 76.0, 'avdd_0')), second]


def band_fixture_with_short(tmp_path, placements, *, bridges=True, options=None):
    from test_ams_composition import fixture
    import hashlib
    cfg = fixture(tmp_path)
    pdk_name = 'gf180mcuD' if layers()[0] == 'Metal4' else 'sky130A'
    cfg['pdk'] = pdk_name
    leaf = tmp_path / 'leaf'
    (leaf / 'leaf.lef').write_text(translate(SHORT_LEF).replace('MACRO short', 'MACRO leaf'))
    manifest = json.loads((leaf / 'leaf.views.json').read_text())
    manifest['hashes']['lef'] = hashlib.sha256((leaf / 'leaf.lef').read_bytes()).hexdigest()
    manifest['pdk'] = pdk_name
    (leaf / 'leaf.views.json').write_text(json.dumps(manifest))
    cfg['ports'] = [p for p in cfg['ports'] if p['name'] not in ('avdd', 'dvdd')] + [
        dict(name=n, direction='inout', kind='power') for n in ('avdd_0', 'avdd_1')]
    cfg['die_area'] = [0, 0, 400, 240]
    cfg['children'] = cfg['children'][:2]
    for i, child in enumerate(cfg['children']):
        child['connections']['vdd'] = f'avdd_{i}'
        child['placement'] = placements[i]
    if bridges:
        cfg['macro_power_bridges'] = True
        if options:
            cfg['power_bridge'] = options
    return cfg


def test_composition_records_the_three_groups_in_composition_json(tmp_path):
    cfg = band_fixture_with_short(tmp_path, placements('FN'),
                                  options=BRIDGES)
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    reach = json.loads((tmp_path / 'out/composition.json').read_text())['power_reach']
    assert reach['status'] == 'PASS' and reach['unreachable'] == [] and reach['unmodelled'] == []
    assert {(i['instance'], i['pin']) for i in reach['direct']} == {('u0', 'vss'), ('u1', 'vss')}
    assert {(i['instance'], i['pin']) for i in reach['bridged']} == {('u0', 'vdd'), ('u1', 'vdd')}
    assert all(i['bridges'] for i in reach['bridged']) and reach['bridges'] == BRIDGES
    assert result['power_reach']['bridged'] == reach['bridged']


def test_unbridgeable_pin_raises_before_the_flow_with_the_reason(tmp_path):
    cfg = band_fixture_with_short(tmp_path, placements('FN'),
                                  options={'min_column_um': 20.0})
    with pytest.raises(PowerReachError, match=r'u0/vdd \(net avdd_0\).*cannot be bridged.*taller than 20 um') as exc:
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert not (tmp_path / 'out').exists() and {f['instance'] for f in exc.value.findings} == {'u0', 'u1'}


def test_default_bridge_selection_keeps_the_tall_column_requirement(tmp_path):
    cfg = band_fixture_with_short(tmp_path, placements())
    with pytest.raises(PowerReachError, match='taller than 100 um'):
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')


@pytest.mark.parametrize('options', [{'min_column_um': 0}, {'edge_um': 'x'}, {'depth': 3}, [1]])
def test_bridge_options_are_validated(tmp_path, options):
    cfg = band_fixture_with_short(tmp_path, placements(), options=options)
    with pytest.raises(ValueError, match='power_bridge'):
        comp.validate_composition(cfg, root=tmp_path)


def test_bridge_options_without_the_bridge_stage_are_refused(tmp_path):
    cfg = band_fixture_with_short(tmp_path, placements(), bridges=False)
    cfg['power_bridge'] = BRIDGES
    with pytest.raises(ValueError, match='require macro_power_bridges'):
        comp.validate_composition(cfg, root=tmp_path)


def test_align_power_with_bridges_finds_a_bridged_location(tmp_path):
    cfg = band_fixture_with_short(tmp_path, [dict(location=[55.25, 80.0], align_power=True),
                                             dict(location=[216.5, 80.0], orientation='FN', align_power=True)], options=BRIDGES)
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    assert result['power_reach']['status'] == 'PASS' and set(result['power_alignment']) == {'u0', 'u1'}


def test_runner_hands_the_selection_options_to_the_container_stage(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('edge_runner_options', root / 'scripts/qualify_macro_integration.py')
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, 'REPO', tmp_path)
    out = tmp_path / 'flow'
    out.mkdir()
    calls = []

    def execute(command, log, timeout):
        calls.append(command)
        if len(calls) == 1:
            stage = out / 'runs/qualification-pdn/21-openroad-generatepdn'
            stage.mkdir(parents=True)
            (stage / 'state_out.json').write_text(json.dumps({'odb': '/work/flow/source.odb'}))
            (out / 'source.odb').write_bytes(b'x')
            return {'status': 'PASS'}
        return {'status': 'FAIL'}
    monkeypatch.setattr(runner, '_execute', execute)
    command = ['docker', 'run', runner.IMAGE, 'librelane', '--run-tag', 'qualification', '--to', 'OpenROAD.IRDropReport', '/work/flow/config.json']
    runner.route_with_edge_bridges(command, out, 'qualification',
                                   {'children': [{'instance': 'u0', 'manifest': 'x'}], 'power_bridge': BRIDGES}, 60)
    sent = json.loads((out / 'edge_bridge.json').read_text())
    assert sent['min_column_um'] == 6.0 and sent['edge_um'] == 25.0 and sent['instances'] == ['u0']
    # the container program gets the technology it must run with (layer names and bridge constants)
    assert sent['settings'] == json.loads(json.dumps(comp.pdn_settings('gf180mcuD')))


def test_runner_hands_the_sky130_layers_and_constants_to_the_container_stage(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location('edge_runner_sky130', root / 'scripts/qualify_macro_integration.py')
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, 'REPO', tmp_path)
    out = tmp_path / 'flow'
    out.mkdir()
    calls = []

    def execute(command, log, timeout):
        calls.append(command)
        if len(calls) == 1:
            stage = out / 'runs/qualification-pdn/21-openroad-generatepdn'
            stage.mkdir(parents=True)
            (stage / 'state_out.json').write_text(json.dumps({'odb': '/work/flow/source.odb'}))
            (out / 'source.odb').write_bytes(b'x')
            return {'status': 'PASS'}
        return {'status': 'FAIL'}
    monkeypatch.setattr(runner, '_execute', execute)
    command = ['docker', 'run', runner.IMAGE, 'librelane', '--run-tag', 'qualification', '--to', 'OpenROAD.IRDropReport', '/work/flow/config.json']
    runner.route_with_edge_bridges(command, out, 'qualification',
                                   {'pdk': 'sky130A', 'children': [{'instance': 'u0', 'manifest': 'x'}], 'power_bridge': BRIDGES}, 60)
    sent = json.loads((out / 'edge_bridge.json').read_text())
    assert sent['settings']['pin_layer'] == 'met4' and sent['settings']['strap_layer'] == 'met5'
    assert sent['settings']['lower_layer'] == 'met3' and sent['settings']['bridge_via_keepout_um'] >= 0.8
    # the container copy of pdn_bridge applies them
    B.configure(sent['settings'])
    try:
        assert B.active_settings()['pin_layer'] == 'met4'
    finally:
        B.configure(None)
    assert B.active_settings()['pin_layer'] == 'Metal4'
