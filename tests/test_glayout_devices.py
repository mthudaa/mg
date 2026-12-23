"""Physical contracts for the shared gLayout MOS generator."""

import klayout.db as db
import pytest

from mg import device_generator
from mg.design_context import Device
from mg.glayout_devices import draw_bridges, geometry, mapped_pdk, mos, sg13_mapped_pdk, strap_sources
from mg.ihp_context import SG13Technology
from mg.matching.layout import matched_row
from mg.pdk_profile import resolve
from mg.placement_engine import PlacementConfig, build_device
from mg.unified_layout import ADAPTERS

PDKS = tuple(ADAPTERS)
IHP = ("ihp-sg13g2", "ihp-sg13cmos5l")


def regions(layout, cell):
    return {
        (info.layer, info.datatype): db.Region(cell.begin_shapes_rec(layout.layer(info))).merged()
        for info in layout.layer_infos()
    }


def assert_channels(masks, pdk, width, length, count):
    active = masks[pdk.get_glayer("active_diff")]
    poly = masks[pdk.get_glayer("poly")]
    gates = list((active & poly).merged().each())
    assert len(gates) == count
    for gate in gates:
        assert gate.is_box()
        assert (gate.bbox().height(), gate.bbox().width()) == (width, length)


@pytest.mark.parametrize("name", PDKS)
@pytest.mark.parametrize("kind", ["nmos", "pmos"])
def test_all_entry_points_use_same_contacted_master(name, kind, tmp_path):
    """Locked slots, exported cells and Hybrid reference GDS agree on all masks."""
    profile = resolve(name)
    pdk = mapped_pdk(profile)
    model = ADAPTERS[name].models[int(kind == "pmos")]
    device = Device("M1", model, kind, width=1.0, length=0.5)
    tech = SG13Technology(profile) if name in IHP else pdk
    fixed = build_device(tech, device, PlacementConfig(profile=profile))
    fixed_masks = regions(*geometry(fixed, "fixed"))
    spec = device_generator.spec_for(dict(pdk=name, kind=kind + "_lv", width_um=1.0, length_um=0.5))
    assert spec["model"] == model
    layout, cell, pins = device_generator.native(spec, profile, tmp_path)
    assert list(pins) == list("DGSB")
    exported = regions(layout, cell)
    channel, info = device_generator.mos_channel(
        profile, ADAPTERS[name], kind, 1000, 500, tmp_path / "reference"
    )
    assert (channel.width(), channel.height()) == (500, 1000)
    assert info["provider"] == "gLayout"
    master = db.Layout()
    master.read(str(tmp_path / "reference" / "primitive.gds"))
    hybrid = regions(master, master.top_cell())
    assert fixed_masks.keys() == hybrid.keys()
    # Only the exported cell has its SKY130 drain bridges. A routed layout gets them after routing.
    bridged = regions(*geometry(draw_bridges(mapped_pdk(profile), fixed), "bridged"))
    assert bridged.keys() == exported.keys()
    for layer, mask in fixed_masks.items():
        assert (mask ^ hybrid[layer]).is_empty()
    for layer, mask in bridged.items():
        assert (mask ^ exported[layer]).is_empty()
    assert_channels(fixed_masks, pdk, 1000, 500, 1)


@pytest.mark.parametrize("name", IHP)
@pytest.mark.parametrize("kind", ["nmos", "pmos"])
def test_sg13_uses_real_glayout_mapped_cells(name, kind):
    from glayout import MappedPDK

    pdk = sg13_mapped_pdk(name)
    assert isinstance(pdk, MappedPDK)
    assert pdk.grid_size == resolve(name).manufacturing_grid_um
    assert "met5" not in pdk.glayers
    pdk.activate()
    for cell in (
        mos(pdk, kind, width=0.3, length=0.13, fingers=4, with_dummy=True),
        matched_row(pdk, kind, "ABBA", width=0.3, length=0.13, dummies=True),
    ):
        masks = regions(*geometry(cell, "array"))
        assert not set(masks).intersection({(999, 0), (999, 1), (32, 0)})
        assert all(port.layer[0] != 999 for port in cell.ports.values())
        assert ((31, 0) in masks) == (kind == "pmos")
        assert_channels(masks, pdk, 300, 130, 6)
        for mask in masks.values():
            assert mask.grid_check(5, 5).is_empty()


@pytest.mark.parametrize(
    "name,width,length",
    [
        ("gf180mcuD", 0.22, 0.28),
        ("sky130A", 0.42, 0.15),
        ("ihp-sg13g2", 0.15, 0.13),
        ("ihp-sg13cmos5l", 0.15, 0.13),
    ],
)
def test_minimum_channels_and_multifinger_sizing(name, width, length):
    pdk = mapped_pdk(resolve(name))
    cell = mos(pdk, "nmos", width=width, length=length, fingers=2, multipliers=2)
    assert_channels(regions(*geometry(cell, "m")), pdk, round(width * 1000), round(length * 1000), 4)


