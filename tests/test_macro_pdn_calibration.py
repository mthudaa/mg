"""The supply model never predicts a connection the real PDN generator did not make.

Evidence below was produced with the pinned LibreLane 3.0.16 image on the
GeneratePDN input of the verified inverter integration: the two macros were
moved in y in 0.1 um steps (all four DEF orientations), real `pdngen` was run
and `check_power_grid` decided whether VSS was connected. The VDD column is
connected at every position. The samples where the real tool connected VSS are
listed here; the model must predict a subset of them (it may be more
conservative, never more optimistic).
"""
import pytest

from mg.pdn_bridge import (PdnGrid, align_location, core_area, parse_lef, predict_supply_reach)

# Pin geometry of the verified MG inverter macro (vdd = west column, vss = south band).
INVERTER_LEF = """MACRO inverter
  CLASS BLOCK ;
  SIZE 60.27 BY 83.01 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.695 2.345 3.695 81.365 ;
      POLYGON 3.815 81.965 1.575 81.965 1.575 1.745 3.815 1.745 ;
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
  OBS
    LAYER Metal4 ;
      RECT 4 4.4 56 82.125 ;
  END
END inverter
"""
# y of the macros (bbox lower-left) at which real pdngen connected VSS, 0.1 um samples 70.0..82.0
REAL_VSS_CONNECTED = {
    'N': [(70.0, 71.9), (80.2, 80.3), (80.7, 82.0)],
    'FN': [(70.0, 71.9), (80.2, 80.3), (80.7, 82.0)],
    'S': [(75.1, 78.3), (78.6, 78.7)],
    'FS': [(75.1, 78.3), (78.6, 78.7)],
}
# y at which real pdngen + check_power_grid connected avdd_0, avdd_1 and vss for BOTH macros
# (x 50 and 220), produced by align_location from several requested positions.
# 130.275 (N, FN): real pdngen + check_power_grid on both macros, no PDN-0179 (W4 round, probe harness, outputs
# ~/mg/final-round/W4-pdn/sweep/out_cal_N.txt and out_cal_FN.txt); the generalised channel rule (9.6 um clearance
# for this PDN, was 12 um) no longer excludes it, the older 129.29 stays valid. 129.605 (N, FN): the same probes WITH the macro fence
# (Metal4 PDN obstruction, bbox + 1.6 um) that the fenced channel rule (fence gap >= 9.2 um) now selects: pdngen OK, all four nets PASS,
# no PDN-0179 (outputs sweep/out_cal_fenced_R0.txt and out_cal_fenced_MY.txt; harness ~/mg/final-round/W4-pdn/sweep/run_probe.sh with MG_OBS).
REAL_ALIGNED_ALL_NETS_CONNECTED = {
    'N': [34.275, 129.29, 130.275, 129.605], 'FN': [34.275, 129.29, 130.275, 129.605],
    'S': [40.675, 124.675, 27.975], 'FS': [40.675, 124.675, 27.975],
}


def grid():
    return PdnGrid(core_area([0, 0, 400, 240], (0.56, 3.92)), ['avdd_0', 'avdd_1'], 'vss',
                   hpitch=12, hoffset=6, vpitch=12, voffset=6)


def inverter(orientation, y, net='avdd_0', x=50):
    return dict(name='u0', lef=parse_lef(INVERTER_LEF), location=[x, y], orientation=orientation,
                nets={'vdd': net, 'vss': 'vss'})


def inside(y, intervals):
    return any(lo - 1e-6 <= y <= hi + 1e-6 for lo, hi in intervals)


@pytest.mark.parametrize('orientation', ['N', 'S', 'FN', 'FS'])
def test_model_never_predicts_vss_where_real_pdngen_failed(orientation):
    g = grid()
    predicted = []
    for k in range(121):
        y = round(70.0 + 0.1 * k, 3)
        findings = {f['pin']: f for f in predict_supply_reach(g, [inverter(orientation, y)])}
        assert findings['vdd']['reached']                      # the column always connects, as in the real tool
        if findings['vss']['reached']:
            predicted.append(y)
    assert len(predicted) >= 15                                # useful, not vacuously conservative
    assert all(inside(y, REAL_VSS_CONNECTED[orientation]) for y in predicted), \
        [y for y in predicted if not inside(y, REAL_VSS_CONNECTED[orientation])]


@pytest.mark.parametrize('orientation', ['N', 'S', 'FN', 'FS'])
def test_aligned_positions_are_the_ones_real_pdngen_connected(orientation):
    g = grid()
    derived = {}
    for requested in (40.0, 133.3, 16.0):
        try:
            derived[requested] = align_location(g, inverter(orientation, requested))[1]
        except ValueError:
            continue
    assert set(derived.values()) <= set(REAL_ALIGNED_ALL_NETS_CONNECTED[orientation])
    assert derived.get(40.0) == REAL_ALIGNED_ALL_NETS_CONNECTED[orientation][0]
