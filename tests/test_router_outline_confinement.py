"""Routing confined to a macro outline.

A macro's metal must stay inside its outline: the router grid extends beyond
the outline (margin), so without a hard block the cheapest path may leave it.
Synthetic contexts only; no EDA process is needed beyond the PDK rule files.
"""
from mg.design_context import BoundingBox, Obstacle, PinAccessPoint, Net
from tests.test_router_synthetic import make_ctx, add_terminal, route

OUTLINE = BoundingBox(0.0, 0.0, 30.0, 14.0)
_LAYERS = ("met1", "met2", "met3", "met4", "met5")


def _scene(with_outline):
    """Two terminals either side of a wall.

    The wall covers the lower part of the outline and ends above its bottom
    edge's neighbourhood, so the cheapest detour passes BELOW the outline
    (outside it); the only detour that stays inside goes over the top.
    """
    ctx = make_ctx("confine")
    add_terminal(ctx, "A", "p", "N1", 3.0, 3.0, orientation=0)
    add_terminal(ctx, "B", "p", "N1", 27.0, 3.0, orientation=180)
    for layer in _LAYERS:
        ctx.add_obstacle(Obstacle(layer=layer, bbox=BoundingBox(13.0, 0.0, 17.0, 8.0),
                                  owner="WALL", net="WALL"))
    if with_outline:
        ctx.macro_bbox = OUTLINE
    return ctx


def _footprints(ctx):
    return ([s.bbox() for s in ctx.segments], [v.bbox() for v in ctx.vias])


def test_route_stays_inside_outline_when_cheapest_path_is_outside():
    ctx = _scene(True)
    _router, res = route(ctx)
    assert res["failed"] == [], res
    segs, vias = _footprints(ctx)
    assert segs and vias
    for bb in segs + vias:
        assert OUTLINE.contains_box(bb), (bb, OUTLINE)


def test_without_outline_the_same_scene_leaves_the_box():
    """Unchanged behaviour: no macro_bbox means no confinement."""
    ctx = _scene(False)
    _router, res = route(ctx)
    assert res["failed"] == [], res
    segs, vias = _footprints(ctx)
    assert any(not OUTLINE.contains_box(bb) for bb in segs + vias)


def test_load_obstacles_blocks_cells_whose_wire_leaves_the_outline():
    ctx = _scene(True)
    router, _ = route(ctx)
    for layer in router.layers:
        half = router.rules.min_width(layer) / 2.0
        for ix in range(router.nx):
            for iy in range(router.ny):
                x, y = router.to_xy(ix, iy)
                inside = (x - half >= OUTLINE.xmin - 1e-9 and x + half <= OUTLINE.xmax + 1e-9
                          and y - half >= OUTLINE.ymin - 1e-9 and y + half <= OUTLINE.ymax + 1e-9)
                if not inside:
                    assert router.occ.is_hard(layer, (ix, iy)), (layer, ix, iy)


def test_metal_legal_rejects_shapes_outside_outline_and_keeps_edge_contact():
    ctx = _scene(True)
    router, _ = route(ctx)
    layers = ["met2"]
    assert router._metal_legal(BoundingBox(2.0, 2.0, 3.0, 2.5), "N1", layers)
    assert not router._metal_legal(BoundingBox(-0.5, 2.0, 1.0, 2.5), "N1", layers)
    assert not router._metal_legal(BoundingBox(2.0, 13.8, 3.0, 14.4), "N1", layers)
    # touching the outline edge from inside stays legal
    assert router._metal_legal(BoundingBox(0.0, 2.0, 1.0, 2.5), "N1", layers)
    assert router._metal_legal(BoundingBox(29.0, 13.5, 30.0, 14.0), "N1", layers)


def test_macro_pin_access_points_face_inward():
    from mg.macro import add_macro_pins, MacroConfig
    from gdsfactory import Component
    from mg.router import RouterConfig
    from glayout import gf180
    ctx = make_ctx("pins")
    ctx.top_ports = ["a", "z", "vdd", "vss", "n", "s"]
    ctx.nets = {p: Net(p) for p in ctx.top_ports}
    ctx.net_to_access = {}
    add_terminal(ctx, "D1", "p", "a", 10.0, 10.0)
    ctx.macro_bbox = BoundingBox(0.0, 0.0, 40.0, 40.0)
    cfg = {"pins": {"a": {"edge": "W", "direction": "input"},
                    "z": {"edge": "E", "direction": "output"},
                    "n": {"edge": "N"}, "s": {"edge": "S"}}}
    pins = add_macro_pins(ctx, Component(), gf180, MacroConfig.from_dict(cfg),
                          RouterConfig(verbosity=0))
    expected = {"W": 0, "E": 180, "N": 270, "S": 90}
    seen = {}
    for aps in ctx.net_to_access.values():
        for ap in aps:
            if ap.instance.startswith("PIN_"):
                seen[ap.instance[4:]] = ap.orientation
    for pin in pins:
        assert seen[pin["name"]] == expected[pin["edge"]], pin["name"]
