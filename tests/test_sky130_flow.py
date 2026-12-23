"""sky130A flow plumbing: router policy, passive names, body names, corners,
Monte Carlo, spec presets.

Everything that needs ngspice is skipped when ngspice or the installed sky130A
model library is missing; nothing here relaxes a check to make a run pass.
"""
import json
import re
import shutil
from pathlib import Path

import pytest

from mg import pdk_profile
from mg.router import RouterConfig

REPO = Path(__file__).resolve().parents[1]
NETLISTS = REPO / "tests" / "netlists" / "sky130"
SKY = pdk_profile.load("sky130A")
GF = pdk_profile.load("gf180mcuD")
SIM_READY = bool(shutil.which("ngspice") and SKY.installed()
                 and SKY.model_file().is_file())
needs_sim = pytest.mark.skipif(not SIM_READY, reason="ngspice + sky130A models required")


# ── 1. router policy reaches flow run / layout generate ──────────────

def test_resolve_router_config_applies_sky130_policy_from_pdk_arg():
    from mg.agent.handlers import resolve_router_config
    cfg = resolve_router_config({"pdk": "sky130A"})
    assert cfg["local_only_layers"] == ["met1"]
    assert cfg["device_connection_layers"] == ["met1", "met2"]
    assert cfg["access_layer"] == "met3"
    RouterConfig(**cfg)                                  # round-trips


def test_resolve_router_config_applies_sky130_policy_from_netlist():
    from mg.agent.handlers import resolve_router_config
    cfg = resolve_router_config({"netlist": str(NETLISTS / "ota_5t.spice")})
    assert cfg["local_only_layers"] == ["met1"]


def test_resolve_router_config_user_override_wins_on_sky130():
    from mg.agent.handlers import resolve_router_config
    cfg = resolve_router_config({"pdk": "sky130A",
                                 "router": {"access_layer": "met4",
                                            "width_multiplier": 1.5}})
    assert cfg["access_layer"] == "met4" and cfg["width_multiplier"] == 1.5
    assert cfg["local_only_layers"] == ["met1"]          # guard stays on


def test_resolve_router_config_gf180_is_exactly_the_default():
    from mg.agent.handlers import resolve_router_config
    base = resolve_router_config({})
    assert base == RouterConfig().layer_policy()
    assert resolve_router_config({"pdk": "gf180mcuD"}) == base
    assert "local_only_layers" not in base


def test_router_config_from_layout_profile_aware():
    from mg.flow_runtime import router_config_from_layout
    assert router_config_from_layout({}, profile=SKY).local_only_layers == ["met1"]
    over = router_config_from_layout({"access_layer": "met4"}, profile=SKY)
    assert over.access_layer == "met4" and over.local_only_layers == ["met1"]
    # no profile / GF180: exactly the old behaviour
    assert router_config_from_layout({}).layer_policy() == RouterConfig().layer_policy()
    assert (router_config_from_layout({}, profile=GF).layer_policy()
            == RouterConfig().layer_policy())


def test_router_config_from_layout_accepts_a_preset_string_through_the_profile():
    from mg.flow_runtime import router_config_from_layout
    for prof in (SKY, GF):
        as_str = router_config_from_layout({"router": "tinytapeout"}, profile=prof)
        as_obj = router_config_from_layout({"router": {"preset": "tinytapeout"}}, profile=prof)
        assert as_str.layer_policy() == as_obj.layer_policy()
        assert as_str.layer_policy()["preset"] == "tinytapeout"        # went through for_profile
    assert router_config_from_layout({"router": "tinytapeout"}, profile=SKY).local_only_layers == ["met1"]
    with pytest.raises(ValueError):
        router_config_from_layout({"router": 3}, profile=SKY)


def test_layout_handler_router_config_uses_profile_policy():
    from mg.agent.handlers.layout import layout_router_config
    cfg = layout_router_config(SKY, {})
    assert cfg.local_only_layers == ["met1"] and cfg.verbosity == 1
    assert layout_router_config(SKY, {"verbosity": 0}).verbosity == 0
    gf = layout_router_config(GF, {})
    assert gf.layer_policy() == RouterConfig().layer_policy() and gf.verbosity == 1


def test_design_init_freezes_the_sky130_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_OUT", str(tmp_path))
    from mg.agent.handlers import resolve_router_config
    policy = resolve_router_config({"pdk": "sky130A"})
    # what design.json would hold must still produce the guard when re-read
    assert RouterConfig(**policy).local_only_layers == ["met1"]


# ── 2. passive parameter names ───────────────────────────────────────

SKY_PASSIVES = ("XR1 a b VSS sky130_fd_pr__res_xhigh_po_1p41 w=1.41 l=5.9\n"
                "XC1 a VSS sky130_fd_pr__cap_mim_m3_1 w=10 l=10\n"
                "XM1 d g s b sky130_fd_pr__nfet_01v8 w=1 l=0.15\n")


