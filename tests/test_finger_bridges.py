"""SKY130 fingers that reach their bus in metal 2, drawn after routing."""

from types import SimpleNamespace

import klayout.db as db
import pytest
from gdsfactory import Component

from mg.design_context import BoundingBox, MatchingGroup, Obstacle, PinAccessPoint, Segment
from mg.glayout_devices import (
    _RoutedMetal,
    bridge_routed,
    draw_bridges,
    finger_bridges,
    geometry,
    mapped_pdk,
    mos,
)
from mg.matching.layout import matched_row
from mg.pdk_profile import resolve

SKY = "sky130A"
METAL1, METAL2, VIA = "met2", "met3", "via2"  # generic layer names


def _masks(pdk, cell):
    layout, top = geometry(cell, "m")
    return {
        name: db.Region(top.begin_shapes_rec(layout.layer(*pdk.get_glayer(name)))).merged()
        for name in ("active_diff", "poly", METAL1, METAL2, VIA)
    }


def _assert_enclosed(cuts, upper, lower):
    """SKY130 via.5a and m2.5: 85 nm of metal on two opposite sides, 55 nm on the others."""
    for cut in cuts:
        assert cut.width() == cut.height() == 150
        for metal in (upper, lower):
            assert any(
                (db.Region(cut.enlarged(dx, dy)) - metal).is_empty() for dx, dy in ((55, 85), (85, 55))
            ), cut


@pytest.mark.parametrize("kind", ["nmos", "pmos"])
@pytest.mark.parametrize(
    "width,fingers,stack", [(0.42, 1, 1), (1.0, 2, 1), (5.0, 1, 1), (2.0, 4, 1), (2.0, 2, 2), (1.0, 1, 3)]
)
def test_every_drain_finger_reaches_its_bus(kind, width, fingers, stack):
    pdk = mapped_pdk(resolve(SKY))
    master = mos(pdk, kind, width=width, length=0.5, fingers=fingers, multipliers=stack)
    bridges = finger_bridges(pdk, master)
    assert len(bridges) == stack * ((fingers + 1) // 2)
    masks = _masks(pdk, draw_bridges(pdk, master))
    channels = masks["active_diff"].interacting(masks["poly"])
    for box, cuts, bus in bridges:
        metal, own = db.Region(box), db.Region(cuts)
        _assert_enclosed(cuts, metal, masks[METAL1])
        landed = masks[METAL1].interacting(own)
        assert landed.count() == 2
        assert landed.interacting(channels).count() == 1
        assert landed.interacting(db.Region(bus)).count() == 1
        assert (own - landed).is_empty()
    assert masks[VIA].space_check(170).count() == 0
    assert masks[METAL2].space_check(140).count() == 0


@pytest.mark.parametrize("stack", [1, 2, 3])
def test_straps_join_sources_and_never_touch_the_drain(stack):
    """The bus of a stacked device is L-shaped; its bounding box covers the drain bus."""
    pdk = mapped_pdk(resolve(SKY))
    masks = _masks(pdk, mos(pdk, "nmos", width=2, length=0.5, fingers=2, multipliers=stack))
    channels = masks["active_diff"].interacting(masks["poly"])
    fingers = masks[METAL1].interacting(channels)
    drains = [f for f in fingers.each() if f.is_box()]
    assert len(drains) == stack and all(f.bbox().height() == 2000 for f in drains)
    # each source bus holds both source fingers, so no finger is left on its own
    assert fingers.count() == 2 * stack
    assert masks[METAL1].space_check(140).count() == 0


def test_other_processes_get_no_bridge():
    pdk = mapped_pdk(resolve("gf180mcuD"))
    cell = mos(pdk, "nmos", width=2, length=0.5)
    assert finger_bridges(pdk, cell) == []
    assert draw_bridges(pdk, cell) is cell
    assert bridge_routed(None, None, pdk) is None


def _context(top_boxes=(), segments=(), obstacles=(), access=()):
    pdk = mapped_pdk(resolve(SKY))
    top = Component()
    for x0, y0, x1, y1 in top_boxes:
        top.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=pdk.get_glayer(METAL2))
    ctx = SimpleNamespace(
        segments=list(segments),
        vias=[],
        obstacles=list(obstacles),
        net_to_access={p.net: [p] for p in access},
        rules=None,
    )
    return _RoutedMetal(ctx, top, pdk), top, pdk


