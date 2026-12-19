"""Evidence gates for standalone native and metal-only device sweeps."""
import json
import shutil
from types import SimpleNamespace

import numpy as np
import pytest

from mg import device_characterization as char
from mg import device_generator as dev
from mg import planar_pex
from mg.agent import registry
from mg.agent.handlers import device
from mg.pdk_profile import by_name
from mg.pex import extraction_inventory
from mg.pex_evidence import inspect_pex


def test_registry_and_matrix_inputs():
    tool = registry.get("device.characterize")
    assert registry.load_handler(tool) is device.characterize
    assert "device_characterize" in {t["name"] for t in registry.mcp_tools()}
    assert device.characterize(dict(kind="all", width_um=2), None).status == "FAIL"
    assert device.characterize(dict(kind="diode_n", name="MG_Post"), None).status == "FAIL"
    assert device.characterize(dict(kind="diode_n", name="../unsafe"), None).status == "FAIL"


def test_diode_geometry_and_zero_caps():
    spec = dev.spec_for(dict(kind="diode_p", pdk=dev.SKY))
    pins = ["A", "K", "SUB"]
    rows = [f"X0 A.t0 K {spec['model']} perim=6e6 area=2e12".split(),
            "R1 A A.t0 0.1".split(), "C2 A.t0 K 1.2f".split(), "C3 K VSUBS 0".split()]
    text, rc = char.native_rc(spec, pins, pins, rows)
    assert "perim=6 area=2" in text and "C3" not in text
    assert rc["total_c_ff"] == pytest.approx(1.2)
    assert rc["skipped_zero_caps"] == 1
    with pytest.raises(ValueError, match="units"):
        char.native_rc(spec, pins, pins, rows)


@pytest.mark.parametrize("problem", ["port", "device", "negative", "short", "no_r", "no_c", "zero_c"])
def test_reject_incomplete_native_rc(problem):
    spec = dev.spec_for(dict(kind="diode_n"))
    pins = ["A", "K"]
    ports = pins[:]
    rows = [f"D0 A.t0 K {spec['model']} area=2p pj=6u".split(),
            "R1 A A.t0 1.2".split(), "C1 K A 0.25f".split()]
    if problem == "port":
        ports.append("SUB")
    elif problem == "device":
        rows[0][3] = "wrong"
    elif problem == "negative":
        rows[1][-1] = "-1"
    elif problem == "short":
        rows[2][1] = "A"
    elif problem == "zero_c":
        rows[2][-1] = "0"
    else:
        rows.pop(1 if problem == "no_r" else 2)
    with pytest.raises(ValueError):
        char.native_rc(spec, pins, ports, rows)


def test_m3_model_not_counted_as_wiring(tmp_path):
    path = tmp_path/"metal.spice"
    text = (".subckt cell P N\nR0 P N sky130_fd_pr__res_generic_m3 w=2 l=6\n"
            "C0 P N 0.44f\n.ends\n")
    path.write_text(text)
    assert not inspect_pex(path, "cell", 3)["valid"]
    assert not extraction_inventory(text)["has_interconnect_rc"]
    path.write_text(text.replace(".ends", "R1 P P.t0 .001\n.ends"))
    evidence = inspect_pex(path, "cell", 3)
    assert evidence["valid"] and evidence["devices"] == evidence["resistors"] == 1
    assert extraction_inventory(path.read_text())["resistors"] == 1


def test_planar_aliases_are_extracted():
    ext = 'port "A" 1\nport "B" 2\nnode "B" 10\nequiv "B" "A"\n'
    assert planar_pex.terminal_nets(ext) == [["A", "B"]]
    assert planar_pex.terminal_nets(ext.replace('equiv "B" "A"', 'node "A"')) == [["A"], ["B"]]
    for corrupt in (ext+'node "floating"', ext+'device mos', ext.replace('port "A"', 'port "P"')):
        with pytest.raises(ValueError):
            planar_pex.terminal_nets(corrupt)


@pytest.mark.parametrize("pdk,kind", [(dev.GF, "mom_cap"), (dev.SKY, "balun"),
                                      (dev.GF, "transmission_line")])
