"""Series resistor topology, electrical identity and gradient cancellation."""

from random import Random

import pytest

from mg.centroid import bundle
from mg.hybrid import options
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve
from mg.resistor_array import divider_metrics, moments, pattern, recognize, select
from mg.unified_layout import ADAPTERS


def test_lab4_top_to_bottom():
    assert pattern(4, 8) == [
        [0, 1, 2, 3, 3, 2, 1, 0],
        [3, 0, 1, 2, 2, 1, 0, 3],
        [2, 3, 0, 1, 1, 0, 3, 2],
        [1, 2, 3, 0, 0, 3, 2, 1],
    ]


@pytest.mark.parametrize("n,units", [(2, 4), (3, 6), (4, 8), (5, 10), (8, 16), (9, 18), (4, 24)])
def test_quadratic_spatial_error(n, units):
    groups = [[] for _ in range(n)]
    for r, row in enumerate(pattern(n, units)):
        for c, label in enumerate(row):
            groups[label].append((3650 * c - 200, 4820 * r + 510))
    assert all(len(group) == units for group in groups)
    assert set(moments(groups)) == {"x", "y", "xx", "xy", "yy"}
    totals = [sum(13 + x - 4*y + 2*x*x - x*y + y*y for x, y in g) for g in groups]
    assert len(set(totals)) == 1


def test_ordinary_abba_cannot_claim_second_order_matching():
    with pytest.raises(ValueError, match="second moments"):
        moments([[(-3, 0), (3, 0)], [(-1, 0), (1, 0)]])


@pytest.mark.parametrize("kind,counts", [
    ("res", [4, 8]), ("res", [4]*4), ("res", [32]*6), ("cap", [4, 4]), ("nmos", [4, 4]),
])
def test_disallow_incompatible_series_inputs(kind, counts):
    with pytest.raises(ValueError):
        bundle(resolve("gf180mcuD"), kind, counts, connection="series")


def _string(pdk="gf180mcuD"):
    profile = resolve(pdk)
    text, hints = bundle(profile, "res", [8]*4, connection="series")
    devices = validate_layout_netlist(text, profile)["devices"]
    return devices, text.splitlines()[0].split()[2:], hints


@pytest.mark.parametrize("pdk", list(ADAPTERS))
def test_recognize_shuffled_array_with_internal_loaded_tap(pdk):
    devices, ports, hints = _string(pdk)
    assert ports == ["VREF", "TAP1", "TAP2", "TAP3", "VSS"]
    ports.remove("TAP2")
    for i, d in enumerate(devices):
        d["name"] = f"XP{i}"
        if i % 3:
            a, b, bulk = d["nodes"]
            d["nodes"] = (b, a, bulk)
    devices.append(dict(name="XM", kind="nmos", nodes=("Y", "TAP2", "VSS", "VSS")))
    Random(81).shuffle(devices)
    arrays, rest = select(devices, ports, "VSS", None, options(hints, devices))
    assert len(arrays) == 1 and not rest
    plan = arrays[0]
    assert plan["taps"] == ["VREF", "TAP1", "TAP2", "TAP3", "VSS"]
    assert [len(seg) for seg in plan["segments"]] == [8]*4
    assert [d["name"] for seg in plan["segments"] for d, _, _ in seg] == [
        f"XP{i}" for i in range(32)
    ]


def test_manual_bank_and_opt_out():
    devices, ports, hints = _string()
    hints["groups"] = [dict(members=[d["name"] for d in devices],
                            region="right", matching="common_centroid")]
    (bank,), rest = select(devices, ports, "VSS", None, options(hints, devices))
    assert not rest and bank["region"] == "right"
    hints["resistor_matching"] = "off"
    arrays, rest = select(devices, ports, "VSS", None, options(hints, devices))
    assert not arrays and len(rest) == 1


