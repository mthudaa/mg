"""The same physical grouping invariants hold for all four PDK adapters."""

from collections import Counter
import pytest

from mg.centroid import bundle, grid, plan, recognize
from mg.hybrid import options
from mg.netlist_check import validate_layout_netlist
from mg.pdk_profile import resolve
from mg.unified_layout import ADAPTERS, transistor_sizes


@pytest.mark.parametrize(
    "counts",
    (
        [4, 4],
        [4, 4, 4],
        [2, 4],
        [2, 4, 6],
        [1, 2, 4],
        [4, 8, 12],
        [2, 2, 2, 2, 2],
        [6, 6, 6],
    ),
)
def test_first_moments(counts):
    rows = grid(counts)
    assert Counter(sum(rows, [])) == dict(enumerate(counts))
    for i in range(len(counts)):
        points = [
            (2 * x + 1 - len(row), 2 * y + 1 - len(rows))
            for y, row in enumerate(rows)
            for x, n in enumerate(row)
            if n == i
        ]
        assert tuple(map(sum, zip(*points))) == (0, 0)


def test_pair_inverts_inner_and_outer():
    assert grid([4, 4]) == [[0, 1, 1, 0], [1, 0, 0, 1]]


@pytest.mark.parametrize(
    "counts", ([1], [1, 1], [2, -2], [True, 2], [2, 2.5], [64, 65, 3])
)
def test_reject_bad_counts(counts):
    with pytest.raises(ValueError):
        grid(counts)


@pytest.mark.parametrize("process", list(ADAPTERS))
@pytest.mark.parametrize("kind", ["nmos", "pmos", "res", "cap"])
def test_three_device_spice(process, kind):
    p = resolve(process)
    text, hints = bundle(p, kind, [4, 4, 4])
    spec = validate_layout_netlist(text, p)
    devices = spec["devices"]
    h = options(hints, devices)
    assert all(d["kind"] == kind for d in devices)
    if kind in ("nmos", "pmos"):
        sizes = transistor_sizes(spec, ADAPTERS[process])
        (group,) = plan(spec, sizes, p, h)
        assert group["counts"] == [4, 4, 4]
        assert group["total_widths_nm"] == [4000] * 3
        assert len(group["grid"]) == 2
    else:
        assert len(devices) == 12
        assert len(h["groups"]) == 1
        assert sorted(Counter(d["nodes"][0] for d in devices).values()) == [4, 4, 4]


def test_connectivity_not_instance_names():
    def transistor(n, d, g, s="vss", kind="nmos"):
        return dict(name=n, kind=kind, model=kind, nodes=[d, g, s, "vss"])

    devices = [
        transistor("a", "x", "x"),
        transistor("b", "y", "x"),
        transistor("c", "z", "x"),
        transistor("d", "tail", "vb"),
        transistor("e", "load", "vb"),
        transistor("f", "p", "g1", "tail"),
        transistor("g", "q", "g2", "tail"),
        transistor("h", "output", "clk"),
        transistor("i", "clk2", "clk"),
        transistor("j", "output", "clk", "vdd", "pmos"),
    ]
    sizes = {d["name"]: (1, 0.5, 4) for d in devices}
    groups = recognize(devices, sizes, ["vdd", "vss"])
    assert {g["role"]: g["members"] for g in groups} == dict(
        current_mirror=["a", "b", "c"],
        current_source=["d", "e"],
        differential_pair=["f", "g"],
    )


def test_split_exact_width_and_reject_illegal_manual_group():
    p = resolve("gf180mcuD")
    text, hints = bundle(p, "nmos", [4, 4])
    spec = validate_layout_netlist(text, p)
    h = options(hints, spec["devices"])
    sizes = {"XMA": (1, 0.5, 1), "XMB": (1, 0.5, 1)}
    (group,) = plan(spec, sizes, p, h)
    assert list(sizes.values()) == [(0.5, 0.5, 2)] * 2
    assert group["total_widths_nm"] == [1000, 1000]
    # 0.25 um is legal with contacted diffusion flares (GF minimum 0.22).
    (narrow,) = plan(spec, dict.fromkeys(sizes, (0.5, 0.5, 1)), p, h)
    assert narrow["unit_width_nm"] == 250
    with pytest.raises(ValueError, match="legal"):
        plan(spec, dict.fromkeys(sizes, (0.4, 0.5, 1)), p, h)


def test_cannot_mix_mos_and_passives():
    devices = [dict(name="a", kind="pmos"), dict(name="b", kind="res")]
    with pytest.raises(ValueError):
        options(
            dict(
                routing_style="hybrid",
                groups=[dict(members=["a", "b"], matching="common_centroid")],
            ),
            devices,
        )


