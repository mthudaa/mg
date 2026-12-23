"""PEX netlists give device geometry in real units, never through `.option scale`.

ngspice applies that option correctly to MOS W and L only. It misreads the
junction areas Magic writes with it, and ignores it for subcircuit passives.
"""

import re
import shutil
from pathlib import Path

import pytest

from mg import checks, config, pdk_profile

READY = pdk_profile.load("gf180mcuD").installed() and config.resolve_magic().ok


def _geometry(path):
    """Every device as (model, sorted parameters), without node names."""
    rows = []
    for line in Path(path).read_text().splitlines():
        if line.startswith(("X", "D")):
            words = line.split()
            model = next(w for w in reversed(words) if "=" not in w)
            rows.append((model, tuple(sorted(w for w in words if "=" in w))))
    return sorted(rows)


def test_scale_option_is_recognised():
    assert checks.has_scale_option("* x\n.option scale=5n\n")
    assert checks.has_scale_option(".options reltol=1e-4 SCALE = 1u\n")
    assert not checks.has_scale_option(".option gmin=1e-15\n* .option scale=5n\n")
    assert not checks.has_scale_option("X0 a b scale_cell\n")
    assert checks.has_scale_option(" .OPT reltol=1e-4\n * note\n  +SCALE = 1u")
    assert checks.has_scale_option(".options\n+ scale\n+ = 1u")
    for comment in ("$", ";", "//"):
        assert not checks.has_scale_option(f".option gmin=1e-12 {comment} scale=1u")
    assert not checks.has_scale_option('.opt title="a scale=1u" xscale=1u')
    assert not checks.has_scale_option(".opt reltol=1e-4\nX1 a b cell\n+ scale=1u")


@pytest.fixture(scope="module")
def layout(tmp_path_factory):
    if not READY:
        pytest.skip("gf180mcuD and Magic required")
    import klayout.db as db

    # One NMOS of W 2 um, L 1 um on the GF180 layers, with its body tie.
    out = tmp_path_factory.mktemp("pex") / "one.gds"
    ly = db.Layout()
    ly.dbu = 0.001
    top = ly.create_cell("one")

    def box(layer, x0, y0, x1, y1):
        top.shapes(ly.layer(*layer)).insert(db.Box(x0, y0, x1, y1))

    box((22, 0), 0, 0, 2200, 2000)
    box((32, 0), -200, -200, 2400, 2200)
    box((30, 0), 600, -300, 1600, 2300)
    ly.write(str(out))
    return out


@pytest.mark.parametrize("mode", [1, 2, 3])
def test_extraction_writes_real_junction_units(layout, tmp_path, mode):
    gds = tmp_path / layout.name
    shutil.copy(layout, gds)
    with pdk_profile.load("gf180mcuD").env():
        result = checks.run_pex(str(gds), mode=mode, workdir=str(tmp_path))
    assert result["status"] == "PASS", result["log"]
    text = Path(result["pex_path"]).read_text()
    assert not checks.has_scale_option(text)
    ((model, params),) = _geometry(result["pex_path"])
    values = {k: checks._spice_value(v) for k, v in (p.split("=") for p in params)}
    assert model == "nfet_03v3"
    assert values["w"] == pytest.approx(2e-6) and values["l"] == pytest.approx(1e-6)
    assert values["ad"] == pytest.approx(1.2e-12) and values["as"] == pytest.approx(1.2e-12)
    assert values["pd"] == pytest.approx(5.2e-6)


def test_scaled_extraction_is_rejected(layout, tmp_path, monkeypatch):
    script = tmp_path / "scaled.sh"
    text = Path(checks.IIC_PEX).read_text()
    assert re.search(r'echo "ext2spice scale off"', text)
    script.write_text(text.replace('echo "ext2spice scale off"', ":"))
    monkeypatch.setattr(checks, "IIC_PEX", str(script))
    gds = tmp_path / layout.name
    shutil.copy(layout, gds)
    with pdk_profile.load("gf180mcuD").env():
        result = checks.run_pex(str(gds), mode=2, workdir=str(tmp_path))
    assert result["status"] == "FAIL" and result["pex_path"] is None
    assert ".option scale" in result["log"]
