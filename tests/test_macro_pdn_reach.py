"""Predicted macro supply reach: horizontal bands, columns, orientations, domains.

The geometry below is the LibreLane GeneratePDN grid of the verified inverter
integration (400x240 die, GF180 7-track library, 12 um pitch, 6 um offset,
1.6 um straps, 1.7 um spacing, nets avdd_0 / vss / avdd_1) and the real LEF
pin shapes of the MG inverter macro.
"""
import pytest

from mg.pdn_bridge import (PdnGrid, PowerReachError, align_location, check_supply_reach,
                            core_area, parse_lef, place_rect, predict_supply_reach,
                            rectilinear_rects, transform_rect)

# Horizontal bands only: VDD near the top edge, VSS on the bottom edge (62 x 80 macro).
# The strap order is avdd_0, vss, avdd_1 at 3.3 um steps, so a macro whose VDD band
# centre lies 68.7 um (= -3.3 mod 12) above its VSS band centre can reach avdd_0 + vss
# when placed N, and avdd_1 + vss when mirrored (FS); it can never reach avdd_1 + vss
# upright. Band centres: vss 2.705, vdd 71.405.
BAND_LEF = """MACRO band
  CLASS BLOCK ;
  SIZE 62 BY 80 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 10 70.405 50 72.405 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 10 1.705 56 3.705 ;
      POLYGON 56.015 3.825 30.815 3.825 30.815 4.305 30.255 4.305 30.255 3.825 9.405 3.825 9.405 1.585 56.015 1.585 ;
    END
  END vss
END band
"""
# One tall Metal4 column per supply: a vertical column crosses every strap.
COLUMN_LEF = """MACRO column
  SIZE 62 BY 80 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.7 2.3 3.7 81.3 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 58 2.3 60 77.7 ;
    END
  END vss
END column
"""


def grid(vdds=('avdd_0', 'avdd_1')):
    core = core_area([0, 0, 400, 240], (0.56, 3.92))
    return PdnGrid(core, list(vdds), 'vss', hpitch=12, hoffset=6, vpitch=12, voffset=6)


def inst(name, lef, location, orientation='N', net='avdd_0'):
    return dict(name=name, lef=parse_lef(lef), location=location, orientation=orientation,
                nets={'vdd': net, 'vss': 'vss'})


def test_core_area_and_strap_phase_match_the_real_generate_pdn_database():
    g = grid()
    assert g.core == pytest.approx((6.72, 15.68, 393.12, 223.44))
    m5 = {}
    for net, rect in g.straps('Metal5'):
        m5.setdefault(net, []).append(rect)
    assert [len(v) for v in m5.values()] == [17, 17, 17]
    # centres seen in the real ODB: avdd_0 213.68, vss 156.98, avdd_1 220.28
    assert (m5['avdd_0'][-1][1] + m5['avdd_0'][-1][3]) / 2 == pytest.approx(213.68)
    assert any(abs((r[1] + r[3]) / 2 - 156.98) < 1e-6 for r in m5['vss'])
    assert (m5['avdd_1'][-1][1] + m5['avdd_1'][-1][3]) / 2 == pytest.approx(220.28)
    assert all(r[0] == pytest.approx(6.72) and r[2] == pytest.approx(393.12) for v in m5.values() for r in v)


def test_lef_polygon_is_decomposed_exactly():
    pin = parse_lef(BAND_LEF)['pins']['vss']
    assert pin['use'] == 'GROUND'
    assert [1.585, 3.825] in [[r[1], r[3]] for _, r in pin['shapes']]
    notch = rectilinear_rects([(56.015, 3.825), (30.815, 3.825), (30.815, 4.305), (30.255, 4.305),
                               (30.255, 3.825), (9.405, 3.825), (9.405, 1.585), (56.015, 1.585)])
    assert sorted(notch) == [[9.405, 1.585, 56.015, 3.825], [30.255, 3.825, 30.815, 4.305]]


