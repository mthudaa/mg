"""scripts/mg_pdk_update.py: gated PDK updates, with no network and no ciel.

Every external command goes through the updater's ``run`` seam. A fake runner
answers `ciel ls-remote/fetch/enable`, the Magic-version probe, `git ls-remote`,
`install.sh --stage eda` and `scripts/mg layout generate` on a throw-away
PDK_ROOT, and records what was called.
"""
import importlib.util
import os
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "mg_pdk_update", REPO / "scripts" / "mg_pdk_update.py")
upd = importlib.util.module_from_spec(_spec)
sys.modules["mg_pdk_update"] = upd
_spec.loader.exec_module(upd)

OLD = "a" * 40
NEW = "b" * 40


class FakeWorld:
    """A PDK_ROOT plus a runner that behaves like ciel / git / install.sh / mg."""

    def __init__(self, tmp: Path, *, latest=NEW, remote_ok=True, requires="8.3.693",
                 magic="8.3.709", smoke_status="PASS", tag_text=""):
        self.root = tmp / "pdk_root"
        self.root.mkdir()
        self.latest, self.remote_ok = latest, remote_ok
        self.requires, self.magic, self.smoke_status = requires, magic, smoke_status
        self.tag_text = tag_text
        self.calls = []
        for fam in upd.FAMILIES.values():
            d = self.root / fam.variant
            d.mkdir()
            (d / "SOURCES").write_text(f"open_pdks {OLD}\n")

    def new_tech(self, fam):
        d = (self.root / "ciel" / fam.name / "versions" / NEW / fam.variant
             / "libs.tech" / "magic")
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{fam.variant}.tech").write_text(
            f"tech\n  format 60\nend\nversion\n version 1.0\n requires magic-{self.requires}\nend\n")

    def kinds(self):
        return [c[0] for c in self.calls]

    def __call__(self, argv, env=None, timeout=None, cwd=None, log=None):
        argv = [str(a) for a in argv]
        joined = " ".join(argv)
        if "-m ciel ls-remote" in joined:
            self.calls.append(("ls-remote", argv))
            if not self.remote_ok:
                return 1, "", "Cannot connect to host"
            return 0, f"{self.latest}\n{OLD}\n", ""
        if "-m ciel fetch" in joined:
            self.calls.append(("fetch", argv))
            fam = next(f for f in upd.FAMILIES.values() if f.name in argv)
            self.new_tech(fam)
            return 0, "", ""
        if "-m ciel enable" in joined:
            self.calls.append(("enable", argv))
            fam = next(f for f in upd.FAMILIES.values() if f.name in argv)
            (self.root / fam.variant / "SOURCES").write_text(f"open_pdks {argv[-1]}\n")
            return 0, "", ""
        if argv[:3] == ["git", "ls-remote", "--tags"]:
            self.calls.append(("git-tags", argv))
            return 0, self.tag_text, ""
        if argv[0].endswith("install.sh"):
            self.calls.append(("eda", argv, dict(env or {})))
            self.magic = (env or {}).get("MG_MAGIC_VERSION", self.magic)
            return 0, "", ""
        if "-c" in argv and "resolve_magic" in joined:
            self.calls.append(("magic-probe", argv))
            return 0, (self.magic or "") + "\n", ""
        if argv[0].endswith("scripts/mg") and "generate" in argv:
            self.calls.append(("smoke", argv, dict(env or {})))
            body = {"status": self.smoke_status, "summary": "fake"}
            return (0 if self.smoke_status == "PASS" else 1), json.dumps(body), ""
        raise AssertionError(f"unexpected command: {joined}")


class UpdaterCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.addCleanup(self._td.cleanup)

    def updater(self, world, **opt):
        run_dir = self.tmp / "run"
        run_dir.mkdir(exist_ok=True)
        return upd.Updater(pdk_root=world.root, out_root=self.tmp / "out",
                           opts=upd.Options(**opt), run=world, repo=REPO,
                           python="python", run_dir=run_dir)

    def enabled(self, world, variant="gf180mcuD"):
        return upd.read_enabled_version(world.root, variant)


