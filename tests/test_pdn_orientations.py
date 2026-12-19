"""Quarter-turn macro orientations (DEF W/E/FW/FE) in the supply model.

Ground truth: OpenDB placed pin geometry of the inverter macro (60.27 x 83.01 um, vdd rect
1.695 2.345 3.695 81.365) at bbox lower-left (50, 82.275), read with the pinned LibreLane image
(OpenROAD 2026-02-17, instance getITerms().getGeometries()); see ~/mg/final-round/W4-pdn/sweep/out_<odb orient>.txt.
LibreLane names: W=R90, E=R270, FW=MXR90, FE=MYR90.
"""
import pytest

from mg import pdn_bridge as pb

VDD = [1.695, 2.345, 3.695, 81.365]
W, H = 60.27, 83.01
NATIVE = {  # DEF orientation -> OpenDB placed vdd rect
    'N': [51.695, 84.62, 53.695, 163.64], 'S': [106.575, 83.92, 108.575, 162.94],
    'FN': [106.575, 84.62, 108.575, 163.64], 'FS': [51.695, 83.92, 53.695, 162.94],
    'W': [51.645, 83.97, 130.665, 85.97], 'E': [52.345, 138.85, 131.365, 140.85],
    'FE': [51.645, 138.85, 130.665, 140.85], 'FW': [52.345, 83.97, 131.365, 85.97],
}


@pytest.mark.parametrize('orientation', sorted(NATIVE))
def test_place_rect_matches_opendb(orientation):
    got = pb.place_rect(VDD, W, H, orientation, [50.0, 82.275])
    assert got == pytest.approx(NATIVE[orientation], abs=1e-6)


def test_placed_size_swaps_for_quarter_turns():
    assert pb.placed_size((W, H), 'N') == (W, H)
    assert pb.placed_size((W, H), 'FS') == (W, H)
    for o in ('W', 'E', 'FW', 'FE'):
        assert pb.placed_size((W, H), o) == (H, W)


def test_odb_orientation_names_cover_every_def_orientation():
    assert pb.ODB_ORIENTATIONS == {'R0': 'N', 'R180': 'S', 'MY': 'FN', 'MX': 'FS',
                                   'R90': 'W', 'R270': 'E', 'MXR90': 'FW', 'MYR90': 'FE'}
    assert pb.placed_master_rect(VDD, W, H, 'R90', (50.0, 82.275)) == pytest.approx(NATIVE['W'], abs=1e-6)


def test_unknown_orientation_is_still_an_error():
    with pytest.raises(ValueError, match='orientation'):
        pb.place_rect(VDD, W, H, 'R45', [0, 0])
