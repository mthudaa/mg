"""PDN-0179 channel rule on the FENCED flow, across PDN configurations: no predicted-safe fence gap failed in any native sweep.

Evidence (W4 follow-up): real `pdngen` + `check_power_grid` from the pinned LibreLane 3.0.16 image (OpenROAD 2026-02-17) on the GeneratePDN input of the
inverter integration rebuilt per configuration (LibreLane to OpenROAD.GeneratePDN); macro u0 moved in 0.1 um steps toward each core edge (N and FS, three
cross-axis phases 0/3/7 um for orig, 0/7 um for tt and big), the Metal4 PDN fence of every macro (bbox + halo + 0.6 um, as `PDN_OBSTRUCTIONS`) added
to the database, one pdngen run per position. Records: ~/mg/final-round/W4-pdn/sweep_{orig,tt,big}_fence.jsonl (probe harness sweep.py, sweep/probe.tcl,
conversion fence_windows.py). Gaps below are FENCE gaps (fence rectangle edge to core edge); WINDOWS lists the merged ranges in which PDN-0179 occurred.

Caveats recorded with the data: the probes move a macro in a database whose rows were cut for another position, so the PDN also sees Metal1 rail
stubs under the fence; with a 2 um / 2 um strap group (the `wide` configuration, 10 um of 12 um pitch) such a probe fails at EVERY gap
(PDN-0178 "Remaining channel ... on Metal1"), so that configuration could not be calibrated and is not covered here. Fence gaps are beyond the scan only
where listed under `scanned`.
"""
import pytest

from mg.pdn_bridge import PdnGrid, channel_bounds, channel_findings, macro_obstructions, parse_lef, transform_rect
from test_macro_pdn_calibration import INVERTER_LEF

LEF = parse_lef(INVERTER_LEF)
M4 = [1.575, 1.585, 56.015, 82.125]
CONFIGS = {
    'orig': dict(label='400 x 240 die, pitch 12 / offset 6, 1.6/1.7 straps, halo 1 (the previous round configuration)', core=[6.72, 15.68, 393.12, 223.44], pdn={'hpitch': 12, 'hoffset': 6, 'vpitch': 12, 'voffset': 6},
         windows={'FS_bottom': [[0.015, 0.415]], 'FS_left': [[-2.675, 1.225], [1.725, 1.725], [1.925, 2.125]], 'FS_right': [], 'FS_top': [[0.015, 1.415], [3.915, 5.915]], 'N_bottom': [[0.015, 0.415]], 'N_left': [[-2.675, 1.225], [1.725, 1.725], [1.925, 2.125]], 'N_right': [], 'N_top': [[0.015, 1.415], [3.915, 5.915]]},
         scanned={'FS_bottom': [-1.985, 8.515], 'FS_left': [-2.675, 7.825], 'FS_right': [-5.355, 5.145], 'FS_top': [-2.685, 7.815], 'N_bottom': [-2.685, 7.815], 'N_left': [-2.675, 7.825], 'N_right': [-5.355, 5.145], 'N_top': [-1.985, 8.515]}),
    'tt': dict(label='346.64 x 325.36 die (TinyTapeout-like 1x2 tile), same PDN', core=[6.72, 15.68, 339.92, 309.68], pdn={'hpitch': 12, 'hoffset': 6, 'vpitch': 12, 'voffset': 6},
         windows={'FS_bottom': [[0.015, 0.415]], 'FS_left': [[-1.575, 1.325]], 'FS_right': [], 'FS_top': [], 'N_bottom': [[0.015, 0.415]], 'N_left': [[-1.575, 1.325]], 'N_right': [], 'N_top': []},
         scanned={'FS_bottom': [-1.985, 8.515], 'FS_left': [-2.675, 7.825], 'FS_right': [-5.355, 5.145], 'FS_top': [-2.685, 7.815], 'N_bottom': [-2.685, 7.815], 'N_left': [-2.675, 7.825], 'N_right': [-5.355, 5.145], 'N_top': [-1.985, 8.515]}),
    'big': dict(label='600 x 420 die, pitch 16 / offset 5, same widths', core=[6.72, 15.68, 593.04, 403.76], pdn={'hpitch': 16, 'hoffset': 5, 'vpitch': 16, 'voffset': 5},
         windows={'FS_bottom': [[0.015, 0.415]], 'FS_left': [[-1.575, 1.425]], 'FS_right': [], 'FS_top': [[0.015, 1.415]], 'N_bottom': [[0.015, 0.415]], 'N_left': [[-1.575, 1.425]], 'N_right': [], 'N_top': [[0.015, 1.415]]},
         scanned={'FS_bottom': [-1.985, 8.515], 'FS_left': [-2.675, 7.825], 'FS_right': [-5.355, 5.145], 'FS_top': [-2.685, 7.815], 'N_bottom': [-2.685, 7.815], 'N_left': [-2.675, 7.825], 'N_right': [-5.355, 5.145], 'N_top': [-1.985, 8.515]}),
}


