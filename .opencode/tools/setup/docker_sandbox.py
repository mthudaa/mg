#!/usr/bin/env python3
"""
Docker-based sandbox: run MG tools in a pre-configured IIC-OSIC-TOOLS container.
No local installation needed — just Docker.
Usage: python3 setup/docker_sandbox.py [--cmd "python examples/inv_full_flow.py"]
"""
import sys, os, argparse, subprocess, json

from pathlib import Path

MG_DIR = str(next(p for p in Path(__file__).resolve().parents
                   if (p / "pyproject.toml").is_file() and (p / "src").is_dir()))
DESIGNS_DIR = os.path.join(MG_DIR, "projects", "chipathon2026", "designs")
CONTAINER_DESIGNS = "/foss/designs"
CONTAINER_PROJECT = "/foss/mg"

def check_docker():
    try:
        r = subprocess.run(["docker", "--version"], capture_output=True, text=True)
        return r.returncode == 0
    except FileNotFoundError:
        return False

def get_container_name():
    """Return running IIC-OSIC-TOOLS container name."""
    try:
        r = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True
        )
        for name in r.stdout.strip().split("\n"):
            if "iic-osic" in name.lower() or "chipathon" in name.lower():
                return name
    except:
        pass
    return None

def start_container():
    """Start a new IIC-OSIC-TOOLS container."""
    print("[SANDBOX] Starting IIC-OSIC-TOOLS container...")
    image = "hpretl/iic-osic-tools:chipathon26"
    cmd = [
        "docker", "run", "-d", "--rm",
        "-v", f"{DESIGNS_DIR}:/foss/designs",
        "-v", f"{MG_DIR}:{CONTAINER_PROJECT}",
        # Mount the host PDK at a generic in-container path; hardcoding a
        # specific developer's home directory made this unusable for anyone else.
        "-v", f"{os.path.expanduser('~/.volare')}:/root/.volare",
        "--name", "mg_sandbox",
        image, "sleep", "infinity"
    ]
    subprocess.run(cmd, check=True)
    print("[SANDBOX] Container started: mg_sandbox")
    return "mg_sandbox"

def run_in_container(container, command, use_venv=True):
    """Run a command inside the container."""
    workdir = os.environ.get("MG_WORKDIR", "/tmp/mg_workspace")
    if use_venv:
        # The mounted checkout may contain an incompatible native .venv.
        # Explicitly select the image's supported GLdev interpreter instead.
        command = (
            "unset PYTHONPATH PYTHONHOME LD_LIBRARY_PATH && "
            "source /headless/conda-env/miniconda3/etc/profile.d/conda.sh && "
            "conda activate GLdev && "
            'export MG_PYTHON="$CONDA_PREFIX/bin/python" && ' + command
        )
    print(f"[SANDBOX] Running: {command}")
    r = subprocess.run(
        ["docker", "exec", "-w", CONTAINER_PROJECT,
         "-e", "MG_PYTHON=python3",
         "-e", "PDK_ROOT=/foss/pdks",
         "-e", "PDK=gf180mcuD",
         "-e", "PDKPATH=/foss/pdks/gf180mcuD",
         "-e", f"MG_WORKDIR={workdir}",
         container, "bash", "-c", command],
        capture_output=True, text=True
    )
    print(r.stdout)
    if r.stderr:
        print(f"[STDERR] {r.stderr[:500]}")
    return r.returncode

def main():
    parser = argparse.ArgumentParser(description="MG Docker sandbox")
    parser.add_argument("--cmd", default="scripts/mg doctor",
                        help="Command to run in container")
    parser.add_argument("--start", action="store_true", help="Force start new container")
    parser.add_argument("--stop", action="store_true", help="Stop sandbox container")
    args = parser.parse_args()

    if args.stop:
        subprocess.run(["docker", "stop", "mg_sandbox"], capture_output=True)
        print("[SANDBOX] Container stopped")
        return

    if not check_docker():
        print("[ERROR] Docker not found. Install from https://docker.com")
        sys.exit(1)

    container = get_container_name()
    if args.start or not container:
        container = start_container()

    print(f"[SANDBOX] Using container: {container}")
    rc = run_in_container(container, args.cmd)
    sys.exit(rc)

if __name__ == "__main__":
    main()
