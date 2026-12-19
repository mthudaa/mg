"""One LibreLane integration case suite, two PDKs: what the profile `integration` block drives.

GF180 values must stay exactly what the calibrated flow used before the block existed; sky130A values come
from the same code path (composition, LibreLane config, PDN layer names, guard ring, standard-cell site,
corner). Nothing here runs EDA: native results belong to scripts/qualify_macro_integration.py.
"""
import json
from pathlib import Path

import pytest

from mg import composition as comp
from mg import output_paths, pdk_profile, pdn_bridge
from test_inverter_integration_regression import PDKS, pdn_layer_names, q, synthetic_macro

CASES = sorted(q.inverter_case_specs())


def prepared(case, pdk, tmp_path, monkeypatch):
    spec = q.inverter_case_specs(pdk)[case]
    (tmp_path / 'm').mkdir()
    manifest = synthetic_macro(tmp_path / 'm', q.inverter_fixture_lefs(pdk)[spec['macro']], pdk)
    monkeypatch.setattr(output_paths, '_artifact_path', lambda value, **kw: manifest)
    monkeypatch.setattr(output_paths, '_artifact_view', lambda mpath, rel: mpath.parent / rel)
    cfg = q.inverter_regression_composition('macro/inverter.views.json', spec['orientations'], macro=spec['macro'],
                                            x_positions=spec['x'], die=spec['die'], pdn=spec['pdn'], pdk=pdk)
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    return cfg, result, json.loads(Path(result['config']).read_text())


# --- the profile block -------------------------------------------------------------------------------------------

@pytest.mark.parametrize('pdk', PDKS)
def test_profile_declares_a_complete_integration_block(pdk):
    block = pdk_profile.load(pdk).integration
    assert {'librelane', 'guardring', 'pdn_layers', 'bridge', 'inverter'} <= set(block)
    assert {'pdk', 'std_cell_libraries', 'site_um', 'voltage_v', 'corner', 'lib_key', 'lib_file', 'views2_pdn'} <= set(block['librelane'])
    assert block['librelane']['pdk'] == pdk and pdk_profile.load(pdk).std_cell_library in block['librelane']['std_cell_libraries']
    assert set(block['pdn_layers']) >= {'pin', 'strap', 'lower', 'pin_cut', 'lower_cut', 'via_prefix', 'pin_gds', 'metals'}
    assert all(isinstance(v, (int, float)) for k, v in block['bridge'].items() if k not in ('calibrated', 'obstruction_spacing_um'))
    assert block['guardring'] in pdk_profile.load(pdk).macro_guardring_modes       # never a ring mode the PDK refuses
    assert comp.integration_pdks() == ['gf180mcuD', 'sky130A']
    with pytest.raises(pdk_profile.ProfileError, match='integration.nope'):
        pdk_profile.load(pdk).integration_section('nope')


def test_both_pdks_are_marked_calibrated_and_the_measured_sky130_values_are_pinned():
    assert pdk_profile.load('gf180mcuD').integration['calibrated'] is True
    assert pdk_profile.load('gf180mcuD').integration['bridge']['calibrated'] is True
    sky = pdk_profile.load('sky130A').integration
    assert sky['calibrated'] is True and sky['bridge']['calibrated'] is True        # native probes + 13/13 native cases (calibration/)
    assert sky['bridge']['via_keepout_um'] >= 0.8                                    # sky130 via4 spacing
    # probe: pdngen contacts a met4 pin at a 1.43 um strap overlap and not at 1.41 um = via4 0.8 + 2 x met5 enclosure 0.31
    assert sky['bridge']['min_contact_um'] == 1.42 and 0 < sky['bridge']['macro_grid_min_overlap_um'] <= 0.02


def test_gf180_integration_values_are_the_constants_the_flow_used_before():
    block = pdk_profile.load('gf180mcuD').integration
    ll = block['librelane']
    assert (ll['voltage_v'], ll['corner']) == (3.3, 'nom_tt_025C_3v30')
    assert ll['lib_file'].format(library='gf180mcu_fd_sc_mcu7t5v0') == \
        'pdk_dir::libs.ref/gf180mcu_fd_sc_mcu7t5v0/lib/gf180mcu_fd_sc_mcu7t5v0__tt_025C_3v30.lib'
    assert ll['views2_pdn'] == {'PDN_VPITCH': 12.0, 'PDN_HPITCH': 12.0, 'PDN_VOFFSET': 6.0, 'PDN_HOFFSET': 6.0,
                                'PDN_HORIZONTAL_HALO': 1.0, 'PDN_VERTICAL_HALO': 1.0, 'KLAYOUT_CONFLICT_RESOLUTION': 'OverwriteCell'}
    assert comp.SITE_UM['gf180mcu_fd_sc_mcu7t5v0'] == (0.56, 3.92) and comp.SITE_UM['gf180mcu_fd_sc_mcu9t5v0'] == (0.56, 5.04)
    assert {k: ll['views2_pdn'][k] for k in comp.VIEWS2_PDN} == comp.VIEWS2_PDN
    assert block['guardring'] == 'dnwell'
    assert (block['pdn_layers']['pin'], block['pdn_layers']['strap'], block['pdn_layers']['lower']) == ('Metal4', 'Metal5', 'Metal3')
    assert (block['pdn_layers']['pin_cut'], block['pdn_layers']['lower_cut'], block['pdn_layers']['via_prefix']) == ('Via4', 'Via3', 'via4_5_')
    assert block['pdn_layers']['pin_gds'] == [46, 0]
    assert block['inverter']['band_outline_um'] == [60.27, 86.28] and block['inverter']['far_outline_um'] == [60.27, 95.38]
    assert block['inverter']['router'] == {'device_connection_layers': ['met1', 'met2'], 'routing_layers': ['met2', 'met3', 'met4'],
                                           'access_layer': 'met3', 'supply_rail_layer': 'met4'}
    assert (block['inverter']['signal_pin_glayer'], block['inverter']['lower_pin_glayer'], block['inverter']['strap_pin_glayer']) == \
        ('met3', 'met3', 'met5')
    assert comp.pdn_settings('gf180mcuD') == dict(pdn_bridge._DEFAULTS, obstruction_spacing_um=(0.23, 0.29))


