"""RF screens use measured multiport responses, including fail-closed cases."""
import math

import numpy as np
import pytest

from mg import device_generator as dev
from mg import planar_em, planar_response as rf
from mg.agent import registry
from mg.agent.handlers import device
from mg.pdk_profile import by_name


def test_functional_inputs():
    assert "device_functional" in {t["name"] for t in registry.mcp_tools()}
    for args in (dict(kind="nmos_hv"), dict(kind="mom_cap", em_steps=40000),
                 dict(kind="loop_antenna", name="../x"), dict(kind="transformer", frequency_ghz=0),
                 dict(kind="balun", em_start_ghz=5)):
        assert device.functional(args, None).status == "FAIL"


@pytest.mark.parametrize("kind", [k for k in dev.PLANAR if k != "mom_cap"])
@pytest.mark.parametrize("pdk", list(dev.NATIVE))
def test_fixture_matches_gds(kind, pdk, tmp_path):
    profile = by_name(pdk)
    if not profile.installed():
        pytest.skip("requires local PDK stack and technology LEF")
    spec = dev.spec_for(dict(kind=kind, pdk=pdk))
    spec["frequency_ghz"] = 1.
    files = {}
    interface, _ = dev.export(spec, dev.planar(spec), tmp_path, files)
    cfg = planar_em.deck(spec, interface, profile, files["gds"], {})
    assert len(cfg["ports"]) == dict(balun=3, spiral=1, differential_inductor=1,
                                    coupled_line=4).get(kind, 2)
    assert all(np.min(np.diff(axis)) > 0 for axis in cfg["mesh_um"])
    for port in cfg["ports"]:
        for end in ("start", "stop"):
            for coord, lines in zip(port[end], cfg["mesh_um"]):
                assert np.min(abs(np.array(lines)-coord)) < 1e-6
    if kind == "loop_antenna":
        assert cfg["ports"][1]["start"][0]-cfg["ports"][0]["start"][0] == pytest.approx(170)
        air = planar_em.deck(spec, interface, profile, files["gds"], {"receiver": "coaxial"})
        assert air["ports"][1]["start"][2]-air["ports"][0]["start"][2] == pytest.approx(25)
    if kind == "balun":
        assert len(cfg["vias"]) == 8
        assert cfg["ports"][2]["sign"] == -1


def test_unmix_loaded_ports():
    z = np.array([[10+10j, 5j], [5j, 20+11j]])
    i = np.array([[2+.5j, .5j], [1., 1j]])
    measured, s = rf.matrices(z @ i, i)
    assert np.allclose(measured, z)
    assert np.allclose(s, (z-50*np.eye(2)) @ np.linalg.inv(z+50*np.eye(2)))
    with pytest.raises(ValueError):
        rf.matrices(z, np.zeros_like(i))


def test_get_mutual_and_branch_inductance():
    z = np.eye(2) + math.tau*1j*np.array([[2, .6], [.6, 2]])
    s = np.array([[0, .1], [.1, 0]], complex)
    t, issues = rf.evaluate("transformer", 1e9, z, s)
    assert not issues and t["mutual_nh"] == pytest.approx(.6) and t["k"] == pytest.approx(.3)
    ct, issues = rf.evaluate("center_tapped_inductor", 1e9, z, s)
    assert not issues and ct["differential"]["l_nh"] == pytest.approx(2.8)
    z[0, 0] *= 2
    assert rf.evaluate("center_tapped_inductor", 1e9, z, s)[1]
    assert rf.evaluate("loop_antenna", 1e9, z, s*1e-6)[1]


def test_balun_needs_phase_and_both_outputs():
    z = np.eye(3)*(1+10j)
    z[0, 1] = z[1, 0] = 2j
    z[0, 2] = z[2, 0] = -2j
    s = np.zeros_like(z)
    s[1, 0] = .1
    for response in (.1, -.001, -.05, .1j):
        s[2, 0] = response
        assert rf.evaluate("balun", 1e9, z, s)[1]
    s[2, 0] = -.1
    t, reasons = rf.evaluate("balun", 1e9, z, s)
    assert not reasons and t["phase_difference_deg"] == 180


