#!/usr/bin/env python3
"""Move MBG directories in place, preserving old absolute paths with symlinks."""

import argparse
import os
from pathlib import Path


def migration_plan(home, venv):
    """Validate every destination before moving the first directory."""
    moves = []
    for base, previous, current in (
        (home, "mbg", "mg"),
        (home, ".mbg", ".mg"),
        (home / ".local", "mbg-tools", "mg-tools"),
        (venv / "share", "mbg", "mg"),
    ):
        old, new = base / previous, base / current
        if not os.path.lexists(old):
            continue
        if old.is_symlink() and old.resolve() == new.resolve() and new.is_dir():
            continue
        if not old.is_dir() or old.is_symlink() or os.path.lexists(new):
            raise ValueError(f"Cannot migrate {old} to {new} without a conflict. Both paths left intact.")
        if previous == ".mbg" and not any(
            (old / marker).is_file() for marker in ("activate.sh", "docker/bin/mbg")
        ):
            raise ValueError(f"Unrecognized installation directory: {old}")
        moves.append((old, new))
    return moves


def migrate(home, venv, *, apply=False):
    moves = migration_plan(home, venv)
    for old, new in moves:
        print(f"{old} -> {new} (keep compatibility link)")
        if apply:
            old.rename(new)
            try:
                old.symlink_to(new.name, target_is_directory=True)
            except OSError:
                new.rename(old)
                raise
    return len(moves)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="perform the moves (default is preview)")
    args = parser.parse_args()
    venv = Path(
        os.environ.get("MG_VENV")
        or os.environ.get("MBG_VENV")
        or Path(__file__).resolve().parents[1] / ".venv"
    )
    try:
        count = migrate(Path.home(), venv, apply=args.apply)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not count:
        print("No directories to migrate.")
    elif not args.apply:
        print("Preview only. Use --apply to migrate.")


if __name__ == "__main__":
    main()