def test_sky130_layer_names_are_the_physical_names_of_the_glayers_the_flow_uses():
    sky = pdk_profile.load('sky130A')
    block = sky.integration
    pin, strap, lower = block['pdn_layers']['pin'], block['pdn_layers']['strap'], block['pdn_layers']['lower']
    assert (pin, strap, lower) == ('met4', 'met5', 'met3')
    router = block['inverter']['router']
    assert sky.physical_layer(router['supply_rail_layer']) == pin                    # rails and supply pins: physical met4 = glayer met5
    assert sky.lef_layer(block['inverter']['lower_pin_glayer']) == lower              # one layer below the pin layer
    assert sky.lef_layer(block['inverter']['strap_pin_glayer']) == pin                # adapted: physical met5 is not drawable
    assert block['inverter']['strap_pin_adapted'] is True
    assert tuple(block['pdn_layers']['pin_gds']) == sky.layer_gds('met5')
    # every drawable metal maps back to a glayer; physical met5 (the PDN strap layer) is routed by LibreLane only
    assert [n for n in block['pdn_layers']['metals'] if not sky.glayer_for_lef(n)] == ['met5']
    assert pdk_profile.load('gf180mcuD').glayer_for_lef('Metal4') == 'met4' and sky.glayer_for_lef('met4') == 'met5' \
        and sky.glayer_for_lef('li1') == 'met1' and sky.glayer_for_lef('via') is None


def test_the_case_table_is_one_table_for_both_pdks():
    gf, sky = q.inverter_case_specs('gf180mcuD'), q.inverter_case_specs('sky130A')
    assert set(gf) == set(sky) and len(gf) == 13
    for name in gf:
        assert {k: v for k, v in gf[name].items() if k != 'die'} == {k: v for k, v in sky[name].items() if k != 'die'}
    assert {n for n in gf if gf[n]['die'] != sky[n]['die']} == set()                   # both profiles carry the same alt_die
    assert gf['alt_die']['die'] == (346.64, 325.36)
    with pytest.raises(ValueError, match='pdk'):
        q.inverter_case_specs('gf180')


# --- compositions and LibreLane configs ------------------------------------------------------------------------------

@pytest.mark.parametrize('case', CASES)
def test_sky130_composition_validates_and_prepares_with_sky130_values(case, tmp_path, monkeypatch):
    cfg, result, ll = prepared(case, 'sky130A', tmp_path, monkeypatch)
    spec = q.inverter_case_specs('sky130A')[case]
    assert cfg['pdk'] == 'sky130A' and result['power_reach']['status'] == 'PASS' and not result['power_reach']['unreachable']
    assert (ll['PDK'], ll['STD_CELL_LIBRARY']) == ('sky130A', 'sky130_fd_sc_hd')
    assert (ll['VDD_PIN_VOLTAGE'], ll['DEFAULT_CORNER'], ll['STA_CORNERS']) == (1.8, 'nom_tt_025C_1v80', ['nom_tt_025C_1v80'])
    assert ll['TIMING_VIOLATION_CORNERS'] == ['nom_tt_025C_1v80']
    assert ll['LIB'] == {'*_tt_025C_1v80': ['pdk_dir::libs.ref/sky130_fd_sc_hd/lib/sky130_fd_sc_hd__tt_025C_1v80.lib']}
    assert ll['KLAYOUT_CONFLICT_RESOLUTION'] == 'OverwriteCell'
    assert (ll['PDN_HWIDTH'], ll['PDN_HSPACING']) == ((spec['pdn'] or {}).get('hwidth', 1.6), (spec['pdn'] or {}).get('hspacing', 1.7))
    assert ll['PDN_VPITCH'] == (spec['pdn'] or {}).get('vpitch', 12.0)                 # a case's own pitch overrides the views/2 recipe
    # the macro fence is drawn on the PDN pin layer of this PDK
    assert ll['PDN_OBSTRUCTIONS'] and {o[0] for o in ll['PDN_OBSTRUCTIONS']} == {'met4'}
    # the core is the one of the sky130_fd_sc_hd site (0.46 x 2.72), not of the GF180 site
    assert result['power_reach']['core_area'] == pdn_bridge.core_area([0, 0, *spec['die']], (0.46, 2.72))
    assert ll['DIE_AREA'] == [0, 0, spec['die'][0], spec['die'][1]]
    assert [ll['MACROS']['inverter']['instances'][f'u{i}']['orientation'] for i in range(2)] == list(spec['orientations'])


