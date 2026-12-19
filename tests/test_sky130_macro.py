"""sky130A macro export: PDK-neutral LEF layer names, boundary layer, rings.

Everything that needs the installed sky130A PDK, Magic, netgen or KLayout is
skipped when it is missing. Nothing here relaxes a check to make a run pass.
The macro views are GENERATED VIEWS; no LibreLane/OpenROAD flow is executed.
"""
import json
import re
from pathlib import Path

import pytest

from mg import pdk_profile

REPO = Path(__file__).resolve().parents[1]
NETLISTS = REPO / "tests" / "netlists" / "sky130"
SKY = pdk_profile.load("sky130A")
GF = pdk_profile.load("gf180mcuD")
READY = SKY.installed()
needs_pdk = pytest.mark.skipif(not READY, reason="sky130A PDK required")
RING = {"enabled": True, "guardring": "ordinary",
        "supplies": {"power": "VDD", "ground": "VSS"}}


# ── profile accessors ────────────────────────────────────────────────

def test_sky130_macro_block_declares_boundary_orientations_and_modes():
    assert SKY.macro_boundary_layer == (235, 4)
    assert SKY.macro_orientations == ["N", "S", "FN", "FS"]
    assert SKY.macro_guardring_modes == ["ordinary"]


def test_gf180_macro_accessors_keep_the_existing_behaviour():
    assert GF.macro_boundary_layer == (0, 0)
    assert GF.macro_orientations == ["N", "S", "FN", "FS"]
    assert GF.macro_guardring_modes == ["ordinary", "dnwell"]
    assert [GF.lef_layer(f"met{i}") for i in range(1, 6)] == [f"Metal{i}" for i in range(1, 6)]


def test_sky130_lef_layers_are_the_physical_names_of_the_shifted_glayers():
    assert [SKY.lef_layer(f"met{i}") for i in range(1, 6)] == ["li1", "met1", "met2", "met3", "met4"]
    with pytest.raises(ValueError):
        SKY.lef_layer("met9")


@needs_pdk
def test_sky130_lef_layer_names_exist_in_the_installed_tech_lef():
    root = SKY.path()
    tlef = root / "libs.ref" / "sky130_fd_sc_hd" / "techlef" / "sky130_fd_sc_hd__nom.tlef"
    if not tlef.is_file():
        pytest.skip("sky130_fd_sc_hd tech LEF not installed")
    names = set(re.findall(r"^LAYER\s+(\S+)", tlef.read_text(), re.M))
    for i in range(1, 6):
        assert SKY.lef_layer(f"met{i}") in names


@needs_pdk
def test_sky130_boundary_layer_is_prboundary_in_the_installed_pdk():
    lyp = (SKY.path() / "libs.tech" / "klayout" / "tech" / "sky130A.lyp").read_text()
    assert "prBoundary.boundary - 235/4" in lyp


# ── guard-ring modes ────────────────────────────────────────────────

NETLIST = (NETLISTS / "inverter.spice").read_text()


def test_deep_nwell_macro_ring_is_refused_on_sky130():
    from mg.pipeline import spice_to_gds_ctx
    with pytest.raises(ValueError, match=r"(?s)dnwell.*gf180mcuD"):
        spice_to_gds_ctx(NETLIST, pdk="sky130A", verbosity=0,
                         macro_config={**RING, "guardring": "dnwell"})


def test_default_macro_ring_mode_is_dnwell_so_it_is_refused_not_downgraded():
    from mg.pipeline import spice_to_gds_ctx
    with pytest.raises(ValueError, match=r"(?s)dnwell.*gf180mcuD"):
        spice_to_gds_ctx(NETLIST, pdk="sky130A", verbosity=0,
                         macro_config={"enabled": True,
                                       "supplies": RING["supplies"]})


def test_isolation_dnwell_is_still_refused_on_sky130():
    from mg.pipeline import spice_to_gds_ctx
    with pytest.raises(ValueError, match="gf180mcuD"):
        spice_to_gds_ctx(NETLIST, pdk="sky130A", verbosity=0,
                         macro_config={"enabled": True, "supplies": RING["supplies"]},
                         isolation="dnwell")


def test_guardring_check_refuses_dnwell_by_profile_not_by_name():
    from types import SimpleNamespace
    from mg.macro_guardring import _check
    ctx = SimpleNamespace(nets={"VDD": 1, "VSS": 1}, profile=SKY)
    pdk = SimpleNamespace(name="not-a-pdk-name-the-check-may-look-at")
    cfg = SimpleNamespace(guardring="dnwell", supplies={"power": "VDD", "ground": "VSS"})
    with pytest.raises(ValueError, match="dnwell"):
        _check(ctx, pdk, cfg)
    cfg.guardring = "ordinary"
    _check(ctx, pdk, cfg)          # no exception: ordinary is qualified


def test_macro_without_explicit_config_stays_off_on_sky130():
    """No macro_config -> the non-macro sky130 flow, exactly as before."""
    from mg.pipeline import spice_to_gds_ctx
    r = spice_to_gds_ctx(NETLIST, pdk="sky130A", verbosity=0)
    assert r["macro_config"]["enabled"] is False
    assert not r["macro_interface"]


