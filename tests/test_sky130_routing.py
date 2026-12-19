"""sky130A routing: the layer map, the routing policy and the per-PDK rules.

gLayout's sky130 mapping *shifts* names: glayer ``met1`` is the physical li1,
``met2`` is physical met1, and so on (glayout/pdk/sky130_mapped/
sky130_mapped.py, ``sky130_glayer_mapping``).  Everything here pins what that
means for the router, and that GF180 behaviour did not move.

Rule values are the sky130A_mr.drc (KLayout) and Magic sky130A.tech numbers;
the rule IDs are in src/mg/pdk_rules.py next to each value.
"""
import os
import re
from pathlib import Path

import pytest

from mg import pdk_profile
from mg.router import RouterConfig

SKY = "sky130A"
GF = "gf180mcuD"

# physical name, GDS (layer, datatype) -- PDK sky130A.lyp / sky130A.map
PHYSICAL_GDS = {
    "li1": (67, 20), "mcon": (67, 44), "met1": (68, 20), "via": (68, 44),
    "met2": (69, 20), "via2": (69, 44), "met3": (70, 20), "via3": (70, 44),
    "met4": (71, 20), "licon1": (66, 44), "poly": (66, 20), "diff": (65, 20),
    "tap": (65, 44), "nsdm": (93, 44), "psdm": (94, 20), "nwell": (64, 20),
    "pwell": (64, 44), "dnwell": (64, 18),
    "li1_pin": (67, 16), "met1_pin": (68, 16), "met2_pin": (69, 16),
    "met3_pin": (70, 16), "met4_pin": (71, 16),
}


def _glayout(name):
    glayout = pytest.importorskip("glayout")
    return getattr(glayout, name)


@pytest.fixture(scope="module")
def sky_pdk():
    pdk = _glayout("sky130")
    pdk.activate()
    return pdk


@pytest.fixture(scope="module")
def gf_pdk():
    pdk = _glayout("gf180")
    pdk.activate()
    return pdk


def _mapping_source():
    glayout = pytest.importorskip("glayout")
    path = Path(glayout.__file__).parent / "pdk" / "sky130_mapped" / "sky130_mapped.py"
    return path.read_text()


# ── 1. layer map ─────────────────────────────────────────────────────


def test_profile_layer_map_exists_with_accessors():
    p = pdk_profile.load(SKY)
    lm = p.layer_map
    assert lm["met1"]["physical"] == "li1"
    assert p.physical_layer("met2") == "met1"
    assert p.physical_layer("met5") == "met4"
    assert p.physical_layer("via1") == "mcon"
    assert p.layer_gds("met1") == (67, 20)
    assert p.glayer_for_physical("li1") == "met1"
    assert p.glayer_for_physical("met4") == "met5"


def test_layer_map_agrees_with_glayout_mapping(sky_pdk):
    p = pdk_profile.load(SKY)
    for glayer, entry in p.layer_map.items():
        if entry.get("gds") is None:
            continue
        got = tuple(sky_pdk.get_glayer(glayer))
        assert got == tuple(entry["gds"]), glayer
        assert got == PHYSICAL_GDS[entry["physical"]], glayer


def test_layer_map_names_agree_with_the_mapping_file():
    """glayer -> physical name straight from sky130_glayer_mapping."""
    src = _mapping_source()
    block = src.split("sky130_glayer_mapping = {", 1)[1].split("}", 1)[0]
    mapping = dict(re.findall(r'"([\w+/]+)":\s*"(\w+)"', block))
    p = pdk_profile.load(SKY)
    for glayer, entry in p.layer_map.items():
        if glayer in mapping:
            assert entry["physical"] == mapping[glayer], glayer
    # and the five routing metals + four cuts are all described
    for g in ("met1", "met2", "met3", "met4", "met5",
              "via1", "via2", "via3", "via4"):
        assert g in p.layer_map and g in mapping


def test_layer_map_matches_installed_pdk_layer_numbers():
    root = Path(os.environ.get("PDK_ROOT", "")) / SKY / "libs.tech" / "klayout" / "tech"
    lyp = root / "sky130A.lyp"
    if not lyp.exists():
        pytest.skip("sky130A klayout layer properties not installed")
    text = lyp.read_text()
    numbers = {}
    for blk in re.findall(r"<properties>(.*?)</properties>", text, re.S):
        n = re.search(r"<name>(\w+)\.drawing", blk)
        s = re.search(r"<source>(\d+)/(\d+)@", blk)
        if n and s:
            numbers[n.group(1)] = (int(s.group(1)), int(s.group(2)))
    p = pdk_profile.load(SKY)
    for glayer, entry in p.layer_map.items():
        phys = entry["physical"]
        if entry.get("gds") is None or phys not in numbers:
            continue
        assert tuple(entry["gds"]) == numbers[phys], (glayer, phys)