@pytest.mark.parametrize('case', CASES)
def test_gf180_composition_values_are_unchanged(case, tmp_path, monkeypatch):
    cfg, result, ll = prepared(case, 'gf180mcuD', tmp_path, monkeypatch)
    spec = q.inverter_case_specs('gf180mcuD')[case]
    assert cfg['pdk'] == 'gf180mcuD' and result['power_reach']['status'] == 'PASS'
    assert (ll['PDK'], ll['STD_CELL_LIBRARY']) == ('gf180mcuD', 'gf180mcu_fd_sc_mcu7t5v0')
    assert (ll['VDD_PIN_VOLTAGE'], ll['DEFAULT_CORNER'], ll['STA_CORNERS']) == (3.3, 'nom_tt_025C_3v30', ['nom_tt_025C_3v30'])
    assert ll['LIB'] == {'*_tt_025C_3v30': ['pdk_dir::libs.ref/gf180mcu_fd_sc_mcu7t5v0/lib/gf180mcu_fd_sc_mcu7t5v0__tt_025C_3v30.lib']}
    assert ll['KLAYOUT_CONFLICT_RESOLUTION'] == 'OverwriteCell'
    assert ('PDN_HWIDTH' in ll) == bool((spec['pdn'] or {}).get('hwidth'))               # GF180 never pins widths unless the case does
    assert {o[0] for o in ll['PDN_OBSTRUCTIONS']} == {'Metal4'}
    assert result['power_reach']['core_area'] == pdn_bridge.core_area([0, 0, *spec['die']], (0.56, 3.92))


@pytest.mark.parametrize('pdk', PDKS)
def test_default_standard_cell_library_and_site_follow_the_pdk(pdk):
    profile = pdk_profile.load(pdk)
    config = dict(pdk=pdk, die_area=[0, 0, 400, 240])
    assert comp.pdn_core_area(config) == pdn_bridge.core_area([0, 0, 400, 240], comp.SITE_UM[profile.std_cell_library])
    assert comp.SITE_UM['sky130_fd_sc_hd'] == (0.46, 2.72)
    assert set(comp.views2_grid_keys(pdk)) >= {'PDN_HPITCH', 'PDN_HOFFSET', 'PDN_VPITCH', 'PDN_VOFFSET'}
    assert ('PDN_HWIDTH' in comp.views2_grid_keys(pdk)) == (pdk == 'sky130A')          # sky130A pins width/spacing, GF180 keeps its defaults


@pytest.mark.parametrize('pdk', PDKS)
def test_every_macro_variant_uses_the_ring_mode_the_pdk_accepts(pdk):
    modes = pdk_profile.load(pdk).macro_guardring_modes
    for make in (q.inverter_regression_macro_config, q.inverter_band_macro_config, q.inverter_short_macro_config,
                 q.inverter_far_macro_config, q.inverter_m3short_macro_config, q.inverter_m5col_macro_config):
        assert make(pdk)['guardring'] in modes
    assert q.inverter_regression_macro_config('sky130A')['guardring'] == 'ordinary'
    assert q.inverter_regression_macro_config('gf180mcuD')['guardring'] == 'dnwell'


@pytest.mark.parametrize('pdk', PDKS)
def test_pin_layers_of_the_special_macro_variants_follow_the_profile(pdk):
    inv = q._inverter_values(pdk)
    assert q.inverter_m3short_macro_config(pdk)['pins']['vdd']['layer'] == inv['lower_pin_glayer']
    assert q.inverter_m5col_macro_config(pdk)['pins']['in']['layer'] == inv['strap_pin_glayer']
    assert q.inverter_regression_macro_config(pdk)['pins']['in']['layer'] == inv['signal_pin_glayer']
    if pdk == 'gf180mcuD':
        assert (inv['lower_pin_glayer'], inv['strap_pin_glayer']) == ('met3', 'met5')
    else:   # one glayer below / at the PDN pin layer (glayer met5 = physical met4)
        assert (inv['lower_pin_glayer'], inv['strap_pin_glayer']) == ('met4', 'met5')


# --- helpers that read or name PDN layers --------------------------------------------------------------------------------

def test_via_hazard_parser_uses_the_pdks_via_prefix():
    def hazard_text(prefix):
        return ('UNITS DISTANCE MICRONS 1000 ;\nSPECIALNETS 1 ;\n - vss ( * vss ) \n'
                f'   ( 1000 2000 ) {prefix}100_200_1_1_1_1\n   ( 1020 2000 ) {prefix}100_300_1_1_1_1 ;\nEND SPECIALNETS\n')
    assert len(q.overlapping_via_hazards(hazard_text('via4_5_'))) == 1                    # the GF180 default
    assert q.overlapping_via_hazards(hazard_text('via5_6_')) == []                        # another PDK's vias are not counted
    assert len(q.overlapping_via_hazards(hazard_text('via5_6_'), 'via5_6_')) == 1


