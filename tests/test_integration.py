#!/usr/bin/env python3
"""Chip-level integration: module discovery and LibreLane deliverables.

Uses synthetic module manifests so it runs in milliseconds — the layout flow is
already covered by tests/test_outputs.py. What matters here is that discovery,
the top-level Verilog, the LibreLane config and the Chipathon files are correct
and consistent with each other.

Run:  python tests/test_integration.py
"""

import json
import os
import shutil
import sys
import tempfile
import unittest


def _repo_src():
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(8):
        cand = os.path.join(d, "src")
        if os.path.isdir(os.path.join(cand, "mg")):
            return cand
        d = os.path.dirname(d)
    raise RuntimeError("could not locate src/mg")


sys.path.insert(0, _repo_src())

from mg.integrate import (  # noqa: E402
    discover_modules, integrate, write_librelane_config, write_top_verilog,
)

MODULES = {
    "ota_5t": ["vdd", "vss", "inp", "inm", "out", "vb"],
    "inverter": ["vdd", "vss", "a", "y"],
}


def _fake_module(root, cell, ports, *, with_lef=True):
    d = os.path.join(root, cell)
    os.makedirs(d, exist_ok=True)
    files = {}
    for view, ext in (("gds", ".gds"), ("lib", ".lib"), ("verilog", ".v"),
                      ("sch_spice", ".spice"), ("pex_spice", ".pex.spice")):
        fn = f"{cell}{ext}"
        open(os.path.join(d, fn), "w").write(f"* {view} for {cell}\n")
        files[view] = fn
    if with_lef:
        fn = f"{cell}.lef"
        open(os.path.join(d, fn), "w").write(
            f"MACRO {cell}\n  SIZE 20.000 BY 30.000 ;\n"
            + "".join(f"  PIN {p}\n  END {p}\n" for p in ports)
            + f"END {cell}\n")
        files["lef"] = fn
    else:
        files["lef"] = None
    json.dump({"cell": cell, "files": files,
               "ports": [{"name": p,
                          "direction": "power" if p == "vdd" else
                                       "ground" if p == "vss" else "inout"}
                         for p in ports]},
              open(os.path.join(d, f"{cell}.views.json"), "w"), indent=2)
    return d


class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        for cell, ports in MODULES.items():
            _fake_module(self.tmp, cell, ports)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_finds_every_module(self):
        mods = discover_modules([self.tmp])
        self.assertEqual([m.cell for m in mods], sorted(MODULES))
        for m in mods:
            self.assertEqual(m.missing(["gds", "lef", "lib", "verilog"]), [])

    def test_reports_a_module_missing_its_lef(self):
        _fake_module(self.tmp, "no_lef", ["vdd", "vss", "z"], with_lef=False)
        mods = {m.cell: m for m in discover_modules([self.tmp])}
        self.assertIn("lef", mods["no_lef"].missing(["lef"]))


