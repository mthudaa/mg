"""Layout-quality metrics: how well a floorplan uses its area, and whether it
degenerated into a strip.  Read-only; WARNINGS only, never a verdict.

    active_density = (sum of device active area) / (design bbox area)
    area_ratio     = (design bbox area) / (sum of device bbox areas)
    aspect_ratio   = max(w, h) / min(w, h) of the core bbox
    row_count      = number of device rows

Active area per device (``basis: "active"``): the union area of the device's
generated component polygons on the PDK's ``active_layers`` (GF180 COMP, which
includes the body taps; sky130 diff + tap).  A resistor counts its poly body
(``body_layers.res``), a BJT its diffusion; a device whose generated component
has no polygons on those layers (MIM caps) counts its bbox, and the basis is
then ``"mixed"`` (``"bbox"`` when no device had layer access).  A matched array
shares one component, so it is counted once.

Thresholds live in the PDK profile (``layout_quality`` object, read through
``mg.pdk_profile``); the constants below are the fallback only.

``compute`` takes a DesignContext or a ``layout_view.snapshot`` dict.  A
snapshot carries the per-device active areas under ``quality.active_by_device``
when they were computed with the context, otherwise bbox areas are used.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

DEFAULTS = {"strip_aspect": 4.0, "strip_min_devices": 4, "min_active_density": 0.01}


def thresholds(profile=None) -> Dict[str, Any]:
    out = dict(DEFAULTS)
    cfg = {}
    if profile is not None:
        try:
            cfg = profile.layout_quality
        except Exception:
            cfg = {}
    for k in DEFAULTS:
        if k in cfg:
            out[k] = cfg[k]
    return out


def _layers(profile, key: str, sub: Optional[str] = None) -> List[Tuple[int, int]]:
    try:
        raw = profile.layout_quality.get(key) or ([] if sub else [])
    except Exception:
        raw = []
    if sub is not None:
        raw = (raw or {}).get(sub, []) if isinstance(raw, dict) else []
    return [tuple(x) for x in raw]


def _union_area(polys) -> float:
    import gdstk

    shapes = [gdstk.Polygon([tuple(p) for p in pts]) for pts in polys]
    shapes = [s for s in shapes if s.area() > 0]
    if not shapes:
        return 0.0
    return float(sum(p.area() for p in gdstk.boolean(shapes, [], "or", precision=1e-4)))


def active_areas(ctx, profile=None) -> Dict[str, Any]:
    """Per-device active area from the generated components.

    Returns ``{"by_device": {dev: um2}, "basis": "active"|"mixed"|"bbox"}``.
    """
    profile = profile or getattr(ctx, "profile", None)
    refs = getattr(ctx, "references", {}) or {}
    groups: Dict[int, Dict[str, Any]] = {}
    for name in ctx.devices:
        ref = refs.get(name)
        key = id(ref) if ref is not None else -hash(name)
        groups.setdefault(key, {"ref": ref, "devs": []})["devs"].append(name)
    by_dev: Dict[str, float] = {}
    n_active = n_total = 0
    for g in groups.values():
        ref, devs = g["ref"], g["devs"]
        kind = ctx.devices[devs[0]].kind
        layers = (
            _layers(profile, "body_layers", "res")
            if kind == "res"
            else _layers(profile, "body_layers", "bjt")
            if kind == "bjt"
            else _layers(profile, "active_layers")
        )
        area = 0.0
        if ref is not None and layers:
            try:
                polys = ref.get_polygons(by_spec=True)
                pts = [p for spec in layers for p in polys.get((int(spec[0]), int(spec[1])), [])]
                area = _union_area(pts)
            except Exception:
                area = 0.0
        n_total += len(devs)
        if area > 0:
            n_active += len(devs)
            for d in devs:
                by_dev[d] = area / len(devs)
        else:
            for d in devs:
                bb = ctx.device_bboxes.get(d)
                by_dev[d] = bb.area if bb is not None else 0.0
    basis = "active" if n_total and n_active == n_total else "mixed" if n_active else "bbox"
    return {"by_device": {k: round(v, 4) for k, v in by_dev.items()}, "basis": basis}


def _from_context(ctx) -> Dict[str, Any]:
    devs = {}
    for n, bb in ctx.device_bboxes.items():
        devs[n] = {"w": bb.width, "h": bb.height}
    rows = {str(p.row) for p in ctx.placements.values()}
    bb = ctx.design_bbox()
    # core = devices + islands + guard rings + routed metal, without a macro
    # frame (rings/pins margin): the extent the circuit itself occupies
    xs0, ys0, xs1, ys1 = [], [], [], []
    for b in ctx.placed_boxes():
        xs0.append(b.xmin)
        ys0.append(b.ymin)
        xs1.append(b.xmax)
        ys1.append(b.ymax)
    for sg in getattr(ctx, "segments", []) or []:
        hw = getattr(sg, "width", 0.0) / 2.0
        xs0.append(min(sg.x1, sg.x2) - hw)
        xs1.append(max(sg.x1, sg.x2) + hw)
        ys0.append(min(sg.y1, sg.y2) - hw)
        ys1.append(max(sg.y1, sg.y2) + hw)
    core = [min(xs0), min(ys0), max(xs1), max(ys1)] if xs0 else [bb.xmin, bb.ymin, bb.xmax, bb.ymax]
    return {
        "bbox": [bb.xmin, bb.ymin, bb.xmax, bb.ymax],
        "core_bbox": core,
        "devices": devs,
        "rows": {r: [] for r in rows},
    }


def compute(src, profile=None, active: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Quality metrics of a DesignContext or a snapshot dict (see module doc)."""
    if isinstance(src, dict):
        snap = src
    else:
        snap = _from_context(src)
        profile = profile or getattr(src, "profile", None)
        if active is None:
            try:
                active = active_areas(src, profile)
            except Exception:
                active = None
    if active is None and isinstance(snap.get("quality"), dict):
        a = snap["quality"].get("active_by_device")
        if a:
            active = {"by_device": a, "basis": snap["quality"].get("basis", "active")}
    th = thresholds(profile)
    devs = {n: d for n, d in snap.get("devices", {}).items() if "w" in d and "h" in d}
    x0, y0, x1, y1 = snap["bbox"]
    w, h = max(0.0, x1 - x0), max(0.0, y1 - y0)
    design_area = w * h
    dev_area = sum(d["w"] * d["h"] for d in devs.values())
    if active and active.get("by_device"):
        act = sum(active["by_device"].get(n, d["w"] * d["h"]) for n, d in devs.items())
        basis = active.get("basis", "active")
    else:
        act, basis = dev_area, "bbox"
    cx0, cy0, cx1, cy1 = snap.get("core_bbox") or snap["bbox"]
    cw, ch = max(0.0, cx1 - cx0), max(0.0, cy1 - cy0)
    lo = min(cw, ch)
    aspect = (max(cw, ch) / lo) if lo > 0 else float("inf")
    rows = len(snap.get("rows") or {})
    n_dev = len(snap.get("devices") or {})
    density = act / design_area if design_area > 0 else 0.0
    q = {
        "active_density": round(density, 4),
        "active_density_basis": basis,
        "area_ratio": round(design_area / dev_area, 4) if dev_area > 0 else None,
        "aspect_ratio": round(aspect, 3) if aspect != float("inf") else None,
        "row_count": rows,
        "thresholds": th,
    }
    q["strip"] = bool(rows == 1 and n_dev >= th["strip_min_devices"] and (aspect > th["strip_aspect"]))
    q["low_density"] = bool(design_area > 0 and density < th["min_active_density"])
    if active and active.get("by_device"):
        q["active_by_device"] = active["by_device"]
    return q