def test_planar_pex_sweep(tmp_path, pdk, kind):
    profile = by_name(pdk)
    if not profile.installed() or not shutil.which("ngspice"):
        pytest.skip("requires installed PDK and ngspice")
    spec = dev.spec_for(dict(pdk=pdk, kind=kind))
    files = {}
    interface, _ = dev.export(spec, dev.planar(spec), tmp_path, files)
    pins = [pin["name"] for pin in interface["pins"]]
    ports = [sorted(group)[0] for group in dev.planar_groups(kind)]
    rows = [["C0", *ports, "3f"], ["C1", ports[0], "VSUBS", "1f"], ["C2", ports[1], "VSUBS", "1f"]]
    network, rc = planar_pex.reduce_rc(spec, interface, profile, files["gds"], ports, rows)
    assert rc["total_c_ff"] == pytest.approx(5)
    assert 0 <= rc["mesh_delta_pct"] <= 10
    files["network"] = tmp_path/"rc.spice"
    files["network"].write_text(network)
    sweep = planar_pex.sweep(spec, pins, tmp_path, files)
    assert sweep["points"] == 31
    if kind == "transmission_line":
        expected = (spec["length_um"]/spec["width_um"]-2)*rc["sheet_and_cut_ohm"]["Metal5"]
        assert rc["branch_ohm"]["IN-OUT"] == pytest.approx(expected, rel=.03)
    if kind == "mom_cap":
        assert "singular matrix" not in files["log"].read_text().lower()
        c = -1/(2*np.pi*1e6*sweep["ports"]["P-N"]["imag_1mhz_ohm"])
        assert c*1e15 == pytest.approx(4, rel=1e-3)
        # With 3 fF mutual and 1 fF to ground, 3/4 of the current returns via N.
        esr = rc["branch_ohm"]["P-P_plate"] + (.75**2)*rc["branch_ohm"]["N-N_plate"]
        assert sweep["ports"]["P-N"]["real_1mhz_ohm"] == pytest.approx(esr, rel=1e-5)
    with pytest.raises(ValueError, match="merged"):
        planar_pex.reduce_rc(spec, interface, profile, files["gds"], ports[:1], rows)


def test_provenance_is_mandatory(monkeypatch, tmp_path):
    spec = dev.spec_for(dict(kind="diode_n"))
    gds = tmp_path / "source.gds"
    gds.write_bytes(b"new")
    (tmp_path / "pex_provenance.json").write_text(json.dumps(
        dict(cell=spec["cell"], mode="full-RC", gds_sha256="stale")))
    monkeypatch.setattr(char, "run_pex", lambda *a, **kw: dict(log="", pex_path="wrong.spice"))
    from contextlib import nullcontext
    with pytest.raises(ValueError, match="provenance"):
        char.extract(spec, SimpleNamespace(env=nullcontext), gds, tmp_path, {})


def test_no_flat_or_truncated_sweep(monkeypatch, tmp_path):
    spec = dev.spec_for(dict(kind="diode_n"))
    reference = tmp_path / "reference.spice"
    reference.write_text(dev.reference(spec, ["A", "K"]))
    profile = SimpleNamespace(name=dev.GF, design_file=lambda: "d", model_file=lambda: "m")

    def fake_sim(wd, lines, files, p):
        data = np.column_stack((np.linspace(0, .7, 21), np.ones((21, 2))))
        np.savetxt(wd/"points", data[:n])

    monkeypatch.setattr(char, "simulate", fake_sim)
    for n in (20, 21):
        with pytest.raises(ValueError):
            char.native_sweep(spec, ["A", "K"], ["A", "K"], profile, reference,
                              tmp_path, {"network": reference})


def test_pex_preserves_magic_terminal_evidence(tmp_path):
    from mg import config
    from mg.composition import digest
    profile = by_name(dev.GF)
    if not profile.installed() or not config.resolve_magic().ok:
        pytest.skip("requires local GF180MCU-D and Magic")
    spec = dev.spec_for(dict(kind="spiral"))
    files = {}
    dev.export(spec, dev.planar(spec), tmp_path, files)
    wd = tmp_path/"characterization"
    wd.mkdir()
    lvs = planar_pex.compare(spec, profile, files["gds"], wd, files)
    assert lvs["layout"] == [["N", "P"]]
    before = digest(files["magic_ext"])
    ports, rows = char.extract(spec, profile, files["gds"], wd, files)
    assert digest(files["magic_ext"]) == before
    assert len(ports) == 1 and rows[0][0].startswith("C")


def test_matrix_reports_failures_and_continues(tmp_path, monkeypatch):
    import csv
    from mg.agent.envelope import Result

    def call(tool, args, ctx, kind):
        folder = ctx.run_dir/kind
        folder.mkdir()
        if kind == "diode_n":
            return Result(tool=tool).set("FAIL", "failed extraction")
        (folder/"characterization.json").write_text("{}")
        return Result(tool=tool).set("PASS", "screened")

    monkeypatch.setattr(device, "_call", call)
    monkeypatch.setattr(device, "ensure_pdk", lambda *args: True)
    result = device.characterize(dict(kind="all"), SimpleNamespace(run_dir=tmp_path))
    assert result.status == "FAIL"
    with (tmp_path/"matrix.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len(dev.NATIVE[dev.GF])+len(dev.PLANAR)
    assert result.metrics["passed"] == len(rows)-1
    assert next(row for row in rows if row["kind"] == "diode_n")["status"] == "FAIL"
    assert rows[-1]["sha256"]
