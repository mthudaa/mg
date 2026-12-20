"""Exercise the host adapters without downloading images or opening a daemon."""

import os
from pathlib import Path
import shutil
import socket
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts/container/local-engine.sh"
LAUNCHER = ROOT / "scripts/container/mg-docker"


def executable(path, script):
    path.write_text("#!/usr/bin/env bash\nset -eu\n" + script)
    path.chmod(0o755)


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MG_HOME", str(tmp_path))
    monkeypatch.setenv("MG_DOCKER_PDK", str(tmp_path / "pdks"))
    monkeypatch.setenv("MG_DOCKER_ID", "test-runtime")
    monkeypatch.setenv("MG_DIGITAL_ID", "test-lane")
    monkeypatch.setenv("MG_OUT", str(tmp_path / "out"))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    executable(tmp_path / "uname", 'case "$1" in -s) echo Darwin;; -m) echo arm64;; esac')
    executable(tmp_path / "docker", """
case "$1 $2" in
    'context inspect') echo "unix://$HOME/docker.sock" ;;
    'context show') echo desktop-linux ;;
    'info --format') echo "${SERVER:-linux}" ;;
    'buildx inspect')
        test "$3" = desktop-linux
        echo "Driver: ${DRIVER:-docker}"
        echo "Platforms: linux/arm64" ;;
    'run --rm')
        test "$DOCKER_DEFAULT_PLATFORM" = linux/amd64
        echo "$*" >>"$HOME/calls"
        echo 42 ;;
    *) echo "Unexpected call $*" >&2; exit 90 ;;
esac
""")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("docker.sock")
        yield tmp_path


@pytest.mark.parametrize(("key", "value", "error"), [
    ("SERVER", "windows", "Linux containers"),
    ("DRIVER", "remote", "local Docker buildx driver"),
    ("DRIVER", "docker", "linux/amd64 support"),
])
def test_incompatible_engine_fails_before_build(desktop, monkeypatch, key, value, error):
    monkeypatch.setenv(key, value)
    result = subprocess.run(["bash", ROOT / "install.sh", "docker"], capture_output=True, text=True)
    assert result.returncode != 0
    assert error in result.stderr
    assert not (desktop / "calls").exists()


def test_desktop_uses_linux_client_only_for_trusted_jobs(desktop):
    calls = desktop / "calls"
    subprocess.run(["bash", LAUNCHER, "doctor"], check=True)
    assert "docker.sock" not in calls.read_text()
    assert "--network=none" in calls.read_text()
    client = desktop / "docker-28.5.2-amd64"
    executable(client, "exit 1")
    subprocess.run(["bash", LAUNCHER, "--librelane", "rtl", "generate"], check=True)
    last = calls.read_text().splitlines()[-1]
    assert f"src={client},dst=/usr/local/bin/docker,readonly" in last
    assert "src=/var/run/docker.sock,dst=/var/run/docker.sock" in last
    assert "--group-add 42" in last


def test_mac_paths_preserve_existing_projects(tmp_path):
    script = """
set -eu
source "$1"
host_os=Darwin
target=$(mg_output_path "new project")
mkdir stage
mg_publish_directory stage "$target"
mkdir another
mg_publish_directory another "$target"
test -d another
test ! -e "$target/another"
test -d "$target"
test ! -d stage
"""
    subprocess.run(["bash", "-c", script, "test", ENGINE], cwd=tmp_path, check=True)


@pytest.mark.skipif(not shutil.which("pwsh"), reason="PowerShell is optional on Linux")
def test_powershell_forwards_wsl_arguments_and_status(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    executable(tmp_path / "wsl.exe", """
[[ $1 == --distribution && $2 == 'Ubuntu Test' && $3 == --exec ]]
shift 3
case "$1" in
    uname) echo 6.6-microsoft-standard-WSL2 ;;
    wslpath) echo '/mnt/c/MG checkout' ;;
    bash) [[ $2 == '/mnt/c/MG checkout/install.sh' && $3 == docker && $4 == --check ]] ;;
    printenv) echo "$HOME" ;;
    "$HOME/.mg/docker/bin/mg")
        [[ $# == 5 && $2 == layout && $3 == generate && $4 == --args && $5 == '@my file.json' ]]
        exit 3 ;;
    *) exit 99 ;;
esac
""")
    command = """
& ./install.ps1 docker -Check -Distro 'Ubuntu Test'
if ($LASTEXITCODE) { exit $LASTEXITCODE }
mg layout generate --args '@my file.json'
exit $LASTEXITCODE
"""
    result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command], cwd=ROOT)
    assert result.returncode == 3
