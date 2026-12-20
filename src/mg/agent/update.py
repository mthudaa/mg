"""Host-side MG updates. Keep this entry point usable without the EDA environment."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .envelope import Result
else:
    # Docker users have no MG installation in the host Python interpreter.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from envelope import Result

ROOT = Path(__file__).resolve().parents[3]
ORIGINS = {
    prefix + "mthudaa/mg" + suffix
    for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
    for suffix in ("", ".git")
}
USAGE = """Usage: mg update [--check | --refresh] [--pretty]

  mg update            Fast-forward a clean MG main checkout and refresh changed dependencies.
  mg update --check    Compare with origin/main without changing the installation.
  mg update --refresh  Update and rerun the active installer even if already current.

Finish running jobs first. Changes to tracked files, other branches and
diverged histories block installation. Local projects and runs are preserved.
"""

# Python sources, launcher code and the CLI are read directly from the checkout.
_RUNTIME = {
    "install.sh",
    "scripts/install-full.sh",
    "requirements-lock.txt",
    "scripts/install_ihp.py",
    "scripts/build_ihp_magic.py",
    "scripts/container/LibreLane.Dockerfile",
    "scripts/container/requirements-pcells.txt",
}


class UpdateError(Exception):
    """A safe error for the JSON envelope. Git diagnostics may contain remote credentials."""


def _git(*args: str, timeout: int = 30) -> str:
    proc = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=ROOT,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
    )
    if proc.returncode:
        raise UpdateError(f"git {args[0]} failed. Check the checkout, remote access and network.")
    return os.fsdecode(proc.stdout).rstrip("\n")


def _version() -> str:
    text = (ROOT / "src/mg/__init__.py").read_text()
    version = re.search(r'^__version__\s*=\s*["\x27]([^"\x27]+)', text, re.MULTILINE)
    return version[1] if version else "unknown"


def _refresh(profile: str) -> bool:
    home = Path(os.environ.get("MG_HOME") or Path.home() / ".mg")
    args = [profile]
    if profile == "native" and not (home / "full.sh").is_file():
        args = ["--stage", "python"]
    if (ROOT / "install.sh").is_symlink() or not _git("ls-files", "--", "install.sh"):
        return False
    installer = subprocess.run(
        [str(ROOT / "install.sh"), *args], cwd=ROOT, stdout=sys.stderr, stdin=subprocess.DEVNULL
    )
    return installer.returncode == 0


def _update(result: Result, profile: str, check: bool, refresh: bool) -> Result:
    if not (ROOT / ".git").exists() or Path(_git("rev-parse", "--show-toplevel")).resolve() != ROOT:
        raise UpdateError("MG needs a Git checkout. Use the installer from github.com/mthudaa/mg.")
    if _git("remote", "get-url", "origin") not in ORIGINS:
        raise UpdateError("This checkout does not use mthudaa/mg as origin. Use the official MG clone.")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    current = _git("rev-parse", "HEAD")
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    pending = Path(_git("rev-parse", "--absolute-git-dir")) / f"mg-refresh-{profile}"
    result.metrics.update(
        profile=profile,
        version=_version(),
        branch=branch,
        current=current,
        tracked_changes=dirty,
        refresh_pending=pending.exists(),
    )
    if not check and (branch != "main" or dirty):
        raise UpdateError("Update requires main with no changes to tracked files. Local work was preserved.")

    ref = "refs/heads/main"
    listing = _git("ls-remote", "--exit-code", "origin", ref).split()
    if len(listing) != 2 or listing[1] != ref or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", listing[0]):
        raise UpdateError("Could not identify origin/main.")
    target = listing[0]
    changed = current != target
    result.metrics.update(latest=target, update_available=changed, updated=False)
    if check:
        state = "matches"
        if changed:
            # A remote tip may not be present locally yet. Never fetch during --check.
            try:
                common = _git("merge-base", current, target)
            except UpdateError:
                common = None
            state = "differs from"
            if common == target:
                state = "is ahead of"
                result.metrics["update_available"] = False
            elif common and common != current:
                state = "has diverged from"
                result.metrics["update_available"] = False
        if branch == "main" and not dirty and (result.metrics["update_available"] or pending.exists()):
            result.next = ["mg update"]
        return result.set("PASS", f"MG {_version()} ({current[:10]}) {state} origin/main ({target[:10]}).")

    refresh = refresh or pending.exists()
    if changed:
        _git("fetch", "--no-tags", "--no-recurse-submodules", "origin", ref, timeout=300)
        if _git("merge-base", current, target) != current:
            raise UpdateError("Local history is ahead or diverged. Only fast-forward updates are allowed.")
        paths = set(_git("diff", "--no-renames", "--name-only", "-z", current, target).split("\0"))
        inputs = (
            {"scripts/container/Dockerfile"}
            if profile == "docker"
            else {
                "pyproject.toml",
                "requirements.txt",
                "scripts/install_klayout_pcells.py",
            }
        )
        refresh = refresh or bool(paths & (_RUNTIME | inputs))
        if (
            _git("rev-parse", "HEAD") != current
            or _git("rev-parse", "--abbrev-ref", "HEAD") != "main"
            or _git("status", "--porcelain", "--untracked-files=no")
        ):
            raise UpdateError("The checkout changed during the update. Retry mg update.")
        _git("merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", target)
        result.metrics.update(
            updated=True, previous=current, current=target, version=_version(), update_available=False
        )
    if refresh:
        pending.touch()
        result.metrics["refresh_pending"] = True
        try:
            installed = _refresh(profile)
        except OSError:
            installed = False
        if not installed:
            result.next = ["mg update --refresh"]
            return result.set(
                "PARTIAL", "Source is current. Runtime refresh failed. Retry mg update --refresh."
            )
        pending.unlink()
        result.metrics["refresh_pending"] = False
    result.metrics["refreshed"] = refresh
    state = "updated" if changed else "already current"
    return result.set("PASS", f"MG {result.metrics['version']} {state} at {target[:10]} ({profile}).")


def main(argv: list[str], profile: str = "native") -> int:
    if "--help" in argv or "-h" in argv:
        print(USAGE)
        return 0
    result = Result(tool="update")
    options = set(argv)
    if options - {"--check", "--pretty", "--refresh"} or {"--check", "--refresh"} <= options:
        result.fail_tool("USAGE", USAGE.splitlines()[0])
    else:
        try:
            # Lock the checkout itself, including when callers start in different projects.
            lock = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _update(result, profile, "--check" in options, "--refresh" in options)
            finally:
                os.close(lock)
        except BlockingIOError:
            result.fail_tool("UPDATE_BUSY", "An MG update is already running for this checkout.")
        except UpdateError as exc:
            result.fail_tool("UPDATE_BLOCKED", str(exc))
        except subprocess.TimeoutExpired:
            result.fail_tool("UPDATE_TIMEOUT", "Git timed out. Check the connection and retry mg update.")
        except OSError as exc:
            result.fail_tool("UPDATE_IO", f"Cannot complete the update: {exc.strerror}")
    print(result.to_json(pretty="--pretty" in options))
    return result.exit_code()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], profile="docker"))
