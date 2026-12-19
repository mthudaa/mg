"""Fail closed when a dependency of the complete MG profile is missing."""

from importlib import import_module, metadata
import json
import tempfile
from pathlib import Path
import subprocess
import sys

from mg import pdk_profile
from mg.agent.klayout import editor_command, editor_environment, technology_files


def check_profile(profile):
    result = subprocess.run(
        [sys.executable, "-m", "mg", "doctor", "--pdk", profile.name],
        stdout=subprocess.PIPE,
        text=True,
        timeout=180,
    )
    report = json.loads(result.stdout)
    stages = report["metrics"]["stages"]
    if result.returncode or report["status"] != "PASS" or not stages or not all(stages.values()):
        raise RuntimeError(f"{report['summary']} {report['issues']} {stages}")
    tech = profile.path() / "libs.tech"
    required = [*technology_files(profile), tech / "librelane" / profile.std_cell_library / "config.tcl"]
    if profile.is_ihp:
        modules = ("psp103", "psp103_nqs", "r3_cmc", "mosvar", "cap_cmomi", "cap_cmomf")
        required.extend(tech / "ngspice" / "osdi" / f"{m}.osdi" for m in modules)
    else:
        required.append(tech / "magic" / f"{profile.name}-extract.tech")
    for path in required:
        if not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f"missing or empty {path}")
    if profile.name == "gf180mcuD":
        import klayout.db as db

        with tempfile.TemporaryDirectory() as work:
            layout = db.Layout()
            layout.create_cell("PROBE")
            gds = Path(work) / "probe.gds"
            layout.write(str(gds))
            env = editor_environment(profile)
            env.update(KLAYOUT_HOME=work, QT_QPA_PLATFORM="offscreen")
            executable = report["metrics"]["tools"]["klayout"]["path"]
            output = subprocess.check_output(
                editor_command(executable, profile, gds, check=True), cwd=work, env=env, text=True, timeout=90
            )
            if "MG_GF180_PCELLS_OK" not in output.splitlines():
                raise RuntimeError("GF180 MOS insertion check failed")
            print("  PASS  KLayout GF180 NMOS and PMOS PCells")
    print(f"  PASS  {profile.name} + {profile.std_cell_library}")


def main():
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True)
    for package in (
        "glayout",
        "gdsfactory",
        "klayout.db",
        "gdstk",
        "scipy",
        "nbformat",
        "nbclient",
        "ipykernel",
        "matplotlib",
    ):
        import_module(package)
    print(f"  gLayout {metadata.version('glayout')} by the OpenFASOC Team")
    from mg.checks import IIC_DRC, IIC_LVS, IIC_PEX

    failures = [
        f"Missing verification script {file}"
        for file in (IIC_DRC, IIC_LVS, IIC_PEX)
        if not Path(file).is_file()
    ]
    for profile in pdk_profile.all_profiles():
        try:
            check_profile(profile)
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failures.append(f"{profile.name} {exc}")
    for engine in ("ihp-magic", "sky130-pnp-magic"):
        root = Path(sys.prefix) / "share/mg" / engine
        if not (root / "bin/magic").is_file() or not (root / "build.json").is_file():
            failures.append(f"Missing compatibility build {root}")
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    main()
