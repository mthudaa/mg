"""Replayable slot edits. Rebuild constraints from the current circuit on every call."""

from __future__ import annotations

from mg.compat import schema_id
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import math

from .planning import validate_plan


def _names(values, names, field):
    if not isinstance(values, list) or not all(isinstance(n, str) and n in names for n in values):
        raise ValueError(f"{field} must list known device names")
    return set(values)


def _delta(value, grid):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("coordinates must be finite numbers in um")
    if abs(value) > 1e6 or abs(value - round(value / grid) * grid) > 1e-8:
        raise ValueError(f"displacements must be multiples of {grid} um within the layout range")
    return round(value, 8)


def edit_slots(model, previous, edits):
    """Apply one atomic unlock/move/lock transaction without mutating the input."""
    base = model["placements"]
    grid = model["grid_um"]
    positions = deepcopy(base)
    locks = set()
    if previous is not None:
        offsets = previous["offsets"]
        if not isinstance(offsets, dict) or set(offsets) != set(base):
            raise ValueError("saved placement must contain every device exactly once")
        for name, xy in offsets.items():
            if not isinstance(xy, list) or len(xy) != 2:
                raise ValueError("saved offsets must be [dx, dy] in um")
            for axis, value in zip(("x", "y"), xy):
                positions[name][axis] += _delta(value, grid)
        validate_plan(model, positions)
        locks = _names(previous["locked"], base, "locked")
    if not isinstance(edits, dict) or set(edits) - {"move", "lock", "unlock"}:
        raise ValueError("edits accepts only move, lock and unlock")
    unlock = _names(edits.get("unlock", []), base, "unlock")
    lock = _names(edits.get("lock", []), base, "lock")
    if unlock & set(model["fixed"]):
        raise ValueError("fixed hints cannot be unlocked by an edit")
    locks -= unlock
    moves = edits.get("move", {})
    if not isinstance(moves, dict) or set(moves) - set(base):
        raise ValueError("move must map known devices to coordinates")
    units = {n: tuple(g) for g in model["groups"] for n in g}
    shifts = {}
    for name, change in moves.items():
        group = units[name]
        if locks.intersection(group):
            raise ValueError(f"unlock {sorted(locks.intersection(group))} before moving {name}")
        if (
            not isinstance(change, dict)
            or not change
            or not (set(change) <= {"x", "y"} or set(change) <= {"dx", "dy"})
        ):
            raise ValueError("move needs x/y or dx/dy in um, without mixing the two")
        shift = []
        for axis in ("x", "y"):
            v = change.get(axis, change.get("d" + axis, 0))
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError("move requires numeric coordinates")
            shift.append(_delta(v - positions[name][axis] if axis in change else v, grid))
        if shifts.setdefault(group, shift) != shift:
            raise ValueError(f"conflicting shifts would split rigid group {group}")
    for group, (dx, dy) in shifts.items():
        for n in group:
            positions[n]["x"] += dx
            positions[n]["y"] += dy
    validate_plan(model, positions)
    offsets = {n: [round(p[a] - base[n][a], 8) for a in ("x", "y")] for n, p in positions.items()}
    return positions, offsets, sorted(locks | lock)


def apply_edit(ctx, cfg, model, placements):
    from mg import row_packing
    from mg.placement_engine import HintError

    # Fingerprint the physical and electrical baseline, never trust groups,
    # device dimensions or connectivity from a saved file.
    hints = {k: v for k, v in cfg.hints.items() if k != "interactive"}
    binding = [
        ctx.name,
        cfg.profile.name,
        getattr(cfg, "isolation_mode", None),
        {
            n: [d.model, d.terminals, d.width, d.length, d.fingers, d.multipliers, d.params]
            for n, d in ctx.devices.items()
        },
        hints,
        {k: model[k] for k in ("placements", "sizes", "groups", "symmetric", "grid_um")},
    ]
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, default=str).encode()).hexdigest()
    saved = cfg.hints.get("interactive")
    if "interactive" in cfg.hints and (
        not isinstance(saved, dict)
        or set(saved) - {"row_packing"} != {"schema", "baseline", "offsets", "locked"}
        or schema_id(saved.get("schema")) != "mg.placement/1"
        or saved.get("baseline") != digest
    ):
        raise HintError("HINT_EDIT_STALE", "different circuit, PDK, isolation or floorplan", "interactive")
    try:
        plan, offsets, locked = edit_slots(model, saved, getattr(cfg, "interactive_edits", {}))
    except (ValueError, OverflowError) as exc:
        raise HintError("HINT_EDIT_INVALID", str(exc), "interactive") from exc
    model["placements"] = plan
    model["fixed"] = sorted(set(model["fixed"]) | set(locked))
    ctx.metrics["interactive"] = {
        "schema": "mg.placement/1",
        "baseline": digest,
        "locked": locked,
        "offsets": offsets,
    }
    if row_packing.replaced(ctx):
        # The offsets start from these rows, so a replay must build them again.
        ctx.metrics["interactive"]["row_packing"] = row_packing.merges(ctx)
    return {n: replace(p, x=plan[n]["x"], y=plan[n]["y"]) for n, p in placements.items()}


def selected_hints(hints, baseline, best):
    """Rebase an optimizer selection onto the original pre-edit slot positions."""
    result = deepcopy(hints)
    offsets = result["interactive"]["offsets"]
    for name, pos in best.items():
        offsets[name] = [
            round(delta + pos[a] - baseline[name][a], 8) for a, delta in zip(("x", "y"), offsets[name])
        ]
    return result
