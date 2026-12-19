"""Regression checks for composition, extracted pin binding and physical search."""
import json

import pytest

from mg import ams_examples, ams_project
from mg.placement_opt.planning import build_model, channel_compactions


def test_pll_outline_follows_macro_size(tmp_path, monkeypatch):
    import mg.config
    monkeypatch.setattr(mg.config, "repo_root", lambda: tmp_path)

    def put(name, w, h):
        path = tmp_path / name
        path.write_text(json.dumps({"interface": {"bounds": [0, 0, w, h]}}))
        return str(path)

    vco = put("vco.json", 100.69, 58.8)
    pump = put("pump.json", 116.7, 166.8)
    assert ams_examples.pll(pump, vco)["die_area"] == [0, 0, 450, 350]
    pump = put("pump.json", 128.02, 298.8)
    assert ams_examples.pll(pump, vco)["die_area"] == [0, 0, 450, 482]
    pump = put("pump.json", 220, 298.8)
    bigger = ams_examples.pll(pump, vco)
    assert bigger["die_area"][2] > 450
    assert bigger["children"][2]["placement"]["location"][0] >= 70 + 220 + 60
    with pytest.raises(ValueError, match="outline"):
        ams_examples.pll(put("invalid.json", 0, 200), vco)
    with pytest.raises(ValueError, match="missing artifact"):
        ams_examples.dac8("package/missing.views.json")
    with pytest.raises(ValueError, match="traversal"):
        ams_examples.dac8("../missing.views.json")


def test_hybrid_bench_preserves_logical_contract():
    template = ams_examples.sar8("sample", "dac", "cmp")
    hybrid = ams_examples.hybrid_composition(template)
    assert "pdn" not in template
    for a, b in zip(template["children"], hybrid["children"]):
        assert a["connections"] == b["connections"]
        if "manifest" in a:
            assert b["placement"]["align_power"]
            assert "align_power" not in a["placement"]


def test_pex_binding_reorders_only_leaf_header():
    deck = ".subckt ref a b\n.ends\n.subckt DUT y x\n+ vss vdd\nR1 y x 10k\n.ends DUT\n"
    out = ams_project._bind_pex_ports(deck, "dut", "vdd vss x y")
    assert out == deck.replace(".subckt DUT y x\n+ vss vdd", ".subckt dut vdd vss x y")
    for bad in (deck.replace("y x", "x x"), deck + deck, deck.replace("vdd", "vdd w=1")):
        with pytest.raises(ValueError, match="PEX"):
            ams_project._bind_pex_ports(bad, "dut", "vdd vss x y")


def test_sar_refinement_preserves_real_jumps():
    rows = [{"vin": t / 5120, "code": c} for t, c in [(0, 0), (19, 0), (21, 1), (39, 3)]]
    assert ams_project._sar_refine(rows, 1.) == [30]
    assert ams_project._sar_refine(rows[:3], 1.) == []


def test_compact_respects_grid_reserves_and_locked_devices():
    plan = {n: dict(instance=n, x=x, y=y, orientation="R0", row=0)
            for n, x, y in [("a", 0., 0.), ("b", 3., 0.), ("c", 0., 7.12)]}
    model = build_model(plan, {n: (2., 2.) for n in plan}, groups=[["a", "b"]], fixed=["c"])
    model.update(clearance=1.5, grid_um=.1, extra_clearance_um={"a": .55})
    proposed = next(channel_compactions(model, plan))
    assert proposed["c"] == plan["c"]
    assert proposed["a"]["y"] == proposed["b"]["y"] == 3.
    assert plan["a"]["y"] == 0.
    model["fixed"] += ["a"]
    assert not list(channel_compactions(model, plan))


