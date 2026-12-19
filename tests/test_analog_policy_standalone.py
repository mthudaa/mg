"""The analog/power-edge audit must run without LibreLane, before and after a flow."""
import json
from pathlib import Path

import pytest

from test_ams_composition import fixture


def _bundle(tmp_path, schematic=None, policy=None, aliases=None):
    """A minimal published-bundle layout: manifest + logical SPICE + recorded policy."""
    d = tmp_path / 'bundle'
    d.mkdir()
    good = ('.subckt ref vdd out\n.ends\n'
            '.subckt t vdd vref\nXu_ref vdd vref ref\n.ends\n')
    (d / 't.spice').write_text(schematic if schematic is not None else good)
    pol = policy or {'top': 't', 'connections': [
        dict(instance='u_ref', model='ref', pin='out', net='vref')]}
    (d / 'analog_policy.json').write_text(json.dumps(pol))
    manifest = dict(schema='mg.views/2', kind='composite', cell='t', pdk='gf180mcuD',
                    files={'sch_spice': 't.spice', 'analog_policy': 'analog_policy.json'},
                    logical_export={'node_aliases': aliases or {}})
    (d / 't.views.json').write_text(json.dumps(manifest))
    return d / 't.views.json'


def test_composition_audit_passes_on_the_prepared_logical_top(tmp_path):
    from mg.composite_bundle import audit_composition
    cfg = fixture(tmp_path)
    r = audit_composition(cfg, root=tmp_path)
    assert r['status'] == 'PASS' and r['violations'] == []
    # three macros x (vdd, vss, vref) are analog/power/ground edges; code0 is digital
    assert r['checked_edges'] == 9
    assert r['source'] == 'prepared RTL'


def test_composition_audit_detects_a_renamed_analog_edge(tmp_path):
    from mg.composite_bundle import audit_composition
    cfg = fixture(tmp_path)
    bad = tmp_path / 'top.v'
    # u0's analog reference pin moved onto a private net: a buffered/renamed path
    bad.write_text('module soc(avdd,dvdd,vss,clk,vref,code);\n'
                   'inout avdd; inout dvdd; inout vss; input clk; input vref; input [2:0] code;\n'
                   'leaf u0 (.vdd(avdd), .vss(vss), .vref(vref_buf), .code0(code[0]));\n'
                   'leaf u1 (.vdd(avdd), .vss(vss), .vref(vref), .code0(code[1]));\n'
                   'leaf u2 (.vdd(avdd), .vss(vss), .vref(vref), .code0(code[2]));\n'
                   'endmodule\n')
    r = audit_composition(cfg, root=tmp_path, verilog=bad.read_text())
    assert r['status'] == 'FAIL'
    assert len(r['violations']) == 1
    assert 'u0.vref expected vref, got vref_buf' in r['violations'][0]
    assert r['source'] == 'supplied logical top'


def test_audit_reports_every_violation_not_only_the_first(tmp_path):
    from mg.composite_bundle import analog_policy_violations, audit_analog_policy
    policy = {'top': 't', 'connections': [dict(instance='u_ref', model='ref', pin='out', net='vref'),
                                          dict(instance='u_ref', model='ref', pin='vdd', net='avdd')]}
    bad = '.subckt ref vdd out\n.ends\n.subckt t vdd vref\nXu_ref vdd2 vref2 ref\n.ends\n'
    assert len(analog_policy_violations(bad, policy)) == 2
    # the raising wrapper keeps its historical message and still stops at the first
    with pytest.raises(ValueError, match='analog/power connectivity: u_ref.out expected vref, got vref2'):
        audit_analog_policy(bad, policy)


def test_bundle_audit_passes_and_detects_a_tampered_schematic(tmp_path):
    from mg.composite_bundle import audit_bundle
    manifest = _bundle(tmp_path)
    ok = audit_bundle(manifest, root=tmp_path)
    assert ok['status'] == 'PASS' and ok['checked_edges'] == 1
    (manifest.parent / 't.spice').write_text(
        '.subckt ref vdd out\n.ends\n.subckt t vdd vref\n'
        'Xu_ref vdd vbuf ref\nXb vbuf vref digital_buf\n.ends\n')
    bad = audit_bundle(manifest, root=tmp_path)
    assert bad['status'] == 'FAIL'
    assert 'u_ref.out expected vref, got vbuf' in bad['violations'][0]


def test_bundle_audit_refuses_view_path_traversal(tmp_path):
    from mg.composite_bundle import audit_bundle
    manifest = _bundle(tmp_path)
    d = json.loads(manifest.read_text())
    d['files']['sch_spice'] = '../t.spice'
    manifest.write_text(json.dumps(d))
    with pytest.raises(ValueError, match='parent traversal'):
        audit_bundle(manifest, root=tmp_path)


def _run(args, tmp_path, monkeypatch):
    from mg.agent.handlers.ams import audit
    from mg.agent.cli import Ctx
    from mg.agent.registry import get
    import mg.config
    monkeypatch.setattr(mg.config, 'repo_root', lambda: tmp_path)
    ctx = Ctx(tool=get('ams.audit'), run_dir=None)
    return audit(args, ctx)


def test_ams_audit_tool_is_registered_on_both_surfaces():
    from mg.agent import registry
    t = registry.get('ams.audit')
    assert t is not None and callable(registry.load_handler(t))
    ams = next(x for x in registry.mcp_tools() if x['name'] == 'ams')
    assert 'audit' in ams['inputSchema']['properties']['action']['enum']


def test_ams_audit_tool_on_a_composition_envelope(tmp_path, monkeypatch):
    cfg = fixture(tmp_path)
    (tmp_path / 'comp.json').write_text(json.dumps(cfg))
    r = _run({'config': 'comp.json'}, tmp_path, monkeypatch)
    assert r.status == 'PASS' and r.metrics['checked_edges'] == 9
    assert r.metrics['physical'] == 'NOT RUN' and not r.issues
    # an edited logical top is audited instead of the generated one
    (tmp_path / 'top.v').write_text(
        'module soc(avdd,dvdd,vss,clk,vref,code);\ninout avdd; inout dvdd; inout vss; input clk; '
        'input vref; input [2:0] code;\n'
        'leaf u0 (.vdd(avdd), .vss(vss), .vref(vref), .code0(code[0]));\n'
        'leaf u1 (.vdd(avdd), .vss(vss), .vref(code[1]), .code0(code[1]));\n'
        'leaf u2 (.vdd(avdd), .vss(vss), .vref(vref), .code0(code[2]));\nendmodule\n')
    r = _run({'config': 'comp.json', 'rtl': 'top.v'}, tmp_path, monkeypatch)
    assert r.status == 'FAIL'
    assert r.issues[0]['code'] == 'ANALOG_POLICY_VIOLATION' and r.issues[0]['hint']
    assert 'u1.vref expected vref, got code[1]' in r.issues[0]['message']


def test_ams_audit_tool_on_a_bundle_and_input_validation(tmp_path, monkeypatch):
    manifest = _bundle(tmp_path)
    r = _run({'bundle': str(manifest.relative_to(tmp_path))}, tmp_path, monkeypatch)
    assert r.status == 'PASS' and r.metrics['source'] == 'bundle'
    for args in ({}, {'config': 'a.json', 'bundle': 'b.json'}):
        r = _run(args, tmp_path, monkeypatch)
        assert r.status == 'FAIL' and r.issues[0]['code'] == 'AUDIT_INPUT'