def test_horizontal_band_reached_when_a_same_net_strap_lies_inside_it():
    # vss straps have centres 24.98 + 12 k; y0 = 24.98 - 2.705 = 22.275 centres one on the
    # VSS band, and the VDD band (centre y0 + 71.405 = 93.68) lands on an avdd_0 strap.
    good = predict_supply_reach(grid(), [inst('u0', BAND_LEF, [50, 22.275])])
    pin = {f['pin']: f for f in good}['vss']
    assert pin['reached'] and pin['contacts'][0]['strap'][1] == pytest.approx(24.18)


def test_horizontal_band_not_reached_when_it_falls_between_straps():
    with pytest.raises(PowerReachError) as exc:
        check_supply_reach(grid(), [inst('u0', BAND_LEF, [50, 26.4])])
    message = str(exc.value)
    assert 'u0/vss' in message and 'net vss' in message and 'nearest vss' in message
    finding = next(f for f in exc.value.findings if f['pin'] == 'vss')
    assert finding['gap_um'] > 0 and finding['nearest_strap'][3] > finding['nearest_strap'][1]


def test_band_touching_a_strap_by_less_than_a_via_is_not_reached():
    # vss strap [24.18,25.78]; the band (top edge y+3.825) enters it from below by 0.3 um
    g = grid()
    y = 24.18 + 0.3 - 3.825
    pin = {f['pin']: f for f in predict_supply_reach(g, [inst('u0', BAND_LEF, [50, y])])}['vss']
    assert not pin['reached']


def test_vertical_column_is_reached_at_any_y_and_any_x():
    for y in (20.0, 26.4, 31.17, 90.0):
        for x in (10.0, 50.3):
            check_supply_reach(grid(), [inst('u0', COLUMN_LEF, [x, y])])


@pytest.mark.parametrize('orientation,net', [('N', 'avdd_0'), ('FN', 'avdd_0'), ('S', 'avdd_1'), ('FS', 'avdd_1')])
def test_every_orientation_has_an_aligned_position_that_the_model_accepts(orientation, net):
    start = inst('u0', BAND_LEF, [50, 26.4], orientation, net)
    with pytest.raises(PowerReachError):
        check_supply_reach(grid(), [start])
    aligned = align_location(grid(), start)
    assert aligned[0] == 50 and aligned != start['location']
    assert abs(aligned[1] - 26.4) <= 12
    check_supply_reach(grid(), [dict(start, location=aligned)])


def test_orientation_is_applied_to_the_pins_not_ignored():
    g = grid()
    north = inst('u0', BAND_LEF, [50, 22.275], 'N')
    check_supply_reach(g, [north])
    # the same location with the macro rotated puts the VSS band at the other edge
    rotated = dict(north, orientation='S')
    with pytest.raises(PowerReachError):
        check_supply_reach(g, [rotated])
    pin = {f['pin']: f for f in predict_supply_reach(g, [rotated])}['vss']
    assert pin['pin_rects'][0][1] == pytest.approx(22.275 + 80 - 3.705)


@pytest.mark.parametrize('orientation,reachable,unreachable', [
    ('N', 'avdd_0', 'avdd_1'), ('FN', 'avdd_0', 'avdd_1'), ('S', 'avdd_1', 'avdd_0'), ('FS', 'avdd_1', 'avdd_0')])
def test_band_spacing_fixes_which_domain_an_orientation_can_reach(orientation, reachable, unreachable):
    g = grid()
    align_location(g, inst('u0', BAND_LEF, [50, 40], orientation, reachable))
    with pytest.raises(PowerReachError, match='no y position'):
        align_location(g, inst('u0', BAND_LEF, [50, 40], orientation, unreachable))


