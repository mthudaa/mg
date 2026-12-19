"""GF180 literals that used to leak into the sky130A path, and the guards.

Each test pins one fix. The GF180 side of every test asserts the old
behaviour unchanged, because the sky130 port must not move a GF180 result.
"""
import os
import re
from pathlib import Path

import gdstk
import pytest

from mg import pdk_profile
from mg.agent.cli import UsageError

SKY = "sky130A"
GF = "gf180mcuD"

SETUP_SAMPLE = "# sample setup\npermute default\nset foo bar\n"

# The text run_lvs appended before the setup text was generated from the
# profile. GF180 must stay byte-identical to it.
LEGACY_GF180_TAIL = (
    '\n# Unconditional drain-source permute for MOSFETs\n'
    'permute "-circuit1 pfet_03v3" 1 3\n'
    'permute "-circuit2 pfet_03v3" 1 3\n'
    'permute "-circuit1 nfet_03v3" 1 3\n'
    'permute "-circuit2 nfet_03v3" 1 3\n'
)


def _prof(name):
    return pdk_profile.load(name)


# ── 1. LVS setup text ────────────────────────────────────────────────


def test_gf180_lvs_setup_is_byte_identical_to_the_legacy_text():
    from mg.checks import lvs_setup_text
    got = lvs_setup_text(SETUP_SAMPLE, _prof(GF))
    assert got == SETUP_SAMPLE.replace("permute default\n", "") + LEGACY_GF180_TAIL


def test_sky130_lvs_setup_has_no_gf180_model_text():
    from mg.checks import lvs_setup_text
    got = lvs_setup_text(SETUP_SAMPLE, _prof(SKY))
    assert "03v3" not in got
    assert 'permute "-circuit1 sky130_fd_pr__pfet_01v8" 1 3' in got
    assert 'permute "-circuit2 sky130_fd_pr__nfet_01v8" 1 3' in got


def test_sky130_lvs_setup_added_text_is_free_of_03v3_for_the_real_pdk_file():
    """The PDK's own file names sky130_fd_pr__nfet_03v3_nvt; only our text is checked."""
    from mg.checks import lvs_setup_text
    setup = Path(os.path.expanduser("~/.volare/sky130A/libs.tech/netgen/sky130A_setup.tcl"))
    if not setup.is_file():
        pytest.skip("sky130A netgen setup not installed")
    original = setup.read_text()
    got = lvs_setup_text(original, _prof(SKY))
    added = got[len(original.replace("permute default\n", "")):]
    assert added and "03v3" not in added


def test_permute_default_handling_is_per_pdk():
    from mg.checks import lvs_setup_text
    from mg.pdk_rules import pdk_constant
    assert pdk_constant(GF, "lvs_strip_permute_default") is True
    keep = pdk_constant(SKY, "lvs_strip_permute_default")
    got = lvs_setup_text(SETUP_SAMPLE, _prof(SKY))
    assert ("permute default\n" not in got) == bool(keep)


def test_default_netgen_pdk_follows_the_active_profile(monkeypatch):
    from mg.checks import _netgen_pdk_names
    monkeypatch.setenv("PDK", SKY)
    monkeypatch.delenv("PDKPATH", raising=False)
    assert _netgen_pdk_names()[1] == SKY
    monkeypatch.delenv("PDK")
    assert _netgen_pdk_names()[1] == GF      # a GF180 call with no PDK is as before


def test_permute_mosfet_sd_default_models_follow_the_active_profile(monkeypatch):
    from mg.checks import permute_mosfet_sd
    text = ("X0 d g s b sky130_fd_pr__nfet_01v8 ad=1 as=2\n"
            "X1 d g s b sky130_fd_pr__nfet_01v8 ad=1 as=2\n")
    monkeypatch.setenv("PDK", SKY)
    out = permute_mosfet_sd(text)
    assert out.splitlines()[1].startswith("X1 s g d b")
    monkeypatch.setenv("PDK", GF)
    assert permute_mosfet_sd(text) == text   # GF180 models only: nothing matches


def test_std_cell_alignment_does_not_fire_for_sky130():
    from mg.checks import _std_cell_alignment_applies
    assert _std_cell_alignment_applies(_prof(GF)) is True
    assert _std_cell_alignment_applies(_prof(SKY)) is False


# ── 2. isolation ─────────────────────────────────────────────────────

_BODY_BIAS = """.subckt t VDD VSS IN OUT VB
XM1n OUT IN VSS VB {n} L=0.5 W=1
XM1p OUT IN VDD VDD {p} L=0.5 W=2
.ends
"""


def _context(text, pdk):
    from mg.spice_parser import build_design_context, parse_netlist_with_pdk
    return build_design_context(parse_netlist_with_pdk(text), profile=_prof(pdk))


