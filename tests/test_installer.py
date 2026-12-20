"""Installer contract tests for the single-file ``install.sh``.

The five former install scripts were merged into one file with six stages.
Nothing tested that file, and a real defect shipped in the gap: in check mode
``do_shell``'s loop variable was named ``rc``, the same name the dispatcher
used to hold ``do_check``'s status. Reading the shell rc files emptied it, so
``exit $rc`` became a bare ``exit`` and returned the status of the *previous*
command instead. ``./install.sh --check --stage shell`` therefore exited 1
while every line it printed said PASS — a false failure that would fail a CI
gate with no visible cause.

These tests only exercise modes that install nothing: --help, --list, --check
and argument rejection.
"""

import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "install.sh"
STAGES = ("python", "pdk", "eda", "shell", "agents", "global", "librelane")


def run(*args, timeout=600):
    return subprocess.run(
        [str(INSTALLER), *args],
        capture_output=True, text=True, timeout=timeout, cwd=str(REPO),
    )


class TestInstallerExists(unittest.TestCase):
    def test_installer_is_present_and_executable(self):
        self.assertTrue(INSTALLER.is_file(), "install.sh is missing")
        self.assertTrue(INSTALLER.stat().st_mode & 0o111, "install.sh is not executable")

    def test_installer_parses(self):
        r = subprocess.run(["bash", "-n", str(INSTALLER)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"install.sh has a syntax error:\n{r.stderr}")

    def test_no_developer_paths_are_baked_in(self):
        # Needles are built up so this file never matches its own check, the
        # same way tests/test_environment.py does it.
        text = INSTALLER.read_text()
        for bad in ("/home/" + "huda", "/Users" + "/"):
            self.assertNotIn(bad, text, f"install.sh hard-codes {bad}")


class TestHelp(unittest.TestCase):
    """--help prints the header comment and must stop at the first line of code."""

    def test_help_succeeds_and_describes_every_stage(self):
        r = run("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for stage in STAGES:
            self.assertIn(stage, r.stdout, f"--help does not mention the {stage} stage")

    def test_help_does_not_leak_script_source(self):
        # usage() used to print a hard-coded line range, which drifted past the
        # end of the comment block and dumped real code into the help text.
        out = run("--help").stdout
        for leak in ("set -uo pipefail", "REPO_ROOT=", "#!/usr/bin/env"):
            self.assertNotIn(leak, out, f"--help leaks script source: {leak!r}")

    def test_list_names_every_stage(self):
        r = run("--list")
        self.assertEqual(r.returncode, 0, r.stderr)
        for stage in STAGES:
            self.assertIn(stage, r.stdout)


class TestArgumentRejection(unittest.TestCase):
    def test_unknown_stage_is_rejected_with_a_distinct_status(self):
        r = run("--stage", "nonesuch")
        self.assertEqual(r.returncode, 2, "an unknown stage must exit 2, not install anything")
        self.assertIn("nonesuch", r.stdout + r.stderr)

    def test_rejection_lists_the_valid_stages(self):
        r = run("--stage", "nonesuch")
        combined = r.stdout + r.stderr
        for stage in STAGES:
            self.assertIn(stage, combined, "the error should show what the valid stages are")


class TestCheckModeExitStatus(unittest.TestCase):
    """The regression that motivated this file.

    --check installs nothing, so its exit status is pure signal: it must
    reflect the environment, and must not depend on which stage was selected.
    """

    def test_a_nonzero_check_always_says_what_failed(self):
        """A non-zero --check must be explained by something it printed.

        Only this direction is asserted. The reverse does not hold: `agents`
        and `global` are optional stages, so their checks can legitimately
        print a failure while the overall verdict stays 0 — a stale generated
        adapter does not make the environment unusable. Asserting "exit 0
        implies no FAIL anywhere" would couple this test to the output of
        every tool install.sh shells out to.
        """
        for stage in (None, *STAGES):
            args = ("--check",) if stage is None else ("--check", "--stage", stage)
            with self.subTest(stage=stage or "all"):
                r = run(*args)
                if r.returncode == 0:
                    continue
                out = r.stdout + r.stderr
                self.assertRegex(
                    out, r"\bFAIL(ED)?\b",
                    f"./install.sh {' '.join(args)} exited {r.returncode} but "
                    f"printed nothing that explains it — a false failure.\n"
                    f"{out[-2000:]}",
                )

    def test_stage_selection_does_not_change_the_verdict(self):
        # Every stage check runs the same environment report; selecting a stage
        # only adds a section. The verdict must therefore be identical.
        baseline = run("--check").returncode
        for stage in STAGES:
            with self.subTest(stage=stage):
                self.assertEqual(
                    run("--check", "--stage", stage).returncode, baseline,
                    f"--check --stage {stage} disagrees with plain --check",
                )

    def test_dry_run_is_an_alias_for_check(self):
        self.assertEqual(run("--dry-run").returncode, run("--check").returncode)


class TestGeneratedFileReferences(unittest.TestCase):
    def test_installer_does_not_cite_the_scripts_it_replaced(self):
        # The five merged scripts are gone; a generated file that names one
        # tells the user to run something that does not exist.
        text = INSTALLER.read_text()
        for dead in ("scripts/setup_env.sh", "install_shell.sh",
                     "install_agents.sh", "install_global.sh"):
            self.assertNotIn(
                dead, text,
                f"install.sh still refers to the removed script {dead}",
            )


class TestSetupDocsKnowTheRealInstall(unittest.TestCase):
    """The skills must describe the environment the installer actually builds.

    All three platforms once documented only "run the installer" and knew
    nothing about $MG_HOME. An agent asked why `mg` was not a command, or
    why /mbg-* worked only inside the clone, had nothing to go on, because the
    canonical skill had never been updated after the global-install work.
    """

    SETUP_DOCS = (
        ".ai/skills/mbg-setup/SKILL.md",
        ".claude/skills/mbg-setup/SKILL.md",
        ".opencode/skills/mbg-setup/SKILL.md",
        "plugins/mbg-analog/skills/mbg-setup/SKILL.md",
        ".ai/workflows/mbg-install.md",
        ".claude/commands/mbg-install.md",
        ".opencode/commands/mbg-install.md",
    )

    def test_every_platform_documents_mg_home(self):
        for rel in self.SETUP_DOCS:
            with self.subTest(doc=rel):
                f = REPO / rel
                self.assertTrue(f.is_file(), f"{rel} is missing")
                text = f.read_text()
                self.assertRegex(
                    text, r"MG_HOME|~/\.mg|\$HOME/\.mg",
                    f"{rel} never mentions where MG installs to",
                )

    def test_every_platform_documents_the_launcher(self):
        for rel in self.SETUP_DOCS:
            with self.subTest(doc=rel):
                self.assertRegex(
                    (REPO / rel).read_text(), r"mg check|mg-python|bin/mg",
                    f"{rel} never mentions the mg launcher",
                )

    def test_setup_docs_do_not_name_removed_scripts(self):
        for rel in self.SETUP_DOCS:
            with self.subTest(doc=rel):
                text = (REPO / rel).read_text()
                for dead in ("scripts/setup_env.sh", "install_shell.sh",
                             "install_agents.sh", "install_global.sh"):
                    self.assertNotIn(dead, text, f"{rel} names removed {dead}")

    def test_setup_docs_only_offer_flags_the_installer_accepts(self):
        """`--locked` was documented for years and never existed.

        A flag is checked on any line that does not name some other command,
        because the flag that caused this was written in prose, not next to
        `./install.sh`. Anything absent from the installer entirely is wrong.
        """
        accepted = set(re.findall(r"--[a-z][a-z-]+", INSTALLER.read_text()))
        other_cmd = re.compile(r"\.py\b|volare|pip |codex |git |python3? ")
        for rel in self.SETUP_DOCS:
            with self.subTest(doc=rel):
                for line in (REPO / rel).read_text().splitlines():
                    if other_cmd.search(line):
                        continue
                    for f in re.findall(r"--[a-z][a-z-]+", line):
                        self.assertIn(
                            f, accepted,
                            f"{rel} documents `{f}`, which appears nowhere in "
                            f"install.sh:\n  {line.strip()}",
                        )


class TestCodexCacheStaleness(unittest.TestCase):
    """Codex copies the plugin at install time; nothing used to notice drift.

    `codex plugin list` still reports "installed" for a cache holding last
    week's instructions, so a check that only asks whether the plugin is
    installed reported "ready" while the agent ran stale skills. That is the
    Codex half of the same bug.
    """

    def test_installer_compares_the_cache_against_the_generated_skills(self):
        text = INSTALLER.read_text()
        self.assertIn("codex_cache_stale_count", text,
                      "install.sh has no Codex cache staleness check")
        self.assertRegex(text, r"\bcmp\b",
                         "the staleness check must compare file contents")

    def test_a_stale_cache_is_reported_not_called_ready(self):
        text = INSTALLER.read_text()
        self.assertRegex(
            text, r"STALE.{0,80}install\.sh --stage agents",
            "a stale Codex cache must name the command that refreshes it",
        )


class TestStalePinScan(unittest.TestCase):
    """install.sh --check reads user MCP configs; the helper must never edit them."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "mg_stale_pins", REPO / "scripts" / "mg_stale_pins.py")
        cls.scan = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.scan)

    def setUp(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def _magic(self, name, version):
        import stat
        d = self.tmp / name / "bin"
        d.mkdir(parents=True)
        exe = d / "magic"
        exe.write_text('#!/bin/sh\necho "%s"\n' % version)
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        return str(exe)

    def _run(self, path, requires="8.3.693"):
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = self.scan.main(["--requires", requires, str(path)])
        self.assertEqual(rc, 0)
        return buf.getvalue()

    def test_stale_and_missing_pins_are_flagged_without_editing(self):
        import json
        old = self._magic("old", "8.3.681")
        secret = "SECRET-TOKEN-XYZ"
        cfg = self.tmp / ".claude.json"
        doc = {"theme": "dark", "apiKey": secret,
               "mcpServers": {"mg": {"command": "x", "env": {
                   "MG_MAGIC": old, "MG_KLAYOUT": str(self.tmp / "gone")}}},
               "projects": {"/p": {"mcpServers": {"other": {"env": {"MG_MAGIC": "/nope"}}}}}}
        cfg.write_text(json.dumps(doc))
        before = cfg.read_bytes()
        out = self._run(cfg)
        self.assertEqual(cfg.read_bytes(), before, "the scan must never write")
        self.assertIn("mcpServers.mg.env.MG_MAGIC", out)
        self.assertIn("8.3.681", out)
        self.assertIn("8.3.693", out)
        self.assertIn("mcpServers.mg.env.MG_KLAYOUT", out)
        self.assertNotIn("other", out, "only the mg entry is scanned")
        self.assertNotIn(secret, out, "no other part of the file may be printed")
        self.assertNotIn("dark", out)

    def test_clean_pin_passes_and_prints_nothing(self):
        import json
        good = self._magic("good", "8.3.709")
        cfg = self.tmp / "mcp_config.json"
        cfg.write_text(json.dumps({"mcp": {"mg": {"environment": {"MG_MAGIC": good}}}}))
        self.assertEqual(self._run(cfg), "")

    def test_codex_toml_and_opencode_shapes_are_read(self):
        import json
        cfg = self.tmp / "config.toml"
        cfg.write_text('[mcp_servers.mg.env]\nMG_NETGEN = "/missing/netgen"\n')
        out = self._run(cfg)
        self.assertIn("mcp_servers.mg.env.MG_NETGEN", out)
        oc = self.tmp / "opencode.json"
        oc.write_text(json.dumps({"mcp": {"mg": {"environment": {"MG_KLAYOUT": "/missing/k"}}}}))
        self.assertIn("mcp.mg.env.MG_KLAYOUT", self._run(oc))

    def test_unparseable_file_is_skipped_with_a_note_not_a_pin_finding(self):
        bad = self.tmp / "opencode.json"
        bad.write_text("{ not json")
        self.assertEqual(self._run(bad), "")


class TestLibreLaneStage(unittest.TestCase):
    """LibreLane is installed through Docker on any Linux, not only Fedora."""

    CASES = {
        "ubuntu": ("ID=ubuntu\nID_LIKE=debian\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n",
                   "download.docker.com/linux/ubuntu"),
        "mint": ("ID=linuxmint\nID_LIKE=\"ubuntu debian\"\nVERSION_CODENAME=wilma\nUBUNTU_CODENAME=noble\n",
                 "linux/ubuntu noble stable"),
        "debian": ("ID=debian\nVERSION_CODENAME=bookworm\n", "linux/debian bookworm stable"),
        "kali": ("ID=kali\nID_LIKE=debian\nVERSION_CODENAME=kali-rolling\n", "apt-get install -y docker.io"),
        "fedora": ("ID=fedora\n", "linux/fedora/docker-ce.repo"),
        "rocky": ("ID=rocky\nID_LIKE=\"rhel centos fedora\"\n", "linux/rhel/docker-ce.repo"),
        "centos": ("ID=centos\nID_LIKE=\"rhel fedora\"\n", "linux/centos/docker-ce.repo"),
        "arch": ("ID=arch\n", "pacman -S --needed --noconfirm docker"),
        "opensuse": ("ID=opensuse-tumbleweed\nID_LIKE=\"opensuse suse\"\n", "zypper install -y docker"),
        "unknown": ("ID=void\n", "docs.docker.com/engine/install"),
    }

    def test_deps_prints_the_right_docker_install_for_each_distribution(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for name, (text, expected) in self.CASES.items():
                with self.subTest(distro=name):
                    path = Path(tmp) / name
                    path.write_text(text)
                    r = subprocess.run([str(INSTALLER), "--deps"], capture_output=True, text=True,
                                       timeout=60, cwd=str(REPO),
                                       env={**os.environ, "MG_OS_RELEASE": str(path)})
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("LibreLane", r.stdout)
                    self.assertIn(expected, r.stdout)
                    if name != "unknown":
                        self.assertIn("systemctl enable --now docker", r.stdout)

    def test_deps_without_yes_never_runs_sudo(self):
        r = run("--deps")
        self.assertIn("--yes", r.stdout)
        self.assertNotIn("--yes given", r.stdout)

    def test_installer_pins_the_same_image_as_mg(self):
        import re
        sys_path = str(REPO / "src")
        import sys
        if sys_path not in sys.path:
            sys.path.insert(0, sys_path)
        from mg.integrate import LIBRELANE_IMAGE
        m = re.search(r'^LIBRELANE_IMAGE="([^"]+)"', INSTALLER.read_text(), re.M)
        self.assertIsNotNone(m, "install.sh must pin LIBRELANE_IMAGE")
        self.assertEqual(m.group(1), LIBRELANE_IMAGE)

    def test_check_without_docker_reports_and_changes_nothing(self):
        import os
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            # PATH with the basic tools but no docker and no librelane.
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            for tool in ("bash", "sh", "sort", "head", "grep", "sed", "awk", "ls", "date", "cat", "dirname",
                         "basename", "readlink", "mkdir", "tr", "env", "uname", "id", "git", "python3"):
                exe = shutil.which(tool)
                if exe:
                    (bindir / tool).symlink_to(exe)
            env = {**os.environ, "PATH": str(bindir), "HOME": str(home),
                   "MG_VENV": str(Path(tmp) / "novenv")}
            r = subprocess.run([str(INSTALLER), "--check", "--stage", "librelane"], capture_output=True,
                               text=True, timeout=120, cwd=str(REPO), env=env)
            self.assertIn("docker", r.stdout)
            self.assertRegex(r.stdout, r"docker\s+.*MISSING")
            self.assertEqual(list(home.iterdir()), [], "--check must not create anything in $HOME")


class CompleteProfiles(unittest.TestCase):
    def test_help_and_bad_flags_need_no_daemon(self):
        for profile in ("native", "docker"):
            result = run(profile, "--help")
            self.assertEqual(result.returncode, 0)
            self.assertIn("gLayout by the OpenFASOC Team", result.stdout)
            result = run(profile, "--unsupported")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Unknown option", result.stderr)

    def test_remote_engine_is_rejected_before_install(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "docker"
            fake.write_text('#!/bin/sh\n[ "$1" = context ] || exit 8\necho ssh://remote\n')
            fake.chmod(0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], MG_HOME=tmp)
            for profile in ("native", "docker"):
                result = subprocess.run([INSTALLER, profile], env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("local Docker Engine", result.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [fake])

    def test_runtime_uses_the_loaded_image_id(self):
        """Buildx may report a config digest that the local image store cannot run."""
        import os
        import socket
        import tempfile

        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as sock:
            sock.bind(tmp + "/engine.sock")
            fake = Path(tmp) / "bin/docker"
            fake.parent.mkdir()
            uname = fake.with_name("uname")
            uname.write_text('#!/bin/sh\ncase "$1" in -s) echo Linux;; -m) echo x86_64;; esac\n')
            uname.chmod(0o755)
            fake.write_text("""#!/usr/bin/env bash
set -eu
case "$1 $2" in
    'context inspect') echo "unix://$MG_HOME/engine.sock" ;;
    'context show') echo default ;;
    'info --format') echo linux ;;
    'buildx inspect') echo 'Driver: docker'; echo 'Platforms: linux/amd64' ;;
    'buildx build')
        cat >/dev/null
        while (( $# )); do
            case "$1" in
                --tag) echo "$2" > "$MG_HOME/tag" ;;
                --iidfile) echo "$CONFIG_ID" > "$2" ;;
            esac
            shift
        done ;;
    'image inspect')
        case "${!#}" in
            ghcr.io/*) exit 0 ;;
            mg-local:librelane-*) echo "$LANE_ID" ;;
            *) [[ "${!#}" == "$(cat "$MG_HOME/tag")" ]] && echo "$LOCAL_ID" ;;
        esac ;;
    'run --rm') [[ " $* " == *" $LANE_ID "* || " $* " == *" $LOCAL_ID "* ]] ;;
    *) echo "Unexpected Docker command: $*" >&2; exit 1 ;;
esac
""")
            fake.chmod(0o755)
            env = dict(os.environ, PATH=str(fake.parent) + os.pathsep + os.environ["PATH"],
                       MG_HOME=tmp, DOCKER_HOST="", PDK_ROOT=tmp, WSL_DISTRO_NAME="",
                       CONFIG_ID="sha256:" + "a" * 64, LOCAL_ID="sha256:" + "b" * 64,
                       LANE_ID="sha256:" + "c" * 64)
            command = [INSTALLER, "docker"]
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            launcher = Path(tmp) / "docker/bin/mg"
            installed = launcher.read_text()
            self.assertIn("MG_DOCKER_ID=" + env["LOCAL_ID"], installed)
            self.assertNotIn(env["CONFIG_ID"], installed)

            # A failed refresh must leave the working launcher intact.
            env["LOCAL_ID"] = "invalid"
            result = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("image ID", result.stderr)
            self.assertEqual(launcher.read_text(), installed)

    def test_docker_uninstall_preserves_unrelated_files(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "docker/bin/mg"
            target.parent.mkdir(parents=True)
            target.write_text("unrelated")
            command = [INSTALLER, "docker", "--uninstall"]
            env = dict(os.environ, MG_HOME=tmp)
            self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
            self.assertEqual(target.read_text(), "unrelated")
            target.write_text("#!/usr/bin/env bash\n# MG Docker launcher\n")
            self.assertEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
