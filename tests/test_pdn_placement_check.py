"""The runner compares each macro's placed location/orientation in the final DEF with the composition."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('qualification_fixture_pc', Path(__file__).parents[1] / 'scripts/qualify_macro_integration.py')
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)

DEF = """VERSION 5.8 ;
UNITS DISTANCE MICRONS 1000 ;
COMPONENTS 3 ;
- u0 inverter + SOURCE NETLIST + FIXED ( 50000 82275 ) W ;
- u1 inverter + SOURCE NETLIST
 + FIXED ( 220000 82275 ) FE ;
- TAP_0 gf180mcu_fd_sc_mcu7t5v0__filltie + SOURCE DIST + FIXED ( 1000 1000 ) N ;
END COMPONENTS
"""


def test_matching_placements_pass():
    out = q.verify_macro_placement(DEF, {'u0': dict(location=[50.0, 82.275], orientation='W'),
                                         'u1': dict(location=[220.0, 82.275], orientation='FE')})
    assert out['status'] == 'PASS' and out['checked'] == 2


def test_wrong_orientation_or_location_fails_and_names_the_instance():
    out = q.verify_macro_placement(DEF, {'u0': dict(location=[50.0, 82.275], orientation='E'),
                                         'u1': dict(location=[220.0, 82.3], orientation='FE')})
    assert out['status'] == 'FAIL'
    assert {m['instance'] for m in out['mismatches']} == {'u0', 'u1'}


def test_missing_instance_is_a_failure_not_a_pass():
    out = q.verify_macro_placement(DEF, {'u9': dict(location=[1.0, 1.0], orientation='N')})
    assert out['status'] == 'FAIL' and out['mismatches'][0]['reason'] == 'instance not in DEF'


def test_a_failed_placement_check_fails_the_qualification():
    result = {'integration': {'status': 'PASS'}, 'dual_drc': {'status': 'PASS'}, 'macro_placement_check': {'status': 'FAIL'}}
    assert q.qualification_status(result) == 'FAIL'


PDN_DEF = """UNITS DISTANCE MICRONS 2000 ;
SPECIALNETS 2 ;
    - vss ( PIN vss ) ( * VSS ) + USE GROUND
      + ROUTED Metal4 0 + SHAPE STRIPE ( 224040 243230 ) via4_5_3200_670_1_3_1040_1040
      NEW Metal4 0 + SHAPE STRIPE ( 224040 243270 ) via4_5_3200_580_1_3_1040_1040
      NEW Metal4 0 + SHAPE STRIPE ( 100000 100000 ) via4_5_3200_3200_3_3_1040_1040
      NEW Metal4 0 + SHAPE STRIPE ( 100000 100000 ) via4_5_3200_3200_3_3_1040_1040 ;
    - avdd_0 ( PIN avdd_0 ) ( * VDD ) + USE POWER
      + ROUTED Metal4 0 + SHAPE STRIPE ( 224040 243230 ) via4_5_3200_670_1_3_1040_1040 ;
END SPECIALNETS
"""


def test_non_identical_overlapping_pdn_vias_are_reported_identical_ones_and_other_nets_are_not():
    bad = q.overlapping_via_hazards(PDN_DEF)
    assert len(bad) == 1 and bad[0][0][0] == 'vss' and bad[0][0][1:3] == (112.02, 121.615) and bad[0][1][2] == 121.635
    assert q.overlapping_via_hazards('VERSION 5.8 ;\nEND DESIGN\n') == []