def grid(cfg):
    p = cfg['pdn']
    return PdnGrid(cfg['core'], ['avdd_0', 'avdd_1'], 'vss', hpitch=p['hpitch'], hoffset=p['hoffset'], vpitch=p['vpitch'], voffset=p['voffset'])


def inst_at_m4_gap(cfg, orientation, edge, gap, other=100.0):
    w, h = LEF['size']
    x0, y0, x1, y1 = transform_rect(M4, w, h, orientation)
    cx0, cy0, cx1, cy1 = cfg['core']
    x, y = {'bottom': (other, cy0 + gap - y0), 'top': (other, cy1 - gap - y1),
            'left': (cx0 + gap - x0, other), 'right': (cx1 - gap - x1, other)}[edge]
    return dict(name='u0', lef=LEF, location=[round(x, 6), round(y, 6)], orientation=orientation, nets={'vdd': 'avdd_0', 'vss': 'vss'})


def at_fence_gap(cfg, orientation, edge, gap):
    g = grid(cfg)
    probe = inst_at_m4_gap(cfg, orientation, edge, 10.0)
    (_, fence), = macro_obstructions(g, [probe])
    cx0, cy0, cx1, cy1 = cfg['core']
    now = dict(left=fence[0] - cx0, right=cx1 - fence[2], bottom=fence[1] - cy0, top=cy1 - fence[3])[edge]
    return inst_at_m4_gap(cfg, orientation, edge, 10.0 + gap - now)


def failing_gaps(cfg):
    for key, wins in cfg['windows'].items():
        orientation, edge = key.split('_')
        for a, b in wins:
            for k in range(int(round((b - a) / 0.1)) + 1):
                yield orientation, edge, round(a + 0.1 * k, 3)


@pytest.mark.parametrize('name', sorted(CONFIGS))
def test_every_measured_failure_is_flagged(name):
    cfg = CONFIGS[name]; g = grid(cfg)
    n = 0
    for orientation, edge, gap in failing_gaps(cfg):
        found = [f for f in channel_findings(g, [at_fence_gap(cfg, orientation, edge, gap)]) if f['edge'] == edge]
        assert found, (name, orientation, edge, gap, channel_bounds(g, edge))
        n += 1
    assert n >= 20


@pytest.mark.parametrize('name', sorted(CONFIGS))
def test_the_clearance_is_accepted_and_keeps_a_margin_above_the_worst_failure(name):
    cfg = CONFIGS[name]; g = grid(cfg)
    free, clear = channel_bounds(g)
    worst = max(b for wins in cfg['windows'].values() for a, b in wins)
    assert clear - worst >= 3.0                                      # 9.2 um against 5.9 um at worst
    for orientation in ('N', 'FS'):
        for edge in ('left', 'right', 'bottom', 'top'):
            assert not [f for f in channel_findings(g, [at_fence_gap(cfg, orientation, edge, clear)]) if f['edge'] == edge]
            assert [f for f in channel_findings(g, [at_fence_gap(cfg, orientation, edge, clear - 0.5)]) if f['edge'] == edge]
    # every edge that had failures was scanned at least 1.5 um beyond its last failure (the unfenced previous-round scans, to 16 um, found none
    # beyond the last failure either); edges without failures were scanned to at least 5 um of fence gap
    for key, wins in cfg['windows'].items():
        hi = cfg['scanned'][key][1]
        assert hi - (max(b for a, b in wins) if wins else 0.0) >= (1.5 if wins else 5.0), key


def test_strap_pitch_offset_and_die_do_not_move_the_bounds():
    bounds = {n: channel_bounds(grid(c)) for n, c in CONFIGS.items()}
    assert bounds['orig'] == bounds['tt'] == bounds['big'] == (float('-inf'), 9.2)


def test_the_bound_grows_with_the_strap_group_and_the_halo():
    wide = PdnGrid([6.72, 15.68, 393.12, 223.44], ['avdd_0', 'avdd_1'], 'vss', hpitch=12, hoffset=6, vpitch=12, voffset=6,
                   hwidth=2.0, hspacing=2.0, vwidth=2.0, vspacing=2.0, halo=2.0)
    assert channel_bounds(wide)[1] == pytest.approx(3 * 2.0 + 2 * 2.0 + 1.0 + 0.5)
