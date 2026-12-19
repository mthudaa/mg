"""sky130A native passives: xhigh-poly resistor, MIM capacitor, vertical PNP.

Each device is drawn from the PDK's own layers (profile-driven), must extract
as the real primitive, and ``layout: true`` in the profile is allowed only
once a standalone cell passed Magic DRC, KLayout, LVS and PEX.  The GF180
drawings are pinned by geometry hash so the sky130 work cannot move them.
"""
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg import passives, pdk_profile                                # noqa: E402

SKY = pdk_profile.load("sky130A")
GF = pdk_profile.load("gf180mcuD")
HAVE_SKY = SKY.installed()
HAVE_TOOLS = bool(shutil.which("magic") and shutil.which("netgen"))
NETLISTS = REPO / "tests" / "netlists" / "sky130"

RES = "sky130_fd_pr__res_xhigh_po_0p35"
CAP = "sky130_fd_pr__cap_mim_m3_1"
PNP = "sky130_fd_pr__pnp_05v5_W3p40L3p40"

# GF180 layer numbers that must never appear in a sky130 drawing.
GF180_ONLY = {(30, 0), (31, 0), (33, 0), (34, 0), (35, 0), (36, 0), (49, 0),
              (62, 0), (75, 0), (81, 0), (110, 5), (117, 5)}


def _geom_hash(c) -> str:
    polys = c.get_polygons(by_spec=True)
    s = repr(sorted((k, sorted(tuple(sorted((round(float(x), 4), round(float(y), 4))
                                            for x, y in p)) for p in v))
                    for k, v in polys.items()))
    ports = repr(sorted((n, tuple(round(float(v), 4) for v in p.center),
                         round(float(p.orientation), 1), str(p.layer))
                        for n, p in c.ports.items()))
    return hashlib.sha256((s + ports).encode()).hexdigest()[:16]


def _boxes(c, layer):
    return [(min(x for x, _ in p), min(y for _, y in p),
             max(x for x, _ in p), max(y for _, y in p))
            for p in c.get_polygons(by_spec=True).get(tuple(layer), [])]


# ── GF180 stays byte-for-byte what it was ────────────────────────────

@pytest.mark.parametrize("build,expect", [
    (lambda: passives.poly_resistor(1.0, 4.0, "ppolyf_u"), "1360281170c5a5fe"),
    (lambda: passives.poly_resistor(1.0, 10.0, "ppolyf_u_1k"), "5cbc2819853a115e"),
    (lambda: passives.mim_cap(5.0), "0e7295294f1d73c9"),
    (lambda: passives.mim_cap(10.0), "83c372685b3e478a"),
    (lambda: passives.mim_cap(6.0, "m2m3"), "7003ab0f6a5b0f0b"),
])
def test_gf180_passive_geometry_is_unchanged(build, expect):
    assert _geom_hash(build()) == expect


# ── 1. res_xhigh_po_0p35 ─────────────────────────────────────────────

def test_res_cell_uses_sky130_layers_only():
    c = passives.sky130_poly_resistor(SKY, RES, width=0.35, length=5.0)
    layers = set(c.get_polygons(by_spec=True))
    assert not layers & GF180_ONLY
    assert {(66, 20), (66, 13), (79, 20), (94, 20), (95, 20), (66, 44),
            (67, 20), (67, 44), (68, 20)} <= layers


def test_res_cell_body_is_the_requested_size():
    c = passives.sky130_poly_resistor(SKY, RES, width=0.35, length=5.0)
    (px0, py0, px1, py1), = _boxes(c, (66, 13))          # poly.res marker
    assert (round(px1 - px0, 3), round(py1 - py0, 3)) == (0.35, 5.0)
    poly = _boxes(c, (66, 20))[0]
    assert round(poly[2] - poly[0], 3) == 0.35           # drawn width


def test_res_cell_meets_the_urpm_width_rule():
    """The Magic generator draws urpm 0.75 um wide; the deck wants 1.27 (urpm.1a)."""
    c = passives.sky130_poly_resistor(SKY, RES, width=0.35, length=5.0)
    (x0, _, x1, _), = _boxes(c, (79, 20))
    assert x1 - x0 >= 1.27 - 1e-9


def test_res_cell_ports_are_on_physical_met1_at_each_head():
    c = passives.sky130_poly_resistor(SKY, RES, width=0.35, length=5.0)
    for term in ("p", "n"):
        for d in "NESW":
            port = c.ports[f"{term}_{d}"]
            assert tuple(port.layer) == (68, 20)
    assert c.ports["p_N"].center[1] > 2.5 > -2.5 > c.ports["n_N"].center[1]


