"""Reusable planar models, terminal conventions and ngspice reference checks."""
import json
import shutil

import numpy as np
import pytest

from mg import device_generator as dev
from mg import planar_spice as ps
from mg.agent.handlers import device
from mg.composition import digest
from mg.pdk_profile import by_name


def test_refuse_geometry_for_library():
    assert device.generate(dict(kind="all-planar", turns=2), None).status == "FAIL"


@pytest.mark.parametrize("pdk", list(dev.NATIVE))
@pytest.mark.parametrize("kind", dev.PLANAR)
def test_geometry_view_and_pin_order(tmp_path, pdk, kind):
    profile = by_name(pdk)
    if not profile.installed() or not shutil.which("ngspice"):
        pytest.skip("requires the installed stack and ngspice")
    spec = dev.spec_for(dict(kind=kind, name="test_model", pdk=pdk))
    _, _, pins = dev.planar(spec)
    rc = "C1 P 0 2f\nC2 N 0 2f\nC3 P N 10f" if kind == "mom_cap" else "\n".join(
        f"R{idx} {a} {b} 3" for idx, (a, b) in enumerate(ps.branches(kind)))
    if kind.endswith("line"):
        rc += "\nC1 "+ps.branches(kind)[0][0]+" GND 2f"
    body = ps.geometry_model(spec, profile, rc)
    files = {}
    result = ps.write_and_check(tmp_path, files, spec, list(pins), body, 1e6)
    expected = ["GND_REF" if p == "GND" else p for p in pins] + (["SUB"] if kind == "mom_cap" else [])
    assert result["status"] == "PASS" and result["pins"] == expected
    lines = files["spice"].read_text().splitlines()
    assert lines[2].split() == [".subckt", "test_model", *expected]
    assert lines[-1] == ".ends test_model"
    assert files["spice_bench"].name == "check.cir"
    assert len(list(files["spice"].parent.glob("*.spice"))) == 1
    if kind == "balun":
        assert any(line.startswith("K0_1 Lw0 Lw1 -") for line in lines)
        assert any(line.startswith("K0_2 Lw0 Lw2 0.") for line in lines)
    if kind == "mom_cap":
        assert "C1 P SUB 2f" in lines
    if kind == "coupled_line":
        assert any(line.startswith("K") for line in lines)


def test_fit_rejects_invalid_networks():
    with pytest.raises(ValueError, match="non-passive"):
        ps.em_model("transformer", np.array([[1+1j, 2j], [2j, 1+1j]]), 1e9)
    with pytest.raises(ValueError, match="shunt"):
        ps.em_model("transmission_line", np.array([[1+1j, .5j], [.5j, 1+1j]]), 1e9)
    with pytest.raises(ValueError, match="missing winding"):
        ps.geometry_model(dict(kind="spiral"), None, "C0 P N .2f")


@pytest.mark.parametrize("kind", [k for k in dev.PLANAR if k != "mom_cap"])
def test_em_fit_roundtrip(tmp_path, kind):
    if not shutil.which("ngspice"):
        pytest.skip("requires ngspice")
    spec = dev.spec_for(dict(kind=kind))
    spec["frequency_ghz"] = 1
    _, _, pins = dev.planar(spec)
    interface = dict(pins=[dict(name=p) for p in pins])
    if kind.endswith("line"):
        def pi(x, c):
            y = 1/(2+1j*x)
            return np.linalg.inv([[y+1j*c, -y], [-y, y+1j*c]])
        z = pi(1, .001)
        if kind == "coupled_line":
            odd = pi(.5, .002)
            z = .5*np.block([[z+odd, z-odd], [z-odd, z+odd]])
    else:
        n = 2 if kind == "loop_antenna" else len(ps.branches(kind))
        z = np.eye(n)*(2+10j) + 1j*np.ones((n, n))
    data = [1e9, 1, 0, 0, 0] + [v for a in z.flat for v in (a.real, a.imag)]
    files = {"impedance": tmp_path/"z.csv"}
    np.savetxt(files["impedance"], [data], delimiter=",", header="fixture")
    result = ps.export_em(spec, interface, tmp_path, files)
    assert result["max_abs_s_error"] < 1e-7
    assert result["subckt"] == "mg_"+kind+"_em"
    if kind == "loop_antenna":
        assert result["pins"] == ["P", "N", "RP", "RN"]
    spec["frequency_ghz"] = 2
    with pytest.raises(ValueError, match="operating point"):
        ps.export_em(spec, interface, tmp_path, files)


