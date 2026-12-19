"""Compatibility contracts for projects created before the mg rename."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest

from mg.compat import inherit_environment
from mg.rtl import read_design

ROOT = Path(__file__).resolve().parents[1]
migrate = runpy.run_path(str(ROOT / "scripts/migrate_mg.py"))["migrate"]


def test_migration_is_idempotent_and_preserves_absolute_paths(tmp_path):
    venv = tmp_path / "venv"
    old = tmp_path / "mbg" / "inv" / "experiment.json"
    old.parent.mkdir(parents=True)
    old.write_text('{"schema":"mbg.views/2"}')
    original = old.stat()
    installation = tmp_path / ".mbg"
    installation.mkdir()
    (installation / "activate.sh").touch()
    (venv / "share/mbg").mkdir(parents=True)
    assert migrate(tmp_path, venv) == 3
    assert not (tmp_path / "mg").exists()
    assert migrate(tmp_path, venv, apply=True) == 3
    assert migrate(tmp_path, venv, apply=True) == 0
    current = tmp_path / "mg/inv/experiment.json"
    assert old.samefile(current) and current.stat().st_ino == original.st_ino
    assert old.read_text() == '{"schema":"mbg.views/2"}'
    assert (venv / "share/mg").samefile(venv / "share/mbg")


def test_migration_rejects_conflict_before_any_move(tmp_path):
    (tmp_path / "mbg").mkdir()
    (tmp_path / ".mbg").mkdir()
    (tmp_path / ".mg").mkdir()
    with pytest.raises(ValueError, match="conflict"):
        migrate(tmp_path, tmp_path / "venv", apply=True)
    assert not (tmp_path / "mg").exists()
    assert not (tmp_path / "mbg").is_symlink()


def test_new_environment_takes_precedence(monkeypatch):
    monkeypatch.delenv("MG_OUT", raising=False)
    monkeypatch.setenv("MBG_OUT", "previous")
    inherit_environment()
    assert os.environ["MG_OUT"] == "previous"
    monkeypatch.setenv("MG_OUT", "current")
    inherit_environment()
    assert os.environ["MG_OUT"] == "current"


def test_old_rtl_config_is_read_only_and_version_checked(tmp_path):
    design = json.loads((ROOT / "examples/rtl/divider.json").read_text())
    for src in design["sources"]:
        target = tmp_path / src
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / src).read_bytes())
    path = tmp_path / "legacy.json"
    for schema in ("mbg.rtl/1", "mg.rtl/1"):
        original = json.dumps(dict(design, schema=schema))
        path.write_text(original)
        read_design(tmp_path, path.name)
        assert path.read_text() == original
    path.write_text(json.dumps(dict(design, schema="mbg.rtl/99")))
    with pytest.raises(ValueError, match="mg.rtl/1"):
        read_design(tmp_path, path.name)


def test_module_and_launcher_match():
    outputs = []
    for cmd in ([sys.executable, "-m", "mg"], [str(ROOT / "scripts/mg")]):
        result = subprocess.check_output([*cmd, "tools"], cwd=ROOT, text=True)
        data = json.loads(result)
        assert data["schema"] == "mg.result/1"
        assert all(line.startswith("mg ") for line in data["next"])
        outputs.append(data["summary"])
    assert outputs[0] == outputs[1]


def test_help_keeps_the_first_letter_of_every_command():
    from mg.agent import registry
    from mg.agent.cli import top_help

    lines = top_help().splitlines()
    for tool in registry.TOOLS:
        name = tool.id.replace(".", " ")
        assert tool.cli == f"mg {name}"
        assert any(line.startswith(f"  {name} ") for line in lines)
