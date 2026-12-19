"""LVS comparison defaults are explicit, symmetric and evidence-backed."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import magic_compat as compat


@pytest.fixture
def cfg(tmp_path):
    tech = tmp_path / "native.tech"
    tech.write_text(
        "device msubcircuit pnp_05p00x05p00 pnp *pdiff pwell,space/w error a1>24.0 a1<26.0\n"
        "device msubcircuit npn_05p00x05p00 npn *ndiff dnwell space/w error a1>24.0 a1<26.0\n")
    models = tmp_path / "active.ngspice"
    models.write_text(
        ".subckt pnp_05p00x05p00 c b e par=1 dtemp=0\n.ends\n"
        ".SUBCKT npn_05p00x05p00 c b e s PARAMS: PAR = 1\n+ DTEMP = 0\n.ends\n")
    return SimpleNamespace(pdk="gf180mcuD", path=tmp_path,
                           magic_techfile=tech, ngspice_models=models)


@pytest.mark.parametrize("model,pins", [("pnp_05p00x05p00", "c b e"),
                                       ("npn_05p00x05p00", "c b e s")])
def test_missing_bjt_lvs_defaults_are_completed_without_changing_pins(cfg, model, pins):
    source = f".subckt top c b e s\nX1 {pins} {model}\n.ends\n"
    fixed, report = compat.complete_bjt_lvs_defaults(source, cfg=cfg)
    assert f"X1 {pins} {model} par=1 dtemp=0" in fixed
    assert report["count"] == 2 and report["checked_count"] == 1
    assert report["instances"][0]["added"] == {"par": "1", "dtemp": "0"}
    assert report["evidence"]["models_sha256"] == hashlib.sha256(cfg.ngspice_models.read_bytes()).hexdigest()
    again, second = compat.complete_bjt_lvs_defaults(fixed, cfg=cfg)
    assert again == fixed and second["count"] == 0


@pytest.mark.parametrize("tail", ["PAR = 2 DTEMP = 7", "par={copies} dtemp={delta}",
                                  "PARAMS: par=1\n+ dtemp=0 $ unchanged"])
def test_explicit_bjt_properties_are_never_overwritten(cfg, tail):
    source = f"X1 c b e pnp_05p00x05p00 {tail}\n"
    fixed, report = compat.complete_bjt_lvs_defaults(source, cfg=cfg)
    assert fixed == source and report["count"] == 0


def test_completion_handles_order_markers_and_leaves_wrappers_and_unknowns(cfg):
    raw = (".subckt pnp_05p00x05p00_0 E C B\nX0 E B C pnp_05p00x05p00\n.ends\n"
           ".subckt top E C B\nXwrap E C B pnp_05p00x05p00_0\n"
           "Xother a b c unrelated_pnp\n.ends\n")
    mappings, _ = compat.supported_bjt_mappings(cfg)
    canonical, _ = compat.normalize_bjt_order(raw, mappings)
    fixed, report = compat.complete_bjt_lvs_defaults(canonical, cfg=cfg)
    assert "X0 C B E pnp_05p00x05p00 par=1 dtemp=0" in fixed
    assert "Xwrap E C B pnp_05p00x05p00_0\n" in fixed
    assert "Xother a b c unrelated_pnp\n" in fixed
    assert report["checked_count"] == 1
    again, _ = compat.complete_bjt_lvs_defaults(fixed, cfg=cfg)
    assert again == fixed


@pytest.mark.parametrize("header", [
    ".subckt pnp_05p00x05p00 c b e",  # no evidence of semantic defaults
    ".subckt pnp_05p00x05p00 c b e par=2 dtemp=0",
    ".subckt pnp_05p00x05p00 c b e par=1 dtemp=7",
    ".subckt pnp_05p00x05p00 c b e par={copies} dtemp=0",
    ".subckt pnp_05p00x05p00 c b e par=1 dtemp=0\n.ends\n"
    ".subckt pnp_05p00x05p00 c b e par=2 dtemp=0",
])
def test_unqualified_or_conflicting_defaults_are_rejected(cfg, header):
    cfg.ngspice_models.write_text(header + "\n.ends\n")
    with pytest.raises(ValueError, match=r"(?i)BJT.*default"):
        compat.complete_bjt_lvs_defaults("X1 c b e pnp_05p00x05p00\n", cfg=cfg)


def test_lvs_copies_complete_both_sides_and_preserve_all_original_bytes(cfg, tmp_path):
    layout, schematic = tmp_path / "extracted.spice", tmp_path / "source.spice"
    raw = b".subckt top c b e\r\nX0 c b e pnp_05p00x05p00\r\n.ends\r\n"
    source = b".subckt top c b e\nXQ1 c b e pnp_05p00x05p00 par=2\n.ends\n"
    layout.write_bytes(raw)
    schematic.write_bytes(source)
    record = compat.prepare_bjt_lvs_comparison(layout, schematic, workdir=tmp_path / "compare", cfg=cfg)
    assert layout.read_bytes() == raw and schematic.read_bytes() == source
    assert record["source_layout_sha256"] == hashlib.sha256(raw).hexdigest()
    assert record["source_schematic_sha256"] == hashlib.sha256(source).hexdigest()
    actual = Path(record["layout_path"])
    expected = Path(record["schematic_path"])
    assert "par=1 dtemp=0" in actual.read_text()
    assert "par=2 dtemp=0" in expected.read_text()
    assert record["layout_sha256"] == hashlib.sha256(actual.read_bytes()).hexdigest()
    assert record["schematic_sha256"] == hashlib.sha256(expected.read_bytes()).hexdigest()
    assert json.loads(Path(record["manifest"]).read_text())["count"] == 3


@pytest.mark.parametrize("tail,match", [("", True), ("par=1 dtemp=0", True),
                                       ("par=2 dtemp=0", False), ("par=1 dtemp=7", False)])
def test_run_lvs_compares_completed_copies_and_keeps_property_failure(cfg, tmp_path, monkeypatch, tail, match):
    from mg import checks
    gds = tmp_path / "top.gds"
    gds.write_bytes(b"synthetic tool boundary")
    extracted = tmp_path / "extracted.spice"
    raw = ".subckt top c b e\nX0 c b e pnp_05p00x05p00\n.ends\n"
    extracted.write_text(raw)
    setup = tmp_path / "libs.tech/netgen/gf180mcuD_setup.tcl"
    setup.parent.mkdir(parents=True)
    setup.write_text("permute default\n")
    monkeypatch.setenv("PDK", "gf180mcuD")
    monkeypatch.setenv("PDKPATH", str(tmp_path))
    monkeypatch.setattr(checks, "_check_env", lambda: None)
    monkeypatch.setattr(checks._config, "pdk_config", lambda: cfg)
    monkeypatch.setattr(checks._config, "netgen_bin", lambda: "synthetic-netgen")
    monkeypatch.setattr(checks, "extract_layout_netlist", lambda *a, **kw: {
        "success": True, "netlist_path": str(extracted), "raw_ports": ["c", "b", "e"],
        "bjt_normalization": {"count": 0}, "pnp_normalization": {"count": 0}})
    calls = []

    def netgen(tool, argv, **kwargs):
        calls.append(argv)
        report = Path(argv[-1])
        report.write_text("Final result: Circuits match uniquely.\n" +
                          ("" if match else "Property errors were found.\n"))
        return {"status": "PASS", "output": "synthetic netgen report", "tool": tool}

    monkeypatch.setattr(checks, "run_tool", netgen)
    source = f".subckt top c b e\nXQ1 c b e pnp_05p00x05p00 {tail}\n.ends\n"
    schematic = tmp_path / "original.spice"
    original_bytes = source.replace("\n", "\r\n").encode()
    schematic.write_bytes(original_bytes)
    result = checks.run_lvs(gds, netlist_path=schematic, cell_name="top", workdir=tmp_path / "lvs")
    assert result["match"] == match
    assert result["status"] == ("PASS" if match else "FAIL")
    proof = result["bjt_lvs_defaults"]
    assert "par=1 dtemp=0" in Path(proof["layout_path"]).read_text()
    expected = Path(proof["schematic_path"]).read_text()
    assert (tail or "par=1 dtemp=0") in expected
    assert "par=" in expected and "dtemp=" in expected
    assert calls[0][3] == proof["layout_path"] + " top"
    assert calls[0][4] == proof["schematic_path"] + " top"
    assert Path(proof["source_schematic_path"]).read_text() == source
    assert schematic.read_bytes() == original_bytes
    assert extracted.read_text() == raw


def test_output_bundle_archives_both_lvs_defaults_copies_and_evidence(cfg, tmp_path):
    from mg.outputs import OutputSet, _record_verification_artifacts
    layout, schematic = tmp_path / "layout.spice", tmp_path / "schematic.spice"
    for path in (layout, schematic):
        path.write_text("X1 c b e pnp_05p00x05p00\n")
    record = compat.prepare_bjt_lvs_comparison(layout, schematic, workdir=tmp_path / "compare", cfg=cfg)
    out = OutputSet("top", str(tmp_path / "views"))
    _record_verification_artifacts({"lvs": {"bjt_lvs_defaults": record}}, out)
    for suffix in ("source_layout", "source_schematic", "layout", "schematic", "manifest"):
        assert Path(out.files["lvs_bjt_defaults_" + suffix]).is_file()


from mg import pdk_profile


@pytest.mark.parametrize("model", pdk_profile.load("gf180mcuD").models("bjt"))
def test_installed_bjt_headers_qualify_native_single_cell_defaults(model):
    profile = pdk_profile.load("gf180mcuD")
    if not profile.installed():
        pytest.skip("installed GF180 model declarations required")
    root = profile.path()
    cfg = SimpleNamespace(pdk=profile.name, path=root,
                          magic_techfile=root / "libs.tech/magic/gf180mcuD.tech",
                          ngspice_models=profile.model_file())
    pins = " ".join(profile.device(model).terminals)
    fixed, report = compat.complete_bjt_lvs_defaults(f"X1 {pins} {model}\n", cfg=cfg)
    assert f"X1 {pins} {model} par=1 dtemp=0" in fixed
    assert report["count"] == 2