def test_lef_interface_names_gLayout_layers_for_each_pdk():
    from mg.composite_bundle import lef_interface
    template = ('MACRO m\n SIZE 10 BY 20 ;\n PIN a\n DIRECTION INOUT ;\n USE POWER ;\n PORT\n LAYER {pin} ;\n RECT 1 1 3 9 ;\n'
                ' LAYER {low} ;\n RECT 5 1 7 9 ;\n END\n END a\nEND m\n')
    gf = lef_interface(template.format(pin='Metal4', low='Metal3'))
    assert [s['layer'] for s in gf['pins'][0]['shapes']] == ['met4', 'met3']
    assert lef_interface(template.format(pin='Metal4', low='Metal3'), 'gf180mcuD') == gf
    sky = lef_interface(template.format(pin='met4', low='met3'), 'sky130A')
    assert [s['layer'] for s in sky['pins'][0]['shapes']] == ['met5', 'met4']             # physical met4/met3 = glayer met5/met4
    assert sky['pins'][0]['kind'] == 'power'


def test_supply_access_corridors_read_the_pdn_pin_layer_of_the_pdk(tmp_path):
    import klayout.db as db
    from mg.macro_access import open_bottom_power_access
    for pdk, gds_layer, lef_layer in (('gf180mcuD', (46, 0), 'Metal4'), ('sky130A', (71, 20), 'met4')):
        l = db.Layout(); l.dbu = .001; c = l.create_cell('macro'); m = l.layer(*gds_layer)
        for x in (2, 8):
            c.shapes(m).insert(db.Box(x * 1000, 5000, (x + 1) * 1000, 39000))
        gds = tmp_path / f'{pdk}.gds'; l.write(str(gds))
        text = 'MACRO macro\n SIZE 10 BY 40 ;\n'
        for pin, x, use in [('vdd', 2, 'POWER'), ('vss', 8, 'GROUND')]:
            text += f' PIN {pin}\n DIRECTION INOUT ;\n USE {use} ;\n PORT\n LAYER {lef_layer} ;\n RECT {x} 5 {x+1} 39 ;\n END\n END {pin}\n'
        text += f' OBS\n LAYER {lef_layer} ;\n RECT 0 0 10 40 ;\n END\nEND macro\n'
        revised, report = open_bottom_power_access(gds, 'macro', text, pdk=pdk)
        assert report['status'] == 'PASS' and report['cleared_obstruction_area_um2'] == 10
        assert f'LAYER {lef_layer} ;' in revised and len(report['corridors']) == 2


def test_prepare_case_accepts_only_manifests_of_its_pdk(tmp_path):
    manifest = synthetic_macro(tmp_path, pdk='gf180mcuD')
    with pytest.raises(ValueError, match='only qualified-interface sky130A macro manifests'):
        q.prepare_case([manifest], tmp_path / 'o', root=tmp_path, pdk='sky130A')
    with pytest.raises(ValueError, match='pdk'):
        q.prepare_case([manifest], tmp_path / 'o2', root=tmp_path, pdk='gf180')


def test_pdk_install_path_never_takes_another_pdks_directory(monkeypatch, tmp_path):
    monkeypatch.setenv('PDK_ROOT', str(tmp_path / 'root'))
    monkeypatch.setenv('PDKPATH', str(tmp_path / 'elsewhere' / 'gf180mcuD'))
    assert q.pdk_install_path('gf180mcuD') == (tmp_path / 'elsewhere' / 'gf180mcuD').resolve()
    assert q.pdk_install_path('sky130A') == (tmp_path / 'root' / 'sky130A').resolve()      # PDKPATH names the GF180 tree
    monkeypatch.setenv('PDKPATH', str(tmp_path / 'x' / 'sky130A'))
    assert q.pdk_install_path('sky130A') == (tmp_path / 'x' / 'sky130A').resolve()
    monkeypatch.delenv('PDKPATH')
    assert q.pdk_install_path('gf180mcuD') == (tmp_path / 'root' / 'gf180mcuD').resolve()


def test_magic_gf180_adapters_are_inert_for_sky130(tmp_path):
    pdk = tmp_path / 'sky130A'
    (pdk / 'libs.tech/magic').mkdir(parents=True)
    (pdk / 'libs.tech/magic/sky130A.tech').write_text('tech sky130A\n')
    assert q.prepare_container_magic(tmp_path / 'out', pdk, name='sky130A') is None
    raw = tmp_path / 'raw.spice'
    raw.write_text('.subckt top a\nQ1 c b e s sky130_fd_pr__pnp_05v5_W3p40L3p40\n.ends\n')
    assert q.normalize_container_pnp(raw, tmp_path, pdk, 'sky130', 'sky130A').get('checked_count', 0) == 0
    assert raw.read_text().startswith('.subckt top a\nQ1 c b e s')


def test_streamed_container_transport_carries_the_requested_pdk(monkeypatch, tmp_path):
    """The streamed transport is PDK-aware: neither PDK is refused, each gets its own install path and name."""
    import mg.container_workspace as cw
    monkeypatch.setenv('MG_CONTAINER_TRANSPORT', 'stream')
    seen = []
    monkeypatch.setattr(cw, 'execute_streamed', lambda argv, **kw: seen.append((argv, kw)) or {'status': 'PASS', 'transport': 'stream'})
    for name in ('sky130A', 'gf180mcuD'):
        out = q._execute(['docker', 'run', q.IMAGE, 'librelane', '--manual-pdk', '--pdk', name], tmp_path / 'log', 5)
        assert out['status'] == 'PASS'
        argv, kw = seen[-1]
        assert kw['pdk_name'] == name and kw['pdk'] == q.pdk_install_path(name)
        assert argv == ['librelane', '--manual-pdk', '--pdk', name] and kw['image'] == q.IMAGE
    out = q._execute(['docker', 'run', q.IMAGE, 'librelane'], tmp_path / 'log', 5)       # no --pdk: the default PDK
    assert seen[-1][1]['pdk_name'] == 'gf180mcuD'


