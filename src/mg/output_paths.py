"""Shared generated-output locations, independent of the checkout and cwd.

Explicit destinations belong to their caller. These defaults never search old
workspaces; set MG_OUT explicitly to use a previous output tree.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
from uuid import uuid4


def output_root() -> Path:
    """Return the expanded, resolved MG_OUT override, or ~/mg."""
    return Path(os.environ.get('MG_OUT') or Path.home() / 'mg').expanduser().resolve()


def _component(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', value):
        raise ValueError('Names must be single safe path components without traversal')
    _reject_secrets(Path(value))
    return value


def _reject_secrets(path: Path) -> None:
    if any(
        p.lower().startswith('.env') or p == '.git' or p.lower().endswith(('.key', '.pem'))
        for p in path.parts
    ):
        raise ValueError('Credential and secret paths are not allowed')


def _contained_path(root: Path, path: Path) -> Path:
    """Check both lexical and resolved paths under an explicitly trusted root."""
    root = Path(root).expanduser().resolve()
    path = Path(path).expanduser()
    if '..' in path.parts:
        raise ValueError('Parent-directory traversal is not allowed')
    try:
        relative = path.relative_to(root)
    except ValueError as error:
        raise ValueError(f'Path is outside authorized root: {path}') from error
    _reject_secrets(relative)
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f'Path escapes authorized root through a symlink: {path}')
    _reject_secrets(resolved.relative_to(root))
    return resolved


def run_root() -> Path:
    """Default run tree or the explicitly configured output tree."""
    root = output_root()
    return root if os.environ.get("MG_OUT") else _contained_path(root, root / "runs")


def run_category(category: str) -> Path:
    """Group generated runs under ~/mg/runs while preserving custom trees."""
    category = _component(category)
    if category == "runs":
        root = output_root()
    else:
        root = run_root()
    return _contained_path(root, root / category)


def new_run_directory(category: str, name: str | None = None) -> Path:
    """Create a unique directory in the selected run category."""
    label = '-' + _component(name) if name is not None else ''
    base = run_category(category)
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
    while True:
        run = _contained_path(base, base / f'{stamp}{label}-{uuid4().hex[:12]}')
        try:
            run.mkdir()
        except FileExistsError:
            continue
        return run


def _output_destination(value: str | Path, *, repository: Path) -> Path:
    """Validate an explicit destination without making it a source-input root."""
    repository = Path(repository).resolve()
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = repository / path
    if '..' in path.parts:
        raise ValueError('Parent-directory traversal is not allowed')
    _reject_secrets(path)
    for boundary in (repository, output_root()):
        if path.is_relative_to(boundary):
            return _contained_path(boundary, path)
    # A caller-supplied external destination authorizes that destination only.
    resolved = path.resolve()
    _reject_secrets(resolved)
    return resolved


def _artifact_path(
    value: str | Path, *, repository: Path, authorized_root: Path | None = None, must_exist: bool = True
) -> Path:
    """Read an artifact from the checkout or an explicitly authorized output tree.

    This helper is for generated artifacts only. Ordinary source inputs retain
    their repository-relative validation. An explicit destination never grants
    read access to its parent or neighboring trees.
    """
    repository = Path(repository).resolve()
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = repository / path
    boundaries = [repository, output_root()]
    if authorized_root is not None:
        boundaries.append(Path(authorized_root).expanduser().resolve())
    for boundary in boundaries:
        if path.is_relative_to(boundary):
            resolved = _contained_path(boundary, path)
            if must_exist and not resolved.is_file():
                raise ValueError(f'missing artifact file: {path}')
            return resolved
    raise ValueError(f'Artifact is outside the checkout and authorized output roots: {path}')


def _artifact_view(manifest: Path, relative: str | Path) -> Path:
    """Resolve one manifest-relative view without granting sibling access."""
    relative = Path(relative)
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError('Manifest view must be relative without parent traversal')
    path = _contained_path(manifest.parent, manifest.parent / relative)
    if not path.is_file():
        raise ValueError(f'missing manifest view: {path}')
    return path


def _display_path(path: Path, repository: Path) -> str:
    path = Path(path)
    repository = Path(repository).resolve()
    return str(path.relative_to(repository)) if path.is_relative_to(repository) else str(path)