class TestSuccess(UpdaterCase):
    def test_newer_release_with_passing_smoke_is_enabled(self):
        w = FakeWorld(self.tmp)
        rep = self.updater(w, families=["gf180mcu"]).execute()
        fam = rep["families"][0]
        self.assertEqual(rep["status"], "PASS", rep)
        self.assertEqual(fam["old"], OLD)
        self.assertEqual(fam["new"], NEW)
        self.assertEqual(fam["smoke"]["status"], "PASS")
        self.assertIn("enabled", fam["actions"])
        self.assertEqual(w.kinds().count("enable"), 1)
        self.assertEqual(self.enabled(w), NEW)
        # fetch happened first, and the smoke ran against a temporary root,
        # not against the real PDK_ROOT
        self.assertLess(w.kinds().index("fetch"), w.kinds().index("smoke"))
        smoke_env = next(c[2] for c in w.calls if c[0] == "smoke")
        self.assertNotEqual(smoke_env["PDK_ROOT"], str(w.root))
        self.assertEqual(smoke_env["PDK"], "gf180mcuD")
        self.assertLess(w.kinds().index("smoke"), w.kinds().index("enable"))

    def test_sky130_enable_passes_library_flags(self):
        w = FakeWorld(self.tmp)
        self.updater(w, families=["sky130"]).execute()
        argv = next(c[1] for c in w.calls if c[0] == "enable")
        self.assertIn("sky130_fd_pr", argv)
        self.assertIn("sky130_fd_sc_hd", argv)
        self.assertEqual(self.enabled(w, "sky130A"), NEW)

    def test_report_files_are_written(self):
        w = FakeWorld(self.tmp)
        rep = self.updater(w, families=["gf180mcu"]).execute()
        path = upd.write_report(rep, self.tmp / "run", self.tmp)
        self.assertEqual(json.loads(path.read_text())["schema"], "mg.pdk-update/1")
        self.assertEqual(json.loads((self.tmp / "latest.json").read_text())["status"], "PASS")


class TestFailures(UpdaterCase):
    def test_failing_smoke_keeps_current_release(self):
        w = FakeWorld(self.tmp, smoke_status="FAIL")
        rep = self.updater(w, families=["gf180mcu"]).execute()
        self.assertEqual(rep["status"], "FAIL")
        self.assertNotIn("enable", w.kinds())
        self.assertEqual(self.enabled(w), OLD)
        self.assertEqual(upd.EXIT[rep["status"]], 1)

    def test_network_error_is_not_available_and_changes_nothing(self):
        w = FakeWorld(self.tmp, remote_ok=False)
        rep = self.updater(w).execute()
        self.assertEqual(rep["status"], "NOT AVAILABLE")
        self.assertEqual(set(w.kinds()), {"ls-remote"})
        self.assertEqual(self.enabled(w), OLD)

    def test_already_latest_takes_no_action(self):
        w = FakeWorld(self.tmp, latest=OLD)
        rep = self.updater(w).execute()
        self.assertEqual(rep["status"], "PASS")
        self.assertEqual(set(w.kinds()), {"ls-remote"})
        self.assertIn("none: already latest", rep["families"][0]["actions"])

    def test_check_and_dry_run_never_fetch_or_enable(self):
        for opt in ({"check": True}, {"dry_run": True}):
            w = FakeWorld(Path(tempfile.mkdtemp(dir=self.tmp)))
            rep = self.updater(w, **opt).execute()
            self.assertTrue(rep["families"][0]["update_available"])
            self.assertEqual(set(w.kinds()), {"ls-remote"}, opt)
            self.assertEqual(self.enabled(w), OLD)

    def test_family_not_installed_is_not_run(self):
        w = FakeWorld(self.tmp)
        (w.root / "sky130A" / "SOURCES").unlink()
        (w.root / "sky130A").rmdir()
        rep = self.updater(w).execute()
        by = {f["family"]: f["status"] for f in rep["families"]}
        self.assertEqual(by["sky130"], "NOT RUN")
        self.assertEqual(by["gf180mcu"], "PASS")


class TestMagicRequirement(UpdaterCase):
    def test_too_old_magic_triggers_eda_build_then_smoke(self):
        w = FakeWorld(self.tmp, requires="8.3.709", magic="8.3.681",
                      tag_text="x\trefs/tags/8.3.700\ny\trefs/tags/8.3.712\n")
        rep = self.updater(w, families=["gf180mcu"]).execute()
        self.assertEqual(rep["status"], "PASS", rep)
        eda = next(c for c in w.calls if c[0] == "eda")
        self.assertEqual(eda[1][-2:], ["--stage", "eda"])
        self.assertEqual(eda[2]["MG_MAGIC_VERSION"], "8.3.712")   # newest tag
        self.assertLess(w.kinds().index("eda"), w.kinds().index("smoke"))
        self.assertEqual(rep["families"][0]["magic"]["required"], "8.3.709")

    def test_build_target_never_below_required(self):
        w = FakeWorld(self.tmp, requires="8.3.720", magic="8.3.681", tag_text="")
        self.updater(w, families=["gf180mcu"]).execute()
        eda = next(c for c in w.calls if c[0] == "eda")
        self.assertEqual(eda[2]["MG_MAGIC_VERSION"], "8.3.720")

    def test_no_build_tools_reports_partial_and_does_not_enable(self):
        w = FakeWorld(self.tmp, requires="8.3.709", magic="8.3.681")
        rep = self.updater(w, families=["gf180mcu"], no_build_tools=True).execute()
        self.assertEqual(rep["status"], "PARTIAL")
        self.assertNotIn("eda", w.kinds())
        self.assertNotIn("smoke", w.kinds())
        self.assertNotIn("enable", w.kinds())
        self.assertIn("build skipped", rep["families"][0]["magic"]["action"])

    def test_magic_that_meets_the_requirement_is_not_rebuilt(self):
        w = FakeWorld(self.tmp, requires="8.3.693", magic="8.3.709")
        self.updater(w, families=["gf180mcu"]).execute()
        self.assertNotIn("eda", w.kinds())