@pytest.mark.parametrize("short", [False, True])
def test_via2_inside_fusetop_contacts_only_upper_plate(tmp_path, short):
    import klayout.db as db
    from mg.ihp_layout import verify_routes
    from mg.unified_layout import GF

    layout = db.Layout()
    cell = layout.create_cell("mim")

    def put(mask, *bounds):
        cell.shapes(layout.layer(*mask)).insert(db.Box(*bounds))

    put(GF.metals[2], 0, 0, 5000, 5000)
    put(GF.mim_m2m3_plate, 500, 500, 4500, 4500)
    for x in (1200, 3800):
        put(GF.metals[3], x - 300, 2000, x + 300, 3000)
        put(GF.vias[1], x - 100, 2400, x + 100, 2600)
    path = tmp_path / "mim.gds"
    layout.write(str(path))
    terminals = [
        ("X.1", "P", 3, 1200, 2500),
        ("X.2", "N", 2, 1200, 2500),
        ("X.3", "N" if short else "P", 3, 3800, 2500),
    ]
    devices = {"X": dict(kind="cap", model="cap_mim_1f5_m2m3_noshield")}
    check = verify_routes(path, terminals, devices, tech=GF)
    assert check["clean"] is not short
    assert bool(check["shorts"]) == short


def test_distributed_mom_requires_complete_physical_evidence(tmp_path):
    from mg.composition import digest
    from mg.pex_evidence import inspect_layout_pex, inspect_pex

    source = ".subckt cc pa pb vss\nXA pa vss cap_cmomf w=5u l=5u\nXB pb vss cap_cmomf w=5u l=5u\n.ends"
    deck = tmp_path / "cc.spice"
    text = ".subckt cc vss pa pb\nR0 pa a 1\nR1 pb b 2\nR2 vss g 3\nC0 a g 45f\nC1 b g 47f\n.ends"
    deck.write_text(text)
    binding = dict(pdk="ihp-sg13cmos5l", gds_sha256="0" * 64)
    mesh = dict(
        gds_sha256="0" * 64, sha256=digest(deck), mesh_delta=0.01, ac=dict(points=31)
    )
    proof = dict(
        verified_gds_sha256="0" * 64,
        lvs=dict(match=True, inputs=dict(**binding, native_lvs=dict(status="PASS"))),
        pex=dict(inputs=binding, mom_mesh=mesh),
    )

    def valid():
        return inspect_layout_pex(deck, "cc", 3, proof, source)["valid"]

    assert not inspect_pex(deck, "cc", 3)["valid"]
    assert valid()
    proof["lvs"]["match"] = False
    assert not valid()
    proof["lvs"]["match"] = True
    mesh["mesh_delta"] = 0.2
    assert not valid()
    mesh["mesh_delta"] = 0.01
    for fault in ("R1 pb a 2", "R1 pa b 2", "R1 pb b -3"):
        deck.write_text(text.replace("R1 pb b 2", fault))
        mesh["sha256"] = digest(deck)
        assert not valid()
    deck.write_text(text)
    assert not valid()


def test_passive_readback_detects_shifted_marker(tmp_path):
    import klayout.db as db
    from mg.unified_layout import GF
    from mg.centroid import readback

    snap = {
        "devices": {
            f"XR{i}[0]": dict(kind="res", center_nm=[i * 5000, 0]) for i in range(4)
        },
        "matching": [dict(unit_groups=[["XR0", "XR3"], ["XR1", "XR2"]])],
    }
    for shift in (0, 10):
        layout = db.Layout()
        cell = layout.create_cell("array")
        for i in range(4):
            x = i * 5000 + (shift if i == 1 else 0)
            cell.shapes(layout.layer(*GF.res_marker)).insert(
                db.Box(x - 500, -1000, x + 500, 1000)
            )
        path = tmp_path / f"test{shift}.gds"
        layout.write(str(path))
        if shift:
            with pytest.raises(ValueError, match="markers"):
                readback(path, snap, GF)
        else:
            assert readback(path, snap, GF)["centroids_nm"] == [[7500, 0]] * 2