def warnings(q: Dict[str, Any]) -> List[Dict[str, str]]:
    out = []
    if q.get("strip"):
        out.append(
            {
                "code": "LAYOUT_STRIP",
                "message": (
                    f"single-row floorplan, aspect ratio {q.get('aspect_ratio')} "
                    f"(> {q['thresholds']['strip_aspect']}) with devices in one row"
                ),
                "hint": "split into two rows with hints rows/order or wrap, or an array for matched devices",
            }
        )
    if q.get("low_density"):
        out.append(
            {
                "code": "LOW_DENSITY",
                "message": (
                    f"active density {q.get('active_density')} is below "
                    f"{q['thresholds']['min_active_density']} (basis {q.get('active_density_basis')})"
                ),
                "hint": "the floorplan is mostly empty or routing channel; tighten rows/gaps or check guard/align gaps",
            }
        )
    return out


def penalty(q: Dict[str, Any]) -> float:
    """Nonnegative ranking penalty for ``layout.optimize quality_weight``:
    relative density shortfall plus 1 for a strip.  0 for a healthy layout."""
    th = q.get("thresholds") or DEFAULTS
    lo = th["min_active_density"] or 1e-9
    short = max(0.0, (lo - (q.get("active_density") or 0.0)) / lo)
    return short + (1.0 if q.get("strip") else 0.0)


def add_to_result(r, q: Dict[str, Any]) -> None:
    """Attach the metrics (compact) and warnings to an envelope Result."""
    r.metrics["layout_quality"] = {k: v for k, v in q.items() if k != "active_by_device"}
    for w in warnings(q):
        r.issue(w["code"], w["message"], severity="warning", hint=w["hint"])
