"""Band bridging (any band spacing), Metal3 supply pins and the Metal5 obstruction model, for both PDKs
(GF180 layer names in the fixtures are translated to the active PDK; see test_macro_pdn_bridge.py).

Geometry is checked against the model alone here; the native cases that run the same
selection rule through real pdngen / LibreLane are in scripts/qualify_macro_integration.py
(qualification cases band_far, m3_short, m5_obs).
"""
import pytest

from mg import pdn_bridge as B
from mg.pdn_bridge import PdnGrid, bridge_options, core_area, parse_lef, plan_supply, power_conflict, supply_straps
from test_macro_pdn_bridge import BRIDGES, SHORT_LEF, grid, groups_of, layers, pdk, short, translate  # noqa: F401  (pdk: autouse, both PDKs)

# vdd band at the top, vss band at the bottom, centres 84 um apart (= 0 mod the 12 um strap pitch).
# avdd_0 and vss straps are 3.3 um apart, so no upright placement reaches both bands directly.
FAR_BANDS = """MACRO far
  SIZE 62 BY 90 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 10 86 52 88 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 10 2 52 4 ;
    END
  END vss
END far
"""


def far(y=30.68, orientation='N', net='avdd_0', lef=FAR_BANDS, x=100.0):
    return dict(name='u0', lef=parse_lef(translate(lef)), location=[x, y], orientation=orientation, nets={'vdd': net, 'vss': 'vss'})


def tuned_xy(gf180_y, wanted):
    """(x, y) of the fixture. GF180: the calibrated position (x = 100). Other PDNs have other contact minima and via keep-outs, so the
    position is found by scanning one strap pitch in y and then in x for the first one at which `wanted(plan_supply result)` holds
    (the property under test is the same; only where it occurs is PDK specific)."""
    if layers()[0] == 'Metal4':
        return 100.0, gf180_y
    for kx in range(int(12 / 0.5) + 1):
        x = round(100.0 + kx * 0.5, 3)
        for k in range(int(12 / 0.05) + 1):
            y = round(30.0 + k * 0.05, 3)
            if wanted(plan_supply(grid(), [far(x=x, y=y)], bridges=BRIDGES)):
                return x, y
    pytest.fail('no (x, y) within one strap pitch shows the property with this PDK\'s calibrated bridge constants')


def test_band_spacing_fitting_no_domain_directly_is_bridged_not_rejected():
    g = plan_supply(grid(), [far()], bridges=BRIDGES)
    assert [i['pin'] for i in g['direct']] == ['vdd']
    assert [i['pin'] for i in g['bridged']] == ['vss'] and not g['unreachable']
    option = g['bridged'][0]['bridges'][0]
    x0, y0, x1, y1 = option['rect_um']
    assert 100 + 10 <= x0 and x1 <= 100 + 52 and x1 - x0 == pytest.approx(2.0)   # a 2 um stub inside the band's x range
    a, z = option['rail_um']
    assert y1 == pytest.approx(30.68 + 2 + 1) and y0 == pytest.approx(a)          # starts on the rail, ends 1 um into the band
    assert option['via_xy_um'][1] == pytest.approx((a + z) / 2)
    assert (z - a) == pytest.approx(1.6) and option['column'][3] - option['column'][1] == pytest.approx(2.0)


def test_band_bridge_is_refused_without_the_bridge_stage():
    g = plan_supply(grid(), [far()], bridges=None)
    assert [i['pin'] for i in g['unreachable']] == ['vss']


def test_band_bridge_goes_up_for_a_top_band_and_is_blocked_by_other_net_metal4():
    g = grid()
    x, y = tuned_xy(33.0, lambda g: 'vdd' in {i['pin'] for i in g['bridged']})
    inst = far(x=x, y=y)     # vdd band off its strap (vss on its own): bridge the top band to an avdd_0 rail above it
    groups = plan_supply(g, [inst], bridges=BRIDGES)
    assert 'vdd' in {i['pin'] for i in groups['bridged']}
    up = next(i for i in groups['bridged'] if i['pin'] == 'vdd')['bridges'][0]
    assert up['rect_um'][1] < up['column'][3] and up['rect_um'][3] > up['column'][3]   # extends above the band
    blocked = [dict(net='other', kind='pdn', rect=[100, 0, 162, 240])]
    options, reasons = bridge_options([up['column']], 'avdd_0', [tuple(s) for n, s in g.straps(layers()[1], 'avdd_0')],
                                      blocked, origin_y=inst['location'][1], top_y=inst['location'][1] + 90,
                                      min_column_um=6, edge_um=25)
    assert not options and any('touches other' in r for r in reasons)