@pytest.mark.parametrize("level", [2, 4])
def test_perimeter_readback_rejects_actual_interior_wire(tmp_path, level):
    import klayout.db as db
    from mg.unified_layout import GF
    from mg.centroid import readback

    layout = db.Layout()
    cell = layout.create_cell("array")
    devices = {}
    for i, x in enumerate((0, 5000, 10000, 15000)):
        for j, y in enumerate((0, 3300)):
            name = "XR" + ("A" if (i in (0, 3)) != bool(j) else "B")
            devices[f"{name}[{i}]"] = dict(kind="res", center_nm=[x, y])
            cell.shapes(layout.layer(*GF.res_marker)).insert(
                db.Box(x - 500, y - 1000, x + 500, y + 1000)
            )
    channels = [
        dict(edge="bottom", tracks_nm={"a": -2000}, unit_y_nm=[-1000, 1000]),
        dict(edge="top", tracks_nm={"b": 5300}, unit_y_nm=[2300, 4300]),
    ]
    snap = dict(
        devices=devices,
        matching=[dict(unit_groups=[["XRA"], ["XRB"]])],
        metrics=dict(floorplan=dict(channels=channels)),
    )
    path = tmp_path / "bank.gds"
    layout.write(str(path))
    assert readback(path, snap, GF)["row_gap_nm"] == 1300
    cell.shapes(layout.layer(*GF.metals[level])).insert(db.Box(0, 1400, 15000, 1800))
    layout.write(str(path))
    with pytest.raises(ValueError, match="row gap"):
        readback(path, snap, GF)


def test_device_guard_readback_checks_dummies_and_loop(tmp_path):
    import klayout.db as db
    from mg.centroid import readback
    from mg.unified_layout import GF

    layout = db.Layout()
    cell = layout.create_cell("bank")
    devices = {}
    for i, name in enumerate(("DL", "A", "B", "B", "A", "DR")):
        x = 5000 + i * 2500
        devices[f"{name}[{i}]"] = dict(
            row=0, kind="res", model="ppolyf_u", dummy=name.startswith("D"),
            terminals={"R1": "VSS", "R2": "VSS", "BN": "VSS"},
            center_nm=[x, 5000], x=x / 1000 - .5, y=4, w=1, h=2,
        )
        cell.shapes(layout.layer(*GF.res_marker)).insert(
            db.Box(x - 500, 4000, x + 500, 6000)
        )
    box = db.Box(4500, 4000, 18000, 6000)
    ring = box.enlarged(GF.resistor_guard_nm)
    bounds = [ring.left, ring.bottom, ring.right, ring.top]
    metal = cell.shapes(layout.layer(*GF.metals[1]))
    metal.insert(db.Region(ring.enlarged(270)) - db.Region(ring.enlarged(-270)))
    snap = dict(
        devices=devices, terminals=[],
        matching=[dict(unit_groups=[["A"], ["B"]])],
        guard_rings=[dict(scope="devices", rows=[0], net="VSS", bounds_nm=bounds,
                          device_bounds_nm=[4500, 4000, 18000, 6000])],
        metrics=dict(floorplan=dict(guard_scope="devices", channels=[
            dict(edge="split", tracks_nm={"a": 0, "b": 10000}, unit_y_nm=[4000, 6000])
        ])),
    )
    path = tmp_path / "devices.gds"
    layout.write(str(path))
    result = readback(path, snap, GF)
    assert result["guard_bounds_nm"] == bounds
    assert (result["units"], result["dummy_units"]) == (4, 2)
    assert result["centroids_nm"] == [[11250, 5000], [11250, 5000]]
    left = devices["DL[0]"]
    left["terminals"]["R1"] = "PA"
    with pytest.raises(ValueError, match="dummy model or bias"):
        readback(path, snap, GF)
    left["terminals"]["R1"] = "VSS"
    bounds[0] -= 500
    with pytest.raises(ValueError, match="device envelope"):
        readback(path, snap, GF)
    bounds[0] += 500
    metal.clear()
    layout.write(str(path))
    with pytest.raises(ValueError, match="Incomplete Metal1"):
        readback(path, snap, GF)


def test_passive_dummy_preserves_fixed_width_and_parameters():
    from mg.spice_parser import add_layout_dummies
    from mg.checks import native_passive_lvs_text

    model = "sky130_fd_pr__res_xhigh_po_1p41"
    text = f".subckt test A B VSS\nXR1 A B VSS {model} w=1.41 l=4\n.ends test\n"
    records = [{"name": "XDUMMY_P0_0_L", "for": "XR1", "kind": "res",
                "model": model, "net": "VSS"}]
    result = add_layout_dummies(text, records)
    assert add_layout_dummies(result, records) == result
    assert f"XDUMMY_P0_0_L VSS VSS VSS {model} w=1.41 l=4" in result
    lvs, changes = native_passive_lvs_text(result, resolve("sky130A"))
    assert changes == 2 and "w=" not in lvs and lvs.count("l=4") == 2
