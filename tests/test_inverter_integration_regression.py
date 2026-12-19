"""The real qualification fixture declares its physical and supply contract.

The fixture is one case table for two PDKs (gf180mcuD, sky130A): every test that is not tied to a GF180
number (strap phases, tuned y values) runs for both. sky130A runs on the stand-in LEFs recorded in
`inverter_fixture_lefs('sky130A')`, which the prepare-only test below checks against freshly generated macros.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import pytest
from mg import composition as comp
from mg import output_paths

spec = importlib.util.spec_from_file_location('qualification_fixture', Path(__file__).parents[1]/'scripts/qualify_macro_integration.py')
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)

PDKS = ['gf180mcuD', 'sky130A']


def pdn_layer_names(pdk):
    """(pin, strap, lower) LEF layer names of the PDN for a PDK: Metal4/Metal5/Metal3 on GF180."""
    from mg.composition import pdn_settings
    s = pdn_settings(pdk)
    return s['pin_layer'], s['strap_layer'], s['lower_layer']


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('orientations', [('N','N'), ('S','FS')])
def test_inverter_fixture_is_two_domain_fixed_outline(orientations, pdk):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations, pdk=pdk)
    assert cfg['pdk'] == pdk
    assert cfg['die_area'] == [0, 0, 400, 240]
    assert [c['placement']['orientation'] for c in cfg['children']] == list(orientations)
    assert [c['connections']['vdd'] for c in cfg['children']] == ['avdd_0','avdd_1']
    assert all(c['connections']['vss'] == 'vss' for c in cfg['children'])
    assert cfg['children'][0]['connections']['out'] == cfg['children'][1]['connections']['in']


def test_missing_runtime_is_not_available(monkeypatch):
    monkeypatch.setattr(q, '_local_container_available', lambda: (False, 'missing docker'))
    assert q.inverter_regression_availability()['status'] == 'NOT AVAILABLE'


def test_missing_container_runtime_gives_specific_reason(monkeypatch):
    def no_docker(*a, **k):
        raise FileNotFoundError('docker')
    monkeypatch.setattr(q.subprocess, 'run', no_docker)
    out = q.inverter_regression_availability()
    assert out['status'] == 'NOT AVAILABLE' and 'docker is not installed' in out['reason']


def test_missing_librelane_image_gives_specific_reason(monkeypatch):
    import subprocess
    def run(cmd, *a, **k):
        if cmd[:2] == ['docker', 'context']:
            return subprocess.CompletedProcess(cmd, 0, stdout='unix:///var/run/docker.sock\n')
        raise subprocess.CalledProcessError(1, cmd)  # docker image inspect: not present
    monkeypatch.setattr(q.subprocess, 'run', run)
    out = q.inverter_regression_availability()
    assert out['status'] == 'NOT AVAILABLE' and 'not present locally' in out['reason']
    assert out['image'] == q.IMAGE


def test_missing_pdk_files_give_specific_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(q, '_local_container_available', lambda: (True, ''))
    monkeypatch.setenv('PDKPATH', str(tmp_path/'gf180mcuD'))
    (tmp_path/'gf180mcuD').mkdir()
    out = q.inverter_regression_availability()
    assert out['status'] == 'NOT AVAILABLE' and 'PDK' in out['reason']
    monkeypatch.setenv('PDKPATH', str(tmp_path/'absent'))
    out = q.inverter_regression_availability()
    assert out['status'] == 'NOT AVAILABLE' and 'PDK directory is missing' in out['reason']


def test_missing_sky130_pdk_files_give_specific_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(q, '_local_container_available', lambda: (True, ''))
    monkeypatch.setenv('PDKPATH', str(tmp_path/'sky130A'))
    (tmp_path/'sky130A').mkdir()
    out = q.inverter_regression_availability('sky130A')
    assert out['status'] == 'NOT AVAILABLE' and 'sky130A PDK files missing' in out['reason'] and 'sky130A.tech' in out['reason']
    # a GF180 PDKPATH is never taken for sky130A
    monkeypatch.setenv('PDKPATH', str(tmp_path/'gf180mcuD'))
    monkeypatch.setenv('PDK_ROOT', str(tmp_path/'root'))
    out = q.inverter_regression_availability('sky130A')
    assert out['status'] == 'NOT AVAILABLE' and 'sky130A PDK directory is missing' in out['reason']
    assert q.required_pdk_files('gf180mcuD') == q.REQUIRED_PDK_FILES
    with pytest.raises(ValueError, match='pdk'):
        q.required_pdk_files('gf180')


def synthetic_macro(tmp_path, lef_text=None, pdk='gf180mcuD'):
    """A mg.views/2 manifest with the same ports and no signal kind on in/out."""
    files = {}
    for key, name in (('gds', 'inverter.gds'), ('lef', 'inverter.lef'),
                      ('verilog', 'inverter.v'), ('sch_spice', 'inverter.spice')):
        text = (lef_text or 'MACRO inverter\n  SIZE 60.27 BY 83.01 ;\nEND inverter\n') if key == 'lef' else f'{key} placeholder\n'
        (tmp_path/name).write_text(text)
        files[key] = name
    manifest = tmp_path/'inverter.views.json'
    manifest.write_text(json.dumps(dict(
        schema='mg.views/2', pdk=pdk, cell='inverter',
        files=files, hashes={k: hashlib.sha256((tmp_path/v).read_bytes()).hexdigest() for k, v in files.items()},
        ports=[dict(name='vdd', direction='power'), dict(name='vss', direction='ground'),
               dict(name='in', direction='input'), dict(name='out', direction='output')],
        interface=dict(pins=[dict(name='vdd', direction='power', edge='N', layer='met4'),
                             dict(name='vss', direction='ground', edge='S', layer='met4'),
                             dict(name='in', direction='input', edge='N', layer='met3'),
                             dict(name='out', direction='output', edge='E', layer='met3')])),
        indent=2))
    return manifest


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('orientations', [('N', 'N'), ('S', 'FS')])
def test_fixture_composition_validates_against_macro_manifest(orientations, pdk, tmp_path, monkeypatch):
    """Native-free reproduction of 'in: explicit signal kind required'."""
    manifest = synthetic_macro(tmp_path, pdk=pdk)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent/rel)
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations, pdk=pdk)
    checked = comp.validate_composition(cfg, root=tmp_path)
    kinds = {c['instance']: c['ports'] for c in checked['children']}
    assert kinds['u0']['in']['kind'] == 'analog' and kinds['u0']['out']['kind'] == 'analog'
    assert kinds['u1']['in']['kind'] == 'analog' and kinds['u1']['out']['kind'] == 'analog'
    assert checked['children'][0]['ports']['vdd']['kind'] == 'power'
    assert checked['children'][0]['ports']['vss']['kind'] == 'ground'
    assert checked['supply_map'] == {'u0': {'vdd': 'avdd_0', 'vss': 'vss'},
                                     'u1': {'vdd': 'avdd_1', 'vss': 'vss'}}


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('orientations', [('N', 'N'), ('S', 'FS')])
def test_fixture_declares_pin_kinds_and_non_default_edge(orientations, pdk):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations, pdk=pdk)
    for child in cfg['children']:
        assert child['pin_kinds'] == {'in': 'analog', 'out': 'analog'}


def test_fixture_macro_and_router_contract():
    macro = q.inverter_regression_macro_config()
    assert macro['pin_grid'] == {'pitch': 2.0, 'origin': 0.0}
    assert macro['pins']['in']['edge'] == 'N' and macro['pins']['out']['edge'] == 'E'
    assert macro['guardring'] == 'dnwell'
    router = q.inverter_regression_router_config()
    assert router.routing_layers == ['met2', 'met3', 'met4']
    assert router.device_connection_layers == ['met1', 'met2']
    assert router.access_layer == 'met3' and router.supply_rail_layer == 'met4'


def test_sky130_fixture_macro_and_router_contract():
    """Same pins and edges; ordinary guard ring; supply rails on glayer met5 = physical met4, the PDN pin layer."""
    macro = q.inverter_regression_macro_config('sky130A')
    assert macro['pin_grid'] == {'pitch': 2.0, 'origin': 0.0} and macro['guardring'] == 'ordinary'
    assert macro['pins']['in']['edge'] == 'N' and macro['pins']['out']['edge'] == 'E'
    assert macro['pins']['vdd'] == {'edge': 'W'} and macro['pins']['vss'] == dict({'edge': 'S'}, **q._inverter_values('sky130A')['vss_pin'])
    assert q.inverter_regression_macro_config('gf180mcuD')['pins']['vss'] == {'edge': 'S', 'offset': 33.0, 'width': 46.0}
    router = q.inverter_regression_router_config('sky130A')
    assert router.routing_layers == ['met2', 'met3', 'met4', 'met5']
    assert router.device_connection_layers == ['met1', 'met2']
    assert router.access_layer == 'met3' and router.supply_rail_layer == 'met5'
    from mg.pdk_profile import load
    assert load('sky130A').physical_layer(router.supply_rail_layer) == pdn_layer_names('sky130A')[0] == 'met4'
    assert load('sky130A').routing_policy['supply_rail_layer'] == router.supply_rail_layer


@pytest.mark.parametrize('orientation,expected', [
    ('N', [0.5, 80.0, 2.0, 82.0]),
    ('S', [58.27, 1.01, 59.77, 3.01]),
    ('FS', [0.5, 1.01, 2.0, 3.01]),
    ('FN', [58.27, 80.0, 59.77, 82.0]),
])
def test_pin_rect_transform_matches_def_orientation(orientation, expected):
    """Inverter macro is 60.27 x 83.01 um; pin rect is on its top (N) edge."""
    got = comp.oriented_rect([0.5, 80.0, 2.0, 82.0], 60.27, 83.01, orientation)
    assert got == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize('orientations', [('N', 'N'), ('S', 'FS')])
def test_transformed_pins_stay_inside_fixed_outline(orientations):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations)
    die = cfg['die_area']
    for child, orient in zip(cfg['children'], orientations):
        lx, ly = child['placement']['location']
        for rect in ([0.5, 80.0, 2.0, 82.0], [58.0, 0.5, 59.5, 2.0]):  # top and bottom edge pins
            x0, y0, x1, y1 = comp.oriented_rect(rect, 60.27, 83.01, orient)
            absolute = [lx + x0, ly + y0, lx + x1, ly + y1]
            assert 0 <= absolute[0] and 0 <= absolute[1]
            assert absolute[2] <= die[2] and absolute[3] <= die[3]


@pytest.mark.parametrize('pdk', PDKS)
def test_prepare_only_validates_compositions_and_stays_not_run(monkeypatch, tmp_path, pdk):
    """Config generation alone is NOT RUN, never PASS, and never starts LibreLane."""
    import mg.pipeline as pipeline
    from mg import output_paths
    variants = ('column', 'bands', 'short', 'far', 'm3short', 'm5col')
    for name in variants:
        (tmp_path/name).mkdir()
    manifests = {name: synthetic_macro(tmp_path/name, q.inverter_fixture_lefs(pdk)[name], pdk) for name in variants}
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifests[
        next((v for v in variants if f'macro-{v}' in str(value)), 'column')])
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent/rel)
    monkeypatch.setattr(q, 'inverter_regression_availability',
                        lambda *a: {'status': 'NOT AVAILABLE', 'reason': 'no container', 'image': q.IMAGE})
    generated = []
    inv = q._inverter_values(pdk)
    def fake_macro(source, *, outdir, macro_config, **kw):
        generated.append(dict(kw, source=source, macro_config=macro_config))
        pins = macro_config['pins']
        variant = (('far' if macro_config['outline'] == q.inverter_band_outline(pdk, far=True) else 'bands') if macro_config.get('outline')
                   else ('m3short' if pins['vdd'].get('layer') == inv['lower_pin_glayer'] else 'short') if pins.get('vdd', {}).get('height')
                   else 'm5col' if pins['in'].get('layer') == inv['strap_pin_glayer'] else 'column')
        manifest = manifests[variant]
        files = {'manifest': str(manifest), 'lef': str(manifest.parent/'inverter.lef')}
        return {'all_pass': True, 'macro': {'status': 'PASS'}, 'views': type('V', (), {'files': files})()}
    monkeypatch.setattr(pipeline, 'spice_to_gds_with_checks', fake_macro)
    monkeypatch.setattr(q, 'main', lambda argv: (_ for _ in ()).throw(AssertionError('flow must not run')))
    out = q.run_inverter_regression(tmp_path/'prep', prepare_only=True, pdk=pdk)
    assert out['status'] == 'NOT RUN' and out['pdk'] == pdk
    # every macro is generated for this PDK, from its own source netlist, ring mode and router policy
    assert {g['pdk'] for g in generated} == {pdk} and len(generated) == len(variants)
    assert {g['macro_config']['guardring'] for g in generated} == {'dnwell' if pdk == 'gf180mcuD' else 'ordinary'}
    assert all(g['router_config'].supply_rail_layer == inv['router']['supply_rail_layer'] for g in generated)
    assert {g['source'] for g in generated} == {(q.REPO/inv['netlist']).read_text()}
    assert {c['pdk'] for c in map(json.loads, (p.read_text() for p in (tmp_path/'prep').glob('*-composition.json')))} == {pdk}
    assert set(out['cases']) == {'normal', 'transformed', 'bands', 'bridge', 'bridge_t', 'quarter', 'quarter_f', 'quarter_bridge', 'band_far',
                                 'm3_short', 'm5_obs', 'alt_die', 'alt_pitch'}
    assert all(c['validated'] and c['status'] == 'NOT RUN' for c in out['cases'].values())
    assert all(c['fixture_lef_matches'] for c in out['cases'].values())
    assert {c['macro'] for c in out['cases'].values()} == set(variants)
    assert ('adapted' in out['cases']['m5_obs']) == (pdk == 'sky130A')           # sky130A: pin on the PDN pin layer, reported as adapted
    only = q.run_inverter_regression(tmp_path/'prep2', prepare_only=True, cases=['bands'], pdk=pdk)
    assert set(only['cases']) == {'bands'}
    with pytest.raises(ValueError, match='cases'):
        q.run_inverter_regression(tmp_path/'prep3', prepare_only=True, cases=['nope'], pdk=pdk)
    with pytest.raises(ValueError, match='pdk'):
        q.run_inverter_regression(tmp_path/'prep4', prepare_only=True, pdk='gf180')


# Decision pinned without native EDA. Strap phases are the observed top-level
# Metal5 centres from the generated PDN database of the failed run
# (20261115T165224-qualification-594e06e585cf/normal/runs/qualification/21-*):
# residues mod 12 um per net, Metal5 strap width 1.6 um.
STRAP_PITCH = 12.0
STRAP_WIDTH = 1.6
STRAP_PHASE = {'vss': 0.98, 'avdd_1': 4.28, 'avdd_0': 9.68}
MACRO_W, MACRO_H = 60.27, 83.01
VSS_BAND_LOCAL = [10.0, 1.705, 56.0, 3.705]  # bottom-edge VSS band (fixture offset 33, width 46)
VDD_BAND_LOCAL = [0.655, 79.135, 56.935, 81.135]  # Metal4 band of the failed run


def _nearest_strap_centre(net, value):
    phase = STRAP_PHASE[net]
    return phase + STRAP_PITCH * round((value - phase) / STRAP_PITCH)


@pytest.mark.parametrize('orientations', [('N', 'N'), ('S', 'FS')])
def test_vdd_is_vertical_west_column_and_vss_stays_on_bottom_band(orientations):
    macro = q.inverter_regression_macro_config()
    assert macro['pins']['vdd'] == {'edge': 'W'}
    assert macro['pins']['vss'] == {'edge': 'S', 'offset': 33.0, 'width': 46.0}
    assert macro['pins']['in']['edge'] == 'N' and macro['pins']['out']['edge'] == 'E'


@pytest.mark.parametrize('orientations', [('N', 'N'), ('S', 'FS')])
def test_vss_band_is_centred_on_a_vss_strap_in_each_orientation(orientations):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations)
    for child, orient in zip(cfg['children'], orientations):
        y = child['placement']['location'][1]
        x0, y0, x1, y1 = comp.oriented_rect(VSS_BAND_LOCAL, MACRO_W, MACRO_H, orient)
        band_centre = y + (y0 + y1) / 2
        strap = _nearest_strap_centre('vss', band_centre)
        assert abs(band_centre - strap) <= 0.5, (child['instance'], orient, band_centre, strap)
        # Overlap of the 1.6 um strap with the 2 um band must be at least 1.0 um.
        lo = max(strap - STRAP_WIDTH/2, y + y0); hi = min(strap + STRAP_WIDTH/2, y + y1)
        assert hi - lo >= 1.0


@pytest.mark.parametrize('orientations', [('N', 'N'), ('S', 'FS')])
def test_vdd_column_spans_macro_height_so_every_same_net_strap_crosses_it(orientations):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations)
    for child, orient in zip(cfg['children'], orientations):
        y = child['placement']['location'][1]
        # Column from the bottom to the top of the macro (edge band; lateral halo ~2 um).
        col = comp.oriented_rect([0.5, 2.0, 2.5, MACRO_H - 2.0], MACRO_W, MACRO_H, orient)
        lo, hi = y + col[1], y + col[3]
        net = child['connections']['vdd']
        strap_count = sum(1 for k in range(-1, 40)
                          if lo + STRAP_WIDTH/2 <= _nearest_strap_centre(net, lo) + k*STRAP_PITCH <= hi - STRAP_WIDTH/2)
        assert strap_count >= 5, (child['instance'], net, strap_count)


def test_the_two_vdd_domains_never_share_a_strap_and_vss_is_common():
    residues = sorted(STRAP_PHASE.items(), key=lambda kv: kv[1])
    for (na, pa), (nb, pb) in zip(residues, residues[1:] + residues[:1]):
        gap = (pb - pa) % STRAP_PITCH
        assert gap >= STRAP_WIDTH, (na, nb, gap)   # no overlap between different nets' straps
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'))
    assert [c['connections']['vdd'] for c in cfg['children']] == ['avdd_0', 'avdd_1']
    assert {c['connections']['vss'] for c in cfg['children']} == {'vss'}


# --- derived placement (no tabulated y) ---------------------------------------

def _grid_and_instances(case, pdk='gf180mcuD'):
    """Grid and instances of a case; call inside `composition.pdn_context(pdk)` (the `pdk_context` fixture)."""
    from mg import composition as c, pdn_bridge
    variant, orientations, xs = q.INVERTER_CASES[case]
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations, macro=variant, x_positions=xs, pdk=pdk)
    skeleton = q._inverter_composition_skeleton(pdk=pdk)
    grid = c.pdn_grid_for(skeleton, c._ports(skeleton['ports'] + skeleton['nets']))
    lef = pdn_bridge.parse_lef(q.inverter_fixture_lefs(pdk)[variant])
    instances = [dict(name=ch['instance'], lef=lef, location=ch['placement']['location'],
                      orientation=ch['placement']['orientation'],
                      nets={'vdd': ch['connections']['vdd'], 'vss': ch['connections']['vss']})
                 for ch in cfg['children']]
    return grid, instances


def test_magic_number_table_is_gone_and_locations_are_derived():
    assert not hasattr(q, 'INVERTER_Y_BY_ORIENTATION')
    # same phase as the hand-tuned values that passed natively (70.275 / 64.675), one pitch up
    normal = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'))
    transformed = q.inverter_regression_composition('macro/inverter.views.json', ('S', 'FS'))
    for child in normal['children']:
        assert (child['placement']['location'][1] - 70.275) % 12 == pytest.approx(0, abs=0.005) or \
               (child['placement']['location'][1] - 70.275) % 12 == pytest.approx(12, abs=0.005)
    for child in transformed['children']:
        assert (child['placement']['location'][1] - 64.675) % 12 == pytest.approx(0, abs=0.005) or \
               (child['placement']['location'][1] - 64.675) % 12 == pytest.approx(12, abs=0.005)


DIRECT_CASES = sorted(n for n, (variant, _, _) in q.INVERTER_CASES.items() if variant != 'short')
BRIDGE_CASES = sorted(n for n, (variant, _, _) in q.INVERTER_CASES.items() if variant == 'short')


@pytest.fixture
def pdk_context(pdk):
    from mg.composition import pdn_context
    with pdn_context(pdk):
        yield pdk


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('case', DIRECT_CASES)
def test_derived_locations_reach_every_supply_pin_of_every_instance(case, pdk, pdk_context):
    from mg import pdn_bridge
    grid, instances = _grid_and_instances(case, pdk)
    findings = pdn_bridge.check_supply_reach(grid, instances)
    assert {(f['instance'], f['pin']) for f in findings} == {('u0', 'vdd'), ('u0', 'vss'), ('u1', 'vdd'), ('u1', 'vss')}
    assert not pdn_bridge.channel_warnings(grid, instances)
    # the two VDD domains and the common VSS use distinct straps of their own nets
    used = {(f['instance'], f['pin']): {n for n, s in grid.straps() if s in [c['strap'] for c in f['contacts']]}
            for f in findings}
    assert used[('u0', 'vdd')] == {'avdd_0'} and used[('u1', 'vdd')] == {'avdd_1'}
    assert used[('u0', 'vss')] == used[('u1', 'vss')] == {'vss'}


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('case', BRIDGE_CASES)
def test_bridge_cases_need_a_bridge_for_vdd_and_not_for_vss(case, pdk, pdk_context):
    from mg import pdn_bridge
    grid, instances = _grid_and_instances(case, pdk)
    groups = pdn_bridge.check_supply_plan(grid, instances, bridges=q.INVERTER_BRIDGE_OPTIONS)
    assert {(f['instance'], f['pin']) for f in groups['direct']} == {('u0', 'vss'), ('u1', 'vss')}
    assert {(f['instance'], f['pin']) for f in groups['bridged']} == {('u0', 'vdd'), ('u1', 'vdd')}
    assert not groups['unreachable'] and not pdn_bridge.channel_findings(grid, instances)
    for item in groups['bridged']:
        assert item['bridges'] and all(b['rect_um'][3] - b['rect_um'][1] < 6 for b in item['bridges'])  # short stub, not a stripe
    # without the bridge stage the same placement is refused: the VDD column reaches no strap
    with pytest.raises(pdn_bridge.PowerReachError, match=r'u\d/vdd'):
        pdn_bridge.check_supply_reach(grid, instances)


@pytest.mark.parametrize('pdk', PDKS)
def test_bridge_cases_cover_unrotated_rotated_and_both_mirrors(pdk):
    assert sorted(o for case in BRIDGE_CASES for o in q.INVERTER_CASES[case][1]) == ['FN', 'FS', 'N', 'S']
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('S', 'FS'), macro='short', pdk=pdk)
    assert cfg['macro_power_bridges'] is True and cfg['power_bridge'] == q.INVERTER_BRIDGE_OPTIONS
    macro = q.inverter_short_macro_config(pdk)
    assert macro['pins']['vdd']['height'] == 8.0 and macro['pins']['vss'] == {'edge': 'E'}


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('case', BRIDGE_CASES)
def test_a_misplaced_bridge_case_is_refused_before_the_flow(case, pdk, tmp_path, monkeypatch):
    variant, orientations, xs = q.INVERTER_CASES[case]
    (tmp_path/'m').mkdir()
    manifest = synthetic_macro(tmp_path/'m', q.inverter_fixture_lefs(pdk)[variant], pdk)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent/rel)
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations, macro=variant, x_positions=xs, pdk=pdk)
    good = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'good')
    assert {p['pin'] for p in good['power_reach']['bridged']} == {'vdd'} and good['power_reach']['status'] == 'PASS'
    # Slide u1 until its VDD column neither touches a strap nor has a rail in its edge window.
    from mg.pdn_bridge import PowerReachError
    if pdk != 'gf180mcuD':
        # The sky130A supply pad is an 11 um plate (the whole connected pad is the pin), so within the 25 um edge window some rail
        # always exists at a 12 um strap pitch; a narrower window (the same selection rule, a smaller `edge_um`) makes a misplacement possible.
        cfg['power_bridge'] = dict(cfg.get('power_bridge') or q.INVERTER_BRIDGE_OPTIONS, edge_um=4.0)
        cfg['children'][0]['placement']['align_power'] = True              # u0 stays a valid placement under the narrow window
    base = cfg['children'][1]['placement']['location'][1]
    for step in range(1, 49):
        cfg['children'][1]['placement']['location'][1] = base + step*0.25
        try:
            comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path/f'slide{step}')
        except PowerReachError:
            break
    else:
        pytest.fail('no y within one pitch makes the VDD column unbridgeable')
    with pytest.raises(PowerReachError, match=r'u1/vdd .*cannot be bridged') as exc:
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'bad')
    assert not (tmp_path/'bad').exists() and exc.value.findings[0]['instance'] == 'u1'


@pytest.mark.parametrize('pdk', PDKS)
def test_bands_case_uses_horizontal_bands_for_both_supplies_and_off_tuned_positions(pdk):
    from mg import pdn_bridge
    lef = pdn_bridge.parse_lef(q.inverter_fixture_lefs(pdk)['bands'])
    pin_layer = pdn_layer_names(pdk)[0]
    for pin in ('vdd', 'vss'):
        rects = [r for layer, r in lef['pins'][pin]['shapes'] if layer == pin_layer]
        # wide, thin: a horizontal band. GF180 keeps its ratio of 10; on sky130A the main shape of the pin is the supply pad
        # (5.3 um tall over 47.1 um, the whole connected pad is exported as the pin polygon), so the ratio there is 8.
        ratio = 10 if pdk == 'gf180mcuD' else 8
        main = max(rects, key=lambda r: (r[2]-r[0])*(r[3]-r[1]))
        assert (main[2]-main[0]) > ratio*(main[3]-main[1])
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('FN', 'S'), macro='bands', pdk=pdk)
    assert [c['placement']['orientation'] for c in cfg['children']] == ['FN', 'S']
    xs = [c['placement']['location'][0] for c in cfg['children']]
    assert xs == [47.3, 213.9]                                                 # not the column fixtures' 50 / 220
    macro = q.inverter_band_macro_config(pdk)
    assert macro['outline'] == q.inverter_band_outline(pdk) and 'vdd' not in macro['pins'] and 'vss' not in macro['pins']
    if pdk == 'gf180mcuD':
        assert macro['outline'] == [60.27, 86.28]                              # the tuned GF180 heights stay pinned in its profile
    with pytest.raises(ValueError, match='requires'):
        q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), macro='bands', pdk=pdk)


def test_band_outlines_follow_the_congruence_rule_on_every_pdk():
    """GF180 pins 86.28 / 95.38 um; a PDK without pinned heights derives them: band spacing S is -(strap width + spacing) modulo
    the strap pitch (`far`: half a pitch), the height is S plus the generator's band-to-edge margin."""
    assert q.inverter_band_outline('gf180mcuD') == [60.27, 86.28] and q.inverter_band_outline('gf180mcuD', far=True) == [60.27, 95.38]
    inv = q._inverter_values('sky130A')
    pitch, step, margin = 12.0, 1.6 + 1.7, inv['band_margin_um']
    width, height = q.inverter_band_outline('sky130A')
    spacing = height - margin
    assert width == inv['band_width_um'] and height >= inv['band_min_height_um']
    assert (spacing + step) / pitch == pytest.approx(round((spacing + step) / pitch), abs=1e-6)       # S = n*pitch - step
    assert height - 12.0 < inv['band_min_height_um']                                                   # the smallest height that fits
    far_height = q.inverter_band_outline('sky130A', far=True)[1]
    assert (far_height - margin) / pitch % 1 == pytest.approx(0.5, abs=1e-6) and far_height >= inv['band_min_height_um']