def test_band_bridge_needs_a_rail_within_the_edge_band():
    options, reasons = bridge_options([(110, 33, 152, 35)], 'a', [(0, 100, 400, 101.6)], [], origin_y=30, top_y=120,
                                      min_column_um=6, edge_um=25)
    assert not options and reasons


# --- Metal3 supply pins -------------------------------------------------------------------------
M3_SHORT = SHORT_LEF.replace('LAYER Metal4 ;\n      RECT 1.695 8 3.695 16 ;', 'LAYER Metal3 ;\n      RECT 1.695 8 3.695 16 ;')


def test_metal3_supply_pin_needs_the_bridge_stage_and_says_so():
    g = plan_supply(grid(), [short(lef=M3_SHORT)], bridges=None)
    bad = {i['pin']: i for i in g['unreachable']}
    assert set(bad) == {'vdd'} and layers()[2] in bad['vdd']['reason'] and 'macro_power_bridges' in bad['vdd']['reason']


def test_metal3_supply_pin_is_bridged_with_a_via3_stack():
    g = plan_supply(grid(), [short(lef=M3_SHORT)], bridges=BRIDGES)
    assert [i['pin'] for i in g['direct']] == ['vss'] and not g['unreachable']
    option = g['bridged'][0]['bridges'][0]
    assert option['stack'] == layers()[2] and len(option['via3_um']) == 4
    x0, y0, x1, y1 = option['rect_um']
    for vx, vy in option['via3_um']:                      # every Via3 cut sits inside the pin and the stub
        assert x0 <= vx <= x1 and y0 <= vy <= y1 and 55.25 + 1.695 <= vx <= 55.25 + 3.695
    pin_y0 = 76.075 + 8
    assert all(pin_y0 <= vy <= pin_y0 + 8 for _, vy in option['via3_um'])


def test_metal4_option_is_unchanged_by_the_layer_support():
    g = plan_supply(grid(), [short()], bridges=BRIDGES)
    assert 'stack' not in g['bridged'][0]['bridges'][0] or g['bridged'][0]['bridges'][0]['stack'] == layers()[0]


def test_metal5_supply_pin_is_unsupported_with_a_clear_reason():
    lef = SHORT_LEF.replace('LAYER Metal4 ;\n      RECT 1.695 8 3.695 16 ;', 'LAYER Metal5 ;\n      RECT 1.695 8 3.695 16 ;')
    for bridges in (None, BRIDGES):
        g = plan_supply(grid(), [short(lef=lef)], bridges=bridges)
        bad = {i['pin']: i for i in g['unreachable']}
        assert layers()[1] in bad['vdd']['reason'] and 'unsupported' in bad['vdd']['reason']


# --- Metal5 obstruction model -------------------------------------------------------------------
M5_OBS = SHORT_LEF.replace('  OBS\n', '  OBS\n    LAYER Metal5 ;\n      RECT 10 10 50 70 ;\n')


def test_macro_metal5_shape_cuts_the_straps_by_shape_plus_halo():
    inst = short(lef=M5_OBS)
    cut = [(n, s) for n, s in supply_straps(grid(), [inst], layers()[1])]
    plain = [(n, s) for n, s in grid().straps(layers()[1])]
    shape = [55.25 + 10 - 1, 76.075 + 10 - 1, 55.25 + 50 + 1, 76.075 + 70 + 1]   # grown by the 1 um halo
    assert len(cut) > len(plain)                                                  # straps through the shape are split
    for _, s in cut:
        assert not (s[0] < shape[2] and s[2] > shape[0] and s[1] < shape[3] and s[3] > shape[1])
    # straps clear of the shape are untouched
    assert all(s in [list(p) for _, p in plain] for n, s in cut if s[1] > shape[3] or s[3] < shape[1])


def test_macro_with_metal5_shapes_is_predicted_exactly_not_unmodelled():
    g = plan_supply(grid(), [short(lef=M5_OBS)], bridges=BRIDGES)
    assert not g['unmodelled'] and sum(len(v) for v in g.values()) == 2