@pytest.mark.parametrize("fault", ["model", "params", "substrate", "unequal", "branch"])
def test_no_silent_matching(fault):
    devices, ports, hints = _string()
    if fault == "model":
        devices[0]["model"] = "other"
    if fault == "params":
        devices[5]["params"] = {"r_width": 5}
    if fault == "substrate":
        devices[0]["nodes"] = (*devices[0]["nodes"][:2], "BODY")
    if fault == "unequal":
        ports.append(devices[4]["nodes"][0])
    if fault == "branch":
        devices.append(dict(devices[0], name="RX", nodes=("NA2", "N", "VSS")))
    assert not recognize(devices, ports, "VSS")
    with pytest.raises(ValueError, match="compatible"):
        select(devices, ports, "VSS", None, options(hints, devices))


def test_no_implicit_split_or_parallel_rewrite():
    p = resolve("gf180mcuD")
    text, hints = bundle(p, "res", [8]*4)
    devices = validate_layout_netlist(text, p)["devices"]
    assert not recognize(devices, text.splitlines()[0].split()[2:], "VSS")
    assert len(hints["groups"]) == 1
    with pytest.raises(ValueError):
        options(dict(routing_style="hybrid", resistor_matching="series"), [])


def test_unloaded_measurement():
    values = dict(x=0.75, y=0.5, z=0.25)
    m = divider_metrics(list(values), values, 25e-6)
    assert m["segment_ohm"] == pytest.approx([10000]*4)
    assert m["spread_ppm"] == m["max_tap_error_uv"] == 0
    with pytest.raises(ValueError):
        divider_metrics(["y", "x"], values, 1e-5)
    with pytest.raises(ValueError):
        divider_metrics(list(values), values, 0)


def test_embedded_readback_and_labeled_view(tmp_path):
    import xml.etree.ElementTree as ET
    import klayout.db as db
    from mg.centroid import series_readback
    from mg.resistor_array import array_svg
    from mg.unified_layout import GF

    layout = db.Layout()
    cell = layout.create_cell("bank")
    devices, groups, edges, grid = {}, [[], []], [], []
    marker = cell.shapes(layout.layer(*GF.res_marker))
    for r, row in enumerate(pattern(2, 4)):
        grid.append([])
        edges.append([])
        for col, label in enumerate([None, *row, None]):
            name = f"R{r}_{col}"
            if label is not None:
                groups[label].append(name)
                grid[r].append(name)
            else:
                edges[r].append(name)
            x, y = 3000 + col*2500, 7000 - r*3000
            marker.insert(db.Box(x-500, y-1000, x+500, y+1000))
            devices[name+"[0]"] = dict(
                kind="res", model="ppolyf_u", row=2, dummy=label is None,
                terminals=dict(R1="VSSA", R2="VSSA", BN="VSSA"),
                center_nm=[x, y], x=x/1000-.5, y=y/1000-1, w=1, h=2,
            )
    box = db.Box(2500, 3000, 16000, 8000)
    ring = box.enlarged(GF.resistor_guard_nm)
    metal = cell.shapes(layout.layer(*GF.metals[1]))
    metal.insert(db.Region(ring.enlarged(270)) - db.Region(ring.enlarged(-270)))
    # Markers from an independent passive group must not enter the calculation.
    marker.insert(db.Box(20000, 2000, 20500, 2800))
    pts = [[devices[n+"[0]"]["center_nm"] for n in members] for members in groups]
    group = dict(role="series_resistor", grid=grid, edge_dummies=edges, unit_groups=groups,
                 moment_sums=moments(pts), substrate="VSSA")
    snap = dict(
        devices=devices, size_um=[22, 10], matching=[dict(role="mirror"), group],
        guard_rings=[dict(scope="devices", rows=[2], net="VSSA",
                          bounds_nm=[ring.left, ring.bottom, ring.right, ring.top],
                          device_bounds_nm=[2500, 3000, 16000, 8000])],
    )
    path = tmp_path / "bank.gds"
    layout.write(str(path))
    (result,) = series_readback(path, snap, GF)
    assert result["units"] == 8 and result["dummy_units"] == 4
    svg = ET.fromstring(array_svg(path, snap, GF))
    assert len(svg.findall(".//{*}title")) == 12
    group["moment_sums"]["xx"] += 1
    with pytest.raises(ValueError, match="marker moments"):
        series_readback(path, snap, GF)
    group["moment_sums"] = moments(pts)
    metal.clear()
    layout.write(str(path))
    with pytest.raises(ValueError, match="guard"):
        series_readback(path, snap, GF)
