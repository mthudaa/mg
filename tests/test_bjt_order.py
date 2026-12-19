"""BJT terminal contracts and extraction adapters; no EDA tools are invoked."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import magic_compat as compat, pdk_profile


PNPS = ("pnp_10p00x00p42", "pnp_05p00x00p42", "pnp_10p00x10p00", "pnp_05p00x05p00")
NPNS = ("npn_10p00x10p00", "npn_05p00x05p00", "npn_00p54x16p00",
        "npn_00p54x08p00", "npn_00p54x04p00", "npn_00p54x02p00")


@pytest.mark.parametrize("model", PNPS + NPNS)
@pytest.mark.parametrize("prefix,uppercase", [("XQ1", False), ("xq1", True), ("X1", False)])
def test_bjt_only_source_infers_gf180_and_binds_profile_pins(model, prefix, uppercase, monkeypatch):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    # No MOS or includes may supply the family accidentally; even a different
    # environment default must yield the model's GF180 profile.
    monkeypatch.setenv("PDK", "sky130A")
    pins = "vss base emitter" if model in PNPS else "collector base emitter vss"
    ports = "vdd vss base emitter" if model in PNPS else "vdd vss collector base emitter"
    name = model.upper() if uppercase else model
    raw = f".subckt only_bjt {ports}\n{prefix} {pins} {name} par=1 dtemp=3\n.ends\n"
    parsed = parse_netlist_with_pdk(raw)
    assert parsed["metadata"]["pdk"] == "gf180"
    profile = pdk_profile.for_netlist(raw)
    assert profile.name == "gf180mcuD"
    ctx = build_design_context(parsed)
    assert ctx.profile.name == "gf180mcuD"
    assert ctx.devices[prefix].kind == "bjt"
    assert ctx.devices[prefix].terminals == dict(zip(profile.device(model).terminals, pins.split()))
    assert ctx.devices[prefix].params["par"] == "1"
    assert ctx.devices[prefix].params["dtemp"] == "3"
    with pytest.raises(pdk_profile.ProfileError, match="gf180"):
        pdk_profile.for_netlist(raw, "sky130A")


@pytest.mark.parametrize("model", ["pnp_not_approved", "npn_99p99x99p99"])
def test_bjt_prefix_alone_does_not_establish_an_approved_pdk(model):
    raw = f".subckt top c b e\nXQ1 c b e {model}\n.ends\n"
    with pytest.raises(pdk_profile.ProfileError, match="could not tell"):
        pdk_profile.for_netlist(raw)


def test_foundry_bjt_models_require_x_subcircuit_prefix_for_layout():
    from mg.netlist_check import check_netlist
    raw = ".subckt top vss base emitter\nQ1 vss base emitter pnp_05p00x05p00 par=1\n.ends\n"
    profile = pdk_profile.for_netlist(raw)
    result = check_netlist(raw, profile)
    assert any(i["code"] == "BJT_NOT_SUBCKT" and "XQ1" in i["hint"] for i in result["issues"])


@pytest.fixture
def cfg(tmp_path):
    tech = tmp_path / "source.tech"
    tech.write_text("\n".join(
        f"device msubcircuit {m} pnp *pdiff pwell,space/w error a1>1 a1<101" for m in PNPS
    ) + "\n" + "\n".join(
        f"device msubcircuit {m} npn *ndiff dnwell space/w error a1>1 a1<101" for m in NPNS
    ) + "\n")
    models = tmp_path / "active.ngspice"
    models.write_text("\n".join(
        f".SUBCKT {m.upper()} c b\n+ e {'s ' if m in NPNS else ''}PARAMS: par = 1 dtemp=0\n.ends"
        for m in PNPS + NPNS
    ))
    return SimpleNamespace(pdk="gf180mcuD", path=tmp_path,
                           magic_techfile=tech, ngspice_models=models,
                           magicrc=tmp_path / "source.magicrc")


def mappings(cfg):
    return compat.supported_bjt_mappings(cfg)[0]


def test_all_ten_models_have_canonical_terminals_and_par():
    p = pdk_profile.load("gf180mcuD")
    assert set(p.models("bjt")) == set(PNPS + NPNS)
    for model in PNPS + NPNS:
        spec = p.device(model)
        assert spec.terminals == (("c", "b", "e") if model in PNPS else ("c", "b", "e", "s"))
        assert spec.substrate_terminals == (("c",) if model in PNPS else ("s",))
        assert spec.params == ("par", "dtemp")
        assert spec.layout and spec.fixed_cell


def test_declaration_evidence_checks_the_active_model_file(cfg):
    have, evidence = compat.supported_bjt_mappings(cfg)
    assert set(have) == set(PNPS + NPNS)
    assert evidence["models"] == str(cfg.ngspice_models)
    assert evidence["models_sha256"] == hashlib.sha256(cfg.ngspice_models.read_bytes()).hexdigest()
    assert have[NPNS[0]]["source_order"] == ["c", "b", "e", "s"]
    assert have[PNPS[0]]["source_order"] == ["e", "b", "c"]


@pytest.mark.parametrize("model", PNPS + NPNS)
def test_mapping_keeps_distinct_collector_base_emitter_substrate(cfg, model):
    raw_pins = "emitter base collector" if model in PNPS else "collector base emitter substrate"
    raw = f".subckt top collector base emitter substrate\nX1 {raw_pins} {model} par=2\n.ends\n"
    fixed, report = compat.normalize_bjt_order(raw, mappings(cfg))
    expected = "collector base emitter" + (" substrate" if model in NPNS else "")
    assert f"X1 {expected} {model} par=2" in fixed
    assert report["count"] == int(model in PNPS)
    assert report["checked_count"] == 1
    again, second = compat.normalize_bjt_order(fixed, mappings(cfg))
    assert again == fixed and second["count"] == 0


def test_continuations_case_parameters_and_unrelated_instances(cfg):
    raw = (".SUBCKT top C B E S\n"
           " xP eMiT\n+ bAsE cOlL PNP_05P00X05P00\n+ par = 2 dtemp=3 $ unchanged\n"
           "xN c b e s NPN_05P00X05P00 par=2\n"
           "X3 E B C unrelated_pnp\n.ends\n")
    fixed, report = compat.normalize_bjt_order(raw, mappings(cfg))
    assert " xP cOlL\n+ bAsE eMiT PNP_05P00X05P00\n+ par = 2 dtemp=3 $ unchanged" in fixed
    assert "xN c b e s NPN_05P00X05P00 par=2" in fixed
    assert "X3 E B C unrelated_pnp" in fixed
    assert report["count"] == 1 and report["checked_count"] == 2


@pytest.mark.parametrize("family,pins", [("pnp", "E B C"), ("npn", "C B E S")])
def test_probe_hierarchy_does_not_swap_wrapper_ports(cfg, family, pins):
    model = family + "_05p00x05p00"
    ports = "E C B" + (" S" if family == "npn" else "")
    raw = (f".subckt {model}_0 {ports}\nX0 {pins} {model}\n.ends\n"
           f".subckt {model} {ports}\nXwrapper {ports} {model}_0\n.ends\n")
    fixed, report = compat.normalize_bjt_order(raw, mappings(cfg))
    assert f".subckt {model}_0 {ports}" in fixed
    assert f"Xwrapper {ports} {model}_0" in fixed
    assert report["checked_count"] == 1


def test_explicit_wrapper_using_native_name_is_not_a_native_device(cfg):
    raw = (".subckt pnp_05p00x05p00 E C B\n"
           "Xinner E B C pnp_10p00x10p00\n.ends\n"
           ".subckt top E C B\nXwrap E C B pnp_05p00x05p00\n.ends\n")
    fixed, report = compat.normalize_bjt_order(raw, mappings(cfg))
    assert "Xwrap E C B pnp_05p00x05p00" in fixed
    assert "Xinner C B E pnp_10p00x10p00" in fixed
    assert report["checked_count"] == 1


@pytest.mark.parametrize("raw", [
    "X1 c b e npn_05p00x05p00\n",  # missing substrate
    "X1 e b c s pnp_05p00x05p00\n",  # extra terminal
    "X1 e b c pnp_unqualified\n",
    "Q1 e b c pnp_05p00x05p00\n",  # not native Magic X representation
])
def test_recognized_unsupported_extraction_fails(cfg, raw):
    with pytest.raises(ValueError, match="BJT"):
        compat.normalize_bjt_order(raw, mappings(cfg))


@pytest.mark.parametrize("change", ["model", "tech", "duplicate"])
def test_unqualified_declarations_cannot_silently_pass(cfg, tmp_path, change):
    if change == "model":
        cfg.ngspice_models.write_text(cfg.ngspice_models.read_text().replace("c b\n+ e s", "e b\n+ c s"))
    elif change == "tech":
        cfg.magic_techfile.write_text(cfg.magic_techfile.read_text().replace("*ndiff dnwell", "*ndiff nwell"))
    else:
        with cfg.ngspice_models.open("a") as f:
            f.write("\n.subckt npn_05p00x05p00 e b c s\n.ends\n")
    deck = tmp_path / "test.spice"
    deck.write_text("X1 c b e s npn_05p00x05p00\n")
    original = deck.read_bytes()
    with pytest.raises(ValueError, match="BJT"):
        compat.normalize_bjt_file(deck, cfg=cfg)
    assert deck.read_bytes() == original


@pytest.mark.parametrize("model,pins", [(PNPS[0], "e b c"), (NPNS[0], "c b e s")])
def test_file_evidence_is_preserved_for_swaps_and_identity(cfg, tmp_path, model, pins):
    deck = tmp_path / "chip.spice"
    original = f"* raw\r\nX1 {pins} {model} par=1\r\n".encode()
    deck.write_bytes(original)
    report = compat.normalize_bjt_file(deck, cfg=cfg)
    assert report["status"] == "PASS" and report["checked_count"] == 1
    assert Path(report["raw_path"]).read_bytes() == original
    assert report["raw_sha256"] == hashlib.sha256(original).hexdigest()
    assert report["normalized_sha256"] == hashlib.sha256(deck.read_bytes()).hexdigest()
    manifest = Path(report["manifest"])
    assert json.loads(manifest.read_text())["evidence"]["models_sha256"]
    raw_hash = report["raw_sha256"]
    second = compat.normalize_bjt_file(deck, cfg=cfg)
    assert second["raw_sha256"] == raw_hash
    assert second["manifest"] == str(manifest)


def test_global_legacy_pnp_marker_never_swaps_npn(cfg):
    raw = compat._MARKER + "\nX1 c b e s npn_05p00x05p00\n"
    fixed, report = compat.normalize_bjt_order(raw, mappings(cfg))
    assert fixed == raw and report["checked_count"] == 1


def test_appending_a_new_pnp_does_not_bypass_normalization(cfg):
    first, _ = compat.normalize_bjt_order("X1 e1 b1 c1 pnp_05p00x05p00\n", mappings(cfg))
    fixed, report = compat.normalize_bjt_order(first + "X2 e2 b2 c2 pnp_05p00x05p00\n", mappings(cfg))
    assert "X1 c1 b1 e1" in fixed and "X2 c2 b2 e2" in fixed
    assert report["count"] == 1


def test_outputs_archive_identity_bjt_evidence(cfg, tmp_path):
    from mg.outputs import OutputSet, _record_verification_artifacts
    deck = tmp_path / "chip.spice"
    deck.write_text("X1 c b e s npn_05p00x05p00\n")
    report = compat.normalize_bjt_file(deck, cfg=cfg)
    out = OutputSet("chip", str(tmp_path / "views"))
    _record_verification_artifacts({"pex": {"bjt_normalization": report}}, out)
    for suffix in ("raw_spice", "normalized_spice", "normalization_manifest"):
        assert Path(out.files["pex_" + suffix]).is_file()


@pytest.mark.parametrize("model", PNPS + NPNS)
def test_parser_binds_x_bjt_by_profile_terminal_order(model):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    profile = pdk_profile.load("gf180mcuD")
    pins = "collector base emitter" + (" substrate" if model in NPNS else "")
    raw = f".subckt top collector base emitter substrate\nXQ1 {pins} {model} par=1 dtemp=3\n.ends\n"
    parsed = parse_netlist_with_pdk(raw)
    ctx = build_design_context(parsed, profile=profile)
    assert ctx.devices["XQ1"].terminals == dict(zip(profile.device(model).terminals, pins.split()))


def test_xq_parameters_are_retained_for_layout_validation():
    from mg.spice_parser import parse_netlist_with_pdk
    raw = ".subckt top c b e s\nXQ1 c b e s npn_05p00x05p00 par=2 dtemp=7\n.ends\n"
    parsed = parse_netlist_with_pdk(raw)
    device = next(c for c in parsed["components"] if c.get("name") == "XQ1")
    assert device["parameters"]["par"] == "2"
    assert device["parameters"]["dtemp"] == "7"


@pytest.mark.parametrize("pins,params,reason", [
    ("c b e", "par=1", r"(?i)(npn|XQ1).*(4|four|terminal|substrate)"),
    ("c b e s", "par=2", r"(?i)(par|multiplic|fixed)"),
])
def test_parser_rejects_invalid_native_layout_contract(pins, params, reason):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    raw = f".subckt top c b e s\nXQ1 {pins} npn_05p00x05p00 {params}\n.ends\n"
    with pytest.raises(ValueError, match=reason):
        build_design_context(parse_netlist_with_pdk(raw), profile=pdk_profile.load("gf180mcuD"))


@pytest.mark.parametrize("params", ["par=1 dtemp=7", "PAR = 1.0 DTEMP = 7", "PARAMS: par=1e0\n+ dtemp=7"])
def test_xq_parameter_syntax_preserves_model_nodes_and_values(params):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    raw = f".subckt top c b e s\nXQ1 c b e s npn_05p00x05p00 {params}\n.ends\n"
    ctx = build_design_context(parse_netlist_with_pdk(raw), profile=pdk_profile.load("gf180mcuD"))
    dev = ctx.devices["XQ1"]
    assert dev.terminals == dict(zip(("c", "b", "e", "s"), ("c", "b", "e", "s")))
    assert float(dev.params["par"]) == 1 and dev.params["dtemp"] == "7"
    assert dev.multipliers == 1


@pytest.mark.parametrize("params", ["par=0", "par=2", "par=1.5", "par={copies}", "par=nan", "m=2", "nf=2"])
def test_fixed_bjt_rejects_nonunit_or_unresolved_multiplicity(params):
    from mg.spice_parser import parse_netlist_with_pdk, build_design_context
    raw = f".subckt top c b e s\nXQ1 c b e s npn_05p00x05p00 {params}\n.ends\n"
    with pytest.raises(ValueError, match=r"(?i)(par|multiplic|fixed)"):
        build_design_context(parse_netlist_with_pdk(raw), profile=pdk_profile.load("gf180mcuD"))


@pytest.mark.parametrize("model,pins", [("pnp_05p00x05p00", "vss b e"),
                                       ("npn_05p00x05p00", "c b e vss")])
def test_static_check_blocks_unsupported_bjt_scaling(model, pins):
    from mg.netlist_check import check_netlist
    raw = f".subckt top c b e vss\nXQ1 {pins} {model} PAR = 2 DTEMP = 7\n.ends\n"
    out = check_netlist(raw, pdk_profile.load("gf180mcuD"))
    errors = [i for i in out["issues"] if i["severity"] == "error"]
    assert any(i["code"] == "BJT_MULTIPLICITY" and "par" in i["message"].lower() for i in errors)
    assert not any(i["code"] == "UNKNOWN_MODEL" for i in errors)


def test_extraction_rejects_unqualified_bjt_without_running_eda(cfg, tmp_path, monkeypatch):
    from mg import checks
    cfg.ngspice_models.write_text("* no native declarations\n")
    gds = tmp_path / "chip.gds"
    gds.write_bytes(b"test boundary placeholder")
    monkeypatch.setattr(checks, "_check_env", lambda: None)
    monkeypatch.setattr(checks._config, "pdk_config", lambda: cfg)
    monkeypatch.setattr(checks._config, "magic_bin", lambda: "test-magic")

    def extract(*args, **kwargs):
        deck = Path(kwargs["workdir"]) / "chip_extracted.spice"
        deck.write_text(".subckt chip c b e s\nX1 c b e s npn_05p00x05p00\n.ends\n")
        return {"status": "PASS", "output": "synthetic extraction"}

    monkeypatch.setattr(checks, "run_tool", extract)
    result = checks.extract_layout_netlist(gds, cell_name="chip", workdir=tmp_path / "extract")
    assert result["status"] == "FAIL" and not result["success"]
    assert result["netlist_path"] is None
    assert "BJT" in result["message"]
    assert result["bjt_normalization"]["status"] == "FAIL"


def test_lvs_propagates_bjt_failure_without_netgen(tmp_path, monkeypatch):
    from mg import checks
    gds = tmp_path / "chip.gds"
    gds.write_bytes(b"test boundary placeholder")
    monkeypatch.setattr(checks, "_check_env", lambda: None)
    failure = {"status": "FAIL", "count": 0, "message": "BJT unknown terminal declaration"}
    monkeypatch.setattr(checks, "extract_layout_netlist", lambda *a, **kw: {
        "success": False, "status": "FAIL", "message": failure["message"],
        "bjt_normalization": failure, "pnp_normalization": failure,
    })
    monkeypatch.setattr(checks, "run_tool", lambda *a, **kw: pytest.fail("netgen must not run"))
    result = checks.run_lvs(gds, netlist_content=".subckt chip c b e s\n.ends\n", workdir=tmp_path)
    assert result["status"] == "FAIL" and not result["match"]
    assert result["bjt_normalization"] == failure


@pytest.mark.parametrize("qualified", [True, False])
def test_pex_qualifies_identity_and_rejects_unqualified_bjt(cfg, tmp_path, monkeypatch, qualified):
    from mg import checks
    if not qualified:
        cfg.ngspice_models.write_text("* no native declarations\n")
    gds = tmp_path / "chip.gds"
    gds.write_bytes(b"test boundary placeholder")
    monkeypatch.setattr(checks, "_check_env", lambda: None)
    monkeypatch.setattr(checks, "_check_script", lambda p: None)
    monkeypatch.setattr(checks._config, "pdk_config", lambda: cfg)
    monkeypatch.setattr(checks._config, "magic_bin", lambda: "test-magic")

    def extract(*args, **kwargs):
        (tmp_path / "chip.pex.spice").write_text(
            ".subckt chip c b e s\nX1 c b e s npn_05p00x05p00 par=1 dtemp=3\n.ends\n")
        return SimpleNamespace(returncode=0, stdout="synthetic extraction", stderr="")

    monkeypatch.setattr(checks.subprocess, "run", extract)
    result = checks.run_pex(gds, cell_name="chip", workdir=tmp_path)
    assert result["status"] == ("PASS" if qualified else "FAIL")
    assert bool(result["pex_path"]) == qualified
    assert result["pnp_normalization"] == result["bjt_normalization"]
    if qualified:
        record = result["bjt_normalization"]
        assert record["count"] == 0 and record["checked_count"] == 1
        assert record["delivered_sha256"] == hashlib.sha256(Path(result["pex_path"]).read_bytes()).hexdigest()
    else:
        assert "BJT" in result["log"]


@pytest.mark.parametrize("model", PNPS + NPNS)
def test_foundry_gds_has_canonical_physical_labels(model):
    """Read labels only; this does not construct a layout or launch EDA."""
    import gdstk
    from mg.fixed_cells import pdk_cell_gds
    profile = pdk_profile.load("gf180mcuD")
    if not profile.installed():
        pytest.skip("installed GF180 native GDS required")
    top = gdstk.read_gds(str(pdk_cell_gds(profile, model))).top_level()[0]
    labels = {label.text.lower() for label in top.get_labels()
              if (label.layer, label.texttype) == (34, 0)}
    assert set(profile.device(model).terminals) <= labels


@pytest.mark.parametrize("model", PNPS + NPNS)
def test_native_fixed_cells_expose_all_physical_terminals(model):
    """Geometry inspection only: import native GDS, never invoke extraction."""
    import gdstk
    from mg.fixed_cells import build_fixed_device, pdk_cell_gds
    profile = pdk_profile.load("gf180mcuD")
    if not profile.installed():
        pytest.skip("installed GF180 native GDS required")
    src = pdk_cell_gds(profile, model)
    native = gdstk.read_gds(str(src)).top_level()[0]
    native.flatten()
    cell = build_fixed_device(profile, model)
    assert not cell.labels
    for terminal in profile.device(model).terminals:
        for side in "NESW":
            assert tuple(cell.ports[f"{terminal}_{side}"].layer) == (36, 0)
    # DNW, well/diffusion and contacts remain exactly the native primitive.
    by_layer = cell.get_polygons(by_spec=True)
    for layer in {(p.layer, p.datatype) for p in native.polygons} - {(34, 0), (35, 0), (36, 0)}:
        original = [p for p in native.polygons if (p.layer, p.datatype) == layer]
        assert not gdstk.boolean(original, by_layer[layer], "xor", precision=0.001)


# ── open_pdks 2fdf40d5: PNP declaration without the substrate token, and a
#    technology split over `include` files ─────────────────────────────────

def _split_tech(tmp_path, pnp_declaration):
    """gf180mcuD.tech that only `include`s the file holding the device lines."""
    tech = tmp_path / "gf180mcuD.tech"
    tech.write_text("tech\n gf180mcuD\nend\nextract\ninclude gf180mcuD-extract\nend\n")
    (tmp_path / "gf180mcuD-extract.tech").write_text(
        "\n".join(pnp_declaration.format(m=m) for m in PNPS) + "\n" + "\n".join(
            f"device msubcircuit {m} npn *ndiff dnwell space/w error a1>1 a1<101" for m in NPNS) + "\n")
    return tech


def test_included_techfile_text_is_resolved_and_hashed_per_file(tmp_path):
    tech = _split_tech(tmp_path, "device msubcircuit {m} pnp *pdiff pwell,space/w a1>1 a1<101")
    text = compat.read_tech_text(tech)
    assert "include" not in text and "device msubcircuit pnp_05p00x05p00 pnp" in text
    sources = compat.tech_sources(tech)
    assert set(sources) == {"gf180mcuD.tech", "gf180mcuD-extract.tech"}
    assert sources["gf180mcuD-extract.tech"] == hashlib.sha256(
        (tmp_path / "gf180mcuD-extract.tech").read_bytes()).hexdigest()
    (tmp_path / "loop.tech").write_text("include loop\n")
    with pytest.raises(ValueError, match="circular"):
        compat.read_tech_text(tmp_path / "loop.tech")
    (tmp_path / "bad.tech").write_text("include nowhere\n")
    with pytest.raises(FileNotFoundError):
        compat.read_tech_text(tmp_path / "bad.tech")


@pytest.mark.parametrize("model", PNPS)
def test_native_cbe_pnp_declaration_is_qualified_as_identity(cfg, tmp_path, model):
    """Qualified by a real extraction against 2fdf40d5: X0 C B E <model>."""
    cfg.magic_techfile = _split_tech(
        tmp_path, "device msubcircuit {m} pnp *pdiff pwell,space/w a1>1 a1<101")
    have, evidence = compat.supported_bjt_mappings(cfg)
    assert set(have) == set(PNPS + NPNS), evidence["rejected"]
    assert have[model]["source_order"] == have[model]["target_order"] == ["c", "b", "e"]
    assert set(evidence["technology_sources"]) == {"gf180mcuD.tech", "gf180mcuD-extract.tech"}
    raw = f"X1 collector base emitter {model} par=2\n"
    fixed, report = compat.normalize_bjt_order(raw, have)
    assert fixed == raw and report["count"] == 0 and report["checked_count"] == 1


@pytest.mark.parametrize("declaration", [
    "device msubcircuit {m} pnp *pdiff nwell a1>1 a1<101",        # unknown well semantics
    "device msubcircuit {m} pnp *pdiff pwell,space/w extra a1>1 a1<101",
    "device msubcircuit {m} pnp *pdiff pwell,space/w",            # no recognition predicate
])
def test_unknown_pnp_declaration_forms_stay_unqualified(cfg, tmp_path, declaration):
    cfg.magic_techfile = _split_tech(tmp_path, declaration)
    have, evidence = compat.supported_bjt_mappings(cfg)
    assert not set(have) & set(PNPS) and set(evidence["rejected"]) == set(PNPS)
    with pytest.raises(compat.BJTOrderError, match="no qualified"):
        compat.normalize_bjt_order("X1 e b c pnp_05p00x05p00\n", have)


def test_installed_technology_declarations_match_a_real_extraction(tmp_path):
    """Probe the installed technology with Magic itself (skipped without Magic/PDK)."""
    import shutil
    import subprocess
    from mg import config
    profile = pdk_profile.load("gf180mcuD")
    if not profile.installed():
        pytest.skip("installed GF180 PDK required")
    try:
        magic = config.magic_bin()
    except Exception:                                            # noqa: BLE001
        pytest.skip("Magic required")
    root = profile.path()
    tech = root / "libs.tech/magic/gf180mcuD.tech"
    cfg = SimpleNamespace(pdk=profile.name, path=root, magic_techfile=tech,
                          ngspice_models=profile.model_file())
    have, _ = compat.supported_bjt_mappings(cfg)
    cells = tmp_path / "mag"            # copies: extraction must not write into the PDK
    cells.mkdir()
    lines = [f"tech load {tech}", f"addpath {cells}"]
    for model in PNPS + NPNS:
        shutil.copy(root / f"libs.ref/gf180mcu_fd_pr/mag/{model}.mag", cells)
        shutil.copy(root / f"libs.ref/gf180mcu_fd_pr/mag/{model}_0.mag", cells)
        lines += [f"load {model}", "extract all", "ext2spice lvs",
                  f"ext2spice -o {cells / (model + '.spice')}"]
    (cells / "probe.tcl").write_text("\n".join(lines + ["quit -noprompt"]) + "\n")
    subprocess.run([str(magic), "-dnull", "-noconsole", "-norcfile", "-T", "gf180mcuD",
                    str(cells / "probe.tcl")], capture_output=True, text=True, cwd=cells, timeout=300)
    for model in PNPS + NPNS:
        deck = (cells / f"{model}.spice").read_text()
        line = next(l.split() for l in deck.splitlines()
                    if l.lower().startswith("x0 ") and l.split()[-1] == model)
        probed = [t.lower() for t in line[1:-1]]
        assert model in have, f"{model} not qualified against the installed technology"
        assert probed == have[model]["source_order"], (model, probed)
