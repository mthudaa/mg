"""Portable paths for saved experiment drivers; archived evidence is read-only.

Use MG_EXPERIMENT_INPUT_DIR to read another run, MG_EXPERIMENT_OUTPUT_DIR
for an explicit destination, or MG_EXPERIMENT_RUN_ID to resume a run.
This module does not simulate, generate layouts, or call model APIs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
from uuid import uuid4

from mg.output_paths import run_category, _contained_path


def repository_root(anchor: str | Path) -> Path:
    """Resolve a checkout without depending on the process working directory."""
    override = os.environ.get("MG_ROOT")
    candidates = [Path(override).expanduser()] if override else Path(anchor).resolve().parents
    for candidate in candidates:
        root = candidate.resolve()
        if (root / "pyproject.toml").is_file() and (root / "src/mg").is_dir():
            return root
    raise ValueError("No MG checkout found; MG_ROOT must contain pyproject.toml and src/mg")


def _relative(value: str | Path) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Expected a relative path without parent traversal: {value}")
    return path


def _component(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("Experiment and run identifiers must be single safe path components")
    return value


def configure_pdk() -> Path:
    """Use the GF180 profile, honoring its supported PDK environment overrides."""
    from mg.pdk_profile import resolve

    profile = resolve("gf180mcuD")
    path = profile.path().resolve()
    os.environ.update(profile.env_vars(root=path.parent))
    return path


@dataclass(frozen=True)
class ExperimentPaths:
    repo: Path
    archive: Path
    input_dir: Path
    run_dir: Path

    def output_path(self, relative: str | Path = ".") -> Path:
        path = (self.run_dir / _relative(relative)).resolve()
        if not path.is_relative_to(self.run_dir):
            raise ValueError("Output path escapes the run directory")
        if path.is_relative_to(self.repo / "experiments"):
            raise ValueError("Experiment archives cannot be output destinations")
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def input_path(self, relative: str | Path) -> Path:
        """Read archived inputs, making portable SPICE copies under this run."""
        path = (self.input_dir / _relative(relative)).resolve()
        if not path.is_relative_to(self.input_dir):
            raise ValueError("Input path escapes the input directory")
        return self.working_copy(path)

    def archive_path(self, relative: str | Path) -> Path:
        """Load a fixed archive resource independently of the circuit input run."""
        path = (self.archive / _relative(relative)).resolve()
        if not path.is_relative_to(self.archive):
            raise ValueError("Resource path escapes the archive directory")
        return self.working_copy(path)

    def working_copy(self, source: str | Path) -> Path:
        """Resolve an explicit input filename and relocate SPICE references safely."""
        path = Path(source).expanduser().resolve()
        if path.suffix.lower() in {".spice", ".sp", ".cir", ".ngspice"} and path.is_file():
            return self._spice_copy(path, {})
        return path

    def _dependency(self, token: str, source: Path) -> Path:
        # Relative references are relative to the source deck, never the CWD.
        candidate = Path(token)
        if not candidate.is_absolute():
            local = source.parent / candidate
            if local.is_file():
                return local.resolve()
        elif candidate.is_file():
            return candidate.resolve()
        normalized = token.replace("\\", "/")
        # Historical checkout prefixes are provenance; remap only in working copies.
        for old, new in (
            ("results/", "experiments/results/"),
            ("prompt-test/", "experiments/prompts/"),
            ("designs/", "projects/chipathon2026/designs/"),
            ("mbg-toplevel/", "projects/chipathon2026/submission/"),
        ):
            if old in normalized:
                target = self.repo / new / normalized.split(old, 1)[1]
                if target.is_file():
                    return target.resolve()
        if "libs.tech/" in normalized:
            from mg.pdk_profile import resolve

            target = resolve("gf180mcuD").path() / "libs.tech" / normalized.split("libs.tech/", 1)[1]
            if target.is_file():
                return target.resolve()
        # Archived flattened wrappers refer to stock PDK siblings that were
        # never part of the experiment archive. Resolve those via the profile.
        if not candidate.is_absolute() and ".." not in candidate.parts:
            from mg.pdk_profile import resolve

            target = resolve("gf180mcuD").path() / "libs.tech/ngspice" / candidate
            if target.is_file():
                return target.resolve()
        raise FileNotFoundError(f"Cannot resolve SPICE dependency {token!r} from {source}")

    def _spice_copy(self, source: Path, seen: dict[Path, Path]) -> Path:
        if source in seen:
            return seen[source]
        # Installed PDK decks already have a stable profile path; do not clone them.
        from mg.pdk_profile import resolve

        if source.is_relative_to(resolve("gf180mcuD").path().resolve()):
            return source
        key = hashlib.sha256(str(source).encode()).hexdigest()[:12]
        destination = self.output_path(Path("inputs") / key / source.name)
        seen[source] = destination
        directive = re.compile(r'''^(\s*\.(?:include|inc|lib)\s+)(?:"([^"]+)"|'([^']+)'|(\S+))(.*)$''', re.I)
        output = []
        for line in source.read_text().splitlines(keepends=True):
            match = directive.match(line.rstrip("\r\n"))
            if not match:
                output.append(line)
                continue
            token = next(value for value in match.group(2, 3, 4) if value is not None)
            # `.lib typical` starts a section; it is not a file reference.
            if (
                match.group(1).strip().lower() == ".lib"
                and not match.group(5).strip()
                and not any(c in token for c in "/\\.")
            ):
                output.append(line)
                continue
            dependency = self._dependency(token, source)
            resolved = self._spice_copy(dependency, seen)
            newline = "\n" if line.endswith("\n") else ""
            output.append(f'{match.group(1)}"{resolved}"{match.group(5)}{newline}')
        destination.write_text("".join(output))
        return destination


_CACHE: dict[tuple[Path, Path, Path, str, str, str], ExperimentPaths] = {}


def paths_for(anchor: str | Path) -> ExperimentPaths:
    root = repository_root(anchor)
    relative = Path(anchor).resolve().relative_to(root / "experiments/results")
    experiment = _component(relative.parts[0])
    archive = root / "experiments/results" / experiment
    run_id = os.environ.get("MG_EXPERIMENT_RUN_ID")
    if not run_id:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:8]
        os.environ["MG_EXPERIMENT_RUN_ID"] = run_id
    _component(run_id)
    override = os.environ.get("MG_EXPERIMENT_OUTPUT_DIR", "")
    inputs = os.environ.get("MG_EXPERIMENT_INPUT_DIR", "")
    generated = run_category("experiments") if not override else None
    key = (root, archive, generated, run_id, override, inputs)
    if key not in _CACHE:
        run = (
            Path(override).expanduser().resolve()
            if override
            else _contained_path(generated, generated / experiment / run_id)
        )
        if run.is_relative_to(root / "experiments") or run == root:
            raise ValueError("Output destination would overwrite maintained inputs or experiment archives")
        input_dir = Path(inputs).expanduser().resolve() if inputs else archive
        run.mkdir(parents=True, exist_ok=True)
        _CACHE[key] = ExperimentPaths(root, archive, input_dir, run)
    return _CACHE[key]