def test_line_modes_and_coupling():
    def uniform(z0):
        g = .2+.1j
        return z0*np.array([[1/np.tanh(g), 1/np.sinh(g)], [1/np.sinh(g), 1/np.tanh(g)]])
    even, odd = uniform(60), uniform(40)
    assert rf.line_impedance(odd) == pytest.approx(40)
    z = .5*np.block([[even+odd, even-odd], [even-odd, even+odd]])
    s = rf.matrices(z, np.eye(4))[1]
    values, issues = rf.evaluate("coupled_line", 1e9, z, s)
    assert not issues
    assert values["even"]["real_ohm"] == pytest.approx(60)
    assert values["odd"]["real_ohm"] == pytest.approx(40)
    s[2:, :2] = 0
    assert rf.evaluate("coupled_line", 1e9, z, s)[1]


def test_mom_ac_must_include_plate_shunt(tmp_path):
    circuit = tmp_path/"model.spice"
    circuit.write_text("C1 P_plate 0 2e-15\nC2 P_plate N_plate 1e-14\n")
    point = dict(real_1mhz_ohm=.1, imag_1mhz_ohm=-1/(math.tau*1e6*12e-15))
    checks = dict(rc=dict(coupling_ff=10.), sweep=dict(ports={"P-N": point}))
    assert rf.mom_response(checks, circuit)["status"] == "PASS"
    checks["rc"]["coupling_ff"] = 15
    assert rf.mom_response(checks, circuit)["status"] == "FAIL"


def test_reject_bad_em_inputs():
    for opts in (dict(kind="balun", target_nh=3), dict(kind="spiral", target_nh=3, outer_um=150),
                 dict(kind="spiral", target_nh=3, pdk=dev.SKY), dict(kind="spiral", em_grid_um=10)):
        assert device.functional(opts, None).status == "FAIL"


def test_spectrum_integrity_and_energy_gate(tmp_path):
    import json
    n = 101
    times = np.arange(n)*1e-13
    u = np.exp(-((np.arange(n)-20)/4)**2)
    freq = np.array([1e9, 2e9])
    cfg = dict(frequencies_hz=freq.tolist(), ports=[{"sign": 1}], steps=1000, mesh_um=[[1, 2]]*3)
    (tmp_path/"solver.json").write_text(json.dumps(dict(cells=8, drive=0, version="test")))
    (tmp_path/"solver.log").write_text("before the end-criteria")
    np.savetxt(tmp_path/"openEMS_stats.txt", [8, 1e-13, 1000, 1e-10])
    data = [freq]
    for k, values in (("u", u), ("i", u/50)):
        np.savetxt(tmp_path/f"port_{k}t_1", np.c_[times, values])
        v = rf._spectrum((times, values), freq, 1)*2e-13
        data.extend((v.real, v.imag))
    np.savetxt(tmp_path/"port.csv", np.column_stack(data), delimiter=",")
    columns, problems, _ = rf.read_drive(tmp_path, cfg, 0)
    assert columns.shape == (2, 2, 2, 1)
    assert problems == ["drive 1 did not reach energy criterion"]
    data[1] *= .99
    np.savetxt(tmp_path/"port.csv", np.column_stack(data), delimiter=",")
    with pytest.raises(ValueError, match="spectrum"):
        rf.read_drive(tmp_path, cfg, 0)


def test_touchstone_orientation_and_partial_gate(tmp_path, monkeypatch):
    # Reciprocal two-port with a deliberate small S12 vs S21 difference.
    s = np.array([[.1+.35j, .2j], [.201j, .1+.35j]])
    cfg = dict(kind="transformer", ports=[dict(name="P"), dict(name="S")],
               frequency_hz=1e9, frequencies_hz=[1e9], grid_um=2,
               end_criteria=1e-4, excitation_hz=400e9)

    def synthetic(path, cfg, j):
        c = np.stack([(np.eye(2)+s)[:, j], (np.eye(2)-s)[:, j]/50])
        return np.stack([c, c])[:, :, None, :], [], {}

    monkeypatch.setattr(rf, "read_drive", synthetic)
    files = {}
    report = rf.analyze(tmp_path, cfg, files)
    assert report["status"] == "PASS"
    tokens = np.loadtxt(files["touchstone"], comments=("!", "#"))
    assert tokens[4] == pytest.approx(.201)
    assert tokens[6] == pytest.approx(.2)
    s[1, 0] = .3j
    report = rf.analyze(tmp_path, cfg, {})
    assert report["status"] == "PARTIAL"
    assert any("reciprocity" in reason for reason in report["reasons"])