BRIDGE = (db.Box(0, 0, 330, 1000), [db.Box(90, 100, 240, 250)], db.Box(-500, 700, 800, 1000))
DRAIN = PinAccessPoint("M1", "D", "D", METAL1, 0.5, 0.85, 90.0)


def _wire(net, x0, x1, y, width=0.3):
    h = width / 2
    return Segment(net, METAL2, x0, y, x1, y, width), (x0 - h, y - h, x1 + h, y + h)


def test_foreign_metal_blocks_and_nothing_is_drawn():
    segment, box = _wire("OUT", -2, 2, 1.25)  # 0.10 um above the bridge
    space, top, pdk = _context([box], [segment], access=[DRAIN])
    assert not space.add([BRIDGE])
    assert pdk.get_glayer(VIA) not in top.get_polygons(by_spec=True)


def test_own_net_may_touch_but_may_not_leave_a_notch():
    segment, box = _wire("D", -2, 2, 1.1)  # overlaps the bridge
    space, top, pdk = _context([box], [segment], access=[DRAIN])
    assert space.add([BRIDGE])
    assert len(top.get_polygons(by_spec=True)[pdk.get_glayer(VIA)]) == 1
    segment, box = _wire("D", -2, 2, 1.285)  # leaves 0.135 um on the same net
    space, _, _ = _context([box], [segment], access=[DRAIN])
    assert not space.add([BRIDGE])


def test_an_old_gap_that_closes_does_not_hide_a_new_one():
    """The first version compared counts, and vref_bgr_sky130 failed m2.2."""
    segments, boxes = zip(_wire("D", -2, 2, 1.285), _wire("D", -2, 2, -0.2), _wire("D", -2, 2, -0.635))
    space, _, _ = _context(boxes, segments, access=[DRAIN])
    assert space.drawn.space_check(140).count() > 0
    assert not space.add([BRIDGE])


def test_unrouted_template_pin_blocks():
    pin = Obstacle(METAL2, BoundingBox(0.4, 0, 0.7, 1), owner="FIXED_ua", kind="fixed_geometry", net="ua")
    space, _, _ = _context(obstacles=[pin], access=[DRAIN])
    assert not space.add([BRIDGE])
    device = Obstacle(METAL2, BoundingBox(0.4, 0, 0.7, 1), owner="M1", kind="device_geometry", net=None)
    space, _, _ = _context(obstacles=[device], access=[DRAIN])
    assert space.add([BRIDGE])


@pytest.mark.parametrize("matched", [True, False])
def test_matched_devices_are_bridged_together_or_not_at_all(matched):
    pdk = mapped_pdk(resolve(SKY))
    top, master = Component(), mos(pdk, "nmos", width=2, length=0.5)
    refs = {}
    for index, name in enumerate(("M1", "M2")):
        refs[name] = top << master
        refs[name].movex(20.0 * index)
    # foreign metal 2 over the drain bridge of M2 only
    box = finger_bridges(pdk, master)[0][0]
    segment, wire = _wire("X", 19.0, 21.0, box.center().y / 1000)
    layer = pdk.get_glayer(METAL2)
    top.add_polygon(
        [(wire[0], wire[1]), (wire[2], wire[1]), (wire[2], wire[3]), (wire[0], wire[3])], layer=layer
    )
    groups = {"pair": MatchingGroup("pair", "current_mirror", ["M1", "M2"])} if matched else {}
    ctx = SimpleNamespace(
        references=refs,
        devices={n: SimpleNamespace(is_mos=True) for n in refs},
        matching_groups=groups,
        segments=[segment],
        vias=[],
        obstacles=[],
        net_to_access={},
        rules=None,
    )
    report = bridge_routed(ctx, top, pdk)
    if matched:
        assert report == {"bridged": [], "partial": [], "blocked": ["M1", "M2"]}
    else:
        assert report == {"bridged": ["M1"], "partial": [], "blocked": ["M2"]}