# ── end to end through the real entry point ─────────────────────────

def _generate(tmp_path_factory, name, config=RING):
    import os
    from mg.pipeline import spice_to_gds_with_checks
    out = tmp_path_factory.mktemp(f"sky_macro_{name}")
    env = dict(MG_KLAYOUT_THREADS="1", MG_OUT=str(out))
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        r = spice_to_gds_with_checks((NETLISTS / f"{name}.spice").read_text(),
                                     pdk="sky130A", outdir=str(out / name),
                                     macro_config=config)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return r


@pytest.fixture(scope="module")
def inverter(tmp_path_factory):
    if not READY:
        pytest.skip("sky130A PDK required")
    return _generate(tmp_path_factory, "inverter")


@needs_pdk
def test_inverter_macro_signs_off_and_views_validate(inverter):
    r = inverter
    assert r["all_pass"], r.get("macro")
    assert r["macro"]["interface"]["status"] == "PASS", r["macro"]["issues"]
    assert r["macro"]["physical"]["status"] == "PASS", r["macro"]["issues"]
    assert r["macro"]["integration"]["status"] == "NOT RUN"
    assert r["macro"]["timing"]["status"] == "NOT RUN"
    assert r["macro_interface"]["boundary_layer"] == [235, 4]
    assert [ring["closed"] for ring in r["macro_interface"]["guardrings"]["rings"]] == [True, True]


@needs_pdk
def test_inverter_lef_names_physical_layers_that_hold_the_gds_metal(inverter):
    """LEF layer -> GDS layer through the profile; pin rect must lie on that
    metal and carry the same net label (no GF180 'Metal<N>' names)."""
    import gdstk
    r = inverter
    lef = Path(r["views"].files["lef"]).read_text()
    assert "Metal" not in lef
    layers = set(re.findall(r"LAYER\s+(\S+)\s*;", lef))
    assert layers <= {"li1", "met1", "met2", "met3", "met4"}
    gds_of = {SKY.lef_layer(g): tuple(SKY.layer_gds(g)) for g in ("met1", "met2", "met3", "met4", "met5")}
    cell = next(c for c in gdstk.read_gds(r["gds_path"]).cells if c.name == r["cell_name"])
    polys, labels = cell.get_polygons(), cell.get_labels()
    for pin in r["macro_interface"]["pins"]:
        block = re.search(r"\bPIN\s+" + re.escape(pin["name"]) + r"\b(.*?)\bEND\s+" + re.escape(pin["name"]),
                          lef, re.S)[1]
        lef_layer = re.search(r"LAYER\s+(\S+)\s*;", block)[1]
        x0, y0, x1, y1 = map(float, re.search(r"RECT\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)", block).groups())
        assert [x0, y0, x1, y1] == pytest.approx(pin["rect"], abs=1e-6)
        spec = gds_of[lef_layer]
        metal = [p for p in polys if (p.layer, p.datatype) == spec]
        rect = gdstk.rectangle((x0, y0), (x1, y1))
        assert not gdstk.boolean([rect], metal, "not", precision=0.001), (pin["name"], lef_layer)
        assert any(l.text == pin["name"] and l.layer == spec[0] and
                   x0 - 1e-6 <= l.origin[0] <= x1 + 1e-6 and y0 - 1e-6 <= l.origin[1] <= y1 + 1e-6
                   for l in labels), (pin["name"], lef_layer)


@needs_pdk
def test_validator_rejects_a_gf180_layer_name_in_a_sky130_lef(inverter, tmp_path):
    """The validator compares against the mapped name; it is not weakened."""
    from mg.outputs import validate_macro_bundle
    r = inverter
    out = r["views"]
    lef_path = Path(out.files["lef"])
    original = lef_path.read_text()
    manifest_path = Path(out.files["manifest"])
    saved = manifest_path.read_text()
    try:
        pin = r["macro_interface"]["pins"][0]
        mapped = SKY.lef_layer(pin["layer"])
        block = re.search(r"(PIN\s+" + re.escape(pin["name"]) + r"\b.*?LAYER\s+)" + mapped, original, re.S)
        lef_path.write_text(original[:block.start()] + block[1] + "Metal" + pin["layer"][3:] + original[block.end():])
        verdict = validate_macro_bundle(r, out)
        assert verdict["interface"]["status"] == "FAIL"
        assert any("LEF" in i for i in verdict["interface"]["issues"])
    finally:
        lef_path.write_text(original)
        manifest_path.write_text(saved)


