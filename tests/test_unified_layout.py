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


@pytest.mark.parametrize("pdk,model,params,expected", [
    ("sky130A", "sky130_fd_pr__nfet_01v8", "W=0.42 L=0.15", (0.42, 0.15, 1)),
    ("gf180mcuD", "nfet_03v3", "W=0.22u L=0.28u", (0.22, 0.28, 1)),
    ("gf180mcuD", "nfet_03v3", "W=100u L=9.9u nf=20 m=8", (5.0, 9.9, 160)),
])
def test_mos_dimensions_follow_model(pdk, model, params, expected):
    text = f".subckt bank D G VSS\nXM1 D G VSS VSS {model} {params}\n.ends bank"
    spec = validate_layout_netlist(text, resolve(pdk))
    assert transistor_sizes(spec, ADAPTERS[pdk])["XM1"] == expected


def test_invalid_finger_width_is_rejected():
    text = ".subckt bank D G VSS\nXM1 D G VSS VSS nfet_03v3 W=1u L=0.28u nf=10\n.ends"
    with pytest.raises(ValueError, match="SIZE_RANGE"):
        validate_layout_netlist(text, resolve("gf180mcuD"))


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


@pytest.mark.parametrize("pdk", list(ADAPTERS))
def test_channel_cardinality_and_diagnostics(pdk):
    tech = ADAPTERS[pdk]
    profile = resolve(pdk)
    suffix = "" if pdk == "sky130A" else "u"

    def parse(width, gates, copies):
        card = (f"XM1 D G VSS VSS {tech.models[0]} W={width}{suffix} "
                f"L=0.5{suffix} {tech.fingers}={gates} m={copies}")
        return validate_layout_netlist(f".subckt bank D G VSS\n{card}\n.ends bank", profile)

    assert transistor_sizes(parse(1000, 100, 100), tech)["XM1"] == (10, 0.5, 10000)
    for width, gates, copies, reason in [
        (1, 0, 1, "FINGER_COUNT"), (1, "1.5", 1, "FINGER_COUNT"),
        (1, 1, 0, "MOS_MULTIPLICITY"), (1, 1, "2.5", "MOS_MULTIPLICITY"),
        (1.001, 1, 1, "MOS_GRID"), (2.01, 2, 1, "PCELL_GRID"),
    ]:
        with pytest.raises(ValueError, match=reason):
            parse(width, gates, copies)


@pytest.mark.parametrize("pdk,max_w,max_l", [
    ("gf180mcuD", 100, 50), ("sky130A", 99.99, 99.99),
    ("ihp-sg13g2", 10, 10), ("ihp-sg13cmos5l", 10, 10),
])
def test_pinned_channel_model_boundaries(pdk, max_w, max_l):
    tech = ADAPTERS[pdk]
    suffix = "" if pdk == "sky130A" else "u"
    for model in tech.models:
        device = resolve(pdk).device(model)
        assert (device.w_max_um, device.l_max_um) == (max_w, max_l)
    for w, length in [(2 * max_w, max_l), (2 * max_w + .02, max_l), (2 * max_w, max_l + .01)]:
        text = (f".subckt bank D G VSS\nXM1 D G VSS VSS {tech.models[0]} "
                f"W={w:g}{suffix} L={length:g}{suffix} {tech.fingers}=2 m=3\n.ends")
        if w / 2 > max_w or length > max_l:
            with pytest.raises(ValueError, match="SIZE_RANGE"):
                validate_layout_netlist(text, resolve(pdk))
        else:
            result = validate_layout_netlist(text, resolve(pdk))
            assert transistor_sizes(result, tech)["XM1"] == (max_w, max_l, 6)


@pytest.mark.parametrize("pdk", list(ADAPTERS))
def test_mos_parameter_sweep(pdk):
    """Each axis varies independently, with W chosen to preserve legal fingers."""
    profile = resolve(pdk)
    tech = ADAPTERS[pdk]
    suffix = "" if pdk == "sky130A" else "u"
    model = tech.models[0]
    rules = profile.device(model)

    def check(w, length, gates=1, copies=1):
        card = (f"XM1 D G VSS VSS {model} W={w}{suffix} L={length}{suffix} "
                f"{tech.fingers}={gates} m={copies}")
        text = f".subckt bank D G VSS\n{card}\n.ends bank"
        if w / gates < rules.w_min_um or length > rules.l_max_um:
            with pytest.raises(ValueError, match="SIZE_RANGE"):
                validate_layout_netlist(text, profile)
            return
        spec = validate_layout_netlist(text, profile)
        unit, drawn_l, channels = transistor_sizes(spec, tech)["XM1"]
        assert (unit, drawn_l, channels) == (w / gates, length, gates * copies)
        assert unit * channels == pytest.approx(w * copies)

    for w in (.22, .42, 1, 5, 10, 20, 50, 100, 200, 500, 1000):
        check(w, .5, max(1, int(w / 10)))
    for length in (rules.l_min_um, .5, 1, 2, 5, 10, 20, 50):
        check(1, length)
    for gates in (1, 2, 4, 8, 16, 20, 32, 64, 100):
        check(gates, .5, gates)
    for copies in (1, 2, 4, 8, 16, 32, 64, 100):
        check(1, .5, copies=copies)


@pytest.mark.parametrize("pdk", list(ADAPTERS))
def test_large_net_and_fanout_counts_are_advisory(pdk):
    profile = resolve(pdk)
    tech = ADAPTERS[pdk]
    suffix = "" if pdk == "sky130A" else "u"
    for n in (19, 32, 64, 128, 256, 512, 1024):
        lines = [".subckt bank D G VSS"]
        for i in range(n):
            drain = "D" if i == n - 1 else f"net{i}"
            source = "VSS" if i == 0 else f"net{i - 1}"
            lines.append(f"XM{i} {drain} G {source} VSS {tech.models[0]} W=1{suffix} L=0.5{suffix}")
        lines.append(".ends bank")
        spec = validate_layout_netlist("\n".join(lines), profile)
        assert spec["metrics"]["mos"] == n
        assert spec["metrics"]["nets"] == n + 2
        assert spec["metrics"]["max_signal_net_degree"] == n


@pytest.mark.parametrize("pdk", sorted(ADAPTERS))
def test_audit_checks_physical_glayout_dimensions_and_process(tmp_path, pdk):
    from mg.device_generator import mos_channel

    folder = tmp_path / "mos_pcells" / "0"
    _, ch = mos_channel(resolve(pdk), ADAPTERS[pdk], "nmos", 1000, 500, folder)
    ch["source"] = "mos_pcells/0/primitive.gds"
    generator = dict(mos="mg.glayout_devices.mos", provider="gLayout", channels=[ch])
    unit = dict(kind="nmos", channel_nm=[500, 1000])
    snapshot = dict(pdk=pdk, devices={"XM1": unit})
    check = portable["audit_channels"]
    check(snapshot, generator, tmp_path)
    mapped = ch["mapped_pdk"]
    ch["mapped_pdk"] = "other_process"
    with pytest.raises(ValueError, match="Wrong process"):
        check(snapshot, generator, tmp_path)
    ch["mapped_pdk"] = mapped
    # Matching metadata alone must not hide a different mask width.
    ch["width_nm"] = unit["channel_nm"][1] = 900
    with pytest.raises(ValueError, match="Wrong dimensions"):
        check(snapshot, generator, tmp_path)
