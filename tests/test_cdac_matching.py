"""Binary capacitor matching and schematic-compatible extracted interfaces."""

from pathlib import Path

import pytest

from mg.checks import _align_pex_ports
from mg.hybrid import _signal_direction
from mg.centroid import candidates
from mg.netlist_check import expand_cap_multipliers, validate_layout_netlist
from mg.pdk_profile import resolve


def _capacitor_source(multiplier):
    return (
        ".subckt bank top bit vss\n"
        "XC1 top bit cap_mim_2f0_m4m5_noshield c_width=10u c_length=10u\n"
        f"+ {multiplier}\n"
        "XC2 top vss cap_mim_2f0_m4m5_noshield c_width=10u c_length=10u\n"
        ".ends bank\n"
    )


def test_capacitor_multiplier_expands_once_and_preserves_terminal_order():
    profile = resolve("gf180mcuD")
    source = _capacitor_source("M = 4")
    expanded = expand_cap_multipliers(source, profile)
    assert expand_cap_multipliers(expanded, profile) == expanded
    assert expanded.count(" top bit cap_mim") == 4
    assert expanded.count(" top vss cap_mim") == 1
    assert validate_layout_netlist(source, profile)["metrics"]["devices"] == 5


@pytest.mark.parametrize("param", ["m=0", "m=1.5", "m=-2", "m=2 m=3", "m={a}"])
def test_bad_capacitor_multipliers_block_layout(param):
    with pytest.raises(ValueError, match="CAP_MULTIPLIER"):
        validate_layout_netlist(_capacitor_source(param), resolve("gf180mcuD"))


def _caps(nets, reverse=False):
    result = []
    for i, net in enumerate(nets):
        nodes = (net, "plate") if reverse else ("plate", net)
        result.append(dict(name=f"XC{i}", model="mim", layout=True, kind="cap", nodes=nodes,
                           params={"c_width": "10u", "c_length": "10u"}))
    return result


@pytest.mark.parametrize("reverse", [True, False])
def test_binary_bank_uses_connectivity_and_preserves_termination(reverse):
    devices = _caps("cxbcacbc", reverse)
    group, = candidates(devices, {"X"}, set(), False)
    assert group["common_plate"] == "PLATE"
    assert group["plate_index"] == int(reverse)
    assert group["branch_nets"] == ["A", "B", "C"]
    assert group["counts"] == [1, 2, 4]
    assert group["termination"] == ["XC1"]
    assert sorted(group["members"] + group["termination"]) == [t["name"] for t in devices]
    for net in "abc":
        assert _signal_direction(net, {}, [], devices) == "INOUT"


@pytest.mark.parametrize("nets", ["abbccccc", "abbccxxx", "abbcccdx", "xxxx", "abx"])
def test_nonbinary_or_unterminated_bank_is_not_split(nets):
    assert all(not g["termination"] for g in candidates(_caps(nets), {"X"}, set(), False))


def test_mixed_plates_are_not_regrouped():
    caps = _caps("abbccccx")
    caps[-1]["nodes"] = ("other", "x")
    group, = candidates(caps, {"X"}, set(), False)
    assert group["counts"] == [1, 2, 4]
    assert "XC7" not in group["members"] and not group["termination"]


@pytest.mark.parametrize("pdk,unit", [
    ("gf180mcuD", "cap_mim_2f0_m2m3_noshield c_width=10u c_length=10u"),
    ("sky130A", "sky130_fd_pr__cap_mim_m3_1 w=10 l=10"),
    ("ihp-sg13g2", "cap_cmim w=10u l=10u"),
    ("ihp-sg13cmos5l", "cap_cmomf w=10u l=10u"),
])
def test_multiplied_and_explicit_spice_have_the_same_binary_intent(pdk, unit):
    def bank(cards):
        text = ".subckt test t a b c d e vss\n" + "\n".join(cards) + "\n.ends test\n"
        spec = validate_layout_netlist(text, resolve(pdk))
        group, = spec["metrics"]["centroid_candidates"]
        assert group["role"] == "binary_capacitor_bank"
        assert group["status"] == "NOT RUN"
        assert group["counts"] == [1, 2, 4, 8, 16]
        assert group["branch_nets"] == list("ABCDE")
        assert len(set(group["members"])) == 31
        assert group["termination"] == ["XCref"]

    reference = f"XCref t vss {unit}"
    order = zip("dceba", [8, 4, 16, 2, 1])
    bank([reference] + [f"XC{k} t {k} {unit} m={n}" for k,n in order])
    bank([f"XC{k}_{i} T {k} {unit}" for j,k in enumerate("abcde") for i in range(2**j)] + [reference])