def test_canonical_passive_params_leaves_sky130_alone():
    from mg.pipeline import _canonical_passive_params
    assert _canonical_passive_params(SKY_PASSIVES, SKY) == SKY_PASSIVES


def test_canonical_passive_params_gf180_is_byte_identical():
    from mg.pipeline import _canonical_passive_params
    text = ("XR1 a b VSS ppolyf_u W=1u L=4u\nXC1 a b cap_mim_2f0_m2m3_noshield W=10u L=10u\n"
            "XM1 d g s b nfet_03v3 W=1u L=1u\n")
    old = _canonical_passive_params(text)
    assert "r_width=1u" in old and "c_length=10u" in old and "W=1u L=1u" in old
    assert _canonical_passive_params(text, GF) == old


def test_sky130_lvs_text_keeps_the_fixed_width_drop_without_rename():
    from mg.checks import native_passive_lvs_text
    out, n = native_passive_lvs_text(SKY_PASSIVES, SKY)
    assert "XR1 a b VSS sky130_fd_pr__res_xhigh_po_1p41 l=5.9" in out   # w dropped
    assert "XC1 a VSS sky130_fd_pr__cap_mim_m3_1 w=10 l=10" in out
    assert n == 1


def test_pipeline_schematic_for_sky130_keeps_pdk_names(tmp_path):
    """The schematic the pipeline writes for netgen must use w/l for sky130."""
    from mg.pipeline import _canonical_passive_params
    text = (NETLISTS / "vref_bgr_sky130.spice").read_text()
    out = _canonical_passive_params(text, SKY)
    assert "r_width" not in out and "r_length" not in out and "w=2.85 l=77" in out


# ── 3. VNB as the sky130 ground name ─────────────────────────────────

def _ctx(text, profile=SKY):
    from mg.spice_parser import build_design_context, parse_netlist_with_pdk
    import glayout
    pdk = getattr(glayout, profile.glayout_pdk)
    return build_design_context(parse_netlist_with_pdk(text), pdk, profile=profile)


def test_vnb_is_the_ground_net_when_it_is_the_only_one():
    text = (NETLISTS / "ota_5t.spice").read_text().replace("VSS", "VNB")
    ctx = _ctx(text)
    assert ctx.ground_nets == {"VNB"}
    assert not any(d.needs_dnwell for d in ctx.devices.values())


def test_vnb_beside_vss_is_refused_because_they_are_one_substrate():
    text = ("* x\n.subckt t VDD VSS VNB IN OUT\n"
            "XM1 OUT IN VSS VNB sky130_fd_pr__nfet_01v8 L=1 W=2 nf=1\n"
            "XM2 OUT IN VDD VDD sky130_fd_pr__pfet_01v8 L=1 W=4 nf=1\n.ends\n")
    with pytest.raises(ValueError, match="VNB.*VSS|same p-substrate"):
        _ctx(text)


def test_vsub_and_other_bodies_still_refused_with_a_ground_hint():
    text = (NETLISTS / "ota_5t.spice").read_text().replace("VSS VSS sky130", "VSUB VSUB sky130")
    with pytest.raises(ValueError, match="ground net"):
        _ctx(text)


def test_gf180_ground_classification_is_unchanged():
    from mg.spice_parser import _GROUND_NAMES
    text = ("* x\n.subckt t VDD AVSS IN OUT\n"
            "XM1 OUT IN AVSS AVSS nfet_03v3 L=1u W=2u nf=1\n"
            "XM2 OUT IN VDD VDD pfet_03v3 L=1u W=4u nf=1\n.ends\n")
    ctx = _ctx(text, GF)
    assert "avss" not in _GROUND_NAMES and ctx.ground_nets == set()


# ── 4. corners really change the device ──────────────────────────────

DIODES = """* two diode-connected devices at a fixed current
.subckt diodes VDD VSS VN VP
XMN VN VN VSS VSS sky130_fd_pr__nfet_01v8 L=0.5 W=2 nf=1
XMP VP VP VDD VDD sky130_fd_pr__pfet_01v8 L=0.5 W=4 nf=1
.ends
"""


def _diode_voltages(corner, workdir, **kw):
    from mg.analysis import Testbench
    tb = Testbench(DIODES, "diodes", pdk="sky130A", corner=corner,
                   supplies={"VDD": 1.8, "VSS": 0.0},
                   isources={"VN": 20e-6, "VP": ("VP", 0)}, probes=["VN", "VP"],
                   workdir=str(workdir), **kw)
    # drive 20 uA into the NMOS diode and pull 20 uA out of the PMOS diode
    tb.isources = {"VN": 20e-6, "VP": -20e-6}
    r = tb.op()
    assert r.ok, r.stdout[-400:]
    return r.value("VN"), 1.8 - r.value("VP"), tb