@pytest.mark.parametrize("model,w", [("sky130_fd_pr__res_xhigh_po_0p69", 0.69),
                                     ("sky130_fd_pr__res_xhigh_po_1p41", 1.41)])
def test_res_other_widths_use_the_same_code(model, w):
    c = passives.sky130_poly_resistor(SKY, model, width=w, length=4.0)
    (x0, _, x1, _), = _boxes(c, (66, 13))
    assert round(x1 - x0, 3) == w


def test_res_width_must_match_the_model():
    with pytest.raises(ValueError):
        passives.sky130_poly_resistor(SKY, RES, width=0.5, length=5.0)


def test_res_length_below_minimum_is_refused():
    with pytest.raises(ValueError):
        passives.sky130_poly_resistor(SKY, RES, width=0.35, length=0.2)


def test_res_mcon_rows_cover_each_head():
    c = passives.sky130_poly_resistor(SKY, RES, width=0.35, length=5.0)
    top = [b for b in _boxes(c, (67, 44)) if b[1] > 0]
    assert len(top) == 6 and all(round(b[2] - b[0], 3) == 0.17 for b in top)


def test_build_device_dispatches_on_the_profile_not_the_name():
    """The GF180 resistor path is taken for GF180 models, the sky130 one for sky130."""
    from mg.placement_engine import _passive_family
    assert _passive_family(SKY) == "sky130"
    assert _passive_family(GF) == "gf180"


# ── LVS comparison copy of the schematic (sky130 passives) ───────────

def test_lvs_schematic_restores_pdk_param_names_and_drops_the_model_width():
    """The pipeline spells W/L as r_width/r_length (GF180's names); sky130's
    model and Magic's extraction use w/l, and the resistor's width is carried
    by the model name, so Magic prints only l."""
    from mg.checks import native_passive_lvs_text
    text = ("XR1 a b VSS sky130_fd_pr__res_xhigh_po_0p35 r_width=0.35 r_length=5\n"
            "XC1 a VSS sky130_fd_pr__cap_mim_m3_1 c_width=10 c_length=10\n"
            "XM1 d g s b sky130_fd_pr__nfet_01v8 w=1 l=0.15\n")
    out, n = native_passive_lvs_text(text, SKY)
    assert "XR1 a b VSS sky130_fd_pr__res_xhigh_po_0p35 l=5" in out
    assert "XC1 a VSS sky130_fd_pr__cap_mim_m3_1 w=10 l=10" in out
    assert "XM1 d g s b sky130_fd_pr__nfet_01v8 w=1 l=0.15" in out     # untouched
    assert n == 2


def test_lvs_schematic_keeps_a_wrong_resistor_width_so_it_mismatches():
    from mg.checks import native_passive_lvs_text
    out, _ = native_passive_lvs_text(
        "XR1 a b VSS sky130_fd_pr__res_xhigh_po_0p35 w=0.5 l=5\n", SKY)
    assert "w=0.5" in out


def test_lvs_schematic_is_untouched_for_gf180():
    from mg.checks import native_passive_lvs_text
    text = "XR1 a b VSS ppolyf_u r_width=1u r_length=4u\n"
    assert native_passive_lvs_text(text, GF) == (text, 0)


# ── 3. pnp_05v5_W3p40L3p40 (foundry fixed cell) ──────────────────────

def _fixed(profile=SKY, model=PNP):
    from mg import fixed_cells
    fixed_cells._CACHE.clear()
    return fixed_cells.build_fixed_device(profile, model)


@pytest.mark.skipif(not HAVE_SKY, reason="sky130A PDK not installed")
def test_pnp_cell_comes_from_the_pdk_library_and_has_no_labels():
    c = _fixed()
    layers = set(c.get_polygons(by_spec=True))
    assert not layers & GF180_ONLY
    assert {(64, 20), (65, 20), (65, 44), (67, 20), (68, 20), (94, 20), (93, 44)} <= layers
    assert not c.labels                       # identical labels would merge PNPs


@pytest.mark.skipif(not HAVE_SKY, reason="sky130A PDK not installed")
def test_pnp_ports_are_on_physical_met1_for_all_three_terminals():
    c = _fixed()
    for term in "ceb":
        names = [n for n in c.ports if n.startswith(term + "_")]
        assert names, term
        assert all(tuple(c.ports[n].layer) == (68, 20) for n in names)
    # the emitter plate is in the middle, the base and collector rings around it
    e = c.ports["e_N"].center
    assert abs(e[0] - 3.35) < 0.5 and abs(e[1] - 3.35) < 0.5