def test_an_unavailable_transport_is_the_qualification_status_not_a_failure():
    assert q.qualification_status({'integration': {'status': 'NOT AVAILABLE', 'reason': 'x'}, 'dual_drc': {'status': 'NOT RUN'}}) == 'NOT AVAILABLE'
    assert q.qualification_status({'integration': {'status': 'FAIL'}}) == 'FAIL'     # a real failure keeps its label


def test_main_rejects_a_pdk_that_differs_from_the_composition(tmp_path, monkeypatch):
    cfg = q.inverter_regression_composition('macro/inverter.views.json', ('N', 'N'), pdk='sky130A')
    # the argument check happens before any macro file is read
    monkeypatch.setattr('mg.composition.local_path', lambda root, value, **kw: tmp_path / 'c.json')
    (tmp_path / 'c.json').write_text(json.dumps(cfg))
    with pytest.raises(SystemExit):
        q.main(['--composition', 'c.json', '--pdk', 'gf180mcuD', '--prepare-only', '--outdir', str(tmp_path / 'o')])
    with pytest.raises(SystemExit):
        q.main(['--inverter-regression', '--pdk', 'gf180'])


def test_hier_lvs_selects_pdk_and_case_and_checks_the_matching_availability(monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location('qualify_hier_lvs_pdk', Path(__file__).parents[1] / 'scripts/qualify_hier_lvs.py')
    h = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h)
    seen = []
    monkeypatch.setattr(h, 'composition_available', lambda *a: seen.append(a) or {'status': 'NOT AVAILABLE', 'reason': 'x'})
    assert h.main(['--out', str(tmp_path / 'a'), '--pdk', 'sky130A', '--case', 'quarter']) == 3
    assert h.main(['--out', str(tmp_path / 'b')]) == 3
    assert seen == [('sky130A',), ()]
    summary = json.loads((tmp_path / 'a' / 'summary.json').read_text())
    assert summary['pdk'] == 'sky130A' and summary['case'] == 'quarter'
    with pytest.raises(SystemExit):
        h.main(['--out', str(tmp_path / 'c'), '--case', 'no_such_case'])
    calls = []
    runner = h._integration_runner()
    monkeypatch.setattr(runner, 'run_inverter_regression',
                        lambda out, timeout, **kw: calls.append(kw) or {'status': 'FAIL', 'cases': {}})
    monkeypatch.setattr(h, '_integration_runner', lambda: runner)
    h.compose_parent(tmp_path / 'd', 5, 'band_far', 'sky130A')
    assert calls == [{'cases': ['band_far'], 'pdk': 'sky130A'}]


def test_obstruction_metal_touching_a_supply_pin_belongs_to_its_net():
    """The sky130A exporter writes the plate around a supply band as pin halo + obstruction strips: that metal is the pin's own."""
    pin = lambda net, rect: dict(net=net, kind='pin', rect=rect)
    obs = lambda rect: dict(net=None, kind='obs', rect=rect)
    items = [pin('avdd_0', [0, 10, 10, 12]), obs([0, 12, 10, 13]), obs([0, 13, 10, 14]),   # chained strips above the vdd band
             obs([0, 20, 10, 21]),                                                          # clear of every pin
             pin('vss', [0, 0, 10, 2]), obs([0, 2, 10, 3]),
             obs([0, 5, 10, 6]), pin('vss', [0, 6, 10, 8]),                                 # abuts vss only
             pin('avdd_0', [20, 0, 30, 2]), obs([30, 0, 31, 2]), pin('vss', [31, 0, 40, 2])]  # joins two nets: stays a conflict
    out = pdn_bridge.adopt_connected_metal(items)
    assert [o['net'] for o in out[:4]] == ['avdd_0', 'avdd_0', 'avdd_0', None]
    assert [o['net'] for o in out[4:8]] == ['vss', 'vss', 'vss', 'vss']
    assert out[9]['net'] is None and out[9]['kind'] == 'obs'
    # a signal pin never connects anything and is never adopted, even between a supply pin and obstruction metal
    sig = pdn_bridge.adopt_connected_metal([pin('avdd_0', [0, 0, 10, 2]), dict(net=None, kind='signal', rect=[0, 2, 10, 3]), obs([0, 3, 10, 4])])
    assert [o['net'] for o in sig] == ['avdd_0', None, None]
    assert [o['rect'] for o in out] == [i['rect'] for i in items] and items[1]['net'] is None   # the input is not modified


