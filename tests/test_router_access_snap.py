"""Access selection must check the snapped conductors commit will emit.

Pure rectangle geometry; no PDK, layout generation, or EDA process is needed.
The d2/src2 coordinates exercise the saved vref_1v2 AUTO M2 spacing boundary.
"""
from types import SimpleNamespace

from mg.connectivity import check_spacing
from mg.design_context import BoundingBox, Obstacle, PinAccessPoint, RoutePlan, Segment, Via
from mg.router import AccessChoice, GridRouter, OccupancyDB, RouterConfig


class Rules:
    @staticmethod
    def snap(value):
        return round(round(value / .005) * .005, 6)

    def snap_xy(self, x, y):
        return self.snap(x), self.snap(y)

    def manufacturing_grid(self):
        return .005

    def min_width(self, layer):
        return .28

    def min_spacing(self, layer):
        return .30

    def routing_width(self, layer):
        return .28

    def via_footprint(self, lower, upper):
        return .50

    def layers_traversed(self, lower, upper):
        return ["met2", "met3"] if lower != upper else [lower]

    def via_stack_between(self, lower, upper):
        return [SimpleNamespace(name="via2", cut_width=.26, cut_spacing=.30)] if lower != upper else []


def _router():
    # Isolate the access chooser: no full-grid initialization or trial routing.
    router = GridRouter.__new__(GridRouter)
    router.rules = Rules()
    router.cfg = RouterConfig(verbosity=0)
    router.origin, router.pitch = (-.42, .20), 1.02
    router.nx = router.ny = 64
    router.li = {"met3": 0}
    router.occ = OccupancyDB(["met3"])
    # Existing device M3 blocks the closer landings, as on the saved circuit.
    # M2 access wires can cross beneath it; their via stacks cannot.
    router.ctx = SimpleNamespace(obstacles=[Obstacle(
        "met3", BoundingBox(3.30, 25.3, 6.0, 26.1), owner="device", net="other")])
    return router


def test_saved_vref_access_geometry_exact_spacing_and_one_grid_violation():
    ctx = SimpleNamespace(rules=Rules(), segments=[
        Segment("d2", "met2", 3.66, 26.83, 3.66, 26.72, .50),
        Segment("src2", "met2", 5.17, 26.03, 2.64, 26.03, .28),
    ], vias=[Via("d2", 3.66, 26.72, "met2", "met3", .50)])
    # The saved geometry is exactly legal (26.72 - .25 - 26.03 - .14).
    assert check_spacing(ctx) == []
    ctx.segments[1] = Segment("src2", "met2", 5.17, 26.035, 2.64, 26.035, .28)
    violations = check_spacing(ctx)
    assert [v.rule for v in violations] == ["MET2_SPACING", "MET2_SPACING"]
    assert [v.nets for v in violations] == [["d2", "src2"], ["src2", "d2"]]


def test_access_selection_keeps_committed_snapped_escapes_clear():
    router = _router()
    drain = PinAccessPoint("XM2", "drain", "d2", "met2", 5.17, 26.83, 180, .5)
    # The raw port is slightly below the committed manufacturing-grid wire.
    source = PinAccessPoint("XM2", "source", "src2", "met2", 5.17, 26.0275, 180, .5)
    previous = AccessChoice(drain, 3.66, 26.72)
    landing = router._find_via_landing(source, [drain, source], [previous])
    assert landing is not None, "a safe alternate landing must remain routable"
    router._chosen_access = {("XM2", "drain"): previous,
                             ("XM2", "source"): AccessChoice(source, *landing)}
    plans = []
    for net, choice in (("d2", previous), ("src2", router._chosen_access[("XM2", "source")])):
        plan = RoutePlan(net)
        cell = router.escape_cell(choice)
        router._commit_access(plan, net, [(cell[0], cell[1], 0)], .28)
        plans.append(plan)
    ctx = SimpleNamespace(rules=router.rules,
                          segments=[s for p in plans for s in p.segments],
                          vias=[v for p in plans for v in p.vias])
    assert ctx.segments and len(ctx.vias) == 2
    assert not check_spacing(ctx), "the unchanged checker must accept actual committed geometry"
    # Selection and commit must describe exactly the same rectangles.
    for plan, choice in zip(plans, (previous, router._chosen_access[("XM2", "source")])):
        selected = sorted((b.xmin, b.ymin, b.xmax, b.ymax)
                          for b, _ in router._choice_boxes(choice))
        committed = sorted((b.xmin, b.ymin, b.xmax, b.ymax)
                           for b in [*(s.bbox() for s in plan.segments), *(v.bbox() for v in plan.vias)])
        assert selected == committed