@pytest.mark.skipif(not HAVE_SKY, reason="sky130A PDK not installed")
def test_pnp_terminal_pads_belong_to_their_own_rings():
    """b and c ports sit on a met1 pad over the ring they name: c outside b."""
    c = _fixed()
    def r(name):
        x, y = c.ports[name].center
        return max(abs(x - 3.35), abs(y - 3.35))
    assert r("b_N") < r("c_N")


@pytest.mark.skipif(not HAVE_SKY, reason="sky130A PDK not installed")
def test_gf180_fixed_cell_is_still_read_from_its_own_file(monkeypatch):
    from mg import fixed_cells
    if not GF.installed():
        pytest.skip("gf180mcuD not installed")
    p = fixed_cells.pdk_cell_gds(GF, "pnp_10p00x10p00")
    assert p.name == "pnp_10p00x10p00.gds"


# ── profile flags: layout:true only where all four legs passed ───────

def test_profile_layout_flags_match_the_qualified_devices():
    d = SKY.devices
    for m in ("sky130_fd_pr__res_xhigh_po_1p41", "sky130_fd_pr__res_xhigh_po_2p85",
              "sky130_fd_pr__res_xhigh_po_5p73", CAP, PNP,
              "sky130_fd_pr__pnp_05v5_W0p68L0p68"):
        assert d[m].layout, m
    # KLayout-clean and LVS-matching, but Magic's rpm.1 flags a body < 0.87 um wide
    for m in (RES, "sky130_fd_pr__res_xhigh_po_0p69"):
        assert not d[m].layout, m
        assert "rpm.1" in d[m].note


def test_gf180_profile_passive_entries_are_untouched():
    for m in ("ppolyf_u", "ppolyf_u_1k", "cap_mim_2f0_m4m5_noshield", "pnp_10p00x10p00"):
        assert GF.device(m).layout, m


def test_body_net_must_be_ground_for_a_sky130_resistor():
    from types import SimpleNamespace
    from mg.placement_engine import PlacementConfig, UnsupportedDeviceError, build_device
    from mg.design_context import Device
    cfg = PlacementConfig()
    cfg.profile = SKY
    dev = Device(name="XR1", model="sky130_fd_pr__res_xhigh_po_1p41", kind="res",
                 terminals={"p": "a", "n": "b", "body": "VDD"}, width=1.41, length=10.0,
                 finger_width=1.41)
    with pytest.raises(UnsupportedDeviceError, match="not a ground net"):
        build_device(SimpleNamespace(name="sky130"), dev, cfg)


def test_body_net_guard_is_not_bypassed_by_a_cached_drawing(monkeypatch):
    """The cache key has no body net, so the refusal must run before the lookup."""
    from types import SimpleNamespace
    import mg.placement_engine as engine
    from mg.design_context import Device

    class AlwaysHit(dict):
        def __contains__(self, key):
            return True

        def __getitem__(self, key):
            return object()

    monkeypatch.setattr(engine, "_DEV_CACHE", AlwaysHit())
    cfg = engine.PlacementConfig()
    cfg.profile = SKY
    dev = Device(name="XR1", model="sky130_fd_pr__res_xhigh_po_1p41", kind="res",
                 terminals={"p": "a", "n": "b", "body": "VDD"}, width=1.41, length=10.0,
                 finger_width=1.41)
    with pytest.raises(engine.UnsupportedDeviceError, match="not a ground net"):
        engine.build_device(SimpleNamespace(name="sky130"), dev, cfg)


# ── standalone cells through the real four-leg flow ──────────────────

def _flow(netlist_name, tmp_path_factory):
    from mg.pipeline import spice_to_gds_with_checks
    out = tmp_path_factory.mktemp(netlist_name)
    text = (NETLISTS / f"{netlist_name}.spice").read_text()
    with SKY.env():
        return spice_to_gds_with_checks(text, pdk="sky130A", outdir=str(out), verbosity=0)


def _extracted_devices(result):
    d = Path(result["outdir"])
    f = next(d.glob("*_extracted.spice"))
    return [l for l in f.read_text().splitlines() if l.startswith("X") and "sky130_fd_pr__" in l]