def test_sky130_nmos_with_non_ground_body_is_an_explicit_error():
    text = _BODY_BIAS.format(n="sky130_fd_pr__nfet_01v8", p="sky130_fd_pr__pfet_01v8")
    with pytest.raises(ValueError) as e:
        _context(text, SKY)
    msg = str(e.value)
    assert "XM1n" in msg and "deep n-well" in msg and "sky130" in msg


def test_sky130_grounded_nmos_is_accepted():
    text = _BODY_BIAS.replace("VSS VB", "VSS VSS").format(
        n="sky130_fd_pr__nfet_01v8", p="sky130_fd_pr__pfet_01v8")
    ctx = _context(text, SKY)
    assert not any(d.needs_dnwell for d in ctx.devices.values())


def test_gf180_nmos_with_non_ground_body_still_gets_dnwell():
    text = _BODY_BIAS.format(n="nfet_03v3", p="pfet_03v3")
    ctx = _context(text, GF)
    assert ctx.devices["XM1n"].needs_dnwell is True
    assert ctx.deep_nwell_flags["XM1n"] is True


def test_explicit_dnwell_request_on_sky130_is_rejected_by_the_placer():
    from mg.placement_engine import PlacementConfig, check_isolation_supported
    ok = PlacementConfig()
    check_isolation_supported(ok, _prof(SKY))                     # no request: fine
    with pytest.raises(ValueError, match="deep n-well"):
        check_isolation_supported(PlacementConfig(with_dnwell=True), _prof(SKY))
    with pytest.raises(ValueError, match="deep n-well"):
        check_isolation_supported(PlacementConfig(dnwell_devices=["XM1n"]), _prof(SKY))
    check_isolation_supported(PlacementConfig(with_dnwell=True), _prof(GF))


# ── 3. verify without --pdk ──────────────────────────────────────────

SKY_LAYERS = [(65, 20), (66, 20), (68, 20)]
GF_LAYERS = [(22, 0), (30, 0), (34, 0)]


def _gds(tmp_path, layers, name="g.gds"):
    lib = gdstk.Library()
    cell = lib.new_cell("top")
    for i, (layer, dt) in enumerate(layers):
        cell.add(gdstk.rectangle((i, 0), (i + 0.5, 1), layer=layer, datatype=dt))
    path = tmp_path / name
    lib.write_gds(str(path))
    return path


@pytest.fixture
def no_env_pdk(monkeypatch):
    monkeypatch.delenv("PDK", raising=False)
    monkeypatch.delenv("PDKPATH", raising=False)


def test_verify_infers_sky130_from_the_gds_when_no_pdk_is_given(tmp_path, no_env_pdk):
    from mg.agent.handlers.verify import profile_for_gds
    prof = profile_for_gds({}, _gds(tmp_path, SKY_LAYERS))
    assert prof.name == SKY


def test_verify_gf180_gds_without_pdk_is_as_before(tmp_path, no_env_pdk):
    from mg.agent.handlers.verify import profile_for_gds
    prof = profile_for_gds({}, _gds(tmp_path, GF_LAYERS))
    assert prof.name == GF


def test_verify_gds_with_no_signature_without_pdk_is_as_before(tmp_path, no_env_pdk):
    from mg.agent.handlers.verify import profile_for_gds
    prof = profile_for_gds({}, _gds(tmp_path, [(1, 0)]))
    assert prof.name == pdk_profile.resolve(None).name == GF


def test_verify_mixed_gds_without_pdk_is_a_usage_error(tmp_path, no_env_pdk):
    from mg.agent.handlers.verify import profile_for_gds
    with pytest.raises(UsageError, match="--pdk"):
        profile_for_gds({}, _gds(tmp_path, SKY_LAYERS + GF_LAYERS))


def test_verify_explicit_pdk_contradicting_the_gds_is_a_usage_error(tmp_path, no_env_pdk):
    from mg.agent.handlers.verify import profile_for_gds
    with pytest.raises(UsageError, match="sky130"):
        profile_for_gds({"pdk": GF}, _gds(tmp_path, SKY_LAYERS))
    assert profile_for_gds({"pdk": SKY}, _gds(tmp_path, SKY_LAYERS)).name == SKY
    assert profile_for_gds({"pdk": GF}, _gds(tmp_path, GF_LAYERS)).name == GF


