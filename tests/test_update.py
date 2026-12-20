"""Use two throwaway, local repositories. No network, user install, or Docker daemon."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from mg.agent import update


def git(directory, *args):
    return subprocess.check_output(["git", *args], cwd=directory, text=True, stderr=subprocess.PIPE).strip()


def commit(repo, name, text):
    path = repo / name
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text)
    git(repo, "add", "--", name)
    git(repo, "commit", "-qm", "Update " + name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "MG Fixture")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("MG_HOME", str(tmp_path / "home"))
    remote = tmp_path / "remote"
    repo = tmp_path / "MG clone"
    git(tmp_path, "init", "-q", "-b", "main", str(remote))
    commit(remote, "src/mg/__init__.py", '__version__ = "0.2.0"\n')
    commit(remote, ".gitignore", "outputs/\n")
    installer = remote / "install.sh"
    installer.write_text('#!/bin/sh\nprintf "%s" "$*" >"$MG_HOME/called"\n')
    installer.chmod(0o755)
    git(remote, "add", "install.sh")
    git(remote, "commit", "-qm", "Include a test installer")
    git(tmp_path, "clone", "-q", str(remote), str(repo))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(update, "ROOT", repo)
    monkeypatch.setattr(update, "ORIGINS", {str(remote)})
    return repo, remote


def invoke(capsys, *args, profile="native", expected=0):
    assert update.main(list(args), profile) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == "mg.result/1" and result["tool"] == "update"
    return result


@pytest.mark.parametrize("profile", ["native", "docker"])
def test_check_then_update_from_another_directory(repos, capsys, profile):
    repo, remote = repos
    start = git(repo, "rev-parse", "HEAD")
    target = commit(remote, "src/mg/__init__.py", '__version__ = "0.3.0"\n')
    project = repo / "inverter"
    project.mkdir()
    netlist = project / "source.spice"
    netlist.write_text("my design")
    check = invoke(capsys, "--check", profile=profile)
    assert check["metrics"]["update_available"]
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/main") == start
    result = invoke(capsys, profile=profile)
    assert result["metrics"]["updated"] and not result["metrics"]["refreshed"]
    assert result["metrics"]["version"] == "0.3.0"
    assert git(repo, "rev-parse", "HEAD") == target
    assert netlist.read_text() == "my design"
    assert not invoke(capsys, profile=profile)["metrics"]["updated"]


@pytest.mark.parametrize("case", ["dirty", "staged", "branch", "detached", "diverged", "other-origin"])
def test_block_unsafe_updates(repos, capsys, case):
    repo, remote = repos
    commit(remote, "new.txt", "release")
    if case in ("dirty", "staged"):
        (repo / ".gitignore").write_text("local edit")
        if case == "staged":
            git(repo, "add", ".gitignore")
    elif case == "branch":
        git(repo, "switch", "-c", "work")
    elif case == "detached":
        git(repo, "switch", "--detach")
    elif case == "diverged":
        commit(repo, "local", "local")
    else:
        git(repo, "remote", "set-url", "origin", str(repo))
    before = git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")
    result = invoke(capsys, expected=3)
    assert result["error"]["code"] == "UPDATE_BLOCKED"
    assert (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")) == before
    assert not (repo / "new.txt").exists()


def test_ignored_output_collision_is_protected(repos, capsys):
    repo, remote = repos
    for folder in (repo, remote):
        (folder / "outputs").mkdir()
        (folder / "outputs/file").write_text(folder.name)
    git(remote, "add", "-f", "outputs/file")
    git(remote, "commit", "-qm", "Exercise an ignored collision")
    invoke(capsys, expected=3)
    assert (repo / "outputs/file").read_text() == repo.name


def test_no_update_when_locally_ahead(repos, capsys):
    repo, _ = repos
    commit(repo, "local", "local")
    result = invoke(capsys, "--check")
    assert not result["metrics"]["update_available"]
    assert not result["next"]
    invoke(capsys, expected=3)


def test_refresh_failure_is_retried(repos, capsys, monkeypatch):
    _, remote = repos
    commit(remote, "requirements-lock.txt", "new")
    calls = []
    monkeypatch.setattr(update, "_refresh", lambda profile: calls.append(profile) or len(calls) > 1)
    result = invoke(capsys, profile="docker", expected=1)
    assert result["status"] == "PARTIAL" and result["metrics"]["refresh_pending"]
    assert invoke(capsys, "--check", profile="docker")["metrics"]["refresh_pending"]
    assert invoke(capsys, profile="docker")["metrics"]["refreshed"]
    assert not invoke(capsys, profile="docker")["metrics"]["refresh_pending"]
    assert calls == ["docker", "docker"]


def test_docker_update_runs_on_host_before_any_docker_access(tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "scripts/container/mg-docker"
    env = dict(os.environ, MG_DOCKER_ID="test", MG_DOCKER_PDK=str(tmp_path / "docker/pdks"))
    result = subprocess.run(
        [launcher, "update", "--help"], env=env, cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0 and "mg update --check" in result.stdout


def test_incompatible_options_rejected(capsys):
    assert invoke(capsys, "--refresh", "--check", expected=2)["error"]["code"] == "USAGE"


@pytest.mark.parametrize(
    "profile,full,expected",
    [
        ("native", False, "--stage python"),
        ("native", True, "native"),
        ("docker", False, "docker"),
    ],
)
def test_refresh_invokes_matching_installer(repos, capfd, profile, full, expected):
    home = Path(os.environ["MG_HOME"])
    home.mkdir()
    if full:
        (home / "full.sh").touch()
    result = invoke(capfd, "--refresh", profile=profile)
    assert result["metrics"]["refreshed"]
    assert (home / "called").read_text() == expected


def test_untracked_project_is_preserved_on_collision(repos, capsys):
    repo, remote = repos
    commit(remote, "project/design.json", "remote")
    (repo / "project").mkdir()
    (repo / "project/design.json").write_text("mine")
    invoke(capsys, expected=3)
    assert (repo / "project/design.json").read_text() == "mine"


def test_concurrent_updates_are_blocked(repos, capsys):
    import fcntl

    repo, _ = repos
    lock = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = invoke(capsys, expected=3)
        assert result["error"]["code"] == "UPDATE_BUSY"
    finally:
        os.close(lock)