class TestParsers(unittest.TestCase):
    def test_requires_magic_line(self):
        txt = "tech\n  format 60\nend\n\nversion\n version 2024.1\n requires magic-8.3.693\nend\n"
        self.assertEqual(upd.parse_requires_magic(txt), (8, 3, 693))

    def test_no_requires_line(self):
        self.assertIsNone(upd.parse_requires_magic("tech\n format 60\nend\n"))

    def test_requires_is_only_read_from_the_header(self):
        txt = "\n" * 200 + " requires magic-9.9.9\n"
        self.assertIsNone(upd.parse_requires_magic(txt))

    def test_version_compare_is_numeric_not_lexical(self):
        self.assertTrue(upd.magic_too_old((8, 3, 99), (8, 3, 693)))
        self.assertFalse(upd.magic_too_old((8, 3, 709), (8, 3, 693)))
        self.assertFalse(upd.magic_too_old((8, 3, 693), (8, 3, 693)))
        self.assertTrue(upd.magic_too_old((8, 3, 1000), (8, 4, 0)))

    def test_missing_magic_is_too_old_but_no_requirement_is_fine(self):
        self.assertTrue(upd.magic_too_old(None, (8, 3, 693)))
        self.assertFalse(upd.magic_too_old(None, None))

    def test_newest_magic_tag(self):
        txt = ("a\trefs/tags/8.3.99\nb\trefs/tags/8.3.709\nc\trefs/tags/8.3.700\n"
               "d\trefs/tags/v1\ne\trefs/heads/master\n")
        self.assertEqual(upd.newest_magic_tag(txt), (8, 3, 709))
        self.assertIsNone(upd.newest_magic_tag("nothing"))

    def test_parse_hashes_ignores_noise(self):
        self.assertEqual(upd.parse_hashes(f"warn\n{NEW}\n{OLD}\n"), [NEW, OLD])

    def test_enabled_version_falls_back_to_symlink_target(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tgt = root / "ciel" / "gf180mcu" / "versions" / NEW / "gf180mcuD"
            tgt.mkdir(parents=True)
            (root / "gf180mcuD").symlink_to(tgt)
            self.assertEqual(upd.read_enabled_version(root, "gf180mcuD"), NEW)
            self.assertIsNone(upd.read_enabled_version(root, "sky130A"))


class TestStalePinAfterBuild(UpdaterCase):
    """After a newer Magic is built, a pin in the updater's own env to an older one is named."""

    def setUp(self):
        super().setUp()
        self._saved = {k: os.environ.get(k) for k in ("MG_MAGIC", "MG_MAGIC_ROOT", "MG_TOOLS_ROOT")}
        for k in ("MG_MAGIC", "MG_MAGIC_ROOT"):
            os.environ.pop(k, None)
        os.environ["MG_TOOLS_ROOT"] = str(self.tmp / "tools")

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def _magic(self, where, ver):
        d = self.tmp / where / "bin"
        d.mkdir(parents=True, exist_ok=True)
        exe = d / "magic"
        exe.write_text('#!/bin/sh\necho "%s"\n' % ver)
        exe.chmod(exe.stat().st_mode | 0o111)
        return str(exe)

    def test_pin_to_older_build_is_named_after_newer_build(self):
        old = self._magic("old", "8.3.681")
        built = self._magic("tools/magic-8.3.712", "8.3.712")
        os.environ["MG_MAGIC"] = old
        msg = upd.stale_pin_warning((8, 3, 712))
        self.assertIsNotNone(msg)
        self.assertTrue(msg.startswith("MG_MAGIC pins magic at " + old), msg)
        self.assertIn("(version 8.3.681)", msg)
        self.assertIn("magic 8.3.712 just built is newer", msg)
        self.assertIn(built, msg)
        self.assertIn("unset MG_MAGIC/MG_MAGIC_ROOT", msg)

    def test_root_pin_is_checked_too(self):
        root = self.tmp / "pinroot"
        self._magic("pinroot", "8.3.681")
        os.environ["MG_MAGIC_ROOT"] = str(root)
        msg = upd.stale_pin_warning((8, 3, 712))
        self.assertTrue(msg and msg.startswith("MG_MAGIC_ROOT pins magic at"), msg)

    def test_no_pin_or_pin_not_older_gives_no_warning(self):
        self.assertIsNone(upd.stale_pin_warning((8, 3, 712)))
        os.environ["MG_MAGIC"] = self._magic("same", "8.3.712")
        self.assertIsNone(upd.stale_pin_warning((8, 3, 712)))


if __name__ == "__main__":
    unittest.main()
