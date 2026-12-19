"""Install GF180 PCell dependencies for the Python ABI embedded in KLayout."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from mg import config


def main():
    tool = config.resolve_klayout()
    if not tool.ok:
        raise SystemExit(tool.reason or "KLayout with Python support is required")
    with tempfile.TemporaryDirectory() as work:
        probe = Path(work) / "probe.py"
        probe.write_text('import sys\nprint("MG_ABI=%d.%d" % sys.version_info[:2])\n')
        output = subprocess.check_output(
            [tool.path, "-b", "-r", str(probe)],
            env=dict(os.environ, KLAYOUT_HOME=work, QT_QPA_PLATFORM="offscreen"),
            text=True,
            timeout=30,
        )
    abi = next((s.split("=")[1] for s in output.splitlines() if s.startswith("MG_ABI=")), "")
    if abi not in ("3.10", "3.11", "3.12"):
        raise SystemExit(
            f"KLayout requires embedded Python 3.10–3.12 for GF180 PCells, found {abi or 'none'}"
        )
    dest = Path(sys.prefix) / "share/mg/klayout-pcells"
    if sys.prefix == sys.base_prefix:
        raise SystemExit("Run with the MG virtual environment Python")
    python = dest / "bin/python"
    if not python.is_file():
        binary = shutil.which(f"python{abi}")
        if not binary:
            raise SystemExit(f"Install Python {abi} with venv to match KLayout")
        subprocess.run([binary, "-m", "venv", dest], check=True)
    if not (dest / "lib" / f"python{abi}").is_dir():
        raise SystemExit(f"{dest} does not match KLayout Python {abi}. Move it aside before reinstalling.")
    pins = Path(__file__).parent / "container/requirements-pcells.txt"
    pip = [python, "-m", "pip", "--disable-pip-version-check"]
    subprocess.run([*pip, "install", "-q", "-r", pins], check=True)
    subprocess.run([*pip, "check"], check=True)


if __name__ == "__main__":
    main()
