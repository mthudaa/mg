"""Geometry, sizing, model and reporting tests for the standalone GF180 spiral."""
import json
import math
import shutil
from types import SimpleNamespace

import pytest

from mg import inductor as coil
from mg.agent import registry
from mg.agent.envelope import Result
from mg.agent.handlers import inductor as handler
from mg.composition import digest


def test_sizing_and_grid_search():
    default = coil.dimensions({})
    assert default["inner_um"] == 116
    assert default["estimated_nh"] == pytest.approx(2.229, abs=0.001)
    solved = coil.dimensions(dict(turns=4, target_nh=3))
    assert solved["outer_um"] == pytest.approx(153.63)
    assert solved["estimated_nh"] == pytest.approx(3, abs=0.0001)
    for delta in (-0.01, 0.01):
        other = coil.dimensions(dict(turns=4, outer_um=solved["outer_um"] + delta))
        assert abs(other["estimated_nh"] - 3) > abs(solved["estimated_nh"] - 3)


@pytest.mark.parametrize("args", [
    dict(name="../coil"), dict(name="bad\nname"), dict(name="x"*33),
    dict(pdk="sky130A"), dict(shape="circle"), dict(turns=True), dict(turns=2.5),
    dict(turns=0), dict(turns=21), dict(outer_um=1001), dict(outer_um=12),
    dict(target_nh=3, outer_um=160), dict(target_nh=1e5), dict(target_nh=math.nan),
    dict(width_um=3.005), dict(spacing_um=0.59), dict(spacing_um=1.001),
    dict(frequency_ghz=math.inf), dict(turns=20, width_um=2, spacing_um=0.6, outer_um=114),
])
def test_bad_spec_rejected_before_export(args):
    with pytest.raises(ValueError):
        coil.dimensions(args)


@pytest.mark.parametrize("args", [
    dict(shape="square", turns=3, width_um=10, spacing_um=0.6, outer_um=73.6),
    dict(shape="octagon", turns=20, width_um=2, spacing_um=0.6, outer_um=122),
    dict(shape="octagon", turns=1, width_um=2, spacing_um=0.6, outer_um=70),
    dict(shape="square", turns=1), dict(shape="octagon", spacing_um=1.005),
])
def test_saved_layers_and_missing_vias(tmp_path, args):
    db = pytest.importorskip("klayout.db")
    spec = coil.dimensions(args)
    path = tmp_path / "coil.gds"
    geo = coil.draw(spec, path)
    assert geo["bounds"] == pytest.approx([0, 0, spec["outer_um"], spec["outer_um"] + spec["lead_um"]])
    assert coil.check_geometry(spec, path)["via_count"] == 2*geo["vias_per_terminal"]
    layout = db.Layout()
    layout.read(str(path))
    layout.top_cell().shapes(layout.layer(*coil.VIA4)).clear()
    layout.write(str(path))
    with pytest.raises(ValueError, match="Via4"):
        coil.check_geometry(spec, path)


@pytest.fixture
def standalone(tmp_path, monkeypatch):
    pytest.importorskip("klayout.db")
    pytest.importorskip("gdstk")
    tech = tmp_path / "libs.ref/lib/techlef/lib__nom.tlef"
    tech.parent.mkdir(parents=True)
    tech.write_text("LAYER Metal5\n RESISTANCE RPERSQ 0.06 ;\nEND Metal5\n"
                    "LAYER Metal4\n RESISTANCE RPERSQ 0.09 ;\nEND Metal4\n"
                    "LAYER Via4\n RESISTANCE 4.5 ;\nEND Via4\n")
    profile = SimpleNamespace(std_cell_library="lib", path=lambda: tmp_path, installed=lambda **kw: True)
    monkeypatch.setattr(handler, "by_name", lambda name: profile)
    monkeypatch.setattr(handler, "installed_pdk", lambda name: dict(id=name, version="test-build"))
    return SimpleNamespace(run_dir=tmp_path / "run", stage=lambda msg: None)