def test_gf180_has_no_layer_map_and_identity_accessors():
    p = pdk_profile.load(GF)
    assert p.layer_map == {}
    assert p.physical_layer("met5") == "met5"      # identity: nothing shifted
    assert p.routing_policy == {}


# ── 2. routing policy ────────────────────────────────────────────────


def test_sky130_policy_is_li1_local_general_met1_to_met4_rails_on_met4():
    pol = pdk_profile.load(SKY).routing_policy
    # glayer names; physical in the comments
    assert pol["device_connection_layers"] == ["met1", "met2"]   # li1, met1
    assert pol["routing_layers"] == ["met2", "met3", "met4", "met5"]  # met1..met4
    assert pol["supply_rail_layer"] == "met5"                    # met4, 47 mohm/sq
    assert pol["local_only_layers"] == ["met1"]                  # li1
    assert "met1" not in pol["routing_layers"]


def test_rail_layer_is_a_lowest_resistance_mapped_metal():
    p = pdk_profile.load(SKY)
    sheet = {g: p.layer_map[g]["sheet_ohm_sq"] for g in
             ("met1", "met2", "met3", "met4", "met5")}
    assert sheet == {"met1": 12.8, "met2": 0.125, "met3": 0.125,
                     "met4": 0.047, "met5": 0.047}
    rail = p.routing_policy["supply_rail_layer"]
    assert sheet[rail] == min(sheet.values())


def test_for_profile_selects_sky130_policy():
    cfg = RouterConfig.for_profile(pdk_profile.load(SKY))
    assert cfg.routing_layers == ["met2", "met3", "met4", "met5"]
    assert cfg.device_connection_layers == ["met1", "met2"]
    assert cfg.supply_rail_layer == "met5"
    assert cfg.local_only_layers == ["met1"]


def test_for_profile_caller_override_wins():
    cfg = RouterConfig.for_profile(pdk_profile.load(SKY),
                                   supply_rail_layer="met4",
                                   routing_layers=["met2", "met3", "met4"])
    assert cfg.supply_rail_layer == "met4"
    assert cfg.routing_layers == ["met2", "met3", "met4"]


def test_li1_cannot_be_a_general_routing_layer_on_sky130(sky_pdk):
    from mg.pdk_rules import get_rules
    rules = get_rules(sky_pdk)
    bad = RouterConfig.for_profile(pdk_profile.load(SKY),
                                   routing_layers=["met1", "met2", "met3"],
                                   access_layer="met2")
    with pytest.raises(ValueError, match="local-only"):
        bad.validate_layers(rules)
    good = RouterConfig.for_profile(pdk_profile.load(SKY))
    good.validate_layers(rules)      # the default policy is accepted


def test_gf180_for_profile_is_the_historical_default():
    a = RouterConfig.for_profile(pdk_profile.load(GF))
    b = RouterConfig()
    for key in ("routing_layers", "device_connection_layers", "supply_rail_layer",
                "access_layer", "width_multiplier", "power_width_multiplier",
                "margin", "via_cost", "ripup_iterations"):
        assert getattr(a, key) == getattr(b, key), key
    assert a.local_only_layers == []


def test_gf180_router_defaults_unchanged():
    cfg = RouterConfig()
    assert cfg.routing_layers == ["met2", "met3", "met4", "met5"]
    assert cfg.device_connection_layers == ["met1", "met2"]
    assert cfg.supply_rail_layer == "met5"
    assert cfg.access_layer == "met3"
    assert cfg.local_only_layers == []


# ── 3. rules: width / spacing / area / vias ──────────────────────────

# glayer -> (min_width, min_spacing, min_area): the physical rule in the
# comment is the sky130A_mr.drc rule.
SKY_RULES = {
    "met1": (0.17, 0.17, 0.0561),    # li.1, li.3, li.6
    "met2": (0.14, 0.14, 0.083),     # m1.1, m1.2, m1.6
    "met3": (0.14, 0.14, 0.0676),    # m2.1, m2.2, m2.6
    "met4": (0.30, 0.30, 0.24),      # m3.1, m3.2, m3.6
    "met5": (0.30, 0.30, 0.24),      # m4.1, m4.2, m4.4a
}


def test_sky130_min_area_values(sky_pdk):
    from mg.pdk_rules import PDKRules
    rules = PDKRules(sky_pdk)
    for glayer, (_, _, area) in SKY_RULES.items():
        assert rules.min_area(glayer) == pytest.approx(area), glayer


def test_sky130_width_and_spacing_cover_the_deck(sky_pdk):
    """The router uses max(glayout, deck): never below a deck rule."""
    from mg.pdk_rules import PDKRules
    rules = PDKRules(sky_pdk)
    for glayer, (w, s, _) in SKY_RULES.items():
        assert rules.min_width(glayer) >= w - 1e-9, glayer
        assert rules.min_spacing(glayer) >= s - 1e-9, glayer