FLOW_CASES = [
    ("res_xhigh_po_1p41", "sky130_fd_pr__res_xhigh_po_1p41", {"l": 10.0}),
    ("res_xhigh_po_2p85", "sky130_fd_pr__res_xhigh_po_2p85", {"l": 20.0}),
    ("res_xhigh_po_5p73", "sky130_fd_pr__res_xhigh_po_5p73", {"l": 40.0}),
    ("cap_mim_m3_1", CAP, {"l": 10.0, "w": 10.0}),
    ("pnp_05v5_W3p40L3p40", PNP, {}),
    ("pnp_05v5_W0p68L0p68", "sky130_fd_pr__pnp_05v5_W0p68L0p68", {}),
]


@pytest.fixture(scope="module")
def flows(tmp_path_factory):
    cache = {}

    def run(name):
        if name not in cache:
            cache[name] = _flow(name, tmp_path_factory)
        return cache[name]
    return run


@pytest.mark.skipif(not (HAVE_SKY and HAVE_TOOLS), reason="sky130A PDK or Magic/netgen missing")
@pytest.mark.parametrize("name,model,values", FLOW_CASES)
def test_standalone_cell_passes_all_four_legs_with_the_right_device(flows, name, model, values):
    r = flows(name)
    assert r["all_pass"], (r["drc"], r["drc_signoff"], r["lvs"], r["verification"])
    assert r["lvs"]["match"] and r["verification"]["clean"]
    assert r["drc_signoff"]["verdict"] == "PASS"
    devs = _extracted_devices(r)
    assert len(devs) == 1 and model in devs[0]
    for key, want in values.items():
        got = float(re.search(rf"\b{key}=([0-9.]+)", devs[0]).group(1))
        assert got == pytest.approx(want, rel=1e-6), (key, devs[0])


@pytest.mark.skipif(not (HAVE_SKY and HAVE_TOOLS), reason="sky130A PDK or Magic/netgen missing")
def test_rc_filter_passes_all_four_legs_and_lvs_compares_value_and_polarity(flows):
    from mg import checks
    r = flows("rc_filter")
    assert r["all_pass"]
    gds = r["gds_path"]
    sch = (NETLISTS / "rc_filter.spice").read_text()
    wd = Path(r["outdir"]) / "lvs_negative"

    def lvs(text, tag):
        with SKY.env():
            return checks.run_lvs(gds, netlist_content=text, workdir=str(wd / tag))["match"]

    assert lvs(sch, "same")
    assert not lvs(sch.replace("l=10", "l=11"), "res_len")          # resistor value
    assert not lvs(sch.replace("w=10 l=10", "w=10 l=9"), "cap_len")  # capacitor value
    assert not lvs(sch.replace("res_xhigh_po_1p41 w=1.41", "res_xhigh_po_2p85 w=2.85"), "model")
    assert not lvs(sch.replace("XC1 vout vss", "XC1 vss vout"), "cap_polarity")
    assert lvs(sch.replace("XR1 vin vout vss", "XR1 vout vin vss"), "res_swapped")  # symmetric


@pytest.mark.skipif(not (HAVE_SKY and HAVE_TOOLS), reason="sky130A PDK or Magic/netgen missing")
def test_pnp_lvs_distinguishes_terminals_and_size(flows):
    from mg import checks
    r = flows("pnp_05v5_W3p40L3p40")
    sch = (NETLISTS / "pnp_05v5_W3p40L3p40.spice").read_text()
    wd = Path(r["outdir"]) / "lvs_negative"

    def lvs(text, tag):
        with SKY.env():
            return checks.run_lvs(r["gds_path"], netlist_content=text, workdir=str(wd / tag))["match"]

    assert lvs(sch, "same")
    assert not lvs(sch.replace("XQ1 VSS B E", "XQ1 VSS E B"), "swap_be")
    assert not lvs(sch.replace("W3p40L3p40 ", "W0p68L0p68 ").replace(
        "sky130_fd_pr__pnp_05v5_W3p40L3p40", "sky130_fd_pr__pnp_05v5_W0p68L0p68"), "size")


@pytest.mark.skipif(not (HAVE_SKY and HAVE_TOOLS), reason="sky130A PDK or Magic/netgen missing")
def test_bandgap_core_layout_qualification_passes_all_four_legs(flows):
    r = flows("vref_bgr_sky130")
    assert r["all_pass"], (r["drc"], r["drc_signoff"], r["lvs"], r["verification"])
    devs = _extracted_devices(r)
    assert sum("res_xhigh_po" in d for d in devs) == 5      # R0..R3 and the OTA tail resistor
    assert sum("pnp_05v5" in d for d in devs) == 2
