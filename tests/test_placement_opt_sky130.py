"""sky130A qualification contracts for the placement optimizer (no EDA jobs)."""
import ast
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_placement_opt_runtime import _fake_pipeline

SKY_NETLIST = '.subckt dut a b vss\n.ends dut'


def test_optimize_runs_on_sky130A_and_forwards_the_pdk(tmp_path, monkeypatch):
    from mg.placement_opt.runtime import optimize
    from mg.placement_opt.search import SearchConfig
    calls = _fake_pipeline(tmp_path, monkeypatch)
    r = optimize(SKY_NETLIST, pdk='sky130A', outdir=tmp_path / 'run', config=SearchConfig(max_candidates=1))
    assert r['status'] != 'NOT AVAILABLE'
    assert r['baseline']['valid'] and r['baseline']['gates']['klayout'] == 'PASS'
    assert calls and all(c['pdk'] == 'sky130A' and c['pex_mode'] == 3 for c in calls)


def test_sky130A_deck_hash_uses_the_sky130_deck_not_the_gf180_one(tmp_path, monkeypatch):
    import mg.drc
    from mg.placement_opt.runtime import optimize
    from mg.placement_opt.search import SearchConfig
    _fake_pipeline(tmp_path, monkeypatch)
    sky, gf = tmp_path / 'sky130A_mr.drc', tmp_path / 'gf180mcu.drc'
    sky.write_text('sky deck'); gf.write_text('gf deck')
    monkeypatch.setattr(mg.drc, 'sky130_klayout_deck', lambda *a, **k: str(sky))
    monkeypatch.setattr(mg.drc, 'klayout_deck', lambda *a, **k: str(gf))
    cfg = SearchConfig(max_candidates=1)
    r = optimize(SKY_NETLIST, pdk='sky130A', outdir=tmp_path / 'run-sky', config=cfg)
    assert r['provenance']['deck_sha256'] == hashlib.sha256(b'sky deck').hexdigest()
    r = optimize(SKY_NETLIST, pdk='gf180mcuD', outdir=tmp_path / 'run-gf', config=cfg)
    assert r['provenance']['deck_sha256'] == hashlib.sha256(b'gf deck').hexdigest()


def test_handler_accepts_sky130A_and_rejects_unsupported(tmp_path, monkeypatch):
    from mg.agent.handlers import optimize as handler
    from mg.agent.cli import Ctx
    from mg.agent import registry
    import mg.netlist_check
    import mg.placement_opt.runtime as runtime
    seen = {}
    def fake_optimize(text, **kw):
        seen['pdk'] = kw['pdk']
        return {'status': 'PARTIAL', 'improved': False, 'best': None, 'baseline': {}}
    monkeypatch.setattr(runtime, 'optimize', fake_optimize)
    monkeypatch.setattr(handler, 'read_netlist', lambda args: (SKY_NETLIST, tmp_path / 'c.spice'))
    monkeypatch.setattr(handler, 'ensure_pdk', lambda *a, **k: True)
    monkeypatch.setattr(mg.netlist_check, 'check_netlist', lambda *a: {'issues': []})
    ctx = Ctx(tool=registry.get('layout.optimize'), run_dir=tmp_path)
    monkeypatch.setattr(handler, 'profile_for', lambda *a: SimpleNamespace(name='sky130A'))
    r = handler.run({'pdk': 'sky130A'}, ctx)
    assert seen['pdk'] == 'sky130A' and r.status == 'PARTIAL'
    monkeypatch.setattr(handler, 'profile_for', lambda *a: SimpleNamespace(name='other130'))
    r = handler.run({'pdk': 'other130'}, ctx)
    assert r.status == 'NOT AVAILABLE'


def test_registry_description_names_both_pdks():
    from mg.agent import registry
    d = registry.get('layout.optimize').summary
    assert 'sky130A' in d and 'GF180 only' not in d


@pytest.mark.parametrize('pdk', ['gf180mcuD', 'sky130A'])
def test_profiles_declare_the_manufacturing_grid(pdk):
    from mg import pdk_profile
    assert pdk_profile.load(pdk).manufacturing_grid_um == 0.005


def test_grid_comes_from_the_model_not_a_hard_coded_constant():
    from mg.placement_opt import planning
    assert planning._grid_delta(0.3) == 0.3
    assert planning._grid_delta(0.3, grid=0.25) == 0.25
    assert planning.model_grid({'grid_um': 0.01}) == 0.01
    assert planning.model_grid({}) == planning.DEFAULT_GRID_UM
    assert planning._profile_grid(SimpleNamespace(manufacturing_grid_um=0.01)) == 0.01
    assert planning._profile_grid(None) == 0.005

    # Count numeric literals regardless of spelling (.005, 0.005 or 5e-3).
    # Only the default may hard-code the grid. Comments and docstrings are fine.
    tree = ast.parse(Path(planning.__file__).read_text())
    grid_literals = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == 0.005
    ]
    default = next(
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "DEFAULT_GRID_UM" for t in node.targets)
    )
    assert grid_literals == [default.value]


