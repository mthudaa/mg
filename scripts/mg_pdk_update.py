#!/usr/bin/env python3
"""mg_pdk_update.py - gated PDK updater for the ciel-managed PDKs.

For each PDK family (gf180mcu -> gf180mcuD, sky130 -> sky130A) it compares the
enabled release with the newest one `ciel ls-remote` lists. A newer release is
fetched WITHOUT being enabled, checked against the Magic that would drive it,
smoke-tested in a throw-away PDK_ROOT, and enabled only when the smoke test
passes. Old releases stay on disk; nothing is ever deleted.

    mg_pdk_update.py --check        report only (queries, changes nothing)
    mg_pdk_update.py --dry-run      like --check, plus what would be done
    mg_pdk_update.py                fetch, smoke test, enable on PASS
    mg_pdk_update.py --full         smoke test = the full reference matrix
    mg_pdk_update.py --family sky130 --no-build-tools

Report: ${MG_OUT:-~/mg}/pdk-updates/<UTC timestamp>/report.json (+ latest.json).
Status labels: PASS, FAIL, PARTIAL, NOT RUN, NOT AVAILABLE.
Exit code: 0 PASS, 1 FAIL/PARTIAL, 3 NOT RUN/NOT AVAILABLE.

Standard library only; ciel and mg are called as subprocesses.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

REPO = Path(__file__).resolve().parents[1]
HASH_RE = re.compile(r"^[0-9a-f]{40}$")
REQUIRES_RE = re.compile(r"requires\s+magic-(\d+)\.(\d+)\.(\d+)")
MAGIC_REPO = "https://github.com/RTimothyEdwards/magic.git"
EXIT = {"PASS": 0, "FAIL": 1, "PARTIAL": 1, "NOT RUN": 3, "NOT AVAILABLE": 3}

Version = Tuple[int, ...]
# (rc, stdout, stderr).  The seam: tests replace this callable.
Runner = Callable[..., Tuple[int, str, str]]


@dataclass(frozen=True)
class Family:
    name: str  # ciel family
    variant: str  # the PDK variant MG uses
    libs: Tuple[str, ...]  # extra ciel -l flags (empty = ciel default)
    smoke_netlist: str  # repo-relative
    matrix_pdk: str


FAMILIES: Dict[str, Family] = {
    "gf180mcu": Family("gf180mcu", "gf180mcuD", (), "tests/netlists/inverter.spice", "gf180mcuD"),
    "sky130": Family(
        "sky130",
        "sky130A",
        ("sky130_fd_pr", "sky130_fd_sc_hd"),
        "tests/netlists/sky130/inverter.spice",
        "sky130A",
    ),
}


class NetworkError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# pure helpers (tested directly)
# --------------------------------------------------------------------------
def parse_requires_magic(text: str, max_lines: int = 80) -> Optional[Version]:
    """`requires magic-X.Y.Z` from the head of a Magic techfile, or None."""
    for line in text.splitlines()[:max_lines]:
        m = REQUIRES_RE.search(line)
        if m:
            return tuple(int(g) for g in m.groups())
    return None


def parse_version(text: str) -> Optional[Version]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(g) for g in m.groups()) if m else None


def version_str(v: Optional[Version]) -> Optional[str]:
    return ".".join(map(str, v)) if v else None


def magic_too_old(resolved: Optional[Version], required: Optional[Version]) -> bool:
    """True when a Magic is needed and the resolved one is missing or older."""
    if required is None:
        return False
    return resolved is None or resolved < required


def parse_hashes(text: str) -> List[str]:
    return [ln.strip() for ln in text.splitlines() if HASH_RE.match(ln.strip())]


def newest_magic_tag(ls_remote_text: str) -> Optional[Version]:
    best: Optional[Version] = None
    for m in re.finditer(r"refs/tags/(?:magic-)?(\d+)\.(\d+)\.(\d+)$", ls_remote_text, re.M):
        v = tuple(int(g) for g in m.groups())
        if best is None or v > best:
            best = v
    return best


def read_enabled_version(pdk_root: Path, variant: str) -> Optional[str]:
    """Hash in `<root>/<variant>/SOURCES` (`open_pdks <hash>`), else from the symlink."""
    link = pdk_root / variant
    try:
        for line in (link / "SOURCES").read_text().splitlines():
            m = re.match(r"open_pdks\s+([0-9a-f]{40})", line)
            if m:
                return m.group(1)
    except OSError:
        pass
    try:
        for part in Path(os.path.realpath(link)).parts:
            if HASH_RE.match(part):
                return part
    except OSError:
        pass
    return None


def utc_stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def default_runner(
    argv: Sequence[str],
    env: Optional[dict] = None,
    timeout: Optional[float] = None,
    cwd: Optional[str] = None,
    log: Optional[Path] = None,
) -> Tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, env=env, timeout=timeout, cwd=cwd)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        rc, out, err = 124, e.stdout or "", f"timeout after {timeout}s"
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
    except OSError as e:
        rc, out, err = 127, "", str(e)
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:
            f.write(f"$ {' '.join(argv)}\n[rc={rc}]\n{out}\n{err}\n")
    return rc, out, err


def venv_python(repo: Path = REPO) -> str:
    if os.environ.get("MG_PYTHON"):
        return os.environ["MG_PYTHON"]
    v = os.environ.get("MG_VENV")
    if v and (Path(v) / "bin/python").exists():
        return str(Path(v) / "bin/python")
    if (repo / ".venv/bin/python").exists():
        return str(repo / ".venv/bin/python")
    return sys.executable


# --------------------------------------------------------------------------
# updater
# --------------------------------------------------------------------------
@dataclass
class Options:
    check: bool = False
    dry_run: bool = False
    full: bool = False
    no_build_tools: bool = False
    families: Optional[List[str]] = None  # explicit --family


@dataclass
class Updater:
    pdk_root: Path
    out_root: Path
    opts: Options
    run: Runner = default_runner
    repo: Path = REPO
    python: str = field(default_factory=venv_python)
    run_dir: Path = field(default_factory=Path)

    # ---- plumbing ---------------------------------------------------
    def log(self) -> Path:
        return self.run_dir / "log.txt"

    def _ciel(self, *args: str, timeout: float = 3600) -> Tuple[int, str, str]:
        env = dict(os.environ, PDK_ROOT=str(self.pdk_root))
        return self.run([self.python, "-m", "ciel", *args], env=env, timeout=timeout, log=self.log())

    def versions_dir(self, fam: Family, version: str) -> Path:
        return self.pdk_root / "ciel" / fam.name / "versions" / version

    # ---- queries ----------------------------------------------------
    def latest_remote(self, fam: Family) -> str:
        rc, out, err = self._ciel(
            "ls-remote", "--pdk-family", fam.name, "--pdk-root", str(self.pdk_root), timeout=120
        )
        hashes = parse_hashes(out)
        if rc != 0 or not hashes:
            raise NetworkError((err or out or f"ciel ls-remote rc={rc}").strip()[-300:])
        return hashes[0]

    def required_magic(self, fam: Family, version: str) -> Optional[Version]:
        tech = self.versions_dir(fam, version) / fam.variant / "libs.tech" / "magic" / f"{fam.variant}.tech"
        try:
            return parse_requires_magic(tech.read_text(errors="replace"))
        except OSError:
            return None

    def smoke_env(self, fam: Family, smoke_root: Path, out: Optional[Path] = None) -> dict:
        env = dict(os.environ)
        env.update(
            PDK_ROOT=str(smoke_root),
            PDK=fam.variant,
            PDKPATH=str(smoke_root / fam.variant),
            MG_KLAYOUT_THREADS="1",
        )
        if out is not None:
            env["MG_OUT"] = str(out)
        return env

    def make_smoke_root(self, fam: Family, version: str) -> Path:
        root = self.run_dir / f"smoke-{fam.name}" / "pdk_root"
        root.mkdir(parents=True, exist_ok=True)
        link = root / fam.variant
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(self.versions_dir(fam, version) / fam.variant)
        return root

    def resolved_magic(self, fam: Family, smoke_root: Path) -> Optional[Version]:
        code = (
            "from mg import config;v=config.resolve_magic(probe=False).version;"
            "print('.'.join(map(str,v)) if v else '')"
        )
        env = self.smoke_env(fam, smoke_root)
        env["PYTHONPATH"] = str(self.repo / "src") + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        rc, out, _ = self.run([self.python, "-c", code], env=env, timeout=120, log=self.log())
        return parse_version(out) if rc == 0 else None

    def magic_target(self, required: Version) -> Version:
        """Newest Magic tag if discoverable, never below what the techfile needs."""
        rc, out, _ = self.run(["git", "ls-remote", "--tags", MAGIC_REPO], timeout=120, log=self.log())
        newest = newest_magic_tag(out) if rc == 0 else None
        return max(required, newest) if newest else required

    # ---- actions ----------------------------------------------------
    def build_magic(self, target: Version) -> bool:
        env = dict(os.environ, MG_MAGIC_VERSION=version_str(target) or "", PDK_ROOT=str(self.pdk_root))
        rc, _, _ = self.run(
            [str(self.repo / "install.sh"), "--stage", "eda"],
            env=env,
            timeout=4 * 3600,
            cwd=str(self.repo),
            log=self.log(),
        )
        return rc == 0

    def fetch(self, fam: Family, version: str) -> bool:
        args = ["fetch", "--pdk-family", fam.name, "--pdk-root", str(self.pdk_root)]
        for lib in fam.libs:
            args += ["-l", lib]
        rc, _, _ = self._ciel(*args, version)
        return rc == 0

    def enable(self, fam: Family, version: str) -> bool:
        args = ["enable", "--pdk-family", fam.name, "--pdk-root", str(self.pdk_root)]
        for lib in fam.libs:
            args += ["-l", lib]
        rc, _, _ = self._ciel(*args, version)
        return rc == 0 and read_enabled_version(self.pdk_root, fam.variant) == version

    def smoke(self, fam: Family, version: str, smoke_root: Path) -> dict:
        """Run on the new release through a temporary PDK_ROOT; never enables it."""
        work = self.run_dir / f"smoke-{fam.name}"
        out = work / "out"
        log = work / "smoke.log"
        res = {"mode": "full" if self.opts.full else "inverter", "log": str(log)}
        env = self.smoke_env(fam, smoke_root, out)
        if self.opts.full:
            matrix = self.repo / "outputs/sky130-port/tools/matrix.py"
            if not matrix.is_file():
                res.update(status="NOT AVAILABLE", reason=f"{matrix.name} not found")
                return res
            rc, o, e = self.run(
                [self.python, str(matrix), fam.matrix_pdk, str(out)],
                env=env,
                timeout=6 * 3600,
                cwd=str(work),
                log=log,
            )
            rows = []
            try:
                rows = json.loads((out / "matrix.json").read_text())
            except (OSError, ValueError):
                pass
            ok = bool(rows) and all(r.get("status") == "PASS" for r in rows)
            res.update(
                status="PASS" if ok else "FAIL",
                passed=sum(r.get("status") == "PASS" for r in rows),
                total=len(rows),
            )
            return res
        src = self.repo / fam.smoke_netlist
        try:
            text = src.read_text()
        except OSError as e:
            res.update(status="NOT AVAILABLE", reason=f"smoke netlist: {e}")
            return res
        lib = smoke_root / fam.variant / "libs.tech" / "ngspice" / "sm141064.ngspice"
        work.mkdir(parents=True, exist_ok=True)
        net = work / src.name
        net.write_text(text.replace("{PDK_LIB}", str(lib)))
        rc, o, e = self.run(
            [
                str(self.repo / "scripts" / "mg"),
                "layout",
                "generate",
                "--netlist",
                str(net),
                "--pdk",
                fam.variant,
                "--wait-s",
                "3000",
            ],
            env=env,
            timeout=3300,
            cwd=str(self.repo),
            log=log,
        )
        try:
            env_json = json.loads(o)
        except ValueError:
            res.update(status="FAIL", reason=f"no result envelope (rc={rc}): {(e or o)[-200:]}")
            return res
        st = env_json.get("status")
        res.update(
            status="PASS" if (st == "PASS" and rc == 0) else "FAIL",
            envelope_status=st,
            summary=str(env_json.get("summary", ""))[:300],
        )
        return res

    # ---- one family -------------------------------------------------
    def process(self, name: str) -> dict:
        fam = FAMILIES[name]
        rec: dict = {
            "family": name,
            "variant": fam.variant,
            "actions": [],
            "old": read_enabled_version(self.pdk_root, fam.variant),
        }

        def done(status: str, reason: str = "") -> dict:
            rec["status"] = status
            if reason:
                rec["reason"] = reason
            return rec

        if rec["old"] is None and not self.opts.families:
            return done("NOT RUN", f"{fam.variant} is not installed here")
        try:
            latest = self.latest_remote(fam)
        except NetworkError as e:
            return done("NOT AVAILABLE", f"cannot query releases: {e}")
        rec["latest"] = latest
        if rec["old"] == latest:
            rec["actions"].append("none: already latest")
            return done("PASS", "already latest")
        rec["new"] = latest
        rec["update_available"] = True
        if self.opts.check or self.opts.dry_run:
            rec["actions"].append(
                "would fetch, smoke test and enable" if self.opts.dry_run else "update available"
            )
            return done("PASS", "update available (not applied)")

        # fetch without enabling
        if not (self.versions_dir(fam, latest) / fam.variant).is_dir():
            if not self.fetch(fam, latest):
                return done("FAIL", "ciel fetch failed")
            rec["actions"].append("fetched")
        else:
            rec["actions"].append("already fetched")
        smoke_root = self.make_smoke_root(fam, latest)

        # Magic must satisfy the new techfile
        required = self.required_magic(fam, latest)
        resolved = self.resolved_magic(fam, smoke_root)
        rec["magic"] = {"required": version_str(required), "resolved": version_str(resolved)}
        if magic_too_old(resolved, required):
            if self.opts.no_build_tools:
                rec["magic"]["action"] = "build skipped (--no-build-tools)"
                rec["actions"].append("not enabled: Magic too old")
                return done(
                    "PARTIAL",
                    f"Magic {version_str(resolved) or 'missing'} < required "
                    f"{version_str(required)}; build skipped",
                )
            target = self.magic_target(required)  # type: ignore[arg-type]
            rec["magic"]["action"] = f"install.sh --stage eda (MG_MAGIC_VERSION={version_str(target)})"
            if not self.build_magic(target):
                rec["actions"].append("magic build failed")
                return done("FAIL", "Magic build failed; current release kept")
            rec["actions"].append(f"built magic {version_str(target)}")
            rec["magic"]["resolved_after"] = version_str(self.resolved_magic(fam, smoke_root))
            warning = stale_pin_warning(target)
            if warning:
                rec["magic"]["stale_pin"] = warning
                print(f"WARN: {warning}", file=sys.stderr)

        # smoke test on the new release, still not enabled
        rec["smoke"] = self.smoke(fam, latest, smoke_root)
        if rec["smoke"]["status"] != "PASS":
            rec["actions"].append("not enabled: smoke test did not pass")
            st = "NOT AVAILABLE" if rec["smoke"]["status"] == "NOT AVAILABLE" else "FAIL"
            return done(st, "smoke test failed; current release kept active")
        if not self.enable(fam, latest):
            return done("FAIL", "ciel enable failed after a passing smoke test")
        rec["actions"].append("enabled")
        return done("PASS", "updated")

    # ---- whole run --------------------------------------------------
    def execute(self) -> dict:
        names = self.opts.families or list(FAMILIES)
        started = _dt.datetime.now(_dt.timezone.utc).isoformat()
        recs = [self.process(n) for n in names]
        statuses = [r["status"] for r in recs]
        if "FAIL" in statuses:
            status = "FAIL"
        elif all(s == "NOT AVAILABLE" for s in statuses):
            status = "NOT AVAILABLE"
        elif all(s == "NOT RUN" for s in statuses):
            status = "NOT RUN"
        elif all(s in ("PASS", "NOT RUN") for s in statuses):
            status = "PASS"
        else:
            status = "PARTIAL"
        mode = "check" if self.opts.check else "dry-run" if self.opts.dry_run else "update"
        return {
            "schema": "mg.pdk-update/1",
            "status": status,
            "mode": mode,
            "full_smoke": self.opts.full,
            "pdk_root": str(self.pdk_root),
            "started": started,
            "finished": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "run_dir": str(self.run_dir),
            "log": str(self.log()),
            "families": recs,
        }


def stale_pin_warning(built: Version) -> Optional[str]:
    """Sentence to print when this process's own environment pins a Magic older
    than the one just built. The pin is authoritative, so MG would keep using
    the old binary; say so, with the same sentence doctor uses. None otherwise."""
    if os.environ.get("MG_MAGIC"):
        pin_var, path = "MG_MAGIC", os.path.expanduser(os.environ["MG_MAGIC"])
    elif os.environ.get("MG_MAGIC_ROOT"):
        pin_var = "MG_MAGIC_ROOT"
        path = str(Path(os.path.expanduser(os.environ["MG_MAGIC_ROOT"])) / "bin" / "magic")
    else:
        return None
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30)
        pinned = parse_version((r.stdout or "") + (r.stderr or ""))
    except (OSError, subprocess.SubprocessError):
        pinned = None
    if pinned is not None and pinned >= built:
        return None
    try:
        # config.py is stdlib-only; load it by path so importing the mg package
        # (PDK env setup, numpy) is not needed just to word a warning.
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "mg_config_standalone", REPO / "src" / "mg" / "config.py"
        )
        cfgmod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
        sys.modules[spec.name] = cfgmod  # dataclasses resolves the module by name
        spec.loader.exec_module(cfgmod)  # type: ignore[union-attr]
        PIN_FIX_HINT, pin_sentence, tools_root = (cfgmod.PIN_FIX_HINT, cfgmod.pin_sentence, cfgmod.tools_root)
    except (ImportError, OSError, AttributeError):
        return (
            f"{pin_var} pins magic at {path} (version {version_str(pinned) or 'unknown'}), "
            f"older than the built magic {version_str(built)}; unset {pin_var} to use it."
        )
    built_path = tools_root() / f"magic-{version_str(built)}" / "bin" / "magic"
    sentence = pin_sentence(
        "magic",
        pin_var,
        path,
        f"version {version_str(pinned) or 'unknown'}",
        f"the magic {version_str(built)} just built is newer",
        str(built_path) if built_path.exists() else None,
    )
    return f"{sentence} {PIN_FIX_HINT}"


def write_report(report: dict, run_dir: Path, updates_root: Path) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "report.json"
    path.write_text(json.dumps(report, indent=2, default=str) + "\n")
    shutil.copyfile(path, updates_root / "latest.json")
    return path


def main(argv: Optional[Sequence[str]] = None, run: Runner = default_runner) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="report only; change nothing")
    ap.add_argument("--dry-run", action="store_true", help="report what would be done")
    ap.add_argument(
        "--full",
        action="store_true",
        help="smoke test with the full reference matrix instead of one inverter",
    )
    ap.add_argument(
        "--no-build-tools", action="store_true", help="do not build Magic; report PARTIAL when it is too old"
    )
    ap.add_argument(
        "--family",
        action="append",
        choices=sorted(FAMILIES),
        help="limit to a family (installs it if absent); repeatable",
    )
    ap.add_argument("--pdk-root", help="default: $PDK_ROOT or ~/.volare")
    a = ap.parse_args(argv)

    pdk_root = Path(a.pdk_root or os.environ.get("PDK_ROOT") or Path.home() / ".volare")
    out_root = Path(os.environ.get("MG_OUT") or Path.home() / "mg")
    updates = out_root / "pdk-updates"
    updates.mkdir(parents=True, exist_ok=True)

    lock = open(updates / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(
            json.dumps(
                {"schema": "mg.pdk-update/1", "status": "NOT RUN", "reason": "another PDK update is running"}
            )
        )
        return EXIT["NOT RUN"]

    run_dir = updates / utc_stamp()
    run_dir.mkdir(parents=True, exist_ok=True)
    up = Updater(
        pdk_root=pdk_root,
        out_root=out_root,
        run_dir=run_dir,
        run=run,
        opts=Options(
            check=a.check, dry_run=a.dry_run, full=a.full, no_build_tools=a.no_build_tools, families=a.family
        ),
    )
    report = up.execute()
    path = write_report(report, run_dir, updates)
    print(json.dumps(report, indent=2, default=str))
    print(f"report: {path}", file=sys.stderr)
    return EXIT[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
