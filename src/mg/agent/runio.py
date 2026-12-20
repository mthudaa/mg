"""Run directories, output capture and background jobs for the agent tools.

Three problems an agent hits when it drives an EDA flow through a shell or
MCP, and how this module answers them:

* **Noisy output.** The layout flow prints hundreds of progress lines and
  Magic/netgen add their own. :func:`captured` redirects the process-level
  file descriptors 1 and 2 into ``<run_dir>/log.txt`` — Python prints, C
  library output and inherited subprocess output alike — so the only thing
  that reaches the agent is the JSON envelope.
* **Where did it go?** Every call gets a run directory. Inside an
  imported design workspace it is a stage directory. Local projects keep stages
  in a separate per-project directory under ``~/mg/runs``. Other calls use
  ``~/mg/runs/<timestamp>-<tool>-<id>/``. Nothing is overwritten: a
  second run of a stage gets ``lvs-2/``.
* **Calls that outlive a tool timeout.** Shell tools in agent harnesses
  time out after a few minutes and MCP clients sooner. Long tools run as a
  detached job (:func:`start_job`); the call waits up to ``wait_s`` and,
  if the job is still going, returns its id so the agent can
  ``mg job wait <id>`` instead of losing the work.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

from mg.output_paths import output_root, new_run_directory, run_category, _contained_path, _component

JOB_FILE = "job.json"
REQUEST_FILE = "request.json"
RESULT_FILE = "result.json"
LOG_FILE = "log.txt"


# ── locations ─────────────────────────────────────────────────────────


def out_root() -> Path:
    """Compatibility name for the shared generated-output root."""
    return output_root()


def workspace_path(name: str) -> Path:
    root = out_root()
    return _contained_path(root, root / safe_name(name))


def local_project(name: str) -> Optional[Path]:
    """Recognize new source projects from inside the project or its parent."""
    name = safe_name(name)
    cwd = Path.cwd()
    for folder in (cwd, cwd / name):
        if folder.name != name or folder.is_symlink():
            continue
        manifest = folder / "experiment.json"
        if not manifest.is_file() or manifest.is_symlink():
            continue
        data = read_json(manifest)
        if not isinstance(data, dict) or data.get("experiment_id") != name:
            continue
        metadata = data.get("metadata")
        if isinstance(metadata, dict) and metadata.get("project_format") == "mg.project/1":
            return folder
    return None


def source_path(name: str) -> Path:
    return local_project(name) or workspace_path(name)


def results_path(name: str) -> Path:
    """Separate identically named projects without registering user paths globally."""
    project = local_project(name)
    if project is None:
        return workspace_path(name)
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:12]
    root = run_category("runs")
    return _contained_path(root, root / f"{name}-{key}")


def _prepare_project(project: Path, base: Path) -> None:
    """Keep the editable inputs read-only and track stage results in the run tree."""
    netlist = _contained_path(project, project / "generated_netlist.spice")
    if not netlist.is_file():
        raise FileNotFoundError(f"Missing project netlist: {netlist}")
    base.mkdir(parents=True, exist_ok=True)
    manifest = _contained_path(base, base / "experiment.json")
    if not manifest.exists():
        manifest.write_bytes((project / "experiment.json").read_bytes())
    snapshot = _contained_path(base, base / "generated_netlist.spice")
    snapshot.write_bytes(netlist.read_bytes())


def rel(path: Any) -> str:
    """A path as short as possible for the agent: relative to cwd when inside it."""
    if path is None:
        return ""
    p = Path(path).resolve()
    try:
        return str(p.relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(p)


def safe_name(name: str) -> str:
    """Validate a design/workspace name: one path component, no traversal."""
    _component(name)
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or len(name) > 120
    ):
        raise ValueError(
            f"invalid name {name!r}: use letters, digits, '-', '_' "
            f"(one path component, no '/', no leading '.')"
        )
    return name


def new_run_dir(tool_id: str, design: Optional[str] = None, stage: Optional[str] = None) -> Path:
    if design:
        base = results_path(design)
        project = local_project(design)
        if project:
            _prepare_project(project, base)
        elif not base.is_dir():
            raise FileNotFoundError(
                f"design workspace {design!r} does not exist under {rel(out_root())}; "
                f"create it with: mg design init {design}"
            )
        name = safe_name(stage or tool_id.replace(".", "_"))
        cand = _contained_path(base, base / name)
        n = 2
        while cand.exists() and any(cand.iterdir()):
            cand = _contained_path(base, base / f"{name}-{n}")
            n += 1
    else:
        return new_run_directory("runs", tool_id.replace('.', '_'))
    cand.mkdir(parents=True, exist_ok=True)
    return cand


# ── output capture ────────────────────────────────────────────────────


@contextlib.contextmanager
def captured(log_path: Path) -> Iterator[int]:
    """Send fd 1 and fd 2 to ``log_path``; yield a dup of the real stdout.

    Done at the descriptor level, not by swapping ``sys.stdout``: Magic,
    netgen and ngspice are subprocesses that inherit fd 1, and gdsfactory
    logs from C extensions. Swapping the Python object would leave all of
    that on the agent's screen.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    real_out = os.dup(1)
    real_err = os.dup(2)
    fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        yield real_out
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os.dup2(real_out, 1)
        os.dup2(real_err, 2)
        os.close(fd)
        os.close(real_err)
        os.close(real_out)


