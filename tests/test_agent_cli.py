"""The agent CLI contract: one JSON envelope on stdout, stable exit codes.

These run the real launcher (`scripts/mg`) as a subprocess, the way every
agent harness calls it, and need no EDA tools or PDK.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from mg.agent import registry, runio  # noqa: E402
from mg.agent.cli import parse_number  # noqa: E402

MG = os.path.join(ROOT, "scripts", "mg")
OTA = os.path.join(ROOT, "tests", "netlists", "ota_5t.spice")


def run(*args, env=None):
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run([MG, *args], capture_output=True, text=True, timeout=120,
                       env=e, cwd=ROOT)
    lines = [l for l in p.stdout.splitlines() if l.strip()]
    return p.returncode, lines, p


class CliContract(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"MG_OUT": self.tmp.name}

    def tearDown(self):
        self.tmp.cleanup()

    def envelope(self, *args):
        code, lines, p = run(*args, env=self.env)
        self.assertEqual(len(lines), 1, f"stdout must be one JSON line: {p.stdout!r}")
        env = json.loads(lines[0])
        self.assertEqual(env["schema"], "mg.result/1")
        for k in ("tool", "ok", "status", "summary", "metrics", "artifacts", "issues", "next"):
            self.assertIn(k, env)
        self.assertIn(env["status"], ("PASS", "FAIL", "PARTIAL", "NOT RUN", "NOT AVAILABLE"))
        return code, env

    def test_tools_lists_the_whole_registry(self):
        code, env = self.envelope("tools")
        self.assertEqual(code, 0)
        ids = {t["id"] for t in env["data"]["tools"]}
        self.assertEqual(ids, {t.id for t in registry.TOOLS})

    def test_one_tool_schema(self):
        code, env = self.envelope("tools", "layout.generate")
        self.assertEqual(code, 0)
        self.assertIn("hints", env["data"]["tool"]["input_schema"]["properties"])

    def test_unknown_command_is_a_usage_error(self):
        code, env = self.envelope("frobnicate")
        self.assertEqual(code, 2)
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "USAGE")

    def test_missing_required_argument(self):
        code, env = self.envelope("spec", "check", "--metrics", "{}")
        self.assertEqual(code, 2)
        self.assertIn("spec", env["error"]["message"])

    def test_netlist_check_pass_and_fail(self):
        code, env = self.envelope("netlist", "check", OTA)
        self.assertEqual(code, 0)
        self.assertEqual(env["status"], "PASS")
        self.assertEqual(env["metrics"]["mos"], 5)
        bad = os.path.join(self.tmp.name, "bad.spice")
        with open(bad, "w") as f:
            f.write(".subckt b VDD VSS A\nXM1 A A VSS VSS nfet_03v3 W=2 L=0.5u\n.ends\n")
        code, env = self.envelope("netlist.check", bad)        # dotted form works too
        self.assertEqual(code, 1)
        self.assertEqual(env["status"], "FAIL")
        self.assertIn("UNIT_MISSING", {i["code"] for i in env["issues"]})

    def test_pdk_info_and_list(self):
        code, env = self.envelope("pdk", "list")
        self.assertEqual(code, 0)
        self.assertIn("sky130A", {p["name"] for p in env["data"]["pdks"]})
        code, env = self.envelope("pdk", "info", "--model", "pnp_10p00x10p00")
        self.assertEqual(env["data"]["device"]["terminals"], ["c", "b", "e"])

    def test_spec_check_with_shorthand(self):
        code, env = self.envelope("spec", "check", "--metrics", '{"tc_ppm_c": 120}',
                                  "--spec", '{"tc_ppm_c": "<= 300"}')
        self.assertEqual((code, env["status"]), (0, "PASS"))
        code, env = self.envelope("spec", "check", "--metrics", '{"tc_ppm_c": 420}',
                                  "--spec", "vref_md")
        self.assertEqual((code, env["status"]), (1, "FAIL"))

    def test_design_workspace(self):
        code, env = self.envelope("design", "init", "cli-test", "--netlist", OTA,
                                  "--prompt", "a 5T OTA")
        self.assertEqual((code, env["status"]), (0, "PASS"))
        ws = os.path.join(self.tmp.name, "cli-test")
        exp = json.load(open(os.path.join(ws, "experiment.json")))
        self.assertEqual(exp["experiment_id"], "cli-test")
        self.assertEqual(exp["pdk"], "gf180mcuD")
        code, env = self.envelope("design", "init", "cli-test")
        self.assertEqual(env["status"], "FAIL")              # never overwritten
        code, env = self.envelope("design", "init", "Bad_Name")
        self.assertEqual(code, 2)
        code, env = self.envelope("netlist", "check", "--design", "cli-test")
        self.assertEqual(env["status"], "PASS")
        self.assertTrue(os.path.isdir(os.path.join(ws, "netlist_check")))

    def test_help_is_text(self):
        p = subprocess.run([MG, "layout", "generate", "--help"], capture_output=True,
                           text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0)
        self.assertIn("--hints", p.stdout)


class Internals(unittest.TestCase):

    def test_spice_numbers(self):
        self.assertAlmostEqual(parse_number("20u"), 20e-6)
        self.assertAlmostEqual(parse_number("1meg"), 1e6)
        self.assertAlmostEqual(parse_number("3.3"), 3.3)
        self.assertAlmostEqual(parse_number("1p"), 1e-12)
        with self.assertRaises(ValueError):
            parse_number("abc")

    def test_mcp_names_are_legal_and_unique(self):
        names = [t["name"] for t in registry.mcp_tools()]
        self.assertEqual(len(names), len(set(names)))
        for n in names:
            self.assertRegex(n, r"^[a-zA-Z0-9_-]{1,64}$")

    def test_import_without_the_layout_stack(self):
        code = ("import sys; sys.modules['glayout'] = None; sys.modules['gdsfactory'] = None\n"
                "import mg; from mg import Spec; from mg.agent.cli import main\n"
                "from mg.netlist_check import check_netlist; from mg import pdk_profile\n"
                "print('ok')")
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": os.path.join(ROOT, "src")})
        self.assertEqual(p.stdout.strip(), "ok", p.stderr)

    def test_background_job_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("MG_OUT")
            os.environ["MG_OUT"] = tmp
            try:
                rd = runio.new_run_dir("netlist.check")
                job = runio.start_job("netlist.check", {"netlist": OTA}, rd, 60)
                self.assertEqual(job["state"], "running")
                state, res = runio.wait_job(rd, 60)
                self.assertEqual(state["state"], "done", runio.log_tail(rd / "log.txt"))
                self.assertEqual(res["status"], "PASS")
                self.assertEqual(runio.find_job(job["id"]), rd)
            finally:
                if old is None:
                    os.environ.pop("MG_OUT", None)
                else:
                    os.environ["MG_OUT"] = old


class TimeoutOption(unittest.TestCase):
    """timeout_s: one schema entry on the three ngspice tools, forwarded."""
    TOOLS = ("sim.run", "measure.vref", "measure.ota")

    class Stop(Exception):
        pass

    def _ctx(self, tmp, tool):
        from types import SimpleNamespace
        return SimpleNamespace(tool=tool, path=lambda n: os.path.join(tmp, n),
                               stage=lambda *_: None, design=None)

    def test_schema_has_timeout_s_number(self):
        for tid in self.TOOLS:
            prop = registry.get(tid).schema["properties"]["timeout_s"]
            self.assertEqual(prop["type"], "number", tid)
            self.assertIn("MG_NGSPICE_TIMEOUT", prop["description"], tid)

    def test_handlers_forward_timeout(self):
        from unittest import mock
        import mg.measure  # noqa: F401  bind the real Testbench before it is patched
        from mg.agent.handlers import measure as hm, sim as hs
        stop = self.Stop
        seen = {}

        def capture(name):
            def f(*a, **kw):
                seen[name] = kw.get("timeout")
                raise stop
            return f

        class TB:
            def __init__(self, *a, **kw):
                seen["sim.run"] = kw.get("timeout")
                raise stop
        cases = {
            "sim.run": (hs.run, {"analysis": "op", "netlist": OTA,
                                 "supplies": {"VDD": 3.3, "VSS": 0}}),
            "measure.vref": (hm.vref, {"netlist": OTA}),
            "measure.ota": (hm.ota, {"netlist": OTA, "out": "OUT", "inp": "INP"}),
        }
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("mg.analysis.Testbench", TB), \
                mock.patch("mg.measure.measure_vref", capture("measure.vref")), \
                mock.patch("mg.measure.measure_ota", capture("measure.ota")):
            for tid, (fn, base) in cases.items():
                ctx = self._ctx(tmp, registry.get(tid))
                for given in (None, 123.5):
                    seen.clear()
                    args = dict(base)
                    if given is not None:
                        args["timeout_s"] = given
                    with self.assertRaises(stop):
                        fn(args, ctx)
                    self.assertEqual(seen[tid], given, (tid, given))

    def test_non_positive_timeout_is_a_usage_error(self):
        from mg.agent.cli import UsageError
        from mg.agent.handlers import measure as hm, sim as hs
        for fn, base in ((hs.run, {"analysis": "op", "netlist": OTA}),
                         (hm.vref, {"netlist": OTA}),
                         (hm.ota, {"netlist": OTA, "out": "OUT", "inp": "INP"})):
            for bad in (0, -5):
                with self.assertRaises(UsageError):
                    fn({**base, "timeout_s": bad}, None)


class BooleanFlagSpaceForm(unittest.TestCase):
    """`--flag false` must be false, not true plus a stray word."""

    def test_space_form_literals(self):
        from mg.agent.cli import parse_args
        tool = registry.get("layout.optimize")
        base = ["--netlist", "x.spice"]
        self.assertIs(parse_args(tool, base + ["--rotate-resistors", "false"])[0]["rotate_resistors"], False)
        self.assertIs(parse_args(tool, base + ["--rotate-resistors", "true"])[0]["rotate_resistors"], True)
        self.assertIs(parse_args(tool, base + ["--rotate-resistors=false"])[0]["rotate_resistors"], False)
        self.assertIs(parse_args(tool, ["--rotate-resistors"] + base)[0]["rotate_resistors"], True)
        self.assertIs(parse_args(tool, base + ["--no-rotate-resistors"])[0]["rotate_resistors"], False)


class KLayoutDesktop(unittest.TestCase):
    def test_cwd_and_technology_selection(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            viewer = folder / "viewer"
            viewer.write_text('#!/bin/sh\nif [ "$1" = -v ]; then echo "KLayout 0.30.10"; exit 0; fi\n'
                              '[ "$QT_QPA_PLATFORM" = xcb ] || exit 5\n'
                              'printf "%s\\n" "${PDK-unset}" "${GF_PDK_OPTION-}" "$PDKPATH" > "$RECORD/technology"\n'
                              'printf "%s\\n" "$@" > "$RECORD/opened"\n')
            viewer.chmod(0o755)
            env = dict(os.environ, PDK_ROOT=tmp, PDKPATH="", MG_KLAYOUT=str(viewer), RECORD=tmp,
                       DISPLAY=":98", WAYLAND_DISPLAY="", QT_QPA_PLATFORM="offscreen", GF_PDK_OPTION="A")
            layout = folder / "my inv.gds"
            layout.touch()
            for name, tech in (("gf180mcuD", "gf180mcu"), ("sky130A", "sky130A"),
                               ("ihp-sg13g2", "sg13g2"), ("ihp-sg13cmos5l", "sg13cmos5l")):
                base = folder / name / "libs.tech/klayout/tech"
                base.mkdir(parents=True)
                files = [base / (tech + suffix) for suffix in (".lyt", ".lyp")]
                for f in files:
                    f.touch()
                proc = subprocess.run([MG, "klayout", layout.name, "--pdk", name],
                                      env=env, cwd=folder, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["metrics"]["pdk"], name)
                expected = ["-e", "-nn", str(files[0]), "-l", str(files[1]), str(layout)]
                expected.extend(["-rr", str(Path(ROOT) / "scripts/klayout_editor.py")])
                self.assertEqual((folder / "opened").read_text().splitlines(), expected)
                self.assertEqual((folder / "technology").read_text().splitlines(),
                                 ["unset" if name == "gf180mcuD" else name,
                                  "D" if name == "gf180mcuD" else "A", str(folder / name)])

    def test_editor_expands_first_child_level_and_preserves_deeper_views(self):
        import runpy
        from types import SimpleNamespace
        from unittest.mock import patch

        for initial, expected in ((1, 2), (2, 2), (5, 5)):
            view = SimpleNamespace(max_hier_levels=initial,
                                   active_cellview=lambda: SimpleNamespace(technology="sky130A"))
            window = SimpleNamespace(current_view=lambda: view)
            app = SimpleNamespace(main_window=lambda: window)
            pya = SimpleNamespace(Application=SimpleNamespace(instance=lambda: app))
            with patch.dict(sys.modules, {"pya": pya}):
                runpy.run_path(os.path.join(ROOT, "scripts", "klayout_editor.py"))
            self.assertEqual(view.max_hier_levels, expected)

    def test_gf180_blank_choices_are_filled_before_pdk_sizing(self):
        import runpy
        from types import SimpleNamespace
        from unittest.mock import patch

        window = SimpleNamespace(current_view=lambda: None)
        app = SimpleNamespace(main_window=lambda: window)
        pya = SimpleNamespace(Application=SimpleNamespace(instance=lambda: app))
        with patch.dict(sys.modules, {"pya": pya}):
            macro = runpy.run_path(os.path.join(ROOT, "scripts", "klayout_editor.py"))

        seen = []
        params = [
            SimpleNamespace(name="bulk", default=None, choice_values=lambda: ["None", "Bulk Tie"]),
            SimpleNamespace(name="volt", default="3.3V", choice_values=lambda: ["3.3V", "5V"]),
            SimpleNamespace(name="gate_con_pos", default=None, choice_values=lambda: ["top", "bottom"]),
        ]
        mos = SimpleNamespace(get_parameters=lambda: params, bulk="", volt=None, gate_con_pos=[])
        mos.coerce_parameters_impl = lambda: seen.append((mos.bulk, mos.volt, mos.gate_con_pos))
        macro["configure_choices"](mos)
        self.assertEqual(params[0].default, "None")
        mos.coerce_parameters_impl()
        mos.bulk, mos.volt, mos.gate_con_pos = "Bulk Tie", "5V", "bottom"
        mos.coerce_parameters_impl()
        self.assertEqual(seen, [("None", "3.3V", "top"), ("Bulk Tie", "5V", "bottom")])

    def test_missing_layout_and_invalid_pdk(self):
        for args in ([], ["missing.gds"], ["missing.gds", "--pdk", "no-such-pdk"], ["../test.gds"]):
            code, _, proc = run("klayout", *args)
            self.assertEqual(code, 2, proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
