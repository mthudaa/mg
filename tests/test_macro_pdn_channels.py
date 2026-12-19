"""PDN-0179 (channel repair) is predicted conservatively on the macro's PDN fence.

History. The previous round calibrated a window of the Metal4 gap on the unfenced flow (11,068 native pdngen positions, 601 failures at
Metal4 gaps 1.0 .. 7.3 um). MG now fences every macro with a Metal4 PDN obstruction (pdn_bridge.macro_obstructions; removes the partial-Via4 XOR
hazard, see tests/test_pdn_via_hazards.py). The channel is then the sliver between the fence and the core edge, which changes where
pdngen fails, so the rule was recalibrated on the fenced flow: tests/test_pdn_channel_configs.py holds the per-configuration windows
(real pdngen + check_power_grid, pinned LibreLane 3.0.16 image, OpenROAD 2026-02-17, ~/mg/final-round/W4-pdn/sweep_*_fence*.jsonl).
This file tests the API on the default configuration (400 x 240 um die, 7-track library, core 6.72 15.68 393.12 223.44, straps 12 um pitch).
"""
import pytest

from mg.pdn_bridge import (ChannelRepairError, PdnGrid, align_location, channel_bounds, channel_findings, check_channels, core_area,
                            macro_obstructions, nearest_safe_location, parse_lef, predict_supply_reach)
from test_macro_pdn_calibration import INVERTER_LEF

CORE = core_area([0, 0, 400, 240], (0.56, 3.92))


def grid():
    return PdnGrid(CORE, ['avdd_0', 'avdd_1'], 'vss', hpitch=12, hoffset=6, vpitch=12, voffset=6)


LEF = parse_lef(INVERTER_LEF)
M4 = [1.575, 1.585, 56.015, 82.125]       # Metal4 bounding box of the macro (pins and obstruction)


def at_gap(orientation, edge, gap, other=100.0):
    """Instance whose Metal4 box lies `gap` um from the given core edge."""
    from mg.pdn_bridge import transform_rect
    w, h = LEF['size']
    x0, y0, x1, y1 = transform_rect(M4, w, h, orientation)
    cx0, cy0, cx1, cy1 = CORE
    x, y = {'bottom': (other, cy0 + gap - y0), 'top': (other, cy1 - gap - y1),
            'left': (cx0 + gap - x0, other), 'right': (cx1 - gap - x1, other)}[edge]
    return dict(name='u0', lef=LEF, location=[round(x, 6), round(y, 6)], orientation=orientation,
                nets={'vdd': 'avdd_0', 'vss': 'vss'})


def fence_gap_of(inst, edge):
    (_, fence), = macro_obstructions(grid(), [inst])
    cx0, cy0, cx1, cy1 = CORE
    return dict(left=fence[0] - cx0, right=cx1 - fence[2], bottom=fence[1] - cy0, top=cy1 - fence[3])[edge]


def at_fence_gap(orientation, edge, gap, other=100.0):
    """A placement whose PDN fence is `gap` um from the core edge (Metal4 extent gap + the fence margin and bbox difference)."""
    probe = at_gap(orientation, edge, 10.0, other)
    return at_gap(orientation, edge, 10.0 + gap - fence_gap_of(probe, edge), other)


def test_clearance_is_the_strap_group_plus_half_the_halo_plus_half_a_micron():
    free, clear = channel_bounds(grid())
    assert free == float('-inf') and clear == pytest.approx(3 * 1.6 + 2 * 1.7 + 0.5 + 0.5)


@pytest.mark.parametrize('orientation', ['N', 'S', 'FN', 'FS'])
@pytest.mark.parametrize('edge', ['left', 'right', 'bottom', 'top'])
def test_every_fence_gap_below_the_clearance_is_flagged_and_the_clearance_is_accepted(orientation, edge):
    _, clear = channel_bounds(grid())
    for gap in (0.0, 0.5, 2.0, 5.0, clear - 0.2):
        inst = at_fence_gap(orientation, edge, gap)
        assert fence_gap_of(inst, edge) == pytest.approx(gap, abs=1e-6)
        assert [f for f in channel_findings(grid(), [inst]) if f['edge'] == edge], (orientation, edge, gap)
    for gap in (clear, clear + 0.5, clear + 20):
        assert not [f for f in channel_findings(grid(), [at_fence_gap(orientation, edge, gap)]) if f['edge'] == edge], (orientation, edge, gap)


def test_a_metal4_shape_outside_the_core_is_refused():
    found = channel_findings(grid(), [at_gap('N', 'left', -1.5)])
    assert found and 'outside the core' in found[0]['message']


def test_error_names_instance_shape_edge_and_a_safe_location():
    inst = at_fence_gap('S', 'top', 4.0)
    with pytest.raises(ChannelRepairError, match=r'PDN-0179') as exc:
        check_channels(grid(), [inst])
    f = exc.value.findings[0]
    assert f['instance'] == 'u0' and f['edge'] == 'top' and abs(f['gap_um'] - 4.0) < 1e-6 and f['m4_gap_um'] > f['gap_um']
    assert f['shape'] and f['nearest_safe_location']
    message = str(exc.value)
    assert 'u0' in message and 'top' in message and 'nearest safe location' in message and str(f['shape']) in message
    # the suggested location is itself accepted
    safe = dict(inst, location=f['nearest_safe_location'])
    assert not channel_findings(grid(), [safe])


def test_nearest_safe_location_is_the_nearest_candidate():
    inst = at_fence_gap('S', 'top', 8.0)
    safe = nearest_safe_location(grid(), inst)
    # the clearance (9.2 um fence gap for this PDN) is 1.2 um inward
    assert abs(abs(safe[1] - inst['location'][1]) - (channel_bounds(grid())[1] - 8.0)) < 0.01 and safe[0] == inst['location'][0]


@pytest.mark.parametrize('orientation', ['N', 'S', 'FN', 'FS'])
def test_align_location_only_returns_channel_safe_locations(orientation):
    g = grid()
    for requested in (30.0, 60.0, 100.0, 133.3, 140.0, 20.0):
        inst = dict(at_gap(orientation, 'top', 30.0), location=[50.0, requested])
        try:
            x, y = align_location(g, inst)
        except ValueError:
            continue
        placed = dict(inst, location=[x, y])
        assert not channel_findings(g, [placed]), (orientation, requested, y)
        assert all(f['reached'] for f in predict_supply_reach(g, [placed]))


def test_align_location_next_to_the_top_edge_skips_the_danger_zone():
    # S macro 8 um below the top edge: the aligner must move out of the zone, not stay in it
    g = grid()
    inst = dict(at_fence_gap('S', 'top', 4.0), location=[50.0, 135.0])
    try:
        moved = align_location(g, inst)
    except ValueError:
        return
    assert not channel_findings(g, [dict(inst, location=moved)])