def test_library_integrity(tmp_path):
    for kind in dev.PLANAR:
        name = "mg_"+kind
        folder = tmp_path/kind
        model = folder/"views"/"spice"/(name+".spice")
        model.parent.mkdir(parents=True)
        model.write_text(f".subckt {name} P N\nR1 P N 10\n.ends {name}\n")
        manifest = dict(status="PASS", pdk=dev.GF, pdk_version="v1", spec=dict(kind=kind),
                        checks=dict(simulation=dict(status="PASS", subckt=name, example="X1 P N "+name)),
                        hashes=dict(spice=digest(model), gds="gds"+kind))
        if kind != "mom_cap":
            fitted = folder/"views"/"spice_em"/(name+"_em.spice")
            fitted.parent.mkdir()
            fitted.write_text(model.read_text().replace(name, name+"_em"))
            fit = dict(status="PASS", subckt=name+"_em", example="X1 P N "+name+"_em")
            rf = dict(status="PASS", pdk_version="v1", spec=dict(kind=kind, pdk=dev.GF),
                      hashes=dict(spice_em=digest(fitted)), gds_sha256="gds"+kind,
                      functional=dict(status="PASS", spice_model=fit))
            (folder/"functional.json").write_text(json.dumps(rf))
        (folder/"device.json").write_text(json.dumps(manifest))
    combined = ps.combine(tmp_path, dev.GF)
    assert combined.read_text().count(".subckt") == len(dev.PLANAR)
    with pytest.raises(ValueError):
        ps.combine(tmp_path, dev.SKY)
    assert ps.combine(tmp_path, dev.GF, em=True).read_text().count(".subckt") == len(dev.PLANAR)-1
    rf["gds_sha256"] = "changed"
    (folder/"functional.json").write_text(json.dumps(rf))
    with pytest.raises(ValueError, match="EM measurement"):
        ps.combine(tmp_path, dev.GF, em=True)
    model.write_text("wrong\n")
    with pytest.raises(ValueError):
        ps.combine(tmp_path, dev.GF)


def test_fit_rejects_singular_port_matrix():
    with pytest.raises(ValueError, match="singular"):
        ps.em_model("transmission_line", np.ones((2, 2)), 1e9)


def test_reject_large_s_error(tmp_path):
    if not shutil.which("ngspice"):
        pytest.skip("requires ngspice")
    with pytest.raises(ValueError, match="exceeds"):
        ps.write_and_check(tmp_path, {}, dev.spec_for(dict(kind="spiral")), ["P", "N"],
                           ["R1 P N 50"], 1e9, reference=np.ones((1, 1)))


@pytest.mark.parametrize("kind", ["transmission_line", "coupled_line"])
def test_line_return_is_a_real_port(kind, tmp_path):
    if not shutil.which("ngspice"):
        pytest.skip("requires ngspice")
    from mg.device_characterization import simulate
    spec = dev.spec_for(dict(kind=kind))
    _, _, pins = dev.planar(spec)
    pairs = ps.branches(kind)
    body = [f"R{i} {a} {b} 1" for i, (a, b) in enumerate(pairs)] + [f"C0 {pairs[0][0]} GND 1p"]
    files = {}
    view = ps.write_and_check(tmp_path, files, spec, list(pins), body, 1e8)
    assert view["pins"][0] == "GND_REF"
    extra = " 0 0" if len(pairs) == 2 else ""
    # ngspice otherwise silently ties the subcircuit return to global 0.
    simulate(tmp_path, ["* Drive only the return", f'.include "{files["spice"]}"',
                        "Vref ret 0 DC 0 AC 1", f'X1 ret a b{extra} {view["subckt"]}',
                        "Rload b 0 50", ".control", "ac lin 1 1e9 1e9",
                        "wrdata return.dat mag(v(b))"], {})
    assert np.loadtxt(tmp_path/"return.dat")[-1] > .1