class Deliverables(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        for cell, ports in MODULES.items():
            _fake_module(self.tmp, cell, ports)
        self.out = os.path.join(self.tmp, "integration")
        self.res = integrate("chip_top", [self.tmp], self.out,
                             title="t", team="team", repo_root=self.tmp,
                             run=False, verbosity=0)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_every_deliverable_written(self):
        for key in ("top_verilog", "config", "info_yaml", "macros"):
            self.assertTrue(os.path.isfile(self.res[key]), f"{key} missing")
        self.assertEqual(len(self.res["lvs_configs"]), len(MODULES))

    def test_supplies_shared_signals_namespaced(self):
        v = open(self.res["top_verilog"]).read()
        # one shared supply pair at the top
        self.assertIn("inout  vdd;", v)
        self.assertIn("inout  vss;", v)
        # signals namespaced per block: two blocks with a pin named `y`/`out`
        # must not be silently tied together
        self.assertIn("ota_5t_out", v)
        self.assertIn("inverter_y", v)
        self.assertIn(".vdd(vdd)", v)

    def test_librelane_config_declares_macros(self):
        cfg = json.load(open(self.res["config"]))
        self.assertEqual(cfg["DESIGN_NAME"], "chip_top")
        self.assertEqual(sorted(cfg["MACROS"]), sorted(MODULES))
        for cell in MODULES:
            m = cfg["MACROS"][cell]
            self.assertTrue(m["lef"] and m["gds"])
            self.assertIn(f"u_{cell}", m["instances"])
        # die area must come from the LEF sizes, not a placeholder
        x0, y0, x1, y1 = cfg["DIE_AREA"]
        self.assertGreater(x1 - x0, 20.0)
        self.assertGreater(y1 - y0, 30.0)

    def test_info_yaml_lists_configs_and_pins(self):
        text = open(self.res["info_yaml"]).read()
        self.assertIn("project:", text)
        self.assertIn("lvs_config:", text)
        for cell in MODULES:
            self.assertIn(f'lvs_config_{cell}.json', text)
            self.assertIn(f'name: "{cell}"', text)

    def test_lvs_config_uses_portable_paths(self):
        for path in self.res["lvs_configs"]:
            cfg = json.load(open(path))
            self.assertTrue(cfg["LAYOUT_FILE"].startswith("$UPRJ_ROOT/"),
                            f"non-portable path: {cfg['LAYOUT_FILE']}")
            self.assertEqual(cfg["TOP_LAYOUT"], "$TOP_SOURCE")

    def test_librelane_absence_is_not_a_pass(self):
        # Generating a config is not running the flow. If LibreLane is not
        # installed the status must say NOT RUN, never PASS.
        st = self.res["librelane"]["status"]
        self.assertIn(st, ("NOT RUN", "PASS", "FAIL"))
        if shutil.which("librelane") is None and shutil.which("openlane") is None:
            self.assertNotEqual(st, "PASS")


def main():
    loader = unittest.TestLoader()
    suite = unittest.TestSuite([loader.loadTestsFromTestCase(c)
                                for c in (Discovery, Deliverables)])
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    ok = res.testsRun - len(res.failures) - len(res.errors)
    print(f"\n=== {ok}/{res.testsRun} PASS ===")
    return 0 if res.wasSuccessful() else 1


class StdCellLibraryPerPdk(unittest.TestCase):
    """integrate() must write the standard-cell library of the PDK it was asked for, not the GF180 one."""

    def _integrate(self, pdk):
        tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        _fake_module(tmp, "inverter", MODULES["inverter"])
        kwargs = {} if pdk is None else {"pdk": pdk}
        res = integrate("chip_top", [tmp], os.path.join(tmp, "integration"), repo_root=tmp, run=False, verbosity=0, **kwargs)
        return json.load(open(res["config"])), json.load(open(res["lvs_configs"][0]))

    def test_gf180_output_is_the_gf180_library(self):
        for pdk in (None, "gf180mcuD"):
            cfg, lvs = self._integrate(pdk)
            self.assertEqual(cfg["STD_CELL_LIBRARY"], "gf180mcu_fd_sc_mcu7t5v0")
            self.assertEqual(lvs["STD_CELL_LIBRARY"], "gf180mcu_fd_sc_mcu7t5v0")
            self.assertEqual(cfg["VDD_PIN_VOLTAGE"], 3.3)
            self.assertEqual(cfg["LIB"], {"*_tt_025C_3v30": [
                "pdk_dir::libs.ref/gf180mcu_fd_sc_mcu7t5v0/lib/gf180mcu_fd_sc_mcu7t5v0__tt_025C_3v30.lib"]})

    def test_sky130_output_is_the_sky130_library_with_a_matching_lib_path(self):
        cfg, lvs = self._integrate("sky130A")
        self.assertEqual(cfg["STD_CELL_LIBRARY"], "sky130_fd_sc_hd")
        self.assertEqual(lvs["STD_CELL_LIBRARY"], "sky130_fd_sc_hd")
        self.assertEqual(cfg["VDD_PIN_VOLTAGE"], 1.8)
        self.assertEqual(cfg["LIB"], {"*_tt_025C_1v80": [
            "pdk_dir::libs.ref/sky130_fd_sc_hd/lib/sky130_fd_sc_hd__tt_025C_1v80.lib"]})

    def test_an_explicit_library_still_wins(self):
        tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        _fake_module(tmp, "inverter", MODULES["inverter"])
        cfg = json.load(open(write_librelane_config(
            "chip_top", discover_modules([tmp]), os.path.join(tmp, "o"), pdk="gf180mcuD",
            std_cell_library="gf180mcu_fd_sc_mcu9t5v0")))
        self.assertEqual(cfg["STD_CELL_LIBRARY"], "gf180mcu_fd_sc_mcu9t5v0")


if __name__ == "__main__":
    sys.exit(main())


# ---- per-PDK discovery, LibreLane transport selection, sign-off environment -----------------------

import types  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import mg.integrate as _integ  # noqa: E402


def _tagged_module(root, cell, pdk):
    d = _fake_module(root, cell, MODULES["inverter"])
    path = os.path.join(d, f"{cell}.views.json")
    data = json.load(open(path))
    data["pdk"] = pdk
    json.dump(data, open(path, "w"))


class PdkFilter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        _tagged_module(self.tmp, "g1", "gf180mcuD")
        _tagged_module(self.tmp, "s1", "sky130A")
        _fake_module(self.tmp, "legacy", MODULES["inverter"])     # declares no PDK

    def test_filter_keeps_matching_and_unlabelled_manifests(self):
        self.assertEqual([m.cell for m in discover_modules([self.tmp], pdk="sky130A")], ["legacy", "s1"])
        self.assertEqual([m.cell for m in discover_modules([self.tmp], pdk="sky130")], ["legacy", "s1"])  # alias
        self.assertEqual([m.cell for m in discover_modules([self.tmp], pdk="gf180mcuD")], ["g1", "legacy"])
        self.assertEqual(len(discover_modules([self.tmp])), 3)            # no pdk: unchanged

    def test_manifests_without_a_pdk_are_reported_not_mixed_in_silently(self):
        seen = []
        mods = discover_modules([self.tmp], pdk="sky130A", undeclared=seen)
        self.assertEqual([m.cell for m in mods], ["legacy", "s1"])
        self.assertEqual([os.path.basename(p) for p in seen], ["legacy.views.json"])
        seen = []
        discover_modules([self.tmp], undeclared=seen)                      # no pdk filter: nothing to report
        self.assertEqual(seen, [])

    def test_integrate_result_carries_the_undeclared_pdk_warning(self):
        res = integrate("chip_top", [self.tmp], os.path.join(self.tmp, "o"), pdk="sky130A", verbosity=0)
        self.assertEqual([os.path.basename(p) for p in res["undeclared_pdk"]], ["legacy.views.json"])
        self.assertTrue(any("legacy.views.json" in w and "declares no pdk" in w for w in res["warnings"]))

    def test_mixed_pdk_root_no_longer_crashes_integrate(self):
        for pdk, cells in (("sky130A", ["legacy", "s1"]), ("gf180mcuD", ["g1", "legacy"])):
            res = integrate("top", [self.tmp], os.path.join(self.tmp, f"o_{pdk}"), pdk=pdk, repo_root=self.tmp,
                            run=False, verbosity=0)
            self.assertEqual(res["modules"], cells)
            self.assertEqual(json.load(open(res["config"]))["PDK"], pdk)

    def test_only_foreign_modules_report_not_run_with_the_pdk_in_the_reason(self):
        tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        _tagged_module(tmp, "g1", "gf180mcuD")
        res = integrate("top", [tmp], os.path.join(tmp, "o"), pdk="sky130A", repo_root=tmp, verbosity=0)
        self.assertEqual(res["status"], "NOT RUN")
        self.assertIn("sky130A", res["reason"])


class RunLibrelaneSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.config = os.path.join(self.tmp, "config.json")
        json.dump({"STD_CELL_LIBRARY": "sky130_fd_sc_hd"}, open(self.config, "w"))
        self.pdk_dir = os.path.join(self.tmp, "pdk", "sky130A")
        os.makedirs(self.pdk_dir)
        pdk_dir = self.pdk_dir
        patch = mock.patch("mg.pdk_profile.PDKProfile.path", lambda self, root=None: Path(pdk_dir))
        patch.start()
        self.addCleanup(patch.stop)

    def _no_native(self):
        return mock.patch.multiple(_integ.shutil, which=lambda name: None), \
            mock.patch.dict(sys.modules, {"librelane": None})

    def test_native_binary_is_used_and_the_image_is_not_touched(self):
        done = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(_integ.shutil, "which", lambda name: "/usr/bin/librelane"), \
                mock.patch.object(_integ.subprocess, "run", return_value=done) as run, \
                mock.patch.object(_integ, "_local_container_image", side_effect=AssertionError("image used")):
            res = _integ.run_librelane(self.config, pdk="sky130A")
        self.assertEqual((res["status"], res["transport"]), ("PASS", "native"))
        self.assertEqual(run.call_args[0][0], ["/usr/bin/librelane", self.config])

    def test_docker_only_cli_without_host_tools_uses_the_pinned_image(self):
        # `pip install librelane` puts only the Docker launcher on PATH; run without
        # --dockerized it would need Yosys/OpenROAD on the host, so MG uses its image.
        which = lambda name: "/home/u/.local/bin/librelane" if name == "librelane" else None
        with mock.patch.dict(os.environ, {"MG_LIBRELANE_TRANSPORT": ""}), \
                mock.patch.object(_integ.shutil, "which", which), \
                mock.patch.object(_integ.subprocess, "run", side_effect=AssertionError("native used")), \
                mock.patch.object(_integ, "_local_container_image", return_value=(False, "no docker")):
            res = _integ.run_librelane(self.config, pdk="sky130A", repo_root=self.tmp)
        self.assertEqual(res["status"], "NOT AVAILABLE")

    def test_transport_override_native_forces_the_cli(self):
        done = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        which = lambda name: "/opt/librelane" if name == "librelane" else None
        with mock.patch.dict(os.environ, {"MG_LIBRELANE_TRANSPORT": "native"}), \
                mock.patch.object(_integ.shutil, "which", which), \
                mock.patch.object(_integ.subprocess, "run", return_value=done) as run, \
                mock.patch.object(_integ, "_local_container_image", side_effect=AssertionError("image used")):
            res = _integ.run_librelane(self.config, pdk="sky130A")
        self.assertEqual(res["transport"], "native")
        self.assertEqual(run.call_args[0][0], ["/opt/librelane", self.config])

    def test_neither_native_nor_image_is_not_available_never_fail(self):
        a, b = self._no_native()
        with a, b, mock.patch.object(_integ, "_local_container_image", return_value=(False, "no docker")):
            res = _integ.run_librelane(self.config, pdk="sky130A", repo_root=self.tmp)
        self.assertEqual(res["status"], "NOT AVAILABLE")
        self.assertIn("no docker", res["reason"])

    def test_missing_pdk_directory_is_not_available(self):
        os.rmdir(self.pdk_dir)
        a, b = self._no_native()
        with a, b, mock.patch.object(_integ, "_local_container_image", return_value=(True, "")):
            res = _integ.run_librelane(self.config, pdk="sky130A", repo_root=self.tmp)
        self.assertEqual(res["status"], "NOT AVAILABLE")

    def test_image_stream_transport_uses_the_pinned_image_and_the_argument_pdk(self):
        a, b = self._no_native()
        with a, b, mock.patch.object(_integ, "_local_container_image", return_value=(True, "")), \
                mock.patch.object(_integ, "_bind_mounts_work", return_value=False), \
                mock.patch("mg.container_workspace.execute_streamed",
                           return_value={"status": "FAIL", "returncode": 1, "transport": "stream"}) as streamed:
            res = _integ.run_librelane(self.config, pdk="sky130A", repo_root=self.tmp)
        argv = streamed.call_args[0][0]
        self.assertEqual(argv[:1] + argv[1:8], ["librelane", "--manual-pdk", "--pdk-root", "/pdk", "--pdk",
                                                 "sky130A", "--scl", "sky130_fd_sc_hd"])
        self.assertEqual(streamed.call_args[1]["image"], _integ.LIBRELANE_IMAGE)
        self.assertIn("@sha256:24640bd645ae", _integ.LIBRELANE_IMAGE)
        self.assertEqual(streamed.call_args[1]["pdk_name"], "sky130A")
        self.assertEqual(res["status"], "FAIL")

    def test_image_bind_transport_command_is_read_only_isolated_and_restores_the_config(self):
        a, b = self._no_native()
        original = open(self.config).read()
        seen = {}

        def fake_run(command, **kw):
            seen["command"] = command
            seen["config_during"] = open(self.config).read()
            return types.SimpleNamespace(returncode=1)
        with a, b, mock.patch.object(_integ, "_local_container_image", return_value=(True, "")), \
                mock.patch.object(_integ, "_bind_mounts_work", return_value=True), \
                mock.patch.object(_integ.subprocess, "run", fake_run):
            res = _integ.run_librelane(self.config, pdk="sky130A", repo_root=self.tmp)
        command = seen["command"]
        self.assertEqual(command[:2], ["docker", "run"])
        for flag in ("--security-opt", "label=disable", "--network", "none", "--user"):
            self.assertIn(flag, command)
        self.assertIn(f"{os.path.realpath(self.tmp)}:/work:ro", command)
        self.assertIn(f"{self.pdk_dir}:/pdk/sky130A:ro", command)
        self.assertTrue(any(c.endswith(":rw") for c in command))
        self.assertIn(_integ.LIBRELANE_IMAGE, command)
        self.assertEqual(open(self.config).read(), original)            # restored
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["transport"], "bind")

    def test_a_finished_flow_with_nonzero_final_checks_is_a_fail(self):
        run_dir = os.path.join(self.tmp, "runs", "integration", "final")
        os.makedirs(run_dir)
        metrics = {k: 0 for k in _integ.LIBRELANE_REQUIRED_CHECKS}
        json.dump(metrics, open(os.path.join(run_dir, "metrics.json"), "w"))
        self.assertEqual(_integ._final_checks(self.tmp, "integration")["status"], "PASS")
        metrics["design__lvs_error__count"] = 2
        json.dump(metrics, open(os.path.join(run_dir, "metrics.json"), "w"))
        checks = _integ._final_checks(self.tmp, "integration")
        self.assertEqual((checks["status"], checks["violations"]), ("FAIL", {"design__lvs_error__count": 2}))
        del metrics["route__drc_errors"]
        json.dump(metrics, open(os.path.join(run_dir, "metrics.json"), "w"))
        self.assertIn("route__drc_errors", _integ._final_checks(self.tmp, "integration")["missing"])
        self.assertEqual(_integ._final_checks(self.tmp, "nope")["status"], "NOT AVAILABLE")