def test_compact_two_blocks_can_align_top_edges():
    plan = {n: dict(instance=n, x=-1., y=y, orientation="R0", row=i)
            for i, (n, y) in enumerate([("a", 0.), ("b", 9.)])}
    model = build_model(plan, {"a": (2., 2.), "b": (2., 3.)})
    model.update(clearance=1., grid_um=.1)
    _, aligned, *_ = channel_compactions(model, plan)
    assert aligned["b"]["y"] + 3 == aligned["a"]["y"] + 2
    assert aligned["a"]["x"] - aligned["b"]["x"] == 3
    model["global_symmetry"] = True
    assert all(p["a"]["x"] == p["b"]["x"] for p in channel_compactions(model, plan))


@pytest.mark.parametrize("missing, substeps, expected", [
    (False, None, "PASS"), (True, None, "FAIL"), (False, 1, "PARTIAL")
])
def test_sar_sweep_uses_measured_samples(monkeypatch, tmp_path, missing, substeps, expected):
    from concurrent.futures import ThreadPoolExecutor
    import csv
    import hashlib

    def convert(job):
        voltage = job[4]
        code = max(0, min(255, int(256 * voltage - .12)))
        return dict(vin=voltage, code=code + int(missing and code == 117))

    monkeypatch.setattr(ams_project, "_sar_conversion", convert)
    monkeypatch.setattr("concurrent.futures.ProcessPoolExecutor",
                        lambda **kwargs: ThreadPoolExecutor(max_workers=2))
    metrics = ams_project._sar_sweep("source", ("typical", 1., 27), 0, (), tmp_path, substeps)
    assert metrics["status"] == expected
    assert metrics["missing_codes"] == ([117] if missing else [])
    rows = json.loads((tmp_path / "conversions.json").read_text())
    with (tmp_path / "sweep.csv").open() as f:
        assert [(float(r["vin"]), int(r["code"])) for r in csv.DictReader(f)] == [
            (r["vin"], r["code"]) for r in rows]
    assert len(rows) == metrics["conversions"]
    assert all(a["vin"] < b["vin"] for a, b in zip(rows, rows[1:]))
    meta = json.loads((tmp_path / "sweep.meta.json").read_text())
    assert meta["netlist_sha256"] == hashlib.sha256(b"source").hexdigest()
    if substeps is None:
        assert metrics["resolution_lsb"] <= .1 + 1e-12


def test_hybrid_clock_change_is_not_a_valid_bench(monkeypatch, tmp_path):
    config = dict(schema="mg.ams/2", pdk="gf180mcuD", composition="top.json", bench="sar8")
    top = ams_examples.hybrid_composition(ams_examples.sar8("sample", "dac", "cmp"))
    path = tmp_path / "top.json"
    monkeypatch.setattr(ams_project, "validate_composition", lambda *a, **kw: {"sources": {}})
    monkeypatch.setattr(ams_project, "resolve_floorplan", lambda checked: None)
    monkeypatch.setattr(ams_project, "views", lambda m: (
        {"cell": m}, {"dut_spice": path, "pex_spice": path}))
    monkeypatch.setattr(ams_project, "physical", lambda *args: None)
    path.write_text(json.dumps(top))
    assert len(ams_project.validate(config, tmp_path)["leaves"]) == 3
    top["clock"]["period_ns"] += 1
    path.write_text(json.dumps(top))
    with pytest.raises(ValueError, match="clock"):
        ams_project.validate(config, tmp_path)


def test_large_hybrid_ip_updates_clearances(tmp_path, monkeypatch):
    import mg.config
    monkeypatch.setattr(mg.config, "repo_root", lambda: tmp_path)
    path = tmp_path / "package.json"
    path.write_text(json.dumps({"interface": {"bounds": [0, 0, 440, 400]}}))
    name = path.name
    for top in (ams_examples.dac8(name), ams_examples.serdes8(name),
                ams_examples.sar8(name, name, name)):
        _, _, w, h = top["die_area"]
        boxes = []
        for c in top["children"]:
            if "manifest" in c:
                x, y = c["placement"]["location"]
                assert x + 440 + 75 <= w and y + 400 + 75 <= h
                for left, bottom in boxes:
                    assert abs(x - left) >= 440 + 60 or abs(y - bottom) >= 400 + 36
                boxes.append((x, y))