def _zone_router(zones=(), obstacles=()):
    router = _router()
    router.ctx = SimpleNamespace(obstacles=list(obstacles), reserved_zones=list(zones),
                                 macro_bbox=None)
    router.origin, router.pitch = (0.0, 0.0), 0.5
    router.li = {"met3": 0, "met4": 1}
    router.layers = ["met3", "met4"]
    router.occ = OccupancyDB(router.layers)
    return router


def test_metal_legal_rejects_met4_entering_mim_keepout_but_not_other_layers():
    from mg.design_context import Zone
    zone = Zone(kind="mim_keepout", bbox=BoundingBox(10.0, 10.0, 20.0, 20.0),
                layers=["met4"], owner="C1")
    router = _zone_router([zone])
    leg = BoundingBox(8.0, 14.0, 12.0, 14.28)          # reaches into the keepout
    assert not router._metal_legal(leg, "n", ["met4"])
    assert router._metal_legal(leg, "n", ["met3"])      # layer not in the zone
    # closer than the layer spacing to the (already inflated) box is rejected,
    near = BoundingBox(7.0, 14.0, 9.8, 14.28)
    assert not router._metal_legal(near, "n", ["met4"])
    # a leg that clears it by the spacing is fine
    far = BoundingBox(6.0, 14.0, 9.6, 14.28)
    assert router._metal_legal(far, "n", ["met4"])


def test_metal_legal_ignores_device_local_zones():
    from mg.design_context import Zone
    zone = Zone(kind="device_local", bbox=BoundingBox(10.0, 10.0, 20.0, 20.0),
                layers=["met4"], owner="D1")
    router = _zone_router([zone])
    assert router._metal_legal(BoundingBox(12.0, 14.0, 14.0, 14.28), "n", ["met4"])


def test_zone_clearance_widens_blocked_halo_in_load_obstacles():
    from mg.design_context import Zone
    box = BoundingBox(10.0, 10.0, 12.0, 12.0)
    def blocked(clearance):
        router = _zone_router([Zone(kind="mim_keepout", bbox=box, layers=["met4"],
                                    clearance=clearance)])
        router._load_obstacles()
        return len(router.occ.hard["met4"]), len(router.occ.hard["met3"])
    base, other = blocked(0.0)
    wide, _ = blocked(2.0)
    assert other == 0 and base > 0 and wide > base


def test_obstacle_clearance_widens_blocked_halo_in_load_obstacles():
    box = BoundingBox(10.0, 10.0, 12.0, 12.0)
    def blocked(clearance):
        router = _zone_router(obstacles=[Obstacle("met3", box, owner="d", net="x",
                                                  clearance=clearance)])
        router._load_obstacles()
        return len(router.occ.hard["met3"])
    assert blocked(2.0) > blocked(0.0) > 0


def test_zone_and_obstacle_clearance_default_is_backwards_compatible():
    from mg.design_context import Zone
    z = Zone("device_local", BoundingBox(0, 0, 1, 1), ["met1"], "D", None)
    o = Obstacle("met1", BoundingBox(0, 0, 1, 1), "D", "device_geometry", None)
    assert z.clearance == 0.0 and o.clearance == 0.0