def test_preview_bundle_and_ac(standalone):
    tool = registry.get("inductor.generate")
    assert registry.load_handler(tool) is handler.generate
    assert "inductor_generate" in {t["name"] for t in registry.mcp_tools()}
    result = handler.generate(dict(preview_only=True, name="Ltest"), standalone)
    assert result.status == "NOT RUN"
    root = standalone.run_dir
    data = json.loads((root / "inductor.json").read_text())
    assert data["pdk_version"] == "test-build"
    assert data["checks"]["lef"]["shapes_checked"] == 2
    assert data["checks"]["simulation"]["status"] == data["checks"]["drc"]["status"] == "NOT RUN"
    for key, rel in data["files"].items():
        assert digest(root / rel) == data["hashes"][key]
    assert data["model"]["resistance_parts_ohm"]["vias"] == pytest.approx(9 / 64)
    assert ".subckt Ltest P N" in (root / data["files"]["spice"]).read_text()
    if shutil.which("ngspice"):
        bench = root / data["files"]["testbench"]
        assert coil.simulate(bench, data["model"])["status"] == "PASS"
        wrong = dict(data["model"], reactance_ohm=0)
        assert coil.simulate(bench, wrong)["status"] == "FAIL"


@pytest.mark.parametrize("drc,ac,status", [
    ("NOT AVAILABLE", "PASS", "PARTIAL"), ("PASS", "FAIL", "FAIL"), ("FAIL", "PASS", "FAIL"),
    ("PASS", "PASS", "FAIL"),  # empty DRC engine evidence
])
def test_missing_evidence_cannot_pass(standalone, monkeypatch, drc, ac, status):
    def verify(tool, args, ctx, folder):
        (ctx.run_dir / folder).mkdir()
        result = Result(tool=tool).set(drc, "test DRC")
        if ac == "FAIL":
            result.metrics["engines"] = {e: dict(status="CLEAN", violations=0) for e in ("magic", "klayout")}
        return result
    monkeypatch.setattr(handler, "_call", verify)
    monkeypatch.setattr(coil, "simulate", lambda *args: dict(status=ac, reason="test AC"))
    assert handler.generate(dict(skip_em=True, skip_pex=True), standalone).status == status


@pytest.mark.parametrize("args", [
    dict(em_start_ghz=2), dict(em_stop_ghz=0.5), dict(em_grid_um=5),
    dict(em_points=1), dict(em_steps=1), dict(em_end_db=0), dict(substrate_s_m=-1),
])
def test_invalid_openems_controls(args):
    with pytest.raises(ValueError):
        handler.inductor_em.settings(args, coil.dimensions({}))


def test_extract_capacitance_strict():
    cap = handler.inductor_pex.substrate_capacitance
    assert cap(".subckt l1 P\nC0 P VSUBS 0.1p\n.ends", "l1") == pytest.approx(100e-15, abs=1e-20)
    for body in ("", "C0 P N 2p", "C0 P VSUBS -1p", "R0 P N 2", "C0 P VSUBS 1p\nC0 P VSUBS 2p"):
        with pytest.raises(ValueError):
            cap(f".subckt l1 P\n{body}\n.ends", "l1")


def test_triangular_sheet_known_rectangle():
    db = pytest.importorskip("klayout.db")
    import numpy as np
    from scipy.sparse.linalg import spsolve
    xy, areas, matrix = handler.inductor_pex._sheet(db.Region(db.Box(0, 0, 10000, 2000)), 2000, 12, 0.06)
    matrix = matrix.tocsr()
    middle = (xy[:, 0] > 0) & (xy[:, 0] < 10000)
    v = (xy[:, 0] == 0).astype(float)
    v[middle] = spsolve(matrix[middle][:, middle], -(matrix @ v)[middle])
    assert 1/(v @ (matrix @ v)) == pytest.approx(0.06*5, rel=1e-6)
    assert areas.sum() == pytest.approx(2e7)


def test_rc_simulation_trace_and_mesh(standalone):
    from mg import inductor_pex as pex
    spec = coil.dimensions({})
    folder = standalone.run_dir
    folder.mkdir()
    gds = folder / "coil.gds"
    geometry = coil.draw(spec, gds)
    model = coil.electrical(spec, geometry, handler.by_name(coil.PDK))
    resistance, weights, vertices = pex.solve_dc(spec, geometry, model, gds, 12)
    assert vertices > 100 and sum(weights) == pytest.approx(1)
    assert resistance == pytest.approx(model["series_resistance_ohm"], rel=0.1)
    if shutil.which("ngspice"):
        result = pex._ladder(folder, spec, resistance, 1e-13, weights, {})
        assert result["dc_ohm"] == pytest.approx(resistance)
        assert result["imag_ohm"] < 0


