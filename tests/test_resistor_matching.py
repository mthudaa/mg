"""Check the resistor reduction independently of placement and foundry tools."""

from copy import deepcopy

import pytest

from mg.centroid import bundle
from mg.hybrid import options
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve
from mg.resistor_array import select
from mg.resistor_matching import validate_replacement, write_reference
from mg.unified_layout import ADAPTERS


def _select(text, profile, **overrides):
    spec = validate_layout_netlist(text, profile)
    hints = dict(routing_style="hybrid", **overrides)
    devices = spec["devices"]
    return select(devices, spec["metrics"]["ports"], "VSS", None, options(hints, devices))


def _expand(tmp_path, profile, text):
    (bank,), pending = _select(text, profile)
    assert not pending
    group = dict(role="matched_resistor",
                 parents=[d["name"] for d in bank["parents"]],
                 unit_groups=[[d["name"] for d, _, _ in cells] for cells in bank["segments"]],
                 midpoints=[[seg[0][2], seg[2][2]] for seg in bank["segments"]])
    return write_reference(text, [group], tmp_path, profile)


@pytest.mark.parametrize("pd", list(ADAPTERS))
@pytest.mark.parametrize("n", [2, 3, 4, 8])
def test_resistance_preserving_banks(pd, n, tmp_path):
    p = resolve(pd)
    text, hints = bundle(p, "res", [4]*n, connection="matched")
    assert hints["resistor_matching"] == "matched"
    expanded, mapping = _expand(tmp_path, p, text)
    assert (tmp_path / "original.spice").read_text() == text
    assert (tmp_path / "resistor_units.spice").read_text() == expanded
    assert len(mapping) == n
    assert not _select(expanded, p)[0]
    midpoints = {net for row in mapping.values() for net in row["midpoints"]}
    assert len(midpoints) == n*2
    assert len(validate_layout_netlist(expanded, p)["devices"]) == 4*n


@pytest.mark.parametrize("kind,counts", [("cap", [4, 4]), ("res", [2, 2]), ("res", [4, 8])])
def test_invalid_unit_counts(kind, counts):
    with pytest.raises(ValueError, match="four cells"):
        bundle(resolve("gf180mcuD"), kind, counts, connection="matched")


SOURCE = """.subckt mixed VIN VOUT VSS
XR1 VIN mbgrm0_0_0 VSS ppolyf_u_1k r_width=1u
+ r_length=10u
XR2 mbgrm0_0_0 VOUT VSS ppolyf_u_1k r_width=1u r_length=10u
XR3 VOUT VSS VSS ppolyf_u_1k r_width=1u r_length=5u
XC1 VOUT VSS cap_mim_2f0_m4m5_noshield c_width=5u c_length=5u
.ends mixed
"""


def test_select_compatible_only_and_route_fixed_group():
    p = resolve("gf180mcuD")
    (bank,), pending = _select(SOURCE, p, groups=[
        dict(members=["xr1", "XR2"], region="left", matching="common_centroid")
    ])
    assert [d["name"] for d in bank["parents"]] == ["XR1", "XR2"]
    assert not pending and bank["region"] == "left"
    assert not _select(SOURCE, p, resistor_matching="off")[0]
    banks, _ = _select(SOURCE, p, resistor_matching="matched")
    assert sorted(len(b["parents"]) for b in banks) == [1, 2]
    with pytest.raises(ValueError, match="identical"):
        _select(SOURCE, p, resistor_matching="matched", groups=[
            dict(members=["XR1", "XR3"], matching="common_centroid")
        ])


@pytest.mark.parametrize("fault", ["body", "width", "node", "private", "extra", "unrelated", "ports"])
def test_reference_must_reduce_to_original(fault, tmp_path):
    p = resolve("gf180mcuD")
    expanded, mapping = _expand(tmp_path, p, SOURCE)
    assert set(mapping) == {"XR1", "XR2"}
    assert mapping["XR1"]["midpoints"][0].upper() != "MBGRM0_0_0"
    before = validate_layout_netlist(SOURCE, p)
    after = validate_layout_netlist(expanded, p)
    changed = deepcopy(after)
    first = changed["devices"][0]
    if fault == "body":
        first["nodes"][2] = "VIN"
    if fault == "width":
        first["params"]["r_width"] = "2u"
    if fault == "node":
        first["nodes"][1] = "VOUT"
    if fault == "private":
        mapping["XR1"]["midpoints"][0] = "vin"
    if fault == "extra":
        changed["devices"].append(dict(first, name="XR_EXCESS"))
    if fault == "unrelated":
        changed["devices"][-1]["nodes"][0] = "VIN"
    if fault == "ports":
        changed["metrics"]["ports"].reverse()
    with pytest.raises(ValueError):
        validate_replacement(before, changed, mapping)


def test_equivalent_dimensions_and_incompatible_models():
    p = resolve("gf180mcuD")
    changed = SOURCE.replace("r_width=1u r_length=10u", "r_width=1000n r_length=1.0e-5")
    (bank,), _ = _select(changed, p)
    assert len(bank["parents"]) == 2
    assert not _select(changed.replace("ppolyf_u_1k", "ppolyf_u", 1), p)[0]


def test_parallel_and_lab4_do_not_expand_in_auto():
    p = resolve("gf180mcuD")
    text, _ = bundle(p, "res", [4, 4])
    assert not _select(text, p)[0]
    text, _ = bundle(p, "res", [8]*4, connection="series")
    (bank,), _ = _select(text, p)
    assert "parents" not in bank and len(bank["segments"]) == 4