def test_sky130_via_rules_cover_the_deck(sky_pdk):
    from mg.pdk_rules import PDKRules
    rules = PDKRules(sky_pdk)
    # glayer via -> (cut width, cut spacing) of the physical cut:
    # ct.1_a/ct.2, via.1a_a/via.2, via2.1a_a/via2.2, via3.1_a/via3.2
    deck = {"via1": (0.17, 0.19), "via2": (0.15, 0.17),
            "via3": (0.20, 0.20), "via4": (0.20, 0.20)}
    for name, (cut, sep) in deck.items():
        v = rules._via_cache[name]
        assert v.cut_width >= cut - 1e-9, name
        assert v.cut_spacing >= sep - 1e-9, name


def test_min_area_comes_from_the_profile_not_a_gf180_table(sky_pdk):
    from mg.pdk_rules import PDKRules, top_metal_rules
    assert top_metal_rules("sky130") == (None, None)      # GF180-only table
    assert PDKRules(sky_pdk).min_area("met5") == pytest.approx(0.24)


def test_gf180_rules_unchanged(gf_pdk):
    from mg.pdk_rules import PDKRules
    rules = PDKRules(gf_pdk)
    # values measured on the tree before the sky130 port (PDKRules.summary())
    widths = {"met1": 0.23, "met2": 0.28, "met3": 0.28, "met4": 0.28}
    for m, w in widths.items():
        assert rules.min_area(m) == 0.0, m
        assert rules.min_width(m) == pytest.approx(w), m
        assert rules.min_spacing(m) == pytest.approx(0.30), m
    for v in rules._via_cache.values():
        assert (v.cut_width, v.cut_spacing) == pytest.approx((0.26, 0.36))
        assert (v.enclosure_lower, v.enclosure_upper) == pytest.approx((0.12, 0.12))
    assert rules.min_area("met5") == pytest.approx(0.5625)
    assert rules.min_width("met5") == pytest.approx(0.44)
    assert rules.min_spacing("met5") == pytest.approx(0.46)


# ── 4. router min-area audit ─────────────────────────────────────────
# boxes are (net, layer, xmin, ymin, xmax, ymax) in um


def test_min_area_audit_flags_a_small_isolated_island(sky_pdk):
    from mg.pdk_rules import PDKRules
    from mg.router import min_area_violations
    rules = PDKRules(sky_pdk)
    # met5 (physical met4) needs 0.24 um2: a 0.3 x 0.5 stub is 0.15
    out = min_area_violations(rules, [("N", "met5", 0.0, 0.0, 0.3, 0.5)])
    assert len(out) == 1 and out[0]["layer"] == "met5" and out[0]["net"] == "N"
    assert out[0]["area"] == pytest.approx(0.15, abs=1e-6)
    assert out[0]["required"] == pytest.approx(0.24)
    assert min_area_violations(rules, [("N", "met5", 0.0, 0.0, 0.3, 1.0)]) == []


def test_min_area_audit_merges_touching_same_net_shapes(sky_pdk):
    from mg.pdk_rules import PDKRules
    from mg.router import min_area_violations
    rules = PDKRules(sky_pdk)
    boxes = [("N", "met5", 0.0, 0.0, 0.3, 0.5), ("N", "met5", 0.0, 0.5, 0.3, 1.0)]
    assert min_area_violations(rules, boxes) == []        # 0.3 x 1.0 = 0.3
    other = [("N", "met5", 0.0, 0.0, 0.3, 0.5), ("M", "met5", 0.0, 0.5, 0.3, 1.0)]
    assert len(min_area_violations(rules, other)) == 2    # different nets: separate


def test_min_area_audit_counts_overlap_once(sky_pdk):
    from mg.pdk_rules import PDKRules
    from mg.router import min_area_violations
    rules = PDKRules(sky_pdk)
    boxes = [("N", "met5", 0.0, 0.0, 0.3, 0.6), ("N", "met5", 0.0, 0.0, 0.3, 0.6)]
    out = min_area_violations(rules, boxes)
    assert out and out[0]["area"] == pytest.approx(0.18, abs=1e-6)


def test_min_area_audit_is_silent_on_gf180_lower_metals(gf_pdk):
    from mg.pdk_rules import PDKRules
    from mg.router import min_area_violations
    rules = PDKRules(gf_pdk)
    assert min_area_violations(rules, [("N", "met3", 0.0, 0.0, 0.28, 0.1)]) == []
    # the GF180 top metal has MT.4 0.5625
    assert len(min_area_violations(rules, [("N", "met5", 0.0, 0.0, 0.44, 0.5)])) == 1


def test_vh_uses_the_shifted_physical_metal_numbers(sky_pdk):
    from mg.pdk_rules import get_rules
    rules = get_rules(sky_pdk)
    assert [rules.preferred_direction(f'met{i}') for i in range(2,6)] == ['V','H','V','H']