def test_openems_deck_matches_layout(standalone):
    import numpy as np
    em = handler.inductor_em
    cfg = coil.dimensions(dict(name="coil", target_nh=3, turns=4))
    profile = handler.by_name(coil.PDK)
    path = profile.path() / "libs.tech/magic/gf180mcuD-extract.tech"
    path.parent.mkdir(parents=True)
    path.write_text("height allm4 4.68 0.55\nheight allm5 5.83 1.0025\n")
    gds = profile.path() / "coil.gds"
    geom = coil.draw(cfg, gds)
    freq = em.sweep(dict(em_start_ghz=0.2, em_stop_ghz=3, em_points=10), 1)
    assert len(freq) == 11 and 1e9 in freq and np.all(np.diff(freq) > 0)
    deck = em.deck(cfg, geom, coil.electrical(cfg, geom, profile), profile, gds, freq)
    assert len(deck["polygons"]["Metal5"]) == 2
    assert deck["via_count"] == 64 and deck["via_centers"][0] == geom["pins"]["N"]
    assert deck["gds_sha256"] == digest(gds)
    assert "estimated_nh" not in deck


def test_openems_analysis_and_rejection(tmp_path):
    import numpy as np
    em = handler.inductor_em
    cfg = dict(frequencies_hz=[1e9, 2e9], steps=2000, end_criteria=1e-4, grid_um=1, gds_sha256="test")
    spec = dict(cell="coil", frequency_ghz=1)
    t = np.arange(100)*1e-12
    i = np.zeros(len(t))
    i[10] = 1
    u = 10*i + 1e3*(i - np.roll(i, 1))
    for name, signal in (("u", u), ("i", i)):
        np.savetxt(tmp_path / f"port_{name}t_1", np.column_stack((t, signal)))
    freq = np.array(cfg["frequencies_hz"])
    U, I = (em._spectrum((t, signal), freq, 1) for signal in (u, i))
    np.savetxt(tmp_path / "port.csv", np.column_stack((freq, U.real, U.imag, I.real, I.imag)), delimiter=",")
    (tmp_path / "solver.json").write_text(json.dumps(dict(cells=100, version="fixture")))
    (tmp_path / "openEMS_stats.txt").write_text("100\n1e-12\n1000\n1e-9\n")
    (tmp_path / "solver.log").write_text("")
    files = {}
    report = em.analyze(tmp_path, cfg, spec, files)
    assert report["status"] == "PASS"
    assert report["inductance_nh"] == pytest.approx(1, rel=1e-5)
    assert "# Hz S RI R 50" in files["em_s1p"].read_text()
    assert em.analyze(tmp_path, dict(cfg, steps=1000), spec, files)["status"] == "PARTIAL"
    fixed = dict(cfg, fixed_window=True, steps=1000)
    energy = tmp_path / "openEMS_run_stats.txt"
    energy.write_text("0 100 0 1\n0 200 0 .1\n0 800 0 .00001\n0 990 0 .00001\n")
    assert em.analyze(tmp_path, fixed, spec, files)["status"] == "PASS"
    energy.write_text("0 100 0 1\n0 200 0 .1\n0 800 0 .1\n0 990 0 .00001\n")
    assert em.analyze(tmp_path, fixed, spec, files)["status"] == "PARTIAL"
    (tmp_path / "port.csv").write_text("1,2,3,4,5\n")
    with pytest.raises(ValueError, match="incomplete"):
        em.analyze(tmp_path, cfg, spec, files)


def test_missing_solver_does_not_erase_pex(standalone, monkeypatch):
    def verify(tool, args, ctx, folder):
        (ctx.run_dir / folder).mkdir()
        r = Result(tool=tool).set("PASS", "test DRC")
        r.metrics["engines"] = {e: dict(status="CLEAN", violations=0) for e in ("magic", "klayout")}
        return r

    def unavailable(*args):
        raise FileNotFoundError("openEMS unavailable")

    monkeypatch.setattr(handler, "_call", verify)
    monkeypatch.setattr(coil, "simulate", lambda *args: dict(status="PASS"))
    monkeypatch.setattr(handler.inductor_em, "simulate", unavailable)
    monkeypatch.setattr(handler.inductor_pex, "extract", lambda *args: dict(status="PASS"))
    result = handler.generate({}, standalone)
    assert result.status == "PARTIAL"
    assert result.metrics["checks"]["em"]["status"] == "NOT AVAILABLE"
    assert result.metrics["checks"]["pex"]["status"] == "PASS"