def log_tail(log_path: Path, lines: int = 15) -> str:
    try:
        text = Path(log_path).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(text[-lines:])


# ── jobs ──────────────────────────────────────────────────────────────


def _jobs_index() -> Path:
    root = out_root()
    d = _contained_path(root, root / ".jobs")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _src_dir() -> str:
    import mg

    return str(Path(mg.__file__).resolve().parents[1])


def start_job(tool_id: str, args: Dict[str, Any], run_dir: Path, timeout_s: int) -> Dict[str, Any]:
    """Launch ``python -m mg _job <run_dir>`` detached; return the job record."""
    # outputs/runs/<id>/ -> "<id>";  outputs/<design>/<stage>/ -> "<design>.<stage>"
    job_id = run_dir.name if run_dir.parent.name == "runs" else f"{run_dir.parent.name}.{run_dir.name}"
    _write_json(run_dir / REQUEST_FILE, {"tool": tool_id, "args": args, "timeout_s": timeout_s})
    job = {
        "id": job_id,
        "tool": tool_id,
        "state": "queued",
        "run_dir": str(run_dir),
        "timeout_s": timeout_s,
        "started": _dt.datetime.now().isoformat(timespec="seconds"),
    }
    _write_json(run_dir / JOB_FILE, job)
    (_jobs_index() / job_id).write_text(str(run_dir))
    env = dict(os.environ)
    env["PYTHONPATH"] = _src_dir() + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    log = open(run_dir / LOG_FILE, "ab")
    proc = subprocess.Popen(
        [sys.executable, "-m", "mg", "_job", str(run_dir)],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        cwd=os.getcwd(),
        env=env,
        start_new_session=True,
    )
    log.close()
    job["pid"] = proc.pid
    job["state"] = "running"
    _write_json(run_dir / JOB_FILE, job)
    return job


def find_job(job_id: str) -> Path:
    """Resolve a job id (or a run directory) to its run directory."""
    p = Path(job_id).expanduser()
    if p.is_dir() and (p / JOB_FILE).is_file():
        return _contained_path(out_root(), p.absolute())
    if "/" in job_id or job_id.startswith("."):
        raise FileNotFoundError(f"no job at {job_id!r}")
    safe_name(job_id)
    idx = _contained_path(out_root(), _jobs_index() / job_id)
    if idx.is_file():
        candidate = _contained_path(out_root(), Path(idx.read_text().strip()))
        if (candidate / JOB_FILE).is_file():
            return candidate
    raise FileNotFoundError(f"unknown job id {job_id!r}")


def _alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A zombie (finished, not reaped) still answers kill(0).
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


def job_state(run_dir: Path) -> Dict[str, Any]:
    job = read_json(run_dir / JOB_FILE) or {"state": "unknown"}
    if job.get("state") == "running" and not _alive(job.get("pid")) and not (run_dir / RESULT_FILE).exists():
        job["state"] = "failed"
        job["reason"] = "the job process exited without writing a result (see log.txt)"
    return job


def wait_job(run_dir: Path, wait_s: float) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Poll until the job finishes or ``wait_s`` elapses."""
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        job = job_state(run_dir)
        if job.get("state") not in ("queued", "running"):
            return job, read_json(run_dir / RESULT_FILE)
        if time.monotonic() >= deadline:
            return job, None
        time.sleep(0.5)


def cancel_job(run_dir: Path) -> Dict[str, Any]:
    job = job_state(run_dir)
    pid = job.get("pid")
    if job.get("state") in ("queued", "running") and pid:
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        job["state"] = "cancelled"
        job["finished"] = _dt.datetime.now().isoformat(timespec="seconds")
        _write_json(run_dir / JOB_FILE, job)
    return job


def mark_job(run_dir: Path, **fields: Any) -> None:
    job = read_json(run_dir / JOB_FILE) or {}
    job.update(fields)
    _write_json(run_dir / JOB_FILE, job)