def test_cut_straps_remove_a_contact_the_uncut_model_would_claim():
    # VSS column on the east edge sits at x 111.755..113.755; the M5 shape (x 65.25..105.25) grown by 1 um stops short of it,
    # so move the shape under the column instead.
    lef = SHORT_LEF.replace('  OBS\n', '  OBS\n    LAYER Metal5 ;\n      RECT 50 0 60.27 83 ;\n')
    plain = {i['pin'] for i in plan_supply(grid(), [short()], bridges=BRIDGES)['direct']}
    cut = {i['pin'] for i in plan_supply(grid(), [short(lef=lef)], bridges=BRIDGES)['direct']}
    assert 'vss' in plain and 'vss' not in cut


def test_a_band_drawn_as_rectangle_and_larger_polygon_gets_one_stub():
    # the generator draws every supply band twice: the pin rectangle and a slightly larger polygon around it
    rails = [(0, 20.0, 400, 21.6)]
    inner, outer = (110.0, 33.0, 152.0, 35.0), (109.4, 32.88, 152.6, 35.12)
    options, reasons = bridge_options([inner, outer], 'a', rails, [], origin_y=30, top_y=120, min_column_um=6, edge_um=25)
    assert len(options) == 1 and options[0]['column'] == list(inner), reasons


# --- Metal4 supply pin under a macro Metal5 obstruction: pdngen aborts (PDN-0006) ---------------------------------------
# Native evidence (W4 round, ~/mg/final-round/W4-pdn/m5_cal*.jsonl): a Metal4 VSS band overlapped by a macro Metal5 obstruction
# (x 13..53, 12.4..54 and 20..40 um of a 46 um band) gave "[PDN-0006] vss on Metal4 is blocked by obstructions on Metal5" at all 310
# positions; a Metal4 VDD column overlapped by one (x 0..12, y 20..60) was connected normally at all 306.
BAND_UNDER_M5 = SHORT_LEF.replace('  OBS\n', '  OBS\n    LAYER Metal5 ;\n      RECT 55 10 60 50 ;\n')


def test_supply_pin_overlapping_a_macro_metal5_obstruction_is_refused_before_the_flow():
    for bridges in (None, BRIDGES):
        g = plan_supply(grid(), [short(lef=BAND_UNDER_M5)], bridges=bridges)
        bad = {i['pin']: i for i in g['unreachable']}
        assert 'vss' in bad and 'PDN-0006' in bad['vss']['reason'] and layers()[1] in bad['vss']['reason']
        assert 'vdd' not in bad or 'PDN-0006' not in bad['vdd']['reason']


def test_a_metal5_shape_that_misses_the_supply_pins_does_not_trigger_the_refusal():
    g = plan_supply(grid(), [short(lef=M5_OBS)], bridges=BRIDGES)
    assert not any('PDN-0006' in i['reason'] for i in g['unreachable'])


# --- a macro without any direct supply contact: pdngen aborts (PDN-0233) -----------------------------------------------
# Native evidence (W4 follow-up, native-fence/band_far): with the macro fence (no Metal4 strap survives inside a macro) a macro whose supply
# pins are all bridged has an empty macro grid and `GeneratePDN` stops with "[PDN-0233] Failed to generate full power grid" ("macro - u0 does not
# contain any shapes or vias") before the bridge stage runs.
def test_macro_with_every_supply_pin_bridged_is_refused_with_the_pdn_0233_reason():
    x, y = tuned_xy(35.65, lambda g: {i['pin'] for i in g['unreachable']} == {'vdd', 'vss'} and all('PDN-0233' in i['reason'] for i in g['unreachable']))
    g = plan_supply(grid(), [far(x=x, y=y)], bridges=BRIDGES)                  # neither band touches a strap of its net (both are bridgeable)
    assert {i['pin'] for i in g['unreachable']} == {'vdd', 'vss'}
    assert all('PDN-0233' in i['reason'] for i in g['unreachable']) and not g['bridged']


def test_one_direct_pin_is_enough_for_the_macro_grid():
    g = plan_supply(grid(), [far()], bridges=BRIDGES)                     # vdd direct, vss bridged
    assert [i['pin'] for i in g['direct']] == ['vdd'] and [i['pin'] for i in g['bridged']] == ['vss'] and not g['unreachable']
