"""Adapter and default-engine contracts for the four-process benchmark."""

import json
import os
from pathlib import Path
import runpy
import subprocess

import pytest

from mg.ihp_context import SG13Technology, config_for, explicit_native
from mg.pdk_profile import resolve
from mg.pdk_rules import get_rules, pdk_family
from mg.unified_layout import requested

ROOT = Path(__file__).resolve().parents[1]
portable = runpy.run_path(str(ROOT / "tests/benchmarks/portable.py"))
IHP = ("sg13g2", "sg13cmos5l")


@pytest.mark.parametrize("pdk", IHP)
def test_context_devices_and_layers(pdk):
    profile = resolve(pdk)
    text = portable["source"]("ota_5t", pdk).replace("XM1 N1 INP", "Xleft n1 inp")
    config = config_for(text, profile)
    header, first, _, mirror, *_ = config["components"]
    assert header["subcir"] == "ota_uniform"
    assert first["name"] == "Xleft"
    assert first["nodes"]["gate"] == "INP"
    assert first["nodes"]["drain"] == mirror["nodes"]["drain"]
    assert first["parameters"] == {"nf": "2", "w": "2u", "l": "0.5u"}
    tech = SG13Technology(profile)
    assert pdk_family(tech) == pdk_family(profile) == "sg13"
    rules = get_rules(tech)
    assert rules.metals == ["met1", "met2", "met3", "met4"]
    assert [v.name for v in rules.via_stack_between("met1", "met4")] == ["via1", "via2", "via3"]
    assert tech.get_glayer("met4") == profile.layer_gds("met4")
    with pytest.raises(KeyError):
        tech.get_glayer("met5")
    with pytest.raises(ValueError):
        config_for(text.replace("ng=2", "ng=0"), profile)


@pytest.mark.parametrize("professional, channel_y", [(False, 26.0), (True, 26.0), (True, 6.0)])
@pytest.mark.parametrize("pdk", IHP)
def test_frame_of_an_ota_connects_and_balances_its_inputs(pdk, professional, channel_y):
    """Frames that once shorted a pin to a ring contact, lost the outer ring, or crossed the inputs.

    The left transistor of this pair is driven by INP, the second name of the pin group.
    """
    from mg.agent.handlers import subckt_ports
    from mg.agent.handlers.layout import _unbalanced, differential_pins
    from mg.pipeline import spice_to_gds_ctx
    from mg.placement_engine import PlacementConfig
    from mg.router import RouterConfig

    source = (ROOT / "tests/netlists/ihp/ota.spice").read_text()
    pins = differential_pins(subckt_ports(source)) if professional else {}
    result = spice_to_gds_ctx(
        source,
        pdk=pdk,
        verbosity=0,
        macro_config={**pins, "guardring": "ordinary"},
        placement_config=PlacementConfig(verbosity=0, channel_x=10.0, channel_y=channel_y, max_channel_y=60.0),
        router_config=RouterConfig.for_profile(resolve(pdk), verbosity=0, auto_mirror=professional or None),
    )
    assert result["verification"]["clean"], result["verification"]
    if professional:
        pair, = result["context"].metrics["diff_pairs"]
        assert {pair["p"], pair["n"]} == {"INP", "INN"} and pair["vias_p"] == pair["vias_n"] > 0
        assert not _unbalanced(result["context"].metrics)


@pytest.mark.parametrize("pdk", portable["PDKS"])
def test_process_defaults(pdk):
    profile = resolve(pdk)
    for hints in (None, {}, {"rows": {"XM1": 0}}, {"fixed": {"XM1": {"x": 1, "y": 2}}}):
        assert not explicit_native(profile, hints)
        assert not requested(hints)
    assert explicit_native(profile, {"routing_style": "compact"}) == profile.is_ihp
    assert requested({"routing_style": "unified"})
    for cell in portable["CASES"]:
        options = portable["context_options"](cell, pdk)
        assert "--hints" not in options
        if cell == "ota_5t":
            assert not options
        if profile.is_ihp:
            config_for(portable["source"](cell, pdk), profile)


@pytest.mark.parametrize("pdk", portable["PDKS"])
@pytest.mark.skipif(
    os.environ.get("MG_TEST_MULTI_PDK") != "1", reason="requires PDKs and verification decks"
)
def test_default_checked_ota(pdk):
    source = ROOT / "tests/netlists/unified" / (("ihp" if pdk in IHP else pdk) + ".spice")
    command = [
        str(ROOT / "scripts/mg"),
        "layout",
        "generate",
        str(source),
        "--pdk",
        pdk,
        "--layout-profile",
        "professional",
        "--pex-mode",
        "3",
        "--wait-s",
        "600",
    ]
    result = json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout)
    assert result["status"] == "PASS"
    assert portable["audit_context"](result, pdk, "ota_5t") == "ota_5t"
    result["metrics"]["internal_clean"] = False
    with pytest.raises(ValueError, match="physical"):
        portable["audit_context"](result, pdk, "ota_5t")