@pytest.mark.parametrize('pdk', PDKS)
@pytest.mark.parametrize('case', DIRECT_CASES)
def test_a_misplaced_instance_is_rejected_with_instance_pin_and_strap(case, pdk, tmp_path, monkeypatch):
    variant, orientations, xs = q.INVERTER_CASES[case]
    (tmp_path/'m').mkdir()
    manifest = synthetic_macro(tmp_path/'m', q.inverter_fixture_lefs(pdk)[variant], pdk)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent/rel)
    cfg = q.inverter_regression_composition('macro/inverter.views.json', orientations, macro=variant, x_positions=xs, pdk=pdk)
    comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'good')            # derived: accepted
    cfg['children'][1]['placement']['location'][1] += 3.1                           # off the strap phase
    from mg.pdn_bridge import PowerReachError
    with pytest.raises(PowerReachError, match=r'u1/vss .*nearest vss strap') as exc:
        comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path/'bad')
    assert not (tmp_path/'bad').exists()
    assert exc.value.findings and exc.value.findings[0]['instance'] == 'u1'


def test_power_prediction_must_match_the_executed_floorplan(tmp_path):
    state = tmp_path/'runs/qualification/13-openroad-floorplan'
    state.mkdir(parents=True)
    (state/'state_out.json').write_text(json.dumps({'metrics': {'design__core__bbox': '6.72 15.68 393.12 223.44'}}))
    prediction = {'core_area': [6.72, 15.68, 393.12, 223.44]}
    ok = q.verify_power_prediction(tmp_path, ['qualification'], prediction)
    assert ok['status'] == 'PASS' and ok['actual_core'] == prediction['core_area']
    wrong = q.verify_power_prediction(tmp_path, ['qualification'], {'core_area': [6.72, 19.6, 393.12, 223.44]})
    assert wrong['status'] == 'FAIL'
    assert q.verify_power_prediction(tmp_path, ['missing'], prediction)['status'] == 'NOT RUN'
    assert q.verify_power_prediction(tmp_path, ['qualification'], None)['status'] == 'NOT RUN'
    assert q.qualification_status({'power_prediction_check': wrong, 'integration': {'status': 'PASS'},
                                   'dual_drc': {'status': 'PASS'}}) == 'FAIL'
