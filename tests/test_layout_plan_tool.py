"""``mg layout plan``: the compile step (hints validated, placement only).

Runs the real launcher as a subprocess, the way an agent harness calls it.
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
OTA = os.path.join(ROOT, "tests", "netlists", "ota_5t.spice")


def run(*args, env=None):
    e = dict(os.environ)
    e["MG_KLAYOUT_THREADS"] = "1"
    e.update(env or {})
    p = subprocess.run([MG, *args], capture_output=True, text=True, timeout=300,
                       env=e, cwd=ROOT)
    lines = [l for l in p.stdout.splitlines() if l.strip()]
    assert len(lines) == 1, f"stdout must be one JSON line: {p.stdout!r} {p.stderr[-400:]!r}"
    return p.returncode, json.loads(lines[0])


class LayoutPlan(unittest.TestCase):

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

    def test_tool_is_registered_on_cli_and_mcp(self):
        from mg.agent import registry
        tool = next(t for t in registry.TOOLS if t.id == "layout.plan")
        self.assertIn("hints", tool.schema["properties"])
        self.assertIsNotNone(tool.mcp)
        self.assertFalse(tool.long)
        code, env = run("tools", "layout.plan", env=self.env)
        self.assertEqual(code, 0)
        self.assertEqual(env["data"]["tool"]["cli"], "mg layout plan")

    def test_plan_passes_and_writes_the_layout_files(self):
        code, env = run("layout", "plan", OTA, env=self.env)
        self.assertEqual((code, env["status"]), (0, "PASS"), env["summary"])
        self.assertEqual(env["tool"], "layout.plan")
        m = env["metrics"]
        self.assertEqual(m["devices"], 5)
        self.assertGreater(m["area_um2"], 0)
        self.assertEqual(len(m["size_um"]), 2)
        self.assertIsNotNone(m["placement_weighted_hpwl"])
        self.assertEqual(m["hint_keys"], [])
        self.assertEqual(env["issues"], [])
        for key in ("layout_json", "layout_txt"):
            self.assertTrue(os.path.isfile(env["artifacts"][key]), key)
        snap = json.load(open(env["artifacts"]["layout_json"]))
        self.assertEqual(set(snap["devices"]), {"XM1", "XM2", "XM3", "XM4", "XM5"})
        # Placement only. Check the stages that ran, since wall time depends on machine load.
        with open(env["artifacts"]["log"]) as fh:
            log = fh.read()
        self.assertIn("[PLACEMENT]", log)
        for stage in ("[ROUTER]", "[DRC]", "[LVS]", "[SIGNOFF]"):
            self.assertNotIn(stage, log)
        run_dir = os.path.dirname(env["artifacts"]["log"])
        self.assertEqual([f for f in os.listdir(run_dir) if f.endswith((".gds", ".lvs.out"))], [])
        self.assertNotIn("drc_magic", m)

    def test_plan_reports_the_hint_keys_used(self):
        code, env = run("layout", "plan", OTA, "--hints",
                        self.hints({"orient": {"XM5": "MX"}, "nets": {}}), env=self.env)
        self.assertEqual(env["status"], "PASS", env["summary"])
        self.assertEqual(env["metrics"]["hint_keys"], ["orient"])

    def test_a_bad_hint_fails_with_code_and_ref(self):
        bad = self.hints({"row_pattern": [{"row": 1, "pattern":
                                           ["XM1", "XM2", "XM2", "XM1"]}]})
        code, env = run("layout", "plan", OTA, "--hints", bad, env=self.env)
        self.assertEqual(code, 1)
        self.assertEqual(env["status"], "FAIL")
        issue = env["issues"][0]
        self.assertEqual(issue["code"], "HINT_PATTERN_INVALID")
        self.assertEqual(issue["ref"], "row_pattern[0].pattern")
        self.assertTrue(issue["message"].startswith("HINT_PATTERN_INVALID:"))
        self.assertIn("XM1 has 1 fingers in the netlist but appears 2 times in the pattern",
                      issue["message"])
        self.assertTrue(issue["hint"])

    def test_spec_override_and_unknown_orientation_name_their_path(self):
        code, env = run("layout", "plan", OTA, "--hints",
                        self.hints({"guard": [{"devices": ["XM3"], "kind": "pfet", "w": 3}]}),
                        env=self.env)
        self.assertEqual(env["issues"][0]["code"], "HINT_SPEC_OVERRIDE")
        self.assertEqual(env["issues"][0]["ref"], "guard[0].w")
        code, env = run("layout", "plan", OTA, "--hints",
                        self.hints({"orient": {"XM3": "R45"}}), env=self.env)
        self.assertEqual(env["issues"][0]["code"], "HINT_INVALID")
        self.assertEqual(env["issues"][0]["ref"], "orient.XM3")

    def test_overlapping_hints_fail_the_plan(self):
        h = self.hints({"fixed": {"XM3": {"x": 0, "y": 0}, "XM4": {"x": 1, "y": 0}}})
        code, env = run("layout", "plan", OTA, "--hints", h, env=self.env)
        self.assertEqual(env["status"], "FAIL")
        issue = next(i for i in env["issues"] if i["code"] == "HINT_OVERLAP")
        self.assertEqual(issue["ref"], "fixed")

    def test_unknown_placement_option_is_rejected(self):
        code, env = run("layout", "plan", OTA, "--placement", json.dumps({"chanel_x": 3}),
                        env=self.env)
        self.assertNotEqual(env["status"], "PASS")
        self.assertIn("unknown placement option(s)", json.dumps(env))


if __name__ == "__main__":
    unittest.main()