class SignoffEnvironment(unittest.TestCase):
    def _run(self, pdk):
        seen = {}
        record = lambda name, ret: (lambda *a, **k: (seen.setdefault(name, (os.environ.get("PDK"),
                                                                            os.environ.get("PDKPATH"))), ret)[1])
        tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        asm = {"gds": os.path.join(tmp, "t.gds"), "ports": [{"name": "a", "direction": "inout"}]}
        with mock.patch("mg.outputs.write_lef", record("lef", "lef")), \
                mock.patch("mg.outputs.write_lib", record("lib", "lib")), \
                mock.patch("mg.checks.run_drc", record("drc", {"clean": True, "summary": "ok"})), \
                mock.patch("mg.checks.run_lvs", record("lvs", {"match": True, "summary": {}})), \
                mock.patch("mg.checks.run_pex", record("pex", {"ok": True})):
            before = os.environ.get("PDK")
            _integ._signoff_top("t", asm, tmp, verbosity=0, pdk=pdk)
            self.assertEqual(os.environ.get("PDK"), before)                # restored
        return seen

    def test_every_leg_runs_in_the_requested_pdk_environment(self):
        for pdk in ("sky130A", "gf180mcuD"):
            seen = self._run(pdk)
            self.assertEqual(sorted(seen), ["drc", "lef", "lib", "lvs", "pex"])
            for name, (env_pdk, path) in seen.items():
                self.assertEqual(env_pdk, pdk, name)
                self.assertTrue(path.endswith(pdk), name)


