"""Structural regression for the opt-in common routing policy."""

import hashlib
import runpy
from pathlib import Path

import klayout.db as db
import pytest

from mg.ihp_layout import verify_routes
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve
from mg.unified_layout import ADAPTERS, requested, transistor_sizes

portable = runpy.run_path(str(Path(__file__).parent / "benchmarks/portable.py"))
PDKS = portable["PDKS"]


@pytest.mark.parametrize("case", portable["CASES"])
def test_portable_mos_sizing(case):
    signatures = []
    for pdk in PDKS:
        profile = resolve(pdk)
        spec = validate_layout_netlist(portable["source"](case, pdk), profile)
        sizes = transistor_sizes(spec, ADAPTERS[profile.name])
        signatures.append(
            [
                (d["name"], d["kind"], d["nodes"], sizes.get(d["name"]))
                for d in spec["devices"]
            ]
        )
    assert signatures[0]
    assert all(s == signatures[0] for s in signatures)


def test_no_implicit_fallback():
    assert not requested({"routing_style": "compact"})
    assert requested({"routing_style": "unified"})
    with pytest.raises(ValueError):
        portable["source"]("../bad", "sky130A")
    with pytest.raises(ValueError, match="routing direction"):
        portable["signature"](
            {
                "backend": "unified",
                "verification": {"clean": True},
                "routing": [
                    {"net": "INP", "layer": 3, "start_nm": [0, 0], "end_nm": [100, 0]}
                ],
            }
        )


@pytest.mark.parametrize("pdk", PDKS)
def test_missing_cut_is_an_open(tmp_path, pdk):
    tech = ADAPTERS[resolve(pdk).name]
    layout = db.Layout()
    cell = layout.create_cell("probe")
    path = tmp_path / "probe.gds"
    for mask in (tech.metals[2], tech.metals[3]):
        cell.shapes(layout.layer(*mask)).insert(db.Box(0, 0, 600, 600))
    terminals = [("a", "n", 2, 200, 200), ("b", "n", 3, 400, 400)]
    layout.write(str(path))
    assert verify_routes(path, terminals, tech=tech)["opens"] == ["n"]
    cell.shapes(layout.layer(*tech.vias[1])).insert(db.Box(200, 200, 400, 400))
    layout.write(str(path))
    assert verify_routes(path, terminals, tech=tech)["clean"]


def test_hybrid_pcell_provenance(tmp_path):
    path = tmp_path / "mos_pcells" / "0" / "primitive.gds"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"reference")
    channel = dict(
        kind="nmos",
        length_nm=300,
        width_nm=500,
        source="mos_pcells/0/primitive.gds",
        gds_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    generator = dict(mos="mg.device_generator.pcell", channels=[channel])
    unit = dict(kind="nmos", channel_nm=[300, 500])
    snapshot = dict(devices={"XM1": unit})
    check = portable["audit_channels"]
    check(snapshot, generator, tmp_path)
    unit["channel_nm"] = [300, 600]
    with pytest.raises(ValueError, match="placed channels"):
        check(snapshot, generator, tmp_path)
    unit["channel_nm"] = [300, 500]
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed PCell"):
        check(snapshot, generator, tmp_path)
    channel["source"] = "../primitive.gds"
    with pytest.raises(ValueError, match="artifact path"):
        check(snapshot, generator, tmp_path)


@pytest.mark.parametrize("pdk", PDKS)
def test_nominal_sizing_preserves_logical_fixtures(pdk):
    profile = resolve(pdk)
    changed = []
    for cell in portable["CASES"]:
        original = portable["source"](cell, pdk)
        resized = portable["nominal_source"](cell, pdk)
        if original == resized:
            continue
        changed.append(cell)
        before, after = (validate_layout_netlist(s, profile) for s in (original, resized))
        transistor_sizes(after, ADAPTERS[profile.name])
        assert [(d["name"], d["nodes"], d["model"]) for d in before["devices"]] == [
            (d["name"], d["nodes"], d["model"]) for d in after["devices"]
        ]
    expected = {
        "gf180mcuD": set(),
        "sky130A": {"vref_bgr_1v2", "telescopic_ota", "ldo", "esd_clamp"},
    }
    assert set(changed) == expected.get(pdk, {"current_mirror", "ldo", "vref_bgr_1v2"})