def test_verify_drc_without_pdk_runs_the_sky130_profile(tmp_path, no_env_pdk, monkeypatch):
    """The handler must hand run_dual_drc the sky130 engines, not GF180's."""
    from mg.agent.handlers import verify
    seen = {}

    class _Ctx:
        run_dir = tmp_path
        def stage(self, _):
            pass

    def fake_dual(gds, cell_name, workdir, engines, primary):
        seen["engines"] = list(engines)
        seen["pdk_env"] = os.environ.get("PDK")
        raise RuntimeError("stop")

    import mg.drc
    monkeypatch.setattr(mg.drc, "run_dual_drc", fake_dual)
    monkeypatch.setattr(verify, "ensure_pdk", lambda *a, **k: True)
    with pytest.raises(RuntimeError, match="stop"):
        verify.drc({"gds": str(_gds(tmp_path, SKY_LAYERS))}, _Ctx())
    assert seen["engines"] == _prof(SKY).drc_engines
    assert seen["pdk_env"] == SKY


def test_verify_lvs_netlist_family_must_agree_with_the_gds(tmp_path, no_env_pdk):
    from mg.agent.handlers.verify import profile_for_gds
    sky_netlist = (Path(__file__).parent / "netlists" / "sky130" / "inverter.spice").read_text()
    with pytest.raises(UsageError):
        profile_for_gds({}, _gds(tmp_path, GF_LAYERS), netlist_text=sky_netlist)
    assert profile_for_gds({}, _gds(tmp_path, SKY_LAYERS), netlist_text=sky_netlist).name == SKY


# ── 3b. full_auto ────────────────────────────────────────────────────


def test_full_auto_rejects_wrong_pdk_before_running_hooks():
    from mg.full_auto import run_full_auto
    from mg.specs import Spec
    text = (Path(__file__).parent / "netlists/inverter.spice").read_text()
    with pytest.raises(pdk_profile.ProfileError, match="netlist models"):
        run_full_auto(None, netlist=text, pdk=SKY, specs=[Spec("gain", ">=", 1)])


# ── 4. rule constants ────────────────────────────────────────────────


def test_rule_constants_gf180_values_are_unchanged():
    from mg.pdk_rules import pdk_constant
    assert pdk_constant(GF, "nwell_placement_floor") == 1.5
    assert pdk_constant(GF, "nwell_space_different") == 1.4
    assert pdk_constant(GF, "nwell_space_equipotential") == 0.6
    assert pdk_constant(GF, "default_length") == 0.5


def test_rule_constants_sky130_values():
    from mg.pdk_rules import pdk_constant
    assert pdk_constant(SKY, "nwell_space_different") == 1.27       # nwell.2a
    assert pdk_constant(SKY, "default_length") == 0.15              # nfet/pfet_01v8 lmin
    assert pdk_constant(SKY, "nwell_placement_floor") > 1.27        # guard band


def test_rule_family_accepts_profiles_names_and_glayout_names():
    from mg.pdk_rules import pdk_family
    assert pdk_family(_prof(SKY)) == "sky130"
    assert pdk_family("sky130") == "sky130"
    assert pdk_family("gf180mcuC") == "gf180"
    assert pdk_family(type("P", (), {"name": "gf180"})()) == "gf180"
    assert pdk_family(object()) is None


def test_placement_config_nwell_floor_follows_the_pdk_unless_explicit():
    from mg.placement_engine import PlacementConfig
    gf = PlacementConfig()
    assert gf.nwell_spacing == 1.5
    gf.bind_pdk(_prof(GF))
    assert gf.nwell_spacing == 1.5
    sky = PlacementConfig()
    sky.bind_pdk(_prof(SKY))
    assert sky.nwell_spacing == 1.37 and sky.nwell_spacing > 1.27
    sky.bind_pdk(_prof(SKY))                                      # idempotent
    assert sky.nwell_spacing == 1.37
    explicit = PlacementConfig(nwell_spacing=2.0)
    explicit.bind_pdk(_prof(SKY))
    assert explicit.nwell_spacing == 2.0
    assert PlacementConfig(profile=_prof(SKY)).nwell_spacing == 1.37


def test_pdk_rules_nwell_spacing_per_pdk():
    from mg.pdk_rules import PDKRules

    class FakePDK:
        def __init__(self, name):
            self.name = name
        def get_grule(self, *a, **k):
            return {}
        def get_glayer(self, *a, **k):
            raise KeyError(a)

    gf = PDKRules(FakePDK("gf180"))
    sky = PDKRules(FakePDK("sky130"))
    assert gf.nwell_spacing() == 1.4 and gf.nwell_spacing(True) == 0.6
    assert sky.nwell_spacing() == 1.27 and sky.nwell_spacing(True) == 1.27


def test_default_device_length_follows_the_pdk():
    from mg.placement_engine import default_device_length
    assert default_device_length(_prof(GF)) == 0.5
    assert default_device_length(type("P", (), {"name": "gf180"})()) == 0.5
    assert default_device_length(_prof(SKY)) == 0.15
    assert default_device_length(object()) == 0.5     # unknown PDK: conservative (longer) L
