"""Power intent (hints ``power`` section): 4-sided VDD/VSS rings and the
exposed rail parameters; ``nets``/``power`` through ``layout.plan``.

The ring runs go through the real launcher, one inverter per PDK, and must
pass all four legs (Magic DRC, KLayout sign-off, LVS, internal connectivity).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

MG = os.path.join(ROOT, "scripts", "mg")
INV = os.path.join(ROOT, "tests", "netlists", "inverter.spice")
INV_SKY = os.path.join(ROOT, "tests", "netlists", "sky130", "inverter.spice")
OTA = os.path.join(ROOT, "tests", "netlists", "ota_5t.spice")


def run(*args, env=None):
    e = dict(os.environ)
    e["MG_KLAYOUT_THREADS"] = "1"
    e.update(env or {})
    p = subprocess.run([MG, *args], capture_output=True, text=True, timeout=900, env=e, cwd=ROOT)
    lines = [l for l in p.stdout.splitlines() if l.strip()]
    assert len(lines) == 1, f"stdout must be one JSON line: {p.stdout!r} {p.stderr[-400:]!r}"
    return p.returncode, json.loads(lines[0])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"MG_OUT": self.tmp.name}

    def tearDown(self):
        self.tmp.cleanup()

    def hints(self, obj):
        path = os.path.join(self.tmp.name, "hints.json")
        with open(path, "w") as fh:
            json.dump(obj, fh)
        return path


class RingFlow(Base):

    def _all_four(self, env):
        self.assertEqual(env["status"], "PASS", env["summary"] + str(env["issues"][:3]))
        self.assertIn("all four legs pass", env["summary"])
        self.assertEqual(env["metrics"]["power"]["ring_sides"], 4)

    def test_gf180_inverter_ring_passes_all_four_legs(self):
        code, env = run("layout", "generate", INV, "--hints",
                        self.hints({"power": {"ring": {"sides": 4}}}), env=self.env)
        self.assertEqual(code, 0, env["summary"])
        self._all_four(env)

    def test_sky130_inverter_ring_with_via_cuts_passes_all_four_legs(self):
        code, env = run("layout", "generate", INV_SKY, "--pdk", "sky130A", "--hints",
                        self.hints({"nets": {"OUT": {"via_cuts": 4}},
                                    "power": {"ring": {"sides": 4}}}), env=self.env)
        self.assertEqual(code, 0, env["summary"])
        self._all_four(env)
        applied = env["metrics"]["net_rules_applied"]["OUT"]
        self.assertEqual(applied["requested"], {"via_cuts": 4})
        # the compact sky130 inverter may leave no room for a bigger landing pad;
        # then the tool must say so instead of silently using one cut
        if applied.get("via_cuts_max", 1) < 4:
            self.assertTrue(any(i["code"] == "NET_RULE_CLAMPED" for i in env["issues"]), env["issues"])


class PowerValidation(Base):

    def _fail(self, power, ref, code="HINT_POWER_INVALID"):
        rc, env = run("layout", "plan", INV, "--hints", self.hints({"power": power}), env=self.env)
        self.assertEqual(env["status"], "FAIL")
        issue = env["issues"][0]
        self.assertEqual((issue["code"], issue.get("ref")), (code, ref), env["summary"])

    def test_invalid_power_is_a_hint_issue_with_ref(self):
        self._fail({"ring": {"sides": 3}}, "power.ring.sides")
        self._fail({"rail_width": -2}, "power.rail_width")
        self._fail({"frobnicate": 1}, "power.frobnicate")

    def test_rail_below_the_layer_minimum_is_refused(self):
        self._fail({"rail_width": 0.01}, "power.rail_width")

    def test_ring_on_a_layer_the_pdk_lacks_is_refused(self):
        self._fail({"ring": {"sides": 4, "layer": "met6"}}, "power.ring.layer")


class PlanValidatesRoutingIntent(Base):

    def test_plan_accepts_valid_nets_and_power_without_routing(self):
        code, env = run("layout", "plan", OTA, "--hints", self.hints(
            {"nets": {"out": {"width": 0.56, "via_cuts": 2}}, "power": {"ring": {"sides": 4}}}),
            env=self.env)
        self.assertEqual((code, env["status"]), (0, "PASS"), env["summary"])
        self.assertEqual(env["metrics"]["net_rules"], ["out"])
        self.assertEqual(env["metrics"]["power_intent"]["ring"]["sides"], 4)

    def test_plan_rejects_unknown_net(self):
        rc, env = run("layout", "plan", OTA, "--hints", self.hints({"nets": {"NOPE": {"width": 1}}}),
                      env=self.env)
        issue = env["issues"][0]
        self.assertEqual((env["status"], issue["code"], issue["ref"]),
                         ("FAIL", "HINT_NET_UNKNOWN", "nets.NOPE"))

    def test_plan_rejects_bad_rule_with_ref(self):
        rc, env = run("layout", "plan", OTA, "--hints",
                      self.hints({"nets": {"out": {"via_cuts": 0}}}), env=self.env)
        issue = env["issues"][0]
        self.assertEqual((issue["code"], issue["ref"]), ("HINT_NET_RULE_INVALID", "nets.out.via_cuts"))

    def test_nested_sizing_keys_in_other_sections_are_still_refused(self):
        rc, env = run("layout", "plan", OTA, "--hints", self.hints({"fixed": {"XM1": {"x": 0, "y": 0, "w": 2}}}),
                      env=self.env)
        self.assertEqual(env["issues"][0]["code"], "HINT_SPEC_OVERRIDE")


class RingGeometry(unittest.TestCase):
    """add_power_rails directly: sides 2 keeps the edge bus, sides 4 closes it."""

    def test_default_edge_bus_is_two_strips_and_ring_is_four_per_supply(self):
        os.environ.setdefault("PDK_ROOT", os.path.expanduser("~/.volare"))
        from glayout import gf180
        from gdsfactory import Component
        from mg.design_context import BoundingBox, DesignContext, Net
        from mg.pdk_rules import get_rules
        from mg.power import add_power_rails

        def ctx():
            gf180.activate()
            c = DesignContext(name="t")
            c.pdk, c.rules = gf180, get_rules(gf180)
            for n in ("vdd", "vss"):
                c.add_net(Net(name=n))
            c.power_nets.add("vdd")
            c.ground_nets.add("vss")
            c.device_bboxes["D"] = BoundingBox(0, 0, 30, 30)
            return c

        bus_ctx, ring_ctx = ctx(), ctx()
        bus = add_power_rails(bus_ctx, Component("bus"), gf180, verbosity=0, bbox=BoundingBox(0, 0, 30, 30))
        ring = add_power_rails(ring_ctx, Component("ring"), gf180, verbosity=0,
                               bbox=BoundingBox(0, 0, 30, 30), ring={"sides": 4})
        self.assertEqual(bus["ring_sides"], 2)
        self.assertEqual(ring["ring_sides"], 4)
        strips = lambda c: [o for o in c.obstacles if o.kind == "power_rail"]
        self.assertEqual(len(strips(bus_ctx)), 2)
        self.assertEqual(len(strips(ring_ctx)), 8)
        vss = {r["net"]: r for r in ring["rails"]}
        self.assertLess(vss["vss"]["offset"], vss["vdd"]["offset"])      # ground inside, power outside
        # custom rail parameters reach the geometry
        wide = ctx()
        add_power_rails(wide, Component("w"), gf180, verbosity=0, bbox=BoundingBox(0, 0, 30, 30),
                        rail_width=3.0, margin=5.0, drop_pitch=6.0)
        self.assertAlmostEqual(strips(wide)[0].bbox.height, 3.0, places=6)
        taps = lambda c: sum(len(v) for v in c.net_to_access.values())
        self.assertGreater(taps(wide), taps(bus_ctx))          # drop_pitch 6 -> more drops


if __name__ == "__main__":
    unittest.main()
