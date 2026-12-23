"""Routing and power intent from a hints file: the ``nets`` and ``power`` sections.

``nets``  per-net routing rules (width, via_cuts, layers, priority, spacing,
          waypoints). Applied by :class:`mg.router.GridRouter`.
``power`` supply geometry (rail_width, margin, drop_pitch, layer, ring).
          Applied by :func:`mg.power.add_power_rails`.

Both validators are structure-only (no netlist, no PDK object), so they can
run when a :class:`mg.router.RouterConfig` is built. Checks that need the
netlist (unknown net) or the grid (waypoint legality) run later, with the
design context, and raise the same :class:`mg.placement_engine.HintError`
codes with a ``ref`` into the hints file.

No micrometre number is hard-coded here: widths are clamped to the layer
minimum by the router from the PDK rules, via cut arrays are laid out from
the PDK's cut size/spacing/enclosure.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

NET_RULE_KEYS = ("width", "via_cuts", "layers", "priority", "spacing", "waypoints", "lock_path")
#: Sub-keys of the ``nets`` section that are not net names: a net literally
#: called ``diff_pairs`` or ``shield`` cannot take per-net rules.
RESERVED_NET_KEYS = ("diff_pairs", "shield")
DIFF_PAIR_KEYS = ("p", "n", "axis")
SHIELD_KEYS = ("net", "with", "width", "gap", "layers")
POWER_KEYS = ("rail_width", "margin", "drop_pitch", "layer", "ring")
RING_KEYS = ("sides", "width", "layer")


def _err(code: str, msg: str, ref: str):
    from mg.placement_engine import HintError

    return HintError(code, msg, ref)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _metal(value, ref: str, code: str) -> str:
    from mg.routing_policy import metal

    try:
        return metal(value)
    except ValueError as e:
        raise _err(code, f"{ref}: {e}", ref)


def validate_net_rules(raw, routing_layers: Optional[Sequence[str]] = None) -> Dict[str, dict]:
    """Normalise the ``nets`` hint section. Raises ``HintError``
    (``HINT_NET_RULE_INVALID``) with ``ref`` ``nets.<NET>.<field>``."""
    C = "HINT_NET_RULE_INVALID"
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _err(C, "'nets' must be an object {net name: rules}", "nets")
    out: Dict[str, dict] = {}
    if any(k in raw for k in RESERVED_NET_KEYS):
        validate_diff_pairs(raw.get("diff_pairs"))
        validate_shields(raw.get("shield"), routing_layers)
    for net, rule in raw.items():
        base = f"nets.{net}"
        if net in RESERVED_NET_KEYS:
            expect = "a list of {p, n, axis}" if net == "diff_pairs" else "a list of {net, with, ...}"
            if not isinstance(rule, list):
                raise _err(C, f"'nets.{net}' is reserved (not a net name) and must be {expect}", base)
            continue
        if not isinstance(net, str) or not net:
            raise _err(C, "net names must be non-empty strings", "nets")
        if not isinstance(rule, dict):
            raise _err(C, f"{base} must be an object of routing rules", base)
        if not rule:
            continue  # an empty rule set is a no-op
        bad = sorted(str(k) for k in rule if k not in NET_RULE_KEYS)
        if bad:
            raise _err(C, f"unknown net rule(s) {bad}; allowed: {list(NET_RULE_KEYS)}", f"{base}.{bad[0]}")
        n: dict = {}
        if "width" in rule:
            w = rule["width"]
            if not (_num(w) and w > 0):
                raise _err(C, "width must be a positive number of micrometres", f"{base}.width")
            n["width"] = float(w)
        if "via_cuts" in rule:
            c = rule["via_cuts"]
            if not (isinstance(c, int) and not isinstance(c, bool) and 1 <= c <= 64):
                raise _err(C, "via_cuts must be an integer from 1 to 64", f"{base}.via_cuts")
            n["via_cuts"] = c
        if "layers" in rule:
            ly = rule["layers"]
            if not (isinstance(ly, (list, tuple)) and ly and all(isinstance(x, str) for x in ly)):
                raise _err(C, "layers must be a non-empty list of metal names", f"{base}.layers")
            names = [_metal(x, f"{base}.layers[{i}]", C) for i, x in enumerate(ly)]
            if routing_layers is not None:
                for i, x in enumerate(names):
                    if x not in routing_layers:
                        raise _err(
                            C,
                            f"layer {x} is not one of the router's routing_layers {list(routing_layers)}",
                            f"{base}.layers[{i}]",
                        )
            n["layers"] = sorted(set(names), key=lambda s: int(s[3:]))
        if "priority" in rule:
            p = rule["priority"]
            if not _num(p):
                raise _err(C, "priority must be a number", f"{base}.priority")
            n["priority"] = float(p)
        if "spacing" in rule:
            s = rule["spacing"]
            if not (_num(s) and s >= 0):
                raise _err(C, "spacing must be a number of micrometres >= 0", f"{base}.spacing")
            n["spacing"] = float(s)
        if "waypoints" in rule:
            wps = rule["waypoints"]
            if not (isinstance(wps, (list, tuple)) and wps):
                raise _err(
                    C, "waypoints must be a non-empty list of [x, y] or [x, y, layer]", f"{base}.waypoints"
                )
            norm: List[Tuple[float, float, Optional[str]]] = []
            for i, wp in enumerate(wps):
                ref = f"{base}.waypoints[{i}]"
                if not (isinstance(wp, (list, tuple)) and len(wp) in (2, 3) and _num(wp[0]) and _num(wp[1])):
                    raise _err(C, "a waypoint is [x, y] or [x, y, layer] in micrometres", ref)
                lay = None
                if len(wp) == 3:
                    if not isinstance(wp[2], str):
                        raise _err(C, "the waypoint layer must be a metal name", ref)
                    lay = _metal(wp[2], ref, C)
                    if routing_layers is not None and lay not in routing_layers:
                        raise _err(
                            C,
                            f"layer {lay} is not one of the router's routing_layers {list(routing_layers)}",
                            ref,
                        )
                norm.append((float(wp[0]), float(wp[1]), lay))
            n["waypoints"] = norm
        if "lock_path" in rule:
            ref = f"{base}.lock_path"
            if type(rule["lock_path"]) is not bool:
                raise _err(C, "lock_path must be boolean", ref)
            if rule["lock_path"]:
                points = n.get("waypoints", [])
                if len(points) < 2 or any(p[2] is None for p in points):
                    raise _err(C, "lock_path requires at least two vertices with explicit layers", ref)
                for i, (a, b) in enumerate(zip(points, points[1:]), 1):
                    if sum(x != y for x, y in zip(a, b)) != 1:
                        raise _err(C, "Change only one coordinate or the layer", f"{base}.waypoints[{i}]")
                n["lock_path"] = True
        out[net] = n
    return out


def split_nets(raw):
    """``(net rules, diff_pairs, shield)`` of a raw ``nets`` section."""
    if not isinstance(raw, dict):
        return raw, None, None
    rules = {k: v for k, v in raw.items() if k not in RESERVED_NET_KEYS}
    return rules, raw.get("diff_pairs"), raw.get("shield")


def validate_diff_pairs(raw) -> List[dict]:
    """Normalise ``nets.diff_pairs``: ``[{"p", "n", "axis": "auto" | {"x": um}}]``.
    Raises ``HINT_DIFF_PAIR_INVALID`` with ``ref`` ``nets.diff_pairs[i].<field>``."""
    C = "HINT_DIFF_PAIR_INVALID"
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _err(C, "'nets.diff_pairs' must be a list of {p, n, axis}", "nets.diff_pairs")
    out: List[dict] = []
    seen: Dict[str, int] = {}
    for i, e in enumerate(raw):
        base = f"nets.diff_pairs[{i}]"
        if not isinstance(e, dict):
            raise _err(C, "a differential pair is an object {p, n, axis}", base)
        bad = sorted(str(k) for k in e if k not in DIFF_PAIR_KEYS)
        if bad:
            raise _err(
                C, f"unknown diff_pairs key(s) {bad}; allowed: {list(DIFF_PAIR_KEYS)}", f"{base}.{bad[0]}"
            )
        for k in ("p", "n"):
            if not (isinstance(e.get(k), str) and e[k]):
                raise _err(C, f"'{k}' must be a net name", f"{base}.{k}")
        if e["p"] == e["n"]:
            raise _err(C, f"p and n must be different nets (both '{e['p']}')", f"{base}.n")
        for k in ("p", "n"):
            if e[k] in seen:
                raise _err(
                    C,
                    f"net '{e[k]}' is already in nets.diff_pairs[{seen[e[k]]}]; "
                    f"a net belongs to at most one pair",
                    f"{base}.{k}",
                )
            seen[e[k]] = i
        axis = e.get("axis", "auto")
        if axis == "auto":
            ax = "auto"
        elif isinstance(axis, dict) and set(axis) == {"x"} and _num(axis["x"]):
            ax = float(axis["x"])
        else:
            raise _err(C, "axis must be \"auto\" or {\"x\": micrometres}", f"{base}.axis")
        out.append({"p": e["p"], "n": e["n"], "axis": ax})
    return out


def validate_shields(raw, routing_layers: Optional[Sequence[str]] = None) -> List[dict]:
    """Normalise ``nets.shield``: ``[{"net", "with", "width"?, "gap"?, "layers"?}]``.
    Raises ``HINT_SHIELD_INVALID`` with ``ref`` ``nets.shield[i].<field>``."""
    C = "HINT_SHIELD_INVALID"
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _err(C, "'nets.shield' must be a list of {net, with, width, gap, layers}", "nets.shield")
    out: List[dict] = []
    seen: Dict[str, int] = {}
    for i, e in enumerate(raw):
        base = f"nets.shield[{i}]"
        if not isinstance(e, dict):
            raise _err(C, "a shield is an object {net, with, width, gap, layers}", base)
        bad = sorted(str(k) for k in e if k not in SHIELD_KEYS)
        if bad:
            raise _err(C, f"unknown shield key(s) {bad}; allowed: {list(SHIELD_KEYS)}", f"{base}.{bad[0]}")
        for k in ("net", "with"):
            if not (isinstance(e.get(k), str) and e[k]):
                raise _err(C, f"'{k}' must be a net name", f"{base}.{k}")
        if e["net"] == e["with"]:
            raise _err(C, f"a net cannot shield itself ('{e['net']}')", f"{base}.with")
        if e["net"] in seen:
            raise _err(
                C, f"net '{e['net']}' already has a shield in nets.shield[{seen[e['net']]}]", f"{base}.net"
            )
        seen[e["net"]] = i
        n: dict = {"net": e["net"], "with": e["with"]}
        for k in ("width", "gap"):
            if k in e:
                if not (_num(e[k]) and e[k] > 0):
                    raise _err(C, f"{k} must be a positive number of micrometres", f"{base}.{k}")
                n[k] = float(e[k])
        if "layers" in e:
            ly = e["layers"]
            if not (isinstance(ly, (list, tuple)) and ly and all(isinstance(x, str) for x in ly)):
                raise _err(C, "layers must be a non-empty list of metal names", f"{base}.layers")
            names = [_metal(x, f"{base}.layers[{j}]", C) for j, x in enumerate(ly)]
            if routing_layers is not None:
                for j, x in enumerate(names):
                    if x not in routing_layers:
                        raise _err(
                            C,
                            f"layer {x} is not one of the router's routing_layers {list(routing_layers)}",
                            f"{base}.layers[{j}]",
                        )
            n["layers"] = sorted(set(names), key=lambda s: int(s[3:]))
        out.append(n)
    return out


def check_pairs_exist(diff_pairs, shields, ctx) -> None:
    """Netlist-dependent checks of ``diff_pairs`` / ``shield``: the nets exist,
    differential nets are not supplies, a shield's ``with`` is a supply."""
    known = set(ctx.nets)
    C = "HINT_DIFF_PAIR_INVALID"
    for i, e in enumerate(diff_pairs or []):
        for k in ("p", "n"):
            if e[k] not in known:
                raise _err(
                    C,
                    f"net '{e[k]}' is not in the netlist (nets: {sorted(known)})",
                    f"nets.diff_pairs[{i}].{k}",
                )
            if ctx.is_power_or_ground(e[k]):
                raise _err(
                    C,
                    f"net '{e[k]}' is a supply; a differential pair is two signal nets",
                    f"nets.diff_pairs[{i}].{k}",
                )
    C = "HINT_SHIELD_INVALID"
    for i, e in enumerate(shields or []):
        for k in ("net", "with"):
            if e[k] not in known:
                raise _err(
                    C, f"net '{e[k]}' is not in the netlist (nets: {sorted(known)})", f"nets.shield[{i}].{k}"
                )
        if not ctx.is_power_or_ground(e["with"]):
            raise _err(
                C,
                f"'with' must be a ground or power net; '{e['with']}' is a signal net",
                f"nets.shield[{i}].with",
            )


