"""Local desktop command. GUI access is intentionally limited to the CLI."""

import argparse
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from mg import config, pdk_profile
from mg.agent.envelope import Result

_TECH = {
    "gf180mcuD": "gf180mcu",
    "sky130A": "sky130A",
    "ihp-sg13g2": "sg13g2",
    "ihp-sg13cmos5l": "sg13cmos5l",
}


def technology_files(profile):
    tech = profile.path() / "libs.tech/klayout/tech"
    name = _TECH[profile.name]
    return tech / f"{name}.lyt", tech / f"{name}.lyp"


def editor_environment(profile):
    env = {**os.environ, **profile.env_vars()}
    if profile.name == "gf180mcuD":
        # gdsfactory treats PDK as an importable Python module. KLayout
        # already has the technology file and the absolute PDK paths.
        env.pop("PDK", None)
        env["GF_PDK_OPTION"] = "D"
        env.setdefault("USER", "mg")
        base = Path(sys.prefix) / "share/mg/klayout-pcells/lib"
        sites = list(base.glob("python*/site-packages"))
        if len(sites) == 1:
            env["KLAYOUT_PYTHONPATH"] = str(sites[0])
            env["PYTHONNOUSERSITE"] = "1"
    return env


@contextmanager
def editor_workdir(profile):
    """GF180 macros create and unlink fixed names like nfet_temp.gds."""
    if profile.name != "gf180mcuD":
        yield None
        return
    scratch = Path(tempfile.mkdtemp(prefix="mg-klayout-"))
    try:
        yield scratch
    finally:
        # Only remove an empty directory. Never erase a layout saved by the user.
        with suppress(OSError):
            scratch.rmdir()


def editor_command(executable, profile, layout, *, check=False):
    tech, layers = technology_files(profile)
    command = [
        executable,
        "-e",
        "-nn",
        str(tech.absolute()),
        "-l",
        str(layers.absolute()),
        str(layout.resolve()),
    ]
    macro = str(config.repo_root() / "scripts/klayout_editor.py")
    if check:
        command.extend(["-z", "-nc", "-rd", "mg_check_pcells=1", "-r", macro])
    else:
        command.extend(["-rr", macro])
    return command


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def launch(argv):
    parser = Parser(prog="mg klayout", description="Edit a layout with the selected PDK in KLayout.")
    parser.add_argument(
        "layout", type=Path, help="GDSII or OASIS file in the current directory or an absolute path"
    )
    parser.add_argument("--pdk", help="PDK name or alias (uses the active PDK by default)")
    result = Result(tool="klayout")
    try:
        args = parser.parse_args(argv)
        profile = pdk_profile.resolve(args.pdk)
        path = args.layout.expanduser()
        if ".." in path.parts or path.suffix.lower() not in (".gds", ".gdsii", ".oas", ".oasis"):
            raise ValueError("Use a GDSII or OASIS file without parent traversal")
        if not path.is_file():
            raise ValueError(f"Missing layout file {path.absolute()}")
    except ValueError as exc:
        return result.fail_tool("USAGE", str(exc), hint="mg klayout inv.gds --pdk gf180mcuD")

    tech, layers = technology_files(profile)
    for required in (tech, layers):
        if not required.is_file():
            return result.set("NOT AVAILABLE", f"Missing {profile.name} technology file {required}")
    tool = config.resolve_klayout()
    if not tool.ok:
        return result.set("NOT AVAILABLE", tool.reason or "KLayout executable unavailable")
    # Some packaged launchers default to offscreen for batch DRC. Override
    # only the viewer child, leaving the parent and verification tools alone.
    if os.environ.get("WAYLAND_DISPLAY"):
        platform = "wayland;xcb" if os.environ.get("DISPLAY") else "wayland"
    elif os.environ.get("DISPLAY"):
        platform = "xcb"
    else:
        return result.set("NOT AVAILABLE", "KLayout needs a Wayland or X11 desktop display")
    result.metrics.update(pdk=profile.name, qt_platform=platform, mode="edit")
    result.artifacts.update(layout=str(path.resolve()), technology=str(tech), layers=str(layers))
    # Keep the process attached. The Docker wrapper must stay alive until the
    # window closes. Reserve stdout for the one MG result envelope.
    try:
        command = editor_command(tool.path, profile, path)
        env = editor_environment(profile)
        env["QT_QPA_PLATFORM"] = platform
        with editor_workdir(profile) as workdir:
            rc = subprocess.run(command, stdout=sys.stderr, env=env, cwd=workdir).returncode
    except OSError as exc:
        return result.fail_tool("KLAYOUT", str(exc))
    if rc:
        return result.set(
            "FAIL", f"KLayout exited with code {rc}. Check the display and KLayout diagnostics."
        )
    return result.set("PASS", f"KLayout closed for {path.name} ({profile.name})")
