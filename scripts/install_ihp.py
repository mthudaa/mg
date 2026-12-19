"""Install the pinned IHP pair into an isolated directory for this Python environment."""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

REVISION = "e73adb4045731ddec21634146d536380057f6a26"
SHA256 = "8fb03c4b7183b5dd37aee2fa290f4763fdd6c4d216aaa24f859155688e21e1d2"
VARIANTS = ("ihp-sg13g2", "ihp-sg13cmos5l")


def install(dest, archive=None):
    if dest.exists() or dest.is_symlink():
        raise SystemExit(f"Already exists: {dest}. Select a new --dest to avoid overwriting files.")
    if not (shutil.which("openvaf-r") or shutil.which("openvaf")):
        raise SystemExit("Put openvaf-r or openvaf on PATH to compile the ngspice models.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        if archive is None:
            archive = Path(tmp) / "pdk.tar.gz"
            url = "https://codeload.github.com/IHP-GmbH/IHP-Open-PDK/tar.gz/" + REVISION
            with urllib.request.urlopen(url, timeout=120) as source, archive.open("wb") as out:
                shutil.copyfileobj(source, out)
        h = hashlib.sha256()
        with archive.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
            if h.hexdigest() != SHA256:
                raise SystemExit("Unexpected IHP archive SHA-256")
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:gz") as tar:
                tar.extractall(tmp, filter="data")
        root = Path(tmp) / ("IHP-Open-PDK-" + REVISION)
        for name in VARIANTS:
            tech = root / name / "libs.tech"
            subprocess.run(["bash", "openvaf-compile-va.sh"], cwd=tech / "verilog-a", check=True)
            for module in ("psp103", "psp103_nqs", "r3_cmc", "mosvar", "cap_cmomi", "cap_cmomf"):
                if not (tech / "ngspice" / "osdi" / (module + ".osdi")).stat().st_size:
                    raise SystemExit(f"Empty {name} {module} model")
        (root / "MG_IHP_REVISION").write_text(REVISION + "\n")
        root.rename(dest)
    print(f"IHP {REVISION} installed in {dest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Pinned upstream tar.gz for offline use")
    parser.add_argument("--dest", type=Path, default=Path(sys.prefix) / "share/mg/ihp")
    args = parser.parse_args()
    if any(".." in p.parts for p in (args.dest, args.archive) if p):
        parser.error("Parent traversal is not supported")
    install(args.dest.expanduser().absolute(), args.archive)