@needs_sim
def test_every_sky130_corner_resolves_to_its_own_library_section(tmp_path):
    for corner in ("tt", "ss", "ff", "sf", "fs"):
        _, _, tb = _diode_voltages(corner, tmp_path / corner)
        libs = tb.lib_lines()
        assert libs == [f".lib '{SKY.model_file()}' {corner}"], (corner, libs)


@needs_sim
def test_sky130_corners_move_the_devices_in_the_expected_direction(tmp_path):
    vgs = {c: _diode_voltages(c, tmp_path / c)[:2] for c in ("tt", "ss", "ff", "sf", "fs")}
    n_tt, p_tt = vgs["tt"]
    eps = 5e-3                                   # corner shifts are tens of mV
    # slow device needs more |Vgs| at a fixed current, fast needs less
    assert vgs["ss"][0] > n_tt + eps and vgs["ss"][1] > p_tt + eps
    assert vgs["ff"][0] < n_tt - eps and vgs["ff"][1] < p_tt - eps
    # Measured on the installed library (ngspice-47): in the sky130 names the
    # *second* letter does not mean the PMOS. "sf" is fast NMOS / slow PMOS and
    # "fs" is slow NMOS / fast PMOS.
    assert vgs["sf"][0] < n_tt - eps and vgs["sf"][1] > p_tt + eps
    assert vgs["fs"][0] > n_tt + eps and vgs["fs"][1] < p_tt - eps
    # no corner is silently the typical one
    assert len({(round(a, 4), round(b, 4)) for a, b in vgs.values()}) == 5


def test_unknown_sky130_corner_is_not_silently_typical():
    from mg.analysis import Testbench
    tb = Testbench(DIODES, "diodes", pdk="sky130A", corner="xx",
                   supplies={"VDD": 1.8, "VSS": 0.0}, workdir="/nonexistent")
    # falls through the profile's documented fallback only for kinds that lack
    # the section; the corner name itself must be reported by the profile
    assert "xx" not in SKY.corners and SKY.canonical_corner("xx") == "xx"
    assert tb.corner == "xx"


# ── 5. Monte Carlo ───────────────────────────────────────────────────

PAIR = """* two identical diode-connected NMOS at a fixed current
.subckt pair VSS A1 A2
XM1 A1 A1 VSS VSS sky130_fd_pr__nfet_01v8 L=0.15 W=1 nf=1
XM2 A2 A2 VSS VSS sky130_fd_pr__nfet_01v8 L=0.15 W=1 nf=1
.ends
"""


def _pair_tb(workdir, seed=None, mismatch=False):
    from mg.analysis import Testbench
    tb = Testbench(PAIR, "pair", pdk="sky130A", corner="tt",
                   supplies={"VSS": 0.0}, probes=["A1", "A2"], workdir=str(workdir))
    tb.isources = {"A1": 20e-6, "A2": 20e-6}
    tb.mismatch, tb.seed = mismatch, seed
    return tb


def test_sky130_deck_uses_the_pdk_mismatch_switch_not_the_gf180_one(tmp_path):
    tb = _pair_tb(tmp_path, seed=3, mismatch=True)
    deck = tb.build_deck([], ["op"])
    assert ".param mc_mm_switch=1" in deck and ".option seed=3" in deck
    assert "sw_stat_mismatch" not in deck and "set seed" not in deck
    nominal = _pair_tb(tmp_path).build_deck([], ["op"])
    assert "mc_mm_switch" not in nominal and "seed" not in nominal


def test_gf180_mismatch_deck_uses_its_own_switch_and_the_option_seed(tmp_path):
    from mg.analysis import Testbench
    tb = Testbench(DIODES.replace("sky130_fd_pr__nfet_01v8", "nfet_03v3")
                   .replace("sky130_fd_pr__pfet_01v8", "pfet_03v3"),
                   "diodes", pdk="gf180mcuD", supplies={"VDD": 3.3, "VSS": 0.0},
                   probes=["VN"], workdir=str(tmp_path))
    tb.mismatch, tb.seed = True, 4
    deck = tb.build_deck([], ["op"])
    assert ".param sw_stat_mismatch=1" in deck and ".option seed=4" in deck and "set seed" not in deck
    assert "mc_mm_switch" not in deck


@needs_sim
def test_sky130_monte_carlo_devices_differ_and_seeds_reproduce(tmp_path):
    def vs(seed, tag, mismatch=True):
        r = _pair_tb(tmp_path / tag, seed=seed, mismatch=mismatch).op()
        assert r.ok, r.stdout[-300:]
        return r.value("A1"), r.value("A2")

    nominal = vs(None, "nom", mismatch=False)
    assert nominal[0] == pytest.approx(nominal[1], abs=1e-9)        # truly identical
    s1, s2, s1b = vs(1, "s1"), vs(2, "s2"), vs(1, "s1b")
    assert abs(s1[0] - s1[1]) > 1e-4 and abs(s2[0] - s2[1]) > 1e-4   # devices differ
    assert s1 != s2                                                  # seeds differ
    assert s1 == s1b                                                 # same seed repeats