def test_transform_matches_def_semantics():
    rect = [1, 2, 3, 5]
    assert transform_rect(rect, 10, 20, 'N') == [1, 2, 3, 5]
    assert transform_rect(rect, 10, 20, 'S') == [7, 15, 9, 18]
    assert transform_rect(rect, 10, 20, 'FN') == [7, 2, 9, 5]
    assert transform_rect(rect, 10, 20, 'FS') == [1, 15, 3, 18]
    assert place_rect(rect, 10, 20, 'FS', [100, 200]) == [101, 215, 103, 218]
    # quarter turns (see tests/test_pdn_orientations.py for the OpenDB ground truth)
    assert transform_rect(rect, 10, 20, 'W') == [15, 1, 18, 3]
    assert transform_rect(rect, 10, 20, 'E') == [2, 7, 5, 9]
    with pytest.raises(ValueError):
        transform_rect(rect, 10, 20, 'R45')


def test_off_grid_position_is_rejected_with_instance_pin_and_nearest_strap():
    with pytest.raises(PowerReachError, match=r'u1/vss .*nearest vss strap'):
        check_supply_reach(grid(), [inst('u0', BAND_LEF, [50, 22.275]), inst('u1', BAND_LEF, [220, 28.0])])


def test_two_vdd_domains_are_never_cross_connected():
    g = grid()
    # The avdd_0 pin sits where only an avdd_1 strap crosses it: not reached.
    avdd1_strap = next(r for n, r in g.straps('Metal5') if n == 'avdd_1')
    y = (avdd1_strap[1] + avdd1_strap[3]) / 2 - 71.405
    finding = {f['pin']: f for f in predict_supply_reach(g, [inst('u0', BAND_LEF, [50, y], net='avdd_0')])}['vdd']
    assert not finding['reached'] and finding['contacts'] == []
    # ... and the same position connects the avdd_1 instance.
    finding = {f['pin']: f for f in predict_supply_reach(g, [inst('u1', BAND_LEF, [50, y], net='avdd_1')])}['vdd']
    assert finding['reached'] and all(c['strap'][1] == avdd1_strap[1] for c in finding['contacts'])


def test_aligned_domains_use_their_own_straps_and_vss_is_common():
    g = grid()
    a = align_location(g, inst('u0', BAND_LEF, [50, 40], 'N', 'avdd_0'))
    b = align_location(g, inst('u1', BAND_LEF, [220, 40], 'FS', 'avdd_1'))
    findings = check_supply_reach(g, [inst('u0', BAND_LEF, a, 'N', 'avdd_0'),
                                      inst('u1', BAND_LEF, b, 'FS', 'avdd_1')])
    nets = {(f['instance'], f['pin']): {n for n, s in g.straps('Metal5') if s in [c['strap'] for c in f['contacts']]}
            for f in findings}
    assert nets[('u0', 'vdd')] == {'avdd_0'} and nets[('u1', 'vdd')] == {'avdd_1'}
    assert nets[('u0', 'vss')] == {'vss'} and nets[('u1', 'vss')] == {'vss'}


def test_pin_off_metal4_or_without_geometry_is_not_claimed_reached():
    lef = BAND_LEF.replace('LAYER Metal4 ;\n      RECT 10 70.405', 'LAYER Metal3 ;\n      RECT 10 70.405')
    finding = {f['pin']: f for f in predict_supply_reach(grid(), [inst('u0', lef, [50, 22.275])])}['vdd']
    assert not finding['reached'] and 'Metal3' in finding['reason']
    with pytest.raises(PowerReachError, match='no supply pin geometry'):
        check_supply_reach(grid(), [inst('u0', 'MACRO x\n SIZE 5 BY 5 ;\nEND x\n', [50, 22.275])])


def test_alignment_fails_loudly_for_a_pin_thinner_than_a_via():
    thin = BAND_LEF.replace('RECT 10 70.405 50 72.405', 'RECT 10 70.405 50 70.905')
    with pytest.raises(PowerReachError):
        align_location(grid(), inst('u0', thin, [50, 40]))


def test_grid_validation_rejects_impossible_pitch():
    with pytest.raises(ValueError, match='fit'):
        PdnGrid([0, 0, 100, 100], ['a', 'b', 'c'], 'vss', hpitch=5, hoffset=1, vpitch=5, voffset=1)
    with pytest.raises(ValueError):
        PdnGrid.from_config({'VDD_NETS': ['a']}, [0, 0, 1, 1])