def _views2_module(root, cell, ports, pdk="sky130A"):
    d = _fake_module(root, cell, ports)
    path = os.path.join(d, f"{cell}.views.json")
    data = json.load(open(path))
    data.update(schema="mg.views/2", pdk=pdk)
    data["ports"] = [{"name": p, "direction": "power" if p.lower() == "vdd" else
                      "ground" if p.lower() == "vss" else "input" if p in ("a", "inp") else "output"}
                     for p in ports]
    json.dump(data, open(path, "w"))


class CompositionBuild(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        _views2_module(self.tmp, "inverter", ["vdd", "vss", "a", "y"])
        _views2_module(self.tmp, "ota_5t", ["vdd", "vss", "inp", "out"])
        self.modules = discover_modules([self.tmp], pdk="sky130A")
        p = mock.patch.object(_integ, "_aligning_orientation", return_value="N")
        p.start()
        self.addCleanup(p.stop)

    def test_default_one_domain_composition(self):
        cfg = _integ.build_composition("chip", self.modules, pdk="sky130A", repo_root=self.tmp)
        self.assertEqual((cfg["schema"], cfg["name"], cfg["pdk"]), ("mg.composition/1", "chip", "sky130A"))
        ports = {p["name"]: p for p in cfg["ports"]}
        self.assertEqual((ports["vdd"]["kind"], ports["vss"]["kind"]), ("power", "ground"))
        self.assertEqual((ports["u_inverter_a"]["kind"], ports["u_inverter_a"]["direction"]), ("analog", "input"))
        self.assertEqual(ports["u_ota_5t_out"]["direction"], "output")
        self.assertEqual(len(ports), 2 + 4)
        kids = {c["instance"]: c for c in cfg["children"]}
        self.assertEqual(sorted(kids), ["u0", "u1"])                  # cell order: inverter, ota_5t
        self.assertEqual(kids["u0"]["connections"]["vdd"], "vdd")
        self.assertEqual(kids["u0"]["pin_kinds"], {"a": "analog", "y": "analog"})
        for kid in kids.values():
            self.assertTrue(kid["placement"]["align_power"])
            self.assertFalse(os.path.isabs(kid["manifest"]))         # inside the repository: repo-relative
            self.assertTrue(kid["manifest"].endswith(".views.json"))
        xs = [kids[n]["placement"]["location"][0] for n in ("u0", "u1")]
        self.assertLess(xs[0] + 20.0, xs[1])                          # side by side, LEF width 20
        self.assertGreater(cfg["die_area"][2], xs[1] + 20.0)

    def test_explicit_supply_map_gives_separate_domains(self):
        smap = {"u_inverter": {"vdd": "avdd_0", "vss": "vss"}, "u_ota_5t": {"vdd": "avdd_1", "vss": "vss"}}
        cfg = _integ.build_composition("chip", self.modules, pdk="sky130A", supply_map=smap, repo_root=self.tmp)
        names = {p["name"] for p in cfg["ports"] if p["kind"] == "power"}
        self.assertEqual(names, {"avdd_0", "avdd_1"})

    def test_explicit_empty_supply_map_is_not_replaced_by_the_default(self):
        # {} is an explicit (empty) map: the macros then have no supplies and are refused,
        # rather than silently getting the one-domain default
        with self.assertRaisesRegex(ValueError, "explicit supply map required"):
            _integ.build_composition("chip", self.modules, pdk="sky130A", supply_map={}, repo_root=self.tmp)

    def test_legacy_views_are_refused(self):
        self.modules[0].schema = "mg.views/1"
        with self.assertRaisesRegex(ValueError, "views/2"):
            _integ.build_composition("chip", self.modules, pdk="sky130A", repo_root=self.tmp)


class AligningOrientation(unittest.TestCase):
    def _pick(self, outcomes):
        child = {"instance": "u0", "placement": {"location": [1, 1], "orientation": "N", "align_power": True}}
        seen = []

        def align(checked, placements):
            seen.append(placements["u0"]["orientation"])
            if not outcomes[len(seen) - 1]:
                raise ValueError("no y position reaches every supply pin")
            return placements, {}
        with mock.patch("mg.composition.validate_composition", lambda c, root: {"config": c}), \
                mock.patch("mg.composition.align_power_placements", align):
            return _integ._aligning_orientation({"children": []}, child, Path(".")), seen

    def test_flips_only_when_north_cannot_reach(self):
        self.assertEqual(self._pick([True]), ("N", ["N"]))
        self.assertEqual(self._pick([False, True]), ("FS", ["N", "FS"]))
        self.assertEqual(self._pick([False, False])[0], "N")      # the qualification flow reports the refusal


class RunPathSelection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _integrate(self, make, **kw):
        make()
        with mock.patch.object(_integ, "_run_qualification_flow",
                               return_value={"status": "PASS", "flow": "composition"}) as qual, \
                mock.patch.object(_integ, "run_librelane", return_value={"status": "NOT AVAILABLE"}) as generic:
            res = integrate("top", [self.tmp], os.path.join(self.tmp, "o"), pdk="sky130A", repo_root=self.tmp,
                            run=True, verbosity=0, **kw)
        return res, qual, generic

    def test_views2_macros_run_through_the_qualification_flow_with_a_default_supply_map(self):
        res, qual, generic = self._integrate(lambda: _views2_module(self.tmp, "inverter", MODULES["inverter"]))
        self.assertEqual(res["librelane"]["flow"], "composition")
        generic.assert_not_called()
        self.assertEqual(qual.call_args[1]["supply_map"], {"u_inverter": {"vdd": "vdd", "vss": "vss"}})

    def test_legacy_macros_keep_the_generic_runner(self):
        res, qual, generic = self._integrate(lambda: _fake_module(self.tmp, "inverter", MODULES["inverter"]))
        qual.assert_not_called()
        generic.assert_called_once()

    def test_without_run_the_generic_recipe_still_needs_an_explicit_supply_map(self):
        _views2_module(self.tmp, "inverter", MODULES["inverter"])
        with self.assertRaisesRegex(ValueError, "explicit supply map"):
            integrate("top", [self.tmp], os.path.join(self.tmp, "o"), pdk="sky130A", repo_root=self.tmp,
                      run=False, verbosity=0)


class QualificationFlowRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mg_integ_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        _views2_module(self.tmp, "inverter", MODULES["inverter"])
        self.modules = discover_modules([self.tmp], pdk="sky130A")
        self.outdir = os.path.join(self.tmp, "o")
        os.makedirs(self.outdir)
        p = mock.patch.object(_integ, "_aligning_orientation", return_value="N")
        p.start()
        self.addCleanup(p.stop)

    def _run(self, report):
        seen = {}
        self.outdir = tempfile.mkdtemp(dir=self.tmp, prefix="o")      # a fresh directory per run

        def fake(command, **kw):
            seen["command"] = command
            if report is not None:
                q = Path(command[command.index("--outdir") + 1])
                q.mkdir(parents=True)
                (q / "qualification.json").write_text(json.dumps(report))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="boom")
        with mock.patch.object(_integ.subprocess, "run", fake):
            res = _integ._run_qualification_flow("top", self.modules, self.outdir, {}, pdk="sky130A",
                                                 repo_root=self.tmp, supply_map=None, verbosity=0)
        return res, seen["command"]

    def test_command_and_status_come_from_the_qualification_report(self):
        res, command = self._run({"status": "PASS", "integration": {"status": "PASS"}, "macro_manifest": "m.json"})
        self.assertEqual((res["status"], res["integration"], res["flow"]), ("PASS", "PASS", "composition"))
        self.assertIn("qualify_macro_integration.py", command[1])
        for flag, value in (("--pdk", "sky130A"), ("--composition", None), ("--outdir", None)):
            self.assertIn(flag, command)
        self.assertEqual(json.load(open(os.path.join(self.outdir, "composition.json")))["name"], "top")

    def test_a_refusal_is_reported_with_its_reason_and_missing_evidence_is_a_fail(self):
        res, _ = self._run({"status": "FAIL", "issue": "no y position reaches every supply pin"})
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("no y position", res["reason"])
        res, _ = self._run(None)
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("no qualification.json", res["reason"])


if __name__ == "__main__":
    sys.exit(main())