def test_pack_plan_snaps_to_the_model_grid():
    import random
    from mg.placement_opt.planning import build_model, pack_plan
    m = build_model({'A': {'x': 0., 'y': 0.}, 'B': {'x': 3.003, 'y': 0.}},
                    {'A': [2., 2.], 'B': [2., 2.]})
    m['grid_um'] = 0.25
    m['clearance'] = 0.7
    plan = pack_plan(m, random.Random(1))
    for n in ('A', 'B'):
        for k in ('x', 'y'):
            off = (plan[n][k] - m['placements'][n][k]) / 0.25
            assert abs(off - round(off)) < 1e-6


def test_summarize_pex_on_a_sky130_mode3_netlist():
    from mg.placement_opt.parasitics import summarize_pex
    schematic = ('.subckt dut in out vss vdd\n' +
                 'XM1 out in vss vss sky130_fd_pr__nfet_01v8 w=2 l=1\n'
                 'XR1 out vdd vss sky130_fd_pr__res_xhigh_po w=1.41 l=5\n.ends dut\n')
    pex = ('* NGSPICE file created from dut.ext - technology: sky130A\n'
           '.subckt dut in out vss vdd\n'
           'X0 out.t0 in.t0 vss.t0 vss.t1 sky130_fd_pr__nfet_01v8 ad=0.78 pd=4.78 as=0.78 ps=4.78 w=2 l=1\n'
           'X1 out.t1 vdd.t0 vss.t2 sky130_fd_pr__res_xhigh_po w=1.41 l=5\n'
           'R0 in in.t0 12.5\nR1 out out.t0 30\nR2 out out.t1 8\nR3 vdd vdd.t0 3\n'
           'R4 vss vss.t0 2\nR5 vss vss.t1 2\nR6 vss vss.t2 2\n'
           'C0 in.t0 vss.t0 1.5e-15\nC1 out.t0 vss.t1 2.5e-15\nC2 out.t0 in.t0 0.5e-15\n'
           'C3 out.t1 vdd.t0 1e-15\n.ends\n')
    r = summarize_pex(pex, schematic, supplies={'vdd', 'vss'})
    assert (r['resistor_count'], r['capacitor_count']) == (7, 4)
    assert r['resistance_ohm'] == pytest.approx(12.5 + 30 + 8 + 3 + 6)
    assert r['capacitance_f'] == pytest.approx(5.5e-15)
    assert r['mapping_conflicts'] == []
    assert r['node_to_net']['out.t0'] == 'out' and r['node_to_net']['vss.t2'] == 'vss'
    assert r['coupling_f'] == pytest.approx(0.5e-15 + 1e-15 * 0)  # only in<->out; vdd/vss are quiet


def test_sky130_example_pex_netlist_parses_if_present():
    pex = Path.home() / 'mg/runs/20261128T041619-verify_pex-7544664392aa/ota_5t_sky130.pex.spice'
    src = Path('outputs/audit-fix/gate/sky130-matrix/ota_5t/ota_5t_sky130.spice')
    if not (pex.is_file() and src.is_file()):
        pytest.skip('sky130 mode-3 example artifacts not present')
    from mg.placement_opt.parasitics import summarize_pex
    r = summarize_pex(pex.read_text(), src.read_text(), supplies={'vdd', 'vss'})
    assert (r['resistor_count'], r['capacitor_count']) == (1671, 515) and not r['mapping_conflicts']


# --- routing-pitch-aware packing clearance (sky130A StrongArm area search) ---

def test_packing_clearance_never_drops_below_one_router_track():
    from mg.placement_opt.planning import routing_clearance
    # GF180: 1.5 um floor, 1.02 um router pitch -> floor stays (outputs unchanged).
    assert routing_clearance(1.5, 1.02) == 1.5
    # sky130A: 1.37 um nwell floor, 1.9 um router pitch -> one track fits the gap.
    assert routing_clearance(1.37, 1.9) == 1.9
    # No router information: the DRC floor alone, as before.
    assert routing_clearance(1.37, None) == 1.37
    assert routing_clearance(1.37, 0) == 1.37


def test_capture_model_clearance_follows_the_router_pitch():
    from mg.placement_engine import Placement
    from mg.placement_opt.planning import capture_or_apply
    pos = {'A': Placement('A', 0, 0), 'B': Placement('B', 4, 0)}

    def clearance(pitch):
        ctx = SimpleNamespace(metrics={}, matching_groups={}, nets={}, devices={
            n: SimpleNamespace(kind='nmos', model='m', width=1.) for n in pos})
        cfg = SimpleNamespace(optimization_plan=None, optimization_capture=True,
                              optimization_objective='area', hints={}, nwell_spacing=1.37,
                              intra_cluster_gap=1.0, channel_x=3., channel_y=6.,
                              optimization_global_symmetry=False, optimization_device_clustering=False,
                              optimization_cluster_mode='soft', optimization_rotate_resistors=False,
                              profile=None, routing_pitch_um=pitch)
        capture_or_apply(ctx, pos, {n: [2, 2] for n in pos}, cfg, None, {}, {})
        return ctx.metrics['optimization_model']['clearance']

    assert clearance(None) == 1.37
    assert clearance(1.02) == 1.37
    assert clearance(1.9) == 1.9


def test_router_pitch_helper_matches_the_grid_the_router_builds():
    import inspect
    from mg import router
    assert 'cfg.grid_pitch or' in inspect.getsource(router.routing_pitch)
    assert 'routing_pitch(ctx, cfg)' in inspect.getsource(router.grid_params)
