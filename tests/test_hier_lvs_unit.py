"""Pure helpers of scripts/qualify_hier_lvs.py: no EDA tools, no LibreLane."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'qualify_hier_lvs.py'


@pytest.fixture(scope='module')
def q():
    spec = importlib.util.spec_from_file_location('qualify_hier_lvs', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PARENT = ('.subckt leaf vdd vss in out\nXM1 out in vss vss nfet_03v3 L=1u W=1u\n.ends\n\n'
          '.subckt top a avdd vss z\n'
          'XFILL_0 avdd avdd vss vss std__fillcap_32\n'
          'Xu0 avdd vss a link leaf\n'
          'Xu1 avdd vss link z leaf\n'
          '.ends top\n')


def test_wrong_parent_swaps_the_last_two_nets_of_one_macro_instance_only(q):
    wrong = q.wrong_parent_schematic(PARENT, 'top', 'u0')
    assert 'Xu0 avdd vss link a leaf' in wrong
    assert 'Xu1 avdd vss link z leaf' in wrong          # the other instance is untouched
    assert 'XM1 out in vss vss' in wrong                # the leaf definition is untouched
    assert wrong != PARENT


def test_wrong_parent_requires_the_instance_inside_the_named_parent(q):
    with pytest.raises(ValueError, match='u9'):
        q.wrong_parent_schematic(PARENT, 'top', 'u9')
    with pytest.raises(ValueError, match='nope'):
        q.wrong_parent_schematic(PARENT, 'nope', 'u0')


def test_netgen_report_helpers(q):
    report = ('Circuit 1: leaf |Circuit 2: leaf\nCircuit 1: top |Circuit 2: top\n'
              'Final result: Circuits match uniquely.\n')
    assert q.compared_cells(report) == [('leaf', 'leaf'), ('top', 'top')]
    assert q.netgen_verdict(report) == 'Final result: Circuits match uniquely.'
    assert q.netgen_verdict('nothing here') is None
    assert q.is_pin_level_mismatch('Top level cell failed pin matching.\n a|b **Mismatch**')
    assert not q.is_pin_level_mismatch(report)


def test_availability_gate_reports_not_available_without_running_anything(q, monkeypatch, tmp_path):
    monkeypatch.setattr(q, 'composition_available', lambda: {'status': 'NOT AVAILABLE', 'reason': 'no image'})
    out = tmp_path / 'run'
    assert q.main(['--out', str(out)]) == 3
    import json
    summary = json.loads((out / 'summary.json').read_text())
    assert summary['status'] == 'NOT AVAILABLE' and 'no image' in summary['reason']


STD = ('.subckt gf180mcu_fd_sc_mcu7t5v0__fillcap_4 VDD VNW VPW VSS\n'
       'XMN VSS VDD VSS VPW nfet_06v0 W=1u L=1u\nXMP VDD VSS VDD VNW pfet_06v0 W=2u L=1u\n.ends\n')


def test_std_cell_models_are_aligned_to_magic_names_but_macro_leaves_are_not(q):
    text = STD + PARENT.replace('nfet_03v3', 'nfet_06v0')
    out, count = q.align_std_cell_models(text)
    assert count == 2
    body = q.subckt_body(out, 'gf180mcu_fd_sc_mcu7t5v0__fillcap_4')
    assert 'nfet_05v0' in body and 'pfet_05v0' in body and '06v0' not in body
    # a macro leaf that really uses a 6V model keeps it: only std-cell bodies are touched
    assert 'nfet_06v0' in q.subckt_body(out, 'leaf')
    assert q.align_std_cell_models(out)[1] == 0     # idempotent


def _bundle(tmp_path, pdk):
    import json
    path = tmp_path / 'composite.views.json'
    path.write_text(json.dumps({'cell': 'top', 'pdk': pdk}))
    return path


def test_bundle_of_another_technology_than_pdk_is_refused(q, tmp_path):
    with pytest.raises(SystemExit) as refused:
        q.main(['--bundle', str(_bundle(tmp_path, 'sky130A')), '--pdk', 'gf180mcuD', '--out', str(tmp_path / 'run')])
    assert refused.value.code == 2 and not (tmp_path / 'run').exists()          # refused before anything is created or run
    with pytest.raises(SystemExit) as refused:
        q.main(['--bundle', str(_bundle(tmp_path, 'gf180mcuD')), '--pdk', 'sky130A', '--out', str(tmp_path / 'run')])
    assert refused.value.code == 2


def test_bundle_technology_is_the_default_pdk_and_must_be_supported(q):
    assert q.resolve_bundle_pdk(None, 'sky130A') == 'sky130A'
    assert q.resolve_bundle_pdk(None, 'gf180mcuD') == 'gf180mcuD'
    assert q.resolve_bundle_pdk('sky130A', 'sky130A') == 'sky130A'
    for bundle_pdk in (None, 'gf180'):
        with pytest.raises(ValueError, match='not support'):
            q.resolve_bundle_pdk(None, bundle_pdk)
    with pytest.raises(ValueError, match='does not match'):
        q.resolve_bundle_pdk('gf180mcuD', 'sky130A')


def test_std_cell_alignment_is_recorded_per_pdk(q, tmp_path):
    text = STD + PARENT
    gf = q.std_cell_model_alignment('gf180mcuD', text, tmp_path / 's.spice')
    assert gf['applied'] is True and gf['devices_renamed'] == 2 and gf['applied_by'] == 'mg.checks.run_lvs'
    assert 'nfet_06v0' in gf['rule'] and gf['pdk'] == 'gf180mcuD'
    sky = q.std_cell_model_alignment('sky130A', text, tmp_path / 's.spice')
    assert sky['applied'] is False and sky['devices_renamed'] == 0 and sky['applied_by'] is None
    assert 'GF180-only' in sky['rule'] and sky['pdk'] == 'sky130A'