@pytest.mark.parametrize("dummies", [False, True])
@pytest.mark.parametrize("pattern", ["ABBA", "AB", "ABABAB"])
def test_matched_row_bridges_both_devices_alike(pattern, dummies):
    pdk = mapped_pdk(resolve(SKY))
    row = matched_row(pdk, "nmos", pattern, width=2, length=0.5, dummies=dummies)
    bridges = finger_bridges(pdk, row)
    # source and drain of A and B: four buses with the same number of fingers
    fingers = [sum(b[2] == bus for b in bridges) for bus in {str(b[2]): b[2] for b in bridges}.values()]
    assert len(fingers) == 4 and len(set(fingers)) == 1
    metal1 = _masks(pdk, row)[METAL1]
    for box, cuts, _ in bridges:
        assert len(cuts) == 3
        _assert_enclosed(cuts, db.Region(box), metal1)


def _routed(cell, wires, devices, access, groups):
    pdk = mapped_pdk(resolve(SKY))
    top = Component()
    ref = top << cell
    segments = []
    for net, x0, x1, y in wires:
        segment, b = _wire(net, x0, x1, y)
        segments.append(segment)
        top.add_polygon(
            [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])], layer=pdk.get_glayer(METAL2)
        )
    ctx = SimpleNamespace(
        references=dict.fromkeys(devices, ref),
        devices={n: SimpleNamespace(is_mos=True) for n in devices},
        matching_groups=groups,
        segments=segments,
        vias=[],
        obstacles=[],
        net_to_access={p.net: [p] for p in access},
        rules=None,
    )
    before = _masks(pdk, top)[VIA]
    report = bridge_routed(ctx, top, pdk)
    return report, _masks(pdk, top)[VIA] - before


def test_lone_device_keeps_every_finger_that_fits():
    pdk = mapped_pdk(resolve(SKY))
    cell = mos(pdk, "nmos", width=2, length=0.5, fingers=6)
    bridges = finger_bridges(pdk, cell)
    first = min(b[0].center().x for b in bridges) / 1000
    wire = ("X", first - 0.3, first + 0.3, bridges[0][0].top / 1000 - 0.3)
    report, cuts = _routed(cell, [wire], ["M1"], [], {})
    assert report == {"bridged": [], "partial": ["M1"], "blocked": []}
    assert cuts.count() == 3 * (len(bridges) - 1)


def test_matched_row_bridges_one_terminal_on_every_finger_or_not_at_all():
    pdk = mapped_pdk(resolve(SKY))
    row = matched_row(pdk, "nmos", "ABBA", width=2, length=0.5)
    buses = sorted({str(b[2]): b[2] for b in finger_bridges(pdk, row)}.values(), key=lambda b: b.bottom)
    pins = [("S", "A"), ("S", "B"), ("D", "A"), ("D", "B")]
    access = [
        PinAccessPoint(
            device, terminal, f"{terminal}{device}", METAL1, b.right / 1000, b.center().y / 1000, 0.0
        )
        for (terminal, device), b in zip(pins, buses)
    ]
    # one foreign wire over a single finger of the outermost bus, which is a drain
    top_finger = next(b for b in finger_bridges(pdk, row) if b[2] == buses[-1])[0]
    x, y = top_finger.center().x / 1000, buses[-1].center().y / 1000
    groups = {"pair": MatchingGroup("pair", "diff_pair", ["A", "B"])}
    report, cuts = _routed(row, [("X", x - 0.1, x + 0.1, y)], ["A", "B"], access, groups)
    assert report == {"bridged": [], "partial": ["A", "B"], "blocked": []}
    fingers = [b for b in finger_bridges(pdk, row) if db.Region(b[1]).interacting(cuts).count()]
    assert {str(b[2]) for b in fingers} == {str(b) for b in buses[:2]}  # both sources, no drain
    assert len(fingers) == 4
