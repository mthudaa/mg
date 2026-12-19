"""Partial Via4 hazard (Magic/KLayout XOR slivers) and the macro fence that removes it.

Finding (W4 follow-up; pdngen-only probes on the verified inverter database, harness ~/mg/final-round/W4-pdn/scan_overlap.py, records
overlap_*.jsonl unfenced and bbox_*.jsonl fenced): pdngen emits two partial Via4 arrays (heights 0.335 and 0.29 um or 0.355 and 0.335 um, cut-row
centres 20 nm apart) where a vertical Metal4 strap piece ends 0.33 .. 0.36 um inside a same-net Metal5 strap AND the end lies inside the
macro grid of pdngen (instance bbox + halo): the macro grid adds its own Via4 next to the stdcell grid's. Magic merges the pair, KLayout keeps
both rows, so the XOR of the two stream-outs reports slivers on layer 41/0 although both DRC engines are clean.
It is NOT specific to quarter turns: unfenced, the upright N orientation produced the pair at 45 of 594 positions, the W orientation at 27 of
250 and 14 of 100, and quarter-turn x scans at 16 of 20 (W/E), 8 of 12 (FW/FE), 16 of 20 (W/FE with the short column macro; the three small x scans were counted with the earlier, looser detector).
The end position around a macro is not predictable (pdngen grows each Metal4 shape by the halo plus a per-shape spacing of 0.235 .. 0.68 um),
so MG removes the cause instead of predicting it: every macro is fenced with one Metal4 PDN obstruction (its bounding box grown by halo + 0.6 um).
Fenced, the same 1,002 placements (N, W, E, FW, FE; the previously hazardous ones included) produced the pair 0 times, although 258 strap ends
with an overlap inside the 0.33 .. 0.375 um window occurred at the fence.
"""
import json
from pathlib import Path

import pytest

from mg import composition as comp
from mg import pdn_bridge as B
from mg.pdn_bridge import OBSTRUCTION_EXTRA_UM, OBSTRUCTION_SPACING_UM, macro_obstructions, parse_lef, supply_straps
from test_macro_pdn_calibration import INVERTER_LEF, grid
from test_macro_pdn_composition import band_fixture

LEF = parse_lef(INVERTER_LEF)          # 60.27 x 83.01 um, the macro of the probes (same bounding box)
ODB = {'R0': 'N', 'R180': 'S', 'MY': 'FN', 'MX': 'FS', 'R90': 'W', 'R270': 'E', 'MXR90': 'FW', 'MYR90': 'FE'}

# (probe, u0 placement, obstruction rectangle that was given to the real pdngen probe) - recorded from the native fenced runs
RECORDED = [
    ('w057', [52.0, 78.85, 'R90'], [50.4, 77.25, 136.61, 140.72]),
    ('w165', [52.0, 84.25, 'R90'], [50.4, 82.65, 136.61, 146.12]),
    ('f010', [50.0, 78.85, 'R90'], [48.4, 77.25, 134.61, 140.72]),
    ('x0', [50.0, 78.985, 'R90'], [48.4, 77.385, 134.61, 140.855]),
    ('fw5', [55.0, 78.985, 'MXR90'], [53.4, 77.385, 139.61, 140.855]),
]
# unfenced vs fenced positions with the non-identical Via4 pair (count of positions, real pdngen)
SCANS = {'N y 76..88': (594, 45, 600, 0), 'W y 76..88.5': (250, 27, 250, 0), 'W y fine': (100, 14, 100, 0),
         'W/E x 44..63': (20, 16, 20, 0), 'FW/FE x 50..61': (12, 8, 12, 0), 'W/FE short x 41.5..60.5': (20, 16, 20, 0)}


def instance(x, y, orientation, name='u0'):
    return dict(name=name, lef=LEF, location=[x, y], orientation=orientation, nets={'vdd': 'avdd_0', 'vss': 'vss'})


@pytest.mark.parametrize('probe,place,rect', RECORDED)
def test_fence_reproduces_the_obstruction_given_to_the_real_probe(probe, place, rect):
    (name, got), = macro_obstructions(1.0, [instance(place[0], place[1], ODB[place[2]])])
    assert name == 'u0' and got == pytest.approx(rect, abs=1e-6), probe