# A GF180 macro as the generator emits it (outputs/.../gf180-prepare-baseline/macro-short/inverter.lef, Metal4 only): the VSS column
# is continued by two OBS slivers that abut it, and an unrelated OBS polygon with an odd number of vertices is not part of this LEF.
GENERATED_GF180_SHORT = """MACRO inverter
  SIZE 60.27 BY 83.01 ;
  PIN vdd
    DIRECTION INOUT ;
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.695 8 3.695 16 ;
      POLYGON 3.815 16.005 1.575 16.005 1.575 7.675 3.815 7.675 ;
    END
  END vdd
  PIN vss
    DIRECTION INOUT ;
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 56.505 0.605 58.505 79.625 ;
      POLYGON 58.625 80.225 56.385 80.225 56.385 0.005 58.625 0.005 ;
    END
  END vss
  OBS
    LAYER Metal4 ;
      POLYGON 58.625 80.385 56.385 80.385 56.385 80.225 58.625 80.225 ;
      POLYGON 8.195 31.695 7.635 31.695 7.635 11.995 8.195 11.995 ;
      POLYGON 58.625 0 58.625 0.005 56.385 0.005 56.385 0 ;
  END
END inverter
"""
SLIVERS = ([56.385, 80.225, 58.625, 80.385], [56.385, 0, 58.625, 0.005])
# The sky130A generator's supply-band plate: pin halo plus an 11-vertex OBS frame that retraces one slit edge.
ODD_POLYGON = [(6.15, 59.1), (0.85, 59.1), (0.85, 1.95), (1.75, 1.95), (1.75, 58.25), (5.25, 58.25), (5.25, 1.95), (1.75, 1.95),
               (0.85, 1.95), (0.85, 0.85), (6.15, 0.85)]


def _short_instance(pdk):
    from mg.composite_bundle import lef_glayer  # noqa: F401  (layer names: GF180 text is translated for sky130A)
    text = GENERATED_GF180_SHORT
    if pdk == 'sky130A':
        text = text.replace('Metal4', 'met4')
    return dict(name='u0', lef=pdn_bridge.parse_lef(text), location=[50.0, 76.0], orientation='N', nets={'vdd': 'avdd_0', 'vss': 'vss'})


def _grid():
    return pdn_bridge.PdnGrid(pdn_bridge.core_area([0, 0, 400, 240], (0.56, 3.92)), ['avdd_0', 'avdd_1'], 'vss',
                              hpitch=12, hoffset=6, vpitch=12, voffset=6)


def _vss_obstruction_nets(pdk):
    from mg import composition
    with composition.pdn_context(pdk):
        inst = _short_instance(pdk)
        out = pdn_bridge.power_obstacles(_grid(), [inst])
        w, h = inst['lef']['size']
        placed = [pdn_bridge.place_rect(r, w, h, 'N', inst['location']) for r in SLIVERS]
        return [next(o['net'] for o in out if o['kind'] == 'obs' and all(abs(a - b) < 1e-6 for a, b in zip(o['rect'], rect))) for rect in placed]


def test_the_adoption_of_connected_obstruction_metal_is_a_profile_setting():
    assert pdk_profile.load('gf180mcuD').integration['bridge']['adopt_connected_obstructions'] is False
    assert pdk_profile.load('sky130A').integration['bridge']['adopt_connected_obstructions'] is False   # LibreLane IllegalOverlap
    assert comp.pdn_settings('gf180mcuD')['adopt_connected_obstructions'] is False
    assert comp.pdn_settings('sky130A')['adopt_connected_obstructions'] is False
    assert pdn_bridge.active_settings()['adopt_connected_obstructions'] is False            # the module default is GF180's


def test_gf180_never_adopts_obstruction_slivers_of_a_generated_macro():
    """On a generated GF180 macro the OBS slivers that continue the VSS column stay foreign (net None) metal."""
    assert _vss_obstruction_nets('gf180mcuD') == [None, None]


def test_sky130_does_not_adopt_obstruction_slivers_by_default():
    """LibreLane's Checker.IllegalOverlap rejects metal over a LEF obstruction even of the same net, so adoption is off."""
    assert _vss_obstruction_nets('sky130A') == [None, None]


def test_sky130_adopts_the_obstruction_slivers_that_continue_a_supply_pin_when_enabled():
    """The function itself still adopts when a profile turns the setting on."""
    enabled = dict(comp.pdn_settings('sky130A'), adopt_connected_obstructions=True)
    with pdn_bridge.configured(enabled):
        inst = _short_instance('sky130A')
        out = pdn_bridge.power_obstacles(_grid(), [inst])
        w, h = inst['lef']['size']
        placed = [pdn_bridge.place_rect(r, w, h, 'N', inst['location']) for r in SLIVERS]
        nets = [next(o['net'] for o in out if o['kind'] == 'obs' and all(abs(a - b) < 1e-6 for a, b in zip(o['rect'], rect)))
                for rect in placed]
    assert nets == ['vss', 'vss']


def test_obstruction_adoption_follows_the_setting_in_the_container_program_too():
    """run() routes the shapes through the same function with the settings it was handed."""
    items = [dict(net='vss', kind='pin', rect=[0, 0, 2, 10]), dict(net=None, kind='obs', rect=[0, 10, 2, 10.2])]
    enabled = dict(comp.pdn_settings('sky130A'), adopt_connected_obstructions=True)
    for settings, expected in ((None, None), (comp.pdn_settings('gf180mcuD'), None), (comp.pdn_settings('sky130A'), None),
                               (enabled, 'vss')):
        with pdn_bridge.configured(settings):
            assert pdn_bridge.obstruction_items(items)[1]['net'] == expected