@needs_pdk
def test_no_gf180_label_leaks_into_any_sky130_text_view(inverter):
    out = inverter["views"]
    for key, path in out.present().items():
        if key in ("gds", "svg"):
            continue
        text = Path(path).read_text(errors="replace")
        assert "gf180" not in text.lower(), key
        assert not re.search(r"\bMetal\d\b", text), key
    config = json.loads(Path(out.files["librelane_config"]).read_text())
    assert config["PDK"] == "sky130A"
    assert config["STD_CELL_LIBRARY"] == "sky130_fd_sc_hd"
    assert "VDD_PIN_VOLTAGE" not in config or config["VDD_PIN_VOLTAGE"] == 1.8
    manifest = json.loads(Path(out.files["manifest"]).read_text())
    assert manifest["pdk"] == "sky130A"
    assert manifest["integration_recipe"]["status"] == "NOT RUN"


@needs_pdk
def test_boundary_layer_is_drawn_at_235_4_over_the_declared_outline(inverter):
    import gdstk
    r = inverter
    cell = next(c for c in gdstk.read_gds(r["gds_path"]).cells if c.name == r["cell_name"])
    boundary = [p for p in cell.get_polygons() if (p.layer, p.datatype) == (235, 4)]
    assert len(boundary) == 1
    (x0, y0), (x1, y1) = boundary[0].bounding_box()
    assert [x0, y0, x1, y1] == pytest.approx(r["macro_interface"]["bounds"], abs=1e-6)


@needs_pdk
def test_sky130_views_are_generated_views_and_name_the_pdk_selecting_runner(inverter):
    """No LibreLane/OpenROAD flow runs here; the guide points at the runner with --pdk sky130A."""
    out = inverter["views"]
    manifest = json.loads(Path(out.files["manifest"]).read_text())
    assert manifest["integration_recipe"]["status"] == "NOT RUN"
    assert manifest["integration_recipe"]["runner"] == "scripts/qualify_macro_integration.py"
    assert manifest["integration_recipe"]["runner_args"] == ["--pdk", "sky130A"]
    assert manifest["timing"]["status"] == "NOT RUN"
    guide = Path(out.files["integration_guide"]).read_text()
    assert "--pdk sky130A --manifest" in guide
    assert "accepts only" not in guide and "GF180 manifests" not in guide


@pytest.fixture(scope="module")
def rc_filter(tmp_path_factory):
    if not READY:
        pytest.skip("sky130A PDK required")
    return _generate(tmp_path_factory, "rc_filter")


@pytest.fixture(scope="module")
def ota_5t(tmp_path_factory):
    if not READY:
        pytest.skip("sky130A PDK required")
    return _generate(tmp_path_factory, "ota_5t")


@needs_pdk
@pytest.mark.parametrize("fixture_name", ["rc_filter", "ota_5t"])
def test_macro_signs_off_with_rings_closed_and_views_valid(fixture_name, request):
    r = request.getfixturevalue(fixture_name)
    assert r["all_pass"]
    assert r["macro"]["status"] == "PASS", r["macro"]["issues"]
    for key in ("lef", "verilog", "lib", "manifest", "librelane_config", "instantiation", "integration_guide"):
        assert Path(r["views"].files[key]).is_file(), key
    rings = r["macro_interface"]["guardrings"]["rings"]
    assert [x["role"] for x in rings] == ["inner_ground", "outer_power"]
    assert all(x["closed"] and x["metal"] for x in rings)
    assert r["macro_interface"]["isolation"]["contains_dnwell"] is False


@needs_pdk
def test_mim_cap_is_kept_inside_the_macro_and_its_rules_still_pass(rc_filter):
    """cap_mim_m3_1 in a macro: the capm plate lies inside the ring-framed
    outline and both decks stay clean (the GF180 mim_keepout zone is not
    generated on sky130; the deck is what holds the MIM spacing there)."""
    import gdstk
    r = rc_filter
    cell = next(c for c in gdstk.read_gds(r["gds_path"]).cells if c.name == r["cell_name"])
    capm = [p for p in cell.get_polygons() if (p.layer, p.datatype) == (89, 44)]
    assert capm, "MIM capm plate is missing from the macro GDS"
    x0, y0, x1, y1 = r["macro_interface"]["bounds"]
    inner = r["macro_interface"]["guardrings"]["rings"][0]["bounds"]
    for p in capm:
        (a, b), (c, d) = p.bounding_box()
        assert inner[0] < a and inner[1] < b and c < inner[2] and d < inner[3]
    assert r["drc"]["clean"] and r["drc_signoff"]["verdict"] == "PASS"


@pytest.fixture(scope="module")
def vref_bgr(tmp_path_factory):
    if not READY:
        pytest.skip("sky130A PDK required")
    return _generate(tmp_path_factory, "vref_bgr_sky130")


@needs_pdk
def test_vref_bgr_macro_has_no_tail_to_vss_short(vref_bgr):
    """XMC's TAIL escape pad sat on the VSS wire routed over a cell that was
    both VSS-obstacle and net-less reserved zone: TAIL == VSS, 7 MOS shorted."""
    v = vref_bgr["verification"]
    assert v["shorts"] == 0, v["short_details"]
    assert v["opens"] == 0 and v["drc"] == 0, (v["open_details"], v["drc_details"])
    assert vref_bgr["all_pass"]
    assert vref_bgr["macro"]["status"] == "PASS", vref_bgr["macro"]["issues"]