def test_invalid_process_or_implicit_size_change_is_rejected():
    with pytest.raises(ValueError, match="No SG13 layer mapping"):
        sg13_mapped_pdk("sky130A")
    pdk = sg13_mapped_pdk(IHP[1])
    for parameters in (
        dict(width=0.305, length=0.13),
        dict(width=0.3, length=0.12),
        dict(width=0.3, length=0.13, fingers=0),
        dict(width=0.3, length=0.13, dnwell=True),
    ):
        with pytest.raises(ValueError):
            mos(pdk, "nmos", **parameters)


@pytest.mark.parametrize("name", IHP)
def test_high_voltage_array_cannot_substitute_a_nominal_master(name):
    from mg.placement_engine import UnsupportedDeviceError, _build_array

    device = Device("M1", "sg13_hv_nmos", "nmos", width=1.0, length=0.5)
    with pytest.raises(UnsupportedDeviceError, match="sg13_hv_nmos"):
        _build_array(SG13Technology(resolve(name)), device, ["A", "B", "B", "A"], False)


def _source_drain_columns(masks, pdk):
    """Contact boxes on gate-bearing diffusion, grouped by (diffusion, column)."""
    active = masks[pdk.get_glayer("active_diff")]
    poly = masks[pdk.get_glayer("poly")]
    columns = {}
    for index, strip in enumerate(active.interacting(poly).each()):
        for cut in (masks[pdk.get_glayer("mcon")] & db.Region(strip)).each():
            box = cut.bbox()
            columns.setdefault((index, box.center().x), []).append(box)
    return columns


@pytest.mark.parametrize("kind", ["nmos", "pmos"])
@pytest.mark.parametrize("width,fingers", [(0.42, 1), (1.0, 2), (5.0, 4)])
def test_sky130_source_reaches_its_bus_in_metal(kind, width, fingers):
    pdk = mapped_pdk(resolve("sky130A"))
    cell = mos(pdk, kind, width=width, length=0.5, fingers=fingers)
    metal = regions(*geometry(cell, "m"))[pdk.get_glayer("met2")]

    def bus(name):
        x, y = (round(1000 * v) for v in cell.ports[f"multiplier_0_{name}_W"].center)
        return metal.interacting(db.Region(db.Box(x, y - 5, x + 10, y + 5)))

    source, drain = bus("source"), bus("drain")
    assert source.count() == drain.count() == 1
    assert (source & drain).is_empty()
    # the bus is one piece with every source finger and none of the drain fingers
    fingers_on_bus = source & db.Region(db.Box(-50_000, -100, 50_000, 100))
    assert fingers_on_bus.count() == fingers // 2 + 1
    assert drain.bbox().height() < 500


def test_matched_rows_and_other_processes_are_not_strapped():
    pdk = mapped_pdk(resolve("sky130A"))
    row = matched_row(pdk, "nmos", "ABBA", width=2, length=0.5)
    masks = regions(*geometry(row, "m"))
    channels = masks[pdk.get_glayer("active_diff")].interacting(masks[pdk.get_glayer("poly")])
    fingers = list(masks[pdk.get_glayer("met2")].interacting(channels).each())
    assert len(fingers) == 8
    assert all(f.is_box() and f.bbox().height() == 2000 for f in fingers)
    gf180 = mapped_pdk(resolve("gf180mcuD"))
    cell = mos(gf180, "nmos", width=2, length=0.5)
    assert strap_sources(gf180, cell) is cell


@pytest.mark.parametrize("kind", ["nmos", "pmos"])
@pytest.mark.parametrize("width,cuts", [(0.42, 1), (0.63, 2), (1.0, 3), (2.0, 6), (5.0, 14)])
def test_sky130_source_drain_columns_are_fully_contacted(kind, width, cuts):
    """gLayout drops one cut per stripe; at 185 or 585 ohm each that dominates RS and RD."""
    pdk = mapped_pdk(resolve("sky130A"))
    enclosure = round(1000 * pdk.get_grule("mcon", "active_diff")["min_enclosure"])
    for cell, stripes in (
        (mos(pdk, kind, width=width, length=0.5, fingers=2, multipliers=2), 6),
        (matched_row(pdk, kind, "ABBA", width=width, length=0.5, dummies=True), 12),
    ):
        masks = regions(*geometry(cell, "m"))
        columns = _source_drain_columns(masks, pdk)
        assert len(columns) == stripes
        assert {len(boxes) for boxes in columns.values()} == {cuts}
        contacts = db.Region([box for boxes in columns.values() for box in boxes])
        assert (contacts.sized(enclosure) - masks[pdk.get_glayer("active_diff")]).is_empty()
        assert (contacts - masks[pdk.get_glayer("met1")]).is_empty()
        assert masks[pdk.get_glayer("mcon")].space_check(170).is_empty()
        assert contacts.grid_check(5, 5).is_empty()
        assert_channels(masks, pdk, round(width * 1000), 500, 6 if stripes == 12 else 4)
