from mg.agent.registry import get


def test_optimizer_rc_controls_are_discoverable():
    schema = get('layout.optimize').schema
    p = schema['properties']
    assert 'rc_first' in p['objective']['enum']
    assert p['initial_pool_size']['minimum'] == 1
    assert p['device_clustering']['type'] == 'boolean'
    assert p['rotate_resistors']['type'] == 'boolean'


def test_cluster_mode_and_workers_are_discoverable():
    p = get('layout.optimize').schema['properties']
    assert p['cluster_mode']['type'] == 'string'
    assert p['cluster_mode']['enum'] == ['soft', 'strict']
    assert p['cluster_mode']['default'] == 'soft' and p['cluster_mode']['description']
    assert p['workers']['type'] == 'integer'
    assert (p['workers']['minimum'], p['workers']['maximum'], p['workers']['default']) == (1, 16, 1)


def test_handler_passes_cluster_mode_and_workers_to_search_config(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import mg.netlist_check
    import mg.placement_opt.runtime as runtime
    from mg.agent import registry
    from mg.agent.cli import Ctx
    from mg.agent.handlers import optimize
    seen = {}

    def fake_optimize(text, **kw):
        seen['cfg'] = kw['config']
        return {'status': 'PARTIAL', 'improved': False, 'best': None, 'baseline': None}
    monkeypatch.setattr(runtime, 'optimize', fake_optimize)
    monkeypatch.setattr(optimize, 'read_netlist', lambda args: ('.subckt c a b\n.ends c', tmp_path / 'c.spice'))
    monkeypatch.setattr(optimize, 'profile_for', lambda *a: SimpleNamespace(name='gf180mcuD'))
    monkeypatch.setattr(optimize, 'ensure_pdk', lambda *a: True)
    monkeypatch.setattr(mg.netlist_check, 'check_netlist', lambda *a: {'issues': []})
    ctx = Ctx(tool=registry.get('layout.optimize'), run_dir=tmp_path)
    optimize.run({'cluster_mode': 'strict', 'workers': 3}, ctx)
    assert (seen['cfg'].cluster_mode, seen['cfg'].workers) == ('strict', 3)
    optimize.run({}, ctx)
    assert (seen['cfg'].cluster_mode, seen['cfg'].workers) == ('soft', 1)
