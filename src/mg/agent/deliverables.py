"""Publish successful design results independently from the full run history."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from mg.agent import runio
from mg.agent.envelope import Result
from mg.output_paths import _contained_path

# Only named outputs from a handler are candidates. Never walk an entire run
# tree, which also contains logs, simulation decks and intermediate layouts.
_FINAL = {
    "gds",
    "svg",
    "lef",
    "lib",
    "verilog",
    "spice",
    "schematic",
    "sch_spice",
    "extracted",
    "extracted_spice",
    "pex",
    "pex_spice",
    "pex_provenance",
    "layout_json",
    "layout",
    "manifest",
    "interface",
    "drc_report",
    "lvs_report",
    "drc_summary",
    "drc_violations",
    "constraint_report",
    "klayout_report",
    "magic_report",
    "report",
    "report_json",
    "csv",
    "summary",
    "matching",
    "measurements",
}
_SCHEMA = "mg.deliverables/1"


def _files(run: Path, result: Result) -> set[Path]:
    files = set()
    for key, value in result.artifacts.items():
        if result.tool == "flow.run":
            key = key.removeprefix("layout_")
        if key not in _FINAL or not value:
            continue
        path = Path(value).absolute()
        if not path.is_relative_to(run):
            continue  # External inputs are never published as outputs.
        path = _contained_path(run, path)
        if path.is_dir():
            continue
        if not path.is_file():
            raise FileNotFoundError(f"Missing final output: {path}")
        files.add(path)
        if path.name.endswith(".views.json"):
            # Keep relative filenames and hashes in the macro manifest valid.
            for ref in json.loads(path.read_text())["files"].values():
                if ref:
                    files.add(_contained_path(run, path.parent / ref))
    return files


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _check_previous(folder: Path) -> None:
    """Refuse to replace an unrelated folder, edits, or links."""
    if folder.is_symlink():
        raise ValueError(f"Refusing a linked destination: {folder}")
    summary = folder / "summary.json"
    if summary.is_symlink():
        raise ValueError(f"Refusing a linked summary: {summary}")
    previous = runio.read_json(summary)
    if not isinstance(previous, dict) or previous.get("schema") != _SCHEMA:
        raise ValueError(f"Unmanaged destination: {folder}")
    actual = {}
    for path in folder.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Unexpected entry: {path}")
        if path.is_file() and path != summary:
            actual[str(path.relative_to(folder))] = _digest(path)
    if actual != previous.get("files"):
        raise ValueError(f"Previous deliverables have local edits: {folder}")


def publish(project: Path, run: Path, result: Result) -> Path:
    """Replace a complete stage only after all its files have been copied."""
    root = project / "result"
    if root.is_symlink():
        raise ValueError(f"Refusing a linked output folder: {root}")
    root.mkdir(exist_ok=True)
    stage = runio.safe_name(run.name.split("-", 1)[0])
    dest = root / stage
    with TemporaryDirectory(dir=root, prefix=".publish-") as scratch:
        pending = Path(scratch) / "new"
        pending.mkdir()
        hashes = {}
        for path in sorted(_files(run, result)):
            relative = path.relative_to(run)
            if relative == Path("summary.json"):
                relative = Path("stage-summary.json")
            target = pending / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            hashes[str(relative)] = _digest(target)
        report = dict(
            schema=_SCHEMA,
            tool=result.tool,
            status=result.status,
            summary=result.summary,
            metrics=result.metrics,
            files=hashes,
            run_dir=str(run),
        )
        (pending / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
        lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = Path(scratch) / "previous"
            if dest.exists() or dest.is_symlink():
                _check_previous(dest)
                dest.rename(old)
            try:
                pending.rename(dest)
            except OSError:
                if old.exists():
                    old.rename(dest)
                raise
        finally:
            os.close(lock)
    return dest