def test_named_benchmarks_are_isolated(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from mg.agent.envelope import Result
    import csv

    def call(tool, args, ctx, kind):
        assert tool == "device.functional" and args["benchmark"]
        assert args["kind"] == kind and args["pdk"] == dev.GF
        folder = ctx.run_dir/kind
        folder.mkdir()
        (folder/"functional.json").write_text("{}")
        return Result(tool=tool).set("PASS")

    def combine(root, pdk, *, em=False):
        assert pdk == dev.GF
        assert all((root/k/"functional.json").is_file() for k in dev.PLANAR)
        path = root/("em.spice" if em else "base.spice")
        path.write_text("* mock library for matrix dispatch")
        return path

    monkeypatch.setattr(device, "_call", call)
    monkeypatch.setattr(device, "ensure_pdk", lambda *args: True)
    monkeypatch.setattr("mg.planar_spice.combine", combine)
    r = device.functional(dict(kind="all"), SimpleNamespace(run_dir=tmp_path))
    assert {"spice", "spice_em"} <= r.artifacts.keys()
    assert r.status == "PASS" and r.metrics["passed"] == 9
    with (tmp_path/"matrix.csv").open() as f:
        assert [row["report"] for row in csv.DictReader(f)] == [k+"/functional.json" for k in dev.PLANAR]
    assert device.functional(dict(kind="all", width_um=2), None).status == "FAIL"
    assert device.functional(dict(kind="balun", benchmark=True, turns=4), None).status == "FAIL"
    assert device.functional(dict(kind="balun", receiver="coaxial"), None).status == "FAIL"


@pytest.mark.parametrize("pdk", list(dev.NATIVE))
def test_benchmark_settings_are_legal(pdk):
    from mg import inductor_em, inductor
    for kind in dev.PLANAR:
        preset = planar_em.benchmark(kind, pdk)
        args = {k: v for k, v in preset.items()
                if not k.startswith("em_") and k not in ("frequency_ghz", "receiver")}
        if "target_nh" in args:
            args["outer_um"] = inductor.dimensions(args)["outer_um"]
            del args["target_nh"]
        spec = dev.spec_for(dict(args, pdk=pdk, kind=kind))
        if kind != "mom_cap":
            spec["frequency_ghz"] = preset["frequency_ghz"]
            inductor_em.settings(preset, spec)


def test_sustained_decay_must_include_both_final_samples():
    history = np.array([[1., 100, 70, 1], [2., 500, 70, .1], [3., 800, 70, .01],
                        [4., 925, 70, .00001]])
    assert rf.sustained_decay(history, 1000) == .01
    history[2, 3] = .000001
    assert rf.sustained_decay(history, 1000) == .00001
    with pytest.raises(ValueError):
        rf.sustained_decay(history, 1500)
    with pytest.raises(ValueError):
        rf.sustained_decay(history[:3], 1000)
    history[2, 3] = float("nan")
    with pytest.raises(ValueError):
        rf.sustained_decay(history, 1000)


@pytest.mark.parametrize("pdk,pulse", [(dev.GF, "offset"), (dev.CMOS, "baseband")])
def test_spiral_benchmark_uses_validated_window(pdk, pulse):
    preset = planar_em.benchmark("spiral", pdk)
    assert preset["em_fixed_window"] and preset["em_steps"] == 48000
    assert preset["em_end_db"] == -36 and preset["em_pulse"] == pulse
    assert preset["frequency_ghz"] == 1 and preset["turns"] == 4
    assert ("target_nh" in preset) == (pdk == dev.GF)