def test_a_signal_pin_touching_a_supply_pin_stays_a_conflict_with_adoption_enabled():
    """With adoption switched on (sky130A's profile has it off since LibreLane rejects metal over OBS) signal pins are never adopted."""
    from mg import composition
    lef = ('MACRO m\n  SIZE 20 BY 40 ;\n'
           '  PIN vdd\n    USE POWER ;\n    PORT\n      LAYER met4 ;\n      RECT 0 10 10 12 ;\n    END\n  END vdd\n'
           '  PIN sig\n    USE SIGNAL ;\n    PORT\n      LAYER met4 ;\n      RECT 0 12 10 14 ;\n    END\n  END sig\n'
           '  OBS\n    LAYER met4 ;\n      RECT 0 14 10 15 ;\n      RECT 0 9 10 10 ;\n  END\nEND m\n')
    enabled = dict(composition.pdn_settings('sky130A'), adopt_connected_obstructions=True)
    with composition.pdn_context('sky130A'), pdn_bridge.configured(enabled):
        inst = dict(name='u0', lef=pdn_bridge.parse_lef(lef), location=[100.0, 100.0], orientation='N', nets={'vdd': 'avdd_0'})
        out = pdn_bridge.power_obstacles(_grid(), [inst])
        macro = {tuple(o['rect']): o for o in out if o['kind'] != 'pdn'}
        assert macro[(100.0, 112.0, 110.0, 114.0)]['kind'] == 'signal' and macro[(100.0, 112.0, 110.0, 114.0)]['net'] is None
        assert macro[(100.0, 114.0, 110.0, 115.0)]['net'] is None        # touches only the signal pin: not adopted
        assert macro[(100.0, 109.0, 110.0, 110.0)]['net'] == 'avdd_0'      # touches the supply pin: adopted
        assert macro[(100.0, 110.0, 110.0, 112.0)]['net'] == 'avdd_0'
        crossing = [101.0, 111.0, 103.0, 116.0]                          # a vdd stub through the signal pin
        assert pdn_bridge.power_conflict(crossing, 'avdd_0', out, 0.5)['kind'] == 'signal'


def test_odd_vertex_polygons_are_rejected_on_gf180_and_accepted_on_sky130():
    from mg import composition
    lef = 'MACRO m\n  SIZE 20 BY 70 ;\n  OBS\n    LAYER {0} ;\n      POLYGON ' + ' '.join(f'{x} {y}' for x, y in ODD_POLYGON) + ' ;\n  END\nEND m\n'
    with composition.pdn_context('gf180mcuD'):
        with pytest.raises(ValueError, match='malformed rectilinear polygon'):
            pdn_bridge.parse_lef(lef.format('Metal4'))
        with pytest.raises(ValueError, match='malformed rectilinear polygon'):
            pdn_bridge.rectilinear_rects(ODD_POLYGON)
    with composition.pdn_context('sky130A'):
        parsed = pdn_bridge.parse_lef(lef.format('met4'))
        assert len(parsed['obs']) == 4
        assert pdn_bridge.rectilinear_rects(ODD_POLYGON) == [[0.85, 0.85, 6.15, 1.95], [0.85, 1.95, 1.75, 58.25],
                                                             [5.25, 1.95, 6.15, 58.25], [0.85, 58.25, 6.15, 59.1]]
        with pytest.raises(ValueError, match='malformed rectilinear polygon'):        # still rejected: odd and not collinear
            pdn_bridge.rectilinear_rects([(0, 0), (1, 0), (1, 1), (0, 1), (0.5, 0.5)])
    assert pdn_bridge.active_settings()['accept_degenerate_polygons'] is False
    assert pdk_profile.load('gf180mcuD').integration['bridge']['accept_degenerate_polygons'] is False
    assert pdk_profile.load('sky130A').integration['bridge']['accept_degenerate_polygons'] is True


def test_gf180_lef_naming_matches_the_profile():
    """composite_bundle / macro_access resolve GF180 without loading the profile; the literals must equal its values."""
    from mg.composite_bundle import lef_glayer
    profile = pdk_profile.load('gf180mcuD')
    layers = profile.integration['pdn_layers']
    to_glayer = lef_glayer('gf180mcuD')
    assert [to_glayer(name) for name in layers['metals']] == [profile.glayer_for_lef(name) for name in layers['metals']] \
        == ['met1', 'met2', 'met3', 'met4', 'met5']
    assert to_glayer('Via4') is None and to_glayer('met4') is None
    assert (layers['pin'], profile.glayer_for_lef(layers['pin']), tuple(layers['pin_gds'])) == ('Metal4', 'met4', (46, 0))
    sky = lef_glayer('sky130A')
    assert [sky(name) for name in ('li1', 'met1', 'met4', 'met5')] == ['met1', 'met2', 'met5', 'met6']      # physical met5 gets the profile's pseudo glayer (unmapped_metals)