def check_nets_exist(rules: Dict[str, dict], net_names) -> None:
    """``HINT_NET_UNKNOWN`` for a rule naming a net the netlist lacks."""
    known = set(net_names)
    for net in rules:
        if net not in known:
            raise _err(
                "HINT_NET_UNKNOWN",
                f"net '{net}' is not in the netlist (nets: {sorted(known)})",
                f"nets.{net}",
            )


def validate_power(raw) -> Optional[dict]:
    """Normalise the ``power`` hint section. Raises ``HINT_POWER_INVALID``."""
    C = "HINT_POWER_INVALID"
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _err(C, "'power' must be an object", "power")
    if not raw:
        return None  # empty = defaults
    bad = sorted(str(k) for k in raw if k not in POWER_KEYS)
    if bad:
        raise _err(C, f"unknown power key(s) {bad}; allowed: {list(POWER_KEYS)}", f"power.{bad[0]}")
    out: dict = {}
    for key in ("rail_width", "margin", "drop_pitch"):
        if key in raw:
            v = raw[key]
            ok = _num(v) and (v >= 0 if key == "margin" else v > 0)
            if not ok:
                raise _err(
                    C,
                    f"{key} must be a {'number >= 0' if key == 'margin' else 'positive number'} (um)",
                    f"power.{key}",
                )
            out[key] = float(v)
    if "layer" in raw:
        if not isinstance(raw["layer"], str):
            raise _err(C, "layer must be a metal name", "power.layer")
        out["layer"] = _metal(raw["layer"], "power.layer", C)
    if "ring" in raw:
        ring = raw["ring"]
        if not isinstance(ring, dict):
            raise _err(C, "ring must be an object {sides, width, layer}", "power.ring")
        badr = sorted(str(k) for k in ring if k not in RING_KEYS)
        if badr:
            raise _err(C, f"unknown ring key(s) {badr}; allowed: {list(RING_KEYS)}", f"power.ring.{badr[0]}")
        r: dict = {}
        sides = ring.get("sides", 4)
        if isinstance(sides, bool) or sides not in (2, 4):
            raise _err(C, "ring.sides must be 2 (edge bus) or 4 (closed ring)", "power.ring.sides")
        r["sides"] = int(sides)
        if "width" in ring:
            if not (_num(ring["width"]) and ring["width"] > 0):
                raise _err(C, "ring.width must be a positive number (um)", "power.ring.width")
            r["width"] = float(ring["width"])
        if "layer" in ring:
            if not isinstance(ring["layer"], str):
                raise _err(C, "ring.layer must be a metal name", "power.ring.layer")
            r["layer"] = _metal(ring["layer"], "power.ring.layer", C)
        out["ring"] = r
    return out