def test_plate_orientation_models_and_dimensions_bound_the_array():
    devices = _caps("aabbccdef")
    devices[0]["params"]["c_length"] = "10000n"
    devices[6]["model"] = "other"
    devices[7]["params"]["c_width"] = "11u"
    devices[8]["nodes"] = ("f", "plate")
    group, = candidates(devices, {"VSS"}, set(), False)
    assert group["counts"] == [2, 2, 2]
    assert group["members"] == [d["name"] for d in devices[:6]]


def test_two_odd_branches_are_not_claimed_as_placed():
    group, = candidates(_caps("abcc"), {"VSS"}, set(), False)
    assert group["status"] == "NOT AVAILABLE" and "odd" in group["reason"]


def test_differential_banks_sharing_bit_lines_are_independent():
    units = []
    for index, branch in enumerate("abbcccc"):
        for plate in ("top_p", "top_n"):
            device = _caps(branch)[0]
            units.append(dict(device, name=f"XC{index}_{plate}", nodes=(plate, branch)))
    for order in (units, units[::-1]):
        groups = candidates(order, {"VSS"}, set(), False)
        assert [g["common_plate"] for g in groups] == ["TOP_N", "TOP_P"]
        assert all(g["counts"] == [1, 2, 4] for g in groups)
        assert len({name for group in groups for name in group["members"]}) == 14


def test_resistor_bank_requires_distinct_connections():
    source = """.subckt rbank a b vss
XR1 a vss vss ppolyf_u_1k r_width=1u r_length=10u
XR2 b vss vss ppolyf_u_1k r_width=1u r_length=10u
.ends rbank
"""
    spec = validate_layout_netlist(source, resolve("gf180mcuD"))
    bank, = spec["metrics"]["centroid_candidates"]
    assert bank["role"] == "resistor_bank" and bank["members"] == ["XR1", "XR2"]


def test_ota_topology_is_visible_before_placement():
    source = (Path(__file__).parent / "netlists/ota_5t.spice").read_text()
    spec = validate_layout_netlist(source, resolve("gf180mcuD"))
    assert {g["role"] for g in spec["metrics"]["centroid_candidates"]} == {
        "current_mirror", "differential_pair"
    }


def test_pex_ports_follow_source_without_rewiring(tmp_path):
    src, pex = tmp_path / "demo.spice", tmp_path / "demo.pex.spice"
    src.write_text(".subckt demo top b0\n+ b1 b2 vss\n.ends\n")
    body = "R1 vss vss.t0 35\nC1 b1 top 3f\n.ends\n"
    pex.write_text(".subckt demo vss top b0 b1 b2\n" + body)
    _align_pex_ports(pex, src, "DEMO", "demo")
    assert pex.read_text() == ".subckt demo top b0 b1 b2 vss\n" + body


@pytest.mark.parametrize("header", [
    ".subckt demo vss top a",
    ".subckt demo vss top top",
    ".subckt demo vss top b params: gain=1",
    ".subckt other vss top b",
    ".subckt child a b\n.ends\n.subckt demo vss top b",
])
def test_pex_never_masks_mismatch_or_drops_parameters(tmp_path, header):
    src, pex = tmp_path / "demo.spice", tmp_path / "demo.pex.spice"
    src.write_text(".subckt demo top b vss\n.ends\n")
    original = header + "\n.ends\n"
    pex.write_text(original)
    _align_pex_ports(pex, src, "demo", "demo")
    assert pex.read_text() == original


def test_capacitor_expansion_is_bounded_by_memory_instead_of_digit_count():
    profile = resolve("gf180mcuD")
    expanded = expand_cap_multipliers(_capacitor_source("m=10000"), profile)
    assert expanded.count(" top bit cap_mim") == 10000
    with pytest.raises(ValueError, match="64 MiB"):
        expand_cap_multipliers(_capacitor_source("m=1000000000"), profile)
