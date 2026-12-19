"""Per-terminal pin-access report, from placement geometry (no routing).

For every device terminal, ``pin_access(ctx)`` returns

    {dev, term, net, status, access_points, blockers}

``status``:

* ``ok``         at least one access point is usable and lies on a routing layer
* ``lower_only`` every usable access point lies on a device-connection / local
                 layer that is not a general routing layer (the router has to
                 escape upward by via)
* ``blocked``    no usable access point

An access point is *usable* unless its metal footprint (``PinAccessPoint
.footprint``) lies inside another device's bounding box or inside a reserved
zone owned by another device or by a guard ring / power structure.  There is no
router probe API cheap enough to run at plan time, so this is derived from
geometry: it finds terminals that placement itself has buried or removed, not
terminals the maze router would later fail on (those are ``ROUTE_*`` issues
after ``layout.generate``).  ``blockers`` lists the covering device names and
``zone:<kind>:<owner>`` entries.  Body terminals with no access point are the
device's own tie (drawn inside the cell) and are not reported.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

_BODY = ("b", "body", "bulk")
DEFAULT_ROUTING_LAYERS = ("met2", "met3", "met4", "met5")


def routing_layers_for(profile=None, router_config=None) -> List[str]:
    if router_config is not None and getattr(router_config, "routing_layers", None):
        return list(router_config.routing_layers)
    if profile is not None:
        try:
            lay = profile.routing_policy.get("routing_layers")
            if lay:
                return list(lay)
        except Exception:
            pass
    return list(DEFAULT_ROUTING_LAYERS)


def _inside(box, x: float, y: float, tol: float = 1e-6) -> bool:
    return (box.xmin - tol <= x <= box.xmax + tol) and (box.ymin - tol <= y <= box.ymax + tol)


def _covering(ctx, dev: str, ap, min_width: float) -> List[str]:
    """Foreign things that cover this access point."""
    fp = ap.footprint(min_width)
    cx, cy = (fp.xmin + fp.xmax) / 2.0, (fp.ymin + fp.ymax) / 2.0
    out: List[str] = []
    own_ref = ctx.references.get(dev) if getattr(ctx, "references", None) else None
    own_bb = ctx.device_bboxes.get(dev)
    for name, bb in ctx.device_bboxes.items():
        if name == dev or not _inside(bb, cx, cy):
            continue
        # members of one matched array share a component and a box: not foreign
        if own_ref is not None and ctx.references.get(name) is own_ref:
            continue
        if own_bb is not None and (bb.xmin, bb.ymin, bb.xmax, bb.ymax) == (
            own_bb.xmin,
            own_bb.ymin,
            own_bb.xmax,
            own_bb.ymax,
        ):
            continue
        out.append(name)
    for z in ctx.reserved_zones:
        if z.owner and z.owner != dev and _inside(z.bbox, cx, cy) and z.kind in ("guardring", "power", "dnw"):
            out.append(f"zone:{z.kind}:{z.owner}")
    return out


def pin_access(ctx, routing_layers: Optional[Sequence[str]] = None, profile=None) -> List[Dict[str, Any]]:
    rl = list(routing_layers or routing_layers_for(profile or getattr(ctx, "profile", None)))
    try:
        mw = float(ctx.rules.min_width(rl[0]))
    except Exception:
        mw = 0.1
    by_term: Dict[tuple, list] = {}
    for aps in ctx.net_to_access.values():
        for ap in aps:
            by_term.setdefault((ap.instance, ap.terminal), []).append(ap)
    rows: List[Dict[str, Any]] = []
    for dname, dev in ctx.devices.items():
        for term, net in dev.terminals.items():
            aps = by_term.get((dname, term), [])
            if not aps and term.lower() in _BODY:
                continue
            blockers: List[str] = []
            usable = []
            for ap in aps:
                cov = _covering(ctx, dname, ap, mw)
                if cov:
                    blockers.extend(c for c in cov if c not in blockers)
                else:
                    usable.append(ap)
            if not usable:
                status = "blocked"
                if not aps:
                    own = ctx.device_bboxes.get(dname)
                    if own is not None:
                        for n, bb in ctx.device_bboxes.items():
                            if (
                                n != dname
                                and bb.xmin < own.xmax
                                and bb.xmax > own.xmin
                                and bb.ymin < own.ymax
                                and bb.ymax > own.ymin
                                and n not in blockers
                            ):
                                blockers.append(n)
            elif any(ap.layer in rl for ap in usable):
                status = "ok"
            else:
                status = "lower_only"
            rows.append(
                {
                    "dev": dname,
                    "term": term,
                    "net": net,
                    "status": status,
                    "access_points": len(usable),
                    "blockers": blockers,
                }
            )
    return rows


def summary(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    out = {"ok": 0, "lower_only": 0, "blocked": 0}
    for r in rows:
        out[r["status"]] += 1
    out["terminals"] = len(rows)
    return out


_HINT_KEYS = ("fixed", "rows", "order", "orient", "array", "align", "row_pattern", "wrap")


def hint_ref(hints: Dict[str, Any], dev: str) -> Optional[str]:
    """The hints entry that placed ``dev`` (``fixed.XM3``, ``rows.XM3``, ...), or None."""
    h = hints or {}
    for key in ("fixed", "rows", "orient"):
        v = h.get(key)
        if isinstance(v, dict) and dev in v:
            return f"{key}.{dev}"
    for key in ("array", "align", "row_pattern"):
        v = h.get(key)
        if isinstance(v, list):
            for i, e in enumerate(v):
                if isinstance(e, dict):
                    devs = e.get("devices") or []
                    if dev in devs or dev in (e.get("pattern") or []) or e.get("ref") == dev:
                        return f"{key}[{i}]"
    order = h.get("order")
    if isinstance(order, dict):
        for row, devs in order.items():
            if dev in (devs or []):
                return f"order.{row}"
    return None