@needs_sim
def test_testbench_monte_carlo_on_sky130_spreads(tmp_path):
    from mg.analysis import Testbench
    tb = Testbench(PAIR, "pair", pdk="sky130A", supplies={"VSS": 0.0},
                   probes=["A1"], workdir=str(tmp_path))
    tb.isources = {"A1": 20e-6, "A2": 20e-6}
    mc = tb.monte_carlo("op", runs=4)
    vals = mc.values("A1")
    assert len(vals) == 4 and len(set(vals)) == 4
    assert mc.stats("A1")["sigma"] > 1e-4
    assert tb.mismatch is False and tb.seed is None     # state restored


def test_monte_carlo_without_a_mismatch_model_is_not_available(tmp_path, monkeypatch):
    from mg.analysis import Testbench
    tb = Testbench(PAIR, "pair", pdk="sky130A", supplies={"VSS": 0.0},
                   probes=["A1"], workdir=str(tmp_path))
    monkeypatch.setitem(tb.profile.data["ngspice"], "monte_carlo", None)
    with pytest.raises(ValueError, match="NOT AVAILABLE"):
        tb.monte_carlo("op", runs=2)


# ── 6. spec presets are not applied across PDKs ──────────────────────

def test_gf180_presets_are_refused_on_sky130():
    from mg.agent.cli import UsageError
    from mg.agent.handlers.spec import check_spec_preset
    for name in ("vref_md", "bandgap"):
        with pytest.raises(UsageError, match="explicit spec"):
            check_spec_preset(name, SKY)
        check_spec_preset(name, GF)                  # GF180 unchanged
    check_spec_preset({"vref_v": "== 1.2 +- 0.05"}, SKY)   # explicit is fine
    check_spec_preset("vref_md", None)


def test_measure_handler_refuses_preset_before_simulating(tmp_path, monkeypatch):
    from mg.agent.cli import Ctx, UsageError
    from mg.agent.handlers import measure
    monkeypatch.setattr("mg.agent.handlers.ensure_pdk", lambda *a, **k: True)
    monkeypatch.setattr(measure, "ensure_pdk", lambda *a, **k: True)
    called = []
    monkeypatch.setattr("mg.measure.measure_vref", lambda *a, **k: called.append(1))
    ctx = Ctx(tool="measure.vref", run_dir=tmp_path, design=None, log=None, in_job=False)
    with pytest.raises(UsageError):
        measure.vref({"netlist": str(NETLISTS / "vref_cmos.spice"), "pdk": "sky130A",
                      "spec": "vref_md"}, ctx)
    assert not called


def test_spec_apply_reports_what_was_applied():
    from mg.agent.envelope import Result
    from mg.agent.handlers.spec import apply
    r = Result(tool="x")
    ok = apply(r, {"vref_v": 1.2}, {"vref_v": "== 1.2 +- 0.05"}, source="pre_layout",
               profile=SKY)
    got = r.data["spec_applied"]["pre_layout"]
    assert ok and got["origin"] == "explicit" and got["pdk"] == "sky130A"
    assert got["targets"] == ["vref_v == 1.2 V +-0.05"] or got["targets"][0].startswith("vref_v == 1.2")
    r2 = Result(tool="x")
    apply(r2, {"vref_v": 1.2, "tc_ppm_c": 1.0, "line_reg_mv_v": 1.0, "dvref_line_mv": 1.0,
               "ivdd_ua": 1.0}, "vref_md", source="s", profile=GF)
    assert r2.data["spec_applied"]["s"]["origin"] == "preset vref_md"


def test_spec_check_refuses_gf180_preset_for_sky130_metrics(tmp_path):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import spec as spec_handler
    m = tmp_path / "m.json"
    m.write_text(json.dumps({"metrics": {"vref_v": 1.2, "conditions": {"pdk": "sky130A"}}}))
    with pytest.raises(UsageError):
        spec_handler.check({"metrics": str(m), "spec": "vref_md"}, None)


# ── vref: a DC solution outside the rails is flagged, not reported as fine ──

def test_rail_bounded_flags_a_nonphysical_reference_voltage():
    from mg.measure import rail_bounded
    assert rail_bounded(1.234, 1.8) and rail_bounded(0.0, 1.8) and rail_bounded(1.9, 1.8)
    assert not rail_bounded(-4103.66, 1.8) and not rail_bounded(5.0, 1.8)
