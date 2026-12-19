#!/usr/bin/env python3
"""Read-only scan of user-level MCP configs for stale MG tool pins.

An agent harness can pin ``MG_MAGIC`` / ``MG_NETGEN`` / ``MG_KLAYOUT`` in the
``env`` block of its ``mg`` MCP server. A pin is authoritative, so a pin to a
missing binary, or to a Magic older than the PDK techfile requires, blocks the
DRC, LVS and PEX stages. This script finds such pins and prints one line per
finding. It never writes, and it prints only the ``mg`` entry's pin keys and
values, never any other part of the file.

    mg_stale_pins.py [--requires X.Y.Z] FILE...

Prints nothing when every pin is usable. Exit code is 0 unless the arguments
are wrong.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

PINS = ("MG_MAGIC", "MG_NETGEN", "MG_KLAYOUT")
SERVER_PARENTS = {"mcpServers", "mcp", "mcp_servers"}
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _load(path: Path):
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".toml":
        try:
            import tomllib  # Python 3.11+
        except ImportError:  # pragma: no cover - older interpreters
            import tomli as tomllib  # type: ignore[no-redef]
        return tomllib.loads(text)
    return json.loads(text)


def mg_entries(node, parent: str = "") -> Iterator[Tuple[str, dict]]:
    """Yield ``(label, entry)`` for every ``mg`` MCP server entry."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "mg" and parent in SERVER_PARENTS and isinstance(value, dict):
                yield f"{parent}.mg", value
            else:
                yield from mg_entries(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from mg_entries(value, parent)


def magic_version(path: str) -> Optional[Tuple[int, ...]]:
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = VERSION_RE.search((r.stdout or "") + (r.stderr or ""))
    return tuple(int(g) for g in m.groups()) if m else None


def _dotted(v: Tuple[int, ...]) -> str:
    return ".".join(map(str, v))


def scan_file(path: Path, requires: Optional[Tuple[int, ...]]) -> List[str]:
    try:
        data = _load(path)
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
        sys.stderr.write(f"note: {path} is not plain JSON/TOML ({type(exc).__name__}); not scanned\n")
        return []
    except Exception as exc:  # tomllib.TOMLDecodeError and friends
        sys.stderr.write(f"note: {path} could not be parsed ({type(exc).__name__}); not scanned\n")
        return []

    findings: List[str] = []
    for label, entry in mg_entries(data):
        env = entry.get("env") if isinstance(entry.get("env"), dict) else entry.get("environment")
        if not isinstance(env, dict):
            continue
        for key in PINS:
            value = env.get(key)
            if not value:
                continue
            target = os.path.expanduser(str(value))
            where = f"{path}: {label}.env.{key}"
            fix = (
                f"remove {key} (and {key}_ROOT) from that MCP env block, then "
                f"restart the harness; ./install.sh --check verifies it"
            )
            if not (os.path.isfile(target) and os.access(target, os.X_OK)):
                findings.append(
                    f"{where} points at {target}, which is missing or not executable. Fix: {fix}."
                )
                continue
            if key == "MG_MAGIC" and requires:
                ver = magic_version(target)
                if ver is not None and ver < requires:
                    findings.append(
                        f"{where} pins magic {_dotted(ver)} but the PDK "
                        f"techfile requires >= {_dotted(requires)}. Fix: {fix}."
                    )
    return findings


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--requires", default="", help="minimum Magic X.Y.Z from the PDK techfile")
    ap.add_argument("files", nargs="*", help="user-level MCP config files to scan")
    a = ap.parse_args(argv)

    requires = None
    if a.requires:
        m = VERSION_RE.search(a.requires)
        if not m:
            ap.error(f"--requires must look like X.Y.Z, got {a.requires!r}")
        requires = tuple(int(g) for g in m.groups())

    for name in a.files:
        path = Path(os.path.expanduser(name))
        if not path.is_file():
            continue
        for line in scan_file(path, requires):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