def test_sky130_interface_geometry_is_checked_on_the_layer_the_lef_names(tmp_path):
    """LEF `met3` is gLayout met4 (GDS 70/20) and LEF `met5` is a metal gLayout cannot draw (72/20): both are looked up on the
    layer the LEF names. A LEF-keyed alias used to look a `met3` pin up on 71/20 and inherit the previous LAYER for `met5`."""
    import gdstk
    from mg.composite_bundle import check_interface_geometry, lef_interface
    lef = ('MACRO m\n SIZE 40 BY 40 ;\n PIN a\n DIRECTION INPUT ;\n USE SIGNAL ;\n PORT\n LAYER met3 ;\n RECT 0 10 1 11 ;\n END\n END a\n'
           ' PIN vdd\n DIRECTION INOUT ;\n USE POWER ;\n PORT\n LAYER met4 ;\n RECT 5 5 7 30 ;\n END\n PORT\n LAYER met5 ;\n RECT 0 20 40 22 ;\n END\n END vdd\nEND m\n')
    interface = lef_interface(lef, 'sky130A')
    assert [(s['layer']) for p in interface['pins'] for s in p['shapes']] == ['met4', 'met5', 'met6']
    lib = gdstk.Library(); cell = lib.new_cell('m')
    for (layer, dt), box in (((70, 20), (0, 10, 1, 11)), ((71, 20), (5, 5, 7, 30)), ((72, 20), (0, 20, 40, 22))):
        cell.add(gdstk.rectangle(box[:2], box[2:], layer=layer, datatype=dt))
    gds = tmp_path / 'm.gds'; lib.write_gds(str(gds))
    assert check_interface_geometry(gds, 'm', interface, pdk='sky130A')['status'] == 'PASS'
    bad = gdstk.Library(); cell = bad.new_cell('m')                       # the met5 strap is absent: the check must notice
    for (layer, dt), box in (((70, 20), (0, 10, 1, 11)), ((71, 20), (5, 5, 7, 30)), ((71, 20), (0, 20, 40, 22))):
        cell.add(gdstk.rectangle(box[:2], box[2:], layer=layer, datatype=dt))
    bad_gds = tmp_path / 'bad.gds'; bad.write_gds(str(bad_gds))
    with pytest.raises(ValueError, match='pin vdd has uncovered GDS access geometry'):
        check_interface_geometry(bad_gds, 'm', interface, pdk='sky130A')


def test_supply_access_envelope_is_a_profile_value_and_gf180_keeps_its_bound():
    from mg.outputs import _access_reach
    gf, sky = {'pdk': 'gf180mcuD'}, {'pdk': 'sky130A'}
    supply, signal = {'direction': 'power'}, {'direction': 'input'}
    assert _access_reach(gf, supply) == _access_reach(gf, signal) == 0.6
    assert _access_reach(sky, signal) == 0.6 and _access_reach(sky, supply) == pdk_profile.load('sky130A').data['macro']['supply_access_envelope_um']
    assert _access_reach(sky, supply) > 1.65          # the sky130A supply pad extends 1.65 um past the pin rectangle (macro LEF, band_far)


def _access_issues(tmp_path, pdk, direction, reach):
    """Issues `_check_physical_pins` reports for a pin whose access geometry extends `reach` um to the left of its rectangle."""
    import gdstk
    from mg.outputs import _check_physical_pins, _metal_layers
    result = {'pdk': pdk, 'cell_name': 'm', 'gds_path': str(tmp_path / f'{pdk}-{direction}-{reach}.gds')}
    layer = _metal_layers(result)['met3']
    pin = [10.0, 10.0, 12.0, 20.0]
    left = 10.0 - reach
    cell = gdstk.Cell('m')
    cell.add(gdstk.rectangle((left, 10.0), (12.0, 20.0), layer=layer[0], datatype=layer[1]))      # pin plus its connected pad
    cell.add(gdstk.Label('p', (11.0, 15.0), layer=layer[0], texttype=layer[1]))
    lib = gdstk.Library(); lib.add(cell); lib.write_gds(result['gds_path'])
    access = [[left, 10.0], [12.0, 10.0], [12.0, 20.0], [left, 20.0]]
    result['macro_interface'] = {'bounds': [0, 0, 40.0, 40.0], 'boundary_layer': [0, 0],
                                 'pins': [{'name': 'p', 'layer': 'met3', 'rect': pin, 'direction': direction,
                                           'access_shapes': [{'layer': 'met3', 'polygon': access}]}]}
    return [i for i in _check_physical_pins(result) if 'access geometry' in i]


@pytest.mark.parametrize('pdk, direction, reach, rejected', [
    ('sky130A', 'power', 1.7, False),     # inside the 1.8 um supply envelope
    ('sky130A', 'power', 1.9, True),      # beyond it
    ('sky130A', 'input', 0.5, False),     # a signal pin keeps the 0.6 um bound on sky130A too
    ('sky130A', 'input', 1.0, True),
    ('gf180mcuD', 'power', 0.5, False),
    ('gf180mcuD', 'power', 0.7, True),    # GF180 stays at 0.6 um for supply pins
])
def test_physical_pin_validator_bounds_supply_access_geometry_by_the_profile_envelope(tmp_path, pdk, direction, reach, rejected):
    issues = _access_issues(tmp_path, pdk, direction, reach)
    if rejected:
        assert any('exceeds its bounded neighborhood' in i for i in issues), issues
    else:
        assert issues == [], issues