def test_the_fence_is_the_bbox_grown_by_halo_plus_0_6_and_follows_a_halo_option():
    (_, rect), = macro_obstructions(1.0, [instance(50.0, 80.0, 'N')])
    assert rect == pytest.approx([50 - 1.6, 80 - 1.6, 50 + 60.27 + 1.6, 80 + 83.01 + 1.6])
    (_, rect), = macro_obstructions(grid(), [instance(50.0, 80.0, 'E')])               # PdnGrid halo 1; quarter turn swaps the footprint
    assert rect == pytest.approx([50 - 1.6, 80 - 1.6, 50 + 83.01 + 1.6, 80 + 60.27 + 1.6])
    (_, rect), = macro_obstructions(2.0, [instance(50.0, 80.0, 'N')])
    assert rect[0] == pytest.approx(50 - 2.6)


@pytest.mark.parametrize('orientation', ['N', 'S', 'FN', 'FS', 'W', 'E', 'FW', 'FE'])
def test_the_fence_covers_pdngens_macro_grid_and_every_measured_shape_cut(orientation):
    g = grid()
    inst = instance(60.0, 70.0, orientation)
    (_, fence), = macro_obstructions(g, [inst])
    w, h = B.placed_size(LEF['size'], orientation)
    macro_grid = [60.0 - g.halo, 70.0 - g.halo, 60.0 + w + g.halo, 70.0 + h + g.halo]          # instance bbox + halo
    assert fence[0] <= macro_grid[0] and fence[1] <= macro_grid[1] and fence[2] >= macro_grid[2] and fence[3] >= macro_grid[3]
    ext = B.place_rect(B.metal4_extent(LEF), *LEF['size'], orientation, [60.0, 70.0])
    largest_cut = g.halo + 0.68                                                                  # halo + largest measured per-shape spacing
    assert fence[0] + OBSTRUCTION_SPACING_UM[0] <= ext[0] - largest_cut and fence[3] - OBSTRUCTION_SPACING_UM[0] >= ext[3] + largest_cut - 0.1


def test_no_metal4_strap_piece_survives_inside_a_fenced_macro():
    g = grid()
    inst = instance(120.0, 70.0, 'W')
    (_, fence), = macro_obstructions(g, [inst])
    pieces = supply_straps(g, [inst], 'Metal4')
    assert pieces and not any(r[0] < fence[2] and r[2] > fence[0] and r[1] < fence[3] and r[3] > fence[1] for _, r in pieces)
    # and the pieces that exist end exactly at the fence grown by the largest measured spacing
    ends = {round(r[1], 3) for _, r in pieces if r[1] > 70} | {round(r[3], 3) for _, r in pieces if r[3] < 150 and r[3] < fence[1] + 1}
    assert round(fence[3] + OBSTRUCTION_SPACING_UM[1], 3) in ends


def test_recorded_scans_show_the_hazard_unfenced_and_never_fenced():
    assert sum(u for _, u, _, _ in SCANS.values()) == 126
    assert sum(n for n, _, _, _ in SCANS.values()) == 996 and sum(m for _, _, m, _ in SCANS.values()) == 1002
    assert all(fenced_hazards == 0 for *_, fenced_hazards in SCANS.values())
    assert all(unfenced > 0 for _, unfenced, _, _ in SCANS.values())        # every scan, N included, had the hazard without the fence


# --- composition -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('orientation', ['FS', 'W', 'FE'])
def test_prepare_composition_fences_every_macro(tmp_path, orientation):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True), dict(location=[220, 40], orientation=orientation, align_power=True)])
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    ll = json.loads(Path(result['config']).read_text())
    obstructions = ll['PDN_OBSTRUCTIONS']
    assert len(obstructions) == 2 and all(o[0] == 'Metal4' and len(o) == 5 for o in obstructions)
    # fence of u1 = its placed bounding box (62 x 80 macro, footprint swapped for quarter turns) grown by 1.6 um
    x, y = ll['MACROS']['leaf']['instances']['u1']['location']
    w, h = (80, 62) if orientation in ('W', 'FE') else (62, 80)
    assert obstructions[1][1:] == pytest.approx([x - 1.6, y - 1.6, x + w + 1.6, y + h + 1.6], abs=0.01)


def test_the_pdn_halo_option_widens_the_fence(tmp_path):
    cfg = band_fixture(tmp_path, [dict(location=[50, 40], align_power=True), dict(location=[220, 40], orientation='FS', align_power=True)])
    cfg['pdn'] = dict(halo=2.0)
    cfg['macro_power_bridges'] = True
    cfg['power_bridge'] = dict(min_column_um=6, edge_um=25)
    result = comp.prepare_composition(cfg, root=tmp_path, outdir=tmp_path / 'out')
    ll = json.loads(Path(result['config']).read_text())
    x, y = ll['MACROS']['leaf']['instances']['u0']['location']
    assert ll['PDN_OBSTRUCTIONS'][0][1:3] == pytest.approx([x - 2.6, y - 2.6], abs=0.01)
