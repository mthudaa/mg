"""Constraint report: did the written GDS honour the declared intent?  Read-only.

Inputs: the GDS, the ``layout.json`` snapshot and the hints that were used.

* symmetry   For each declared pair (``hints.symmetry.pairs``) and each pair the
             placer extracted (``snapshot["symmetry"]["pairs"]``): the mirror
             error ``|(cx_a + cx_b)/2 - axis|`` and ``|cy_a - cy_b|`` from the
             snapshot device boxes, and the number of device-layer polygons the
             GDS holds inside each device box.  ``axis`` is
             ``snapshot["symmetry_axis_um"]`` when present, else the mean
             midpoint of all pairs (the router's convention).  A pair is met
             when both errors are within one grid pitch and both boxes hold
             polygons.
* guards     For each ``hints.guard`` entry: the ring's outer box (the
             devices' union box grown by the placer's margin + tap width, see
             ``guard_report``) must be tapped on all four sides, i.e. tap-layer
             polygons cover at least ``COVER_MIN`` of a band along each side.
* diff pairs ``metrics.diff_pairs`` mismatch is copied through when given.

Warnings only: an unmet declared constraint is CONSTRAINT_UNMET, never a
verdict.  Layer sets come from the PDK profile (``layout_quality``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

COVER_MIN = 0.9
DEFAULT_GRID_UM = 0.5  # fallback when the caller has no router pitch
BAND_UM = 0.3


def _polys_by_layer(gds_path: str, layers: List[Tuple[int, int]]):
    import gdstk

    lib = gdstk.read_gds(str(gds_path))
    tops = lib.top_level()
    top = tops[0] if tops else lib.cells[0]
    want = set(layers)
    return [p for p in top.get_polygons(depth=None) if (p.layer, p.datatype) in want]


def _bbox_of(polys):
    return [p.bounding_box() for p in polys]


def _count_inside(boxes, dev) -> int:
    x0, y0, x1, y1 = dev["x"], dev["y"], dev["x"] + dev["w"], dev["y"] + dev["h"]
    n = 0
    for a, b in boxes:
        cx, cy = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0
        if x0 <= cx <= x1 and y0 <= cy <= y1:
            n += 1
    return n


def _center(d) -> Tuple[float, float]:
    return d["x"] + d["w"] / 2.0, d["y"] + d["h"] / 2.0


def _declared(hints) -> Tuple[List[List[str]], List[str]]:
    sym = (hints or {}).get("symmetry") or {}
    return [list(p) for p in sym.get("pairs", [])], list(sym.get("self", []))


def symmetry_report(snap, hints, boxes, grid_um: float) -> List[Dict[str, Any]]:
    devs = snap.get("devices", {})
    decl, _ = _declared(hints)
    auto = [list(p) for p in (snap.get("symmetry") or {}).get("pairs", [])]
    pairs: List[Tuple[List[str], str]] = [(p, "declared") for p in decl]
    seen = {tuple(sorted(p)) for p in decl}
    for p in auto:
        if tuple(sorted(p)) not in seen:
            pairs.append((p, "auto"))
    # Pairs placed side by side have an axis each, given relative to one origin.
    own = (snap.get("symmetry") or {}).get("axes") or {}
    mids = []
    for (a, b), _src in pairs:
        if a in devs and b in devs and "x" in devs[a] and "x" in devs[b]:
            mids.append((_center(devs[a])[0] + _center(devs[b])[0]) / 2.0 - own.get(f"{a}/{b}", 0.0))
    axis = snap.get("symmetry_axis_um")
    if axis is None:
        axis = sum(mids) / len(mids) if mids else 0.0
    out = []
    for (a, b), src in pairs:
        da, db = devs.get(a), devs.get(b)
        if not da or not db or "x" not in da or "x" not in db:
            out.append({"pair": [a, b], "source": src, "met": False, "reason": "device not placed"})
            continue
        (xa, ya), (xb, yb) = _center(da), _center(db)
        pair_axis = axis + own.get(f"{a}/{b}", 0.0)
        ex, ey = abs((xa + xb) / 2.0 - pair_axis), abs(ya - yb)
        na, nb = _count_inside(boxes, da), _count_inside(boxes, db)
        met = ex <= grid_um and ey <= grid_um and na > 0 and nb > 0
        out.append(
            {
                "pair": [a, b],
                "source": src,
                "axis_um": round(pair_axis, 4),
                "axis_err_um": round(ex, 4),
                "dy_um": round(ey, 4),
                "gds_polygons": {a: na, b: nb},
                "met": bool(met),
            }
        )
    return out


def _union_box(snap, devices):
    ds = [snap["devices"][d] for d in devices if d in snap.get("devices", {}) and "x" in snap["devices"][d]]
    if not ds:
        return None
    return [
        min(d["x"] for d in ds),
        min(d["y"] for d in ds),
        max(d["x"] + d["w"] for d in ds),
        max(d["y"] + d["h"] for d in ds),
    ]


def _ring_sides(tap_polys, ring, tap_w: float) -> Dict[str, float]:
    """Coverage of a band along each side of the ring's outer box by tap polygons.

    The band is centred on the ring centreline (half a tap width in from the
    outer edge) and half a tap width thick, so a rounding of the ring edge
    does not read as a gap."""
    import gdstk

    x0, y0, x1, y1 = ring
    t = max(0.05, min(BAND_UM, tap_w * 0.5))
    c = tap_w / 2.0
    bands = {
        "left": (x0 + c - t / 2, y0, x0 + c + t / 2, y1),
        "right": (x1 - c - t / 2, y0, x1 - c + t / 2, y1),
        "bottom": (x0, y0 + c - t / 2, x1, y0 + c + t / 2),
        "top": (x0, y1 - c - t / 2, x1, y1 - c + t / 2),
    }
    out = {}
    for side, (a, b, cx, d) in bands.items():
        rect = gdstk.rectangle((a, b), (cx, d))
        clipped = gdstk.boolean(list(tap_polys), [rect], "and", precision=1e-4)
        covered = sum(p.area() for p in gdstk.boolean(clipped, [], "or", precision=1e-4)) if clipped else 0.0
        out[side] = covered / rect.area() if rect.area() > 0 else 0.0
    return out


def guard_report(snap, hints, tap_polys, grid_um: float) -> List[Dict[str, Any]]:
    """The ring's outer box is the devices' union box grown by the placer's
    recorded ``margin_um + tap_width_um`` (the snapshot's ``guards`` entry; the
    placer's own ``bbox_um`` is in pre-shift coordinates and is not used), or by
    the hint's margin + 0.4 um when nothing was recorded."""
    out = []
    recorded = snap.get("guards") or []
    for i, g in enumerate((hints or {}).get("guard") or []):
        devs = list(g.get("devices", []))
        rec = next((r for r in recorded if sorted(r.get("devices", [])) == sorted(devs)), None)
        union = _union_box(snap, devs)
        if union is None:
            out.append({"index": i, "devices": devs, "present": False, "reason": "devices not placed"})
            continue
        if rec and rec.get("tap_width_um") is not None:
            tap_w = float(rec["tap_width_um"])
            grow = float(rec.get("margin_um") or 0.0) + tap_w
            basis = "placer"
        else:
            tap_w = 0.4
            grow = float(g.get("margin", 1.0)) + tap_w
            basis = "devices+margin"
        ring = [union[0] - grow, union[1] - grow, union[2] + grow, union[3] + grow]
        sides = _ring_sides(tap_polys, ring, tap_w)
        present = all(v >= COVER_MIN for v in sides.values())
        out.append(
            {
                "index": i,
                "devices": devs,
                "ring_box_um": [round(v, 3) for v in ring],
                "ring_box_basis": basis,
                "side_coverage": {k: round(v, 3) for k, v in sides.items()},
                "present": bool(present),
            }
        )
    return out


def build(
    gds_path,
    snap: Dict[str, Any],
    hints: Optional[Dict[str, Any]],
    profile=None,
    grid_um: float = DEFAULT_GRID_UM,
    metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The constraint report as plain data (see module doc)."""
    layers: List[Tuple[int, int]] = []
    taps: List[Tuple[int, int]] = []
    if profile is not None:
        try:
            cfg = profile.layout_quality
            layers = [tuple(x) for x in cfg.get("active_layers", [])]
            taps = [tuple(x) for x in cfg.get("tap_layers", [])]
        except Exception:
            pass
    gds = Path(str(gds_path))
    rep: Dict[str, Any] = {
        "schema": "mg.constraint_report/1",
        "gds": gds.name,
        "grid_um": grid_um,
        "symmetry": [],
        "guards": [],
        "diff_pairs": (metrics or {}).get("diff_pairs"),
        "diff_pair_length_mismatch_um": (metrics or {}).get("diff_pair_length_mismatch_um"),
    }
    if not gds.is_file():
        rep["error"] = f"{gds} not found"
        return rep
    boxes = _bbox_of(_polys_by_layer(gds, layers)) if layers else []
    rep["symmetry"] = symmetry_report(snap, hints, boxes, grid_um)
    if (hints or {}).get("guard"):
        rep["guards"] = guard_report(snap, hints, _polys_by_layer(gds, taps) if taps else [], grid_um)
    return rep


def summarize(rep: Dict[str, Any]) -> Dict[str, Any]:
    sym = rep.get("symmetry") or []
    guards = rep.get("guards") or []
    out: Dict[str, Any] = {}
    if sym:
        vals = [max(s.get("axis_err_um", 0.0), s.get("dy_um", 0.0)) for s in sym if "axis_err_um" in s]
        out["symmetry_max_err_um"] = round(max(vals), 4) if vals else None
    if guards:
        out["guards_present"] = f"{sum(1 for g in guards if g.get('present'))}/{len(guards)}"
    dm = rep.get("diff_pair_length_mismatch_um")
    if dm is not None:
        out["diff_pair_max_mismatch_um"] = dm
    return out


def unmet(rep: Dict[str, Any]) -> List[Dict[str, str]]:
    """Issues (code CONSTRAINT_UNMET, warning) for declared constraints not met."""
    out = []
    for s in rep.get("symmetry") or []:
        if s.get("source") == "declared" and not s.get("met"):
            why = s.get("reason") or (
                f"axis error {s.get('axis_err_um')} um, dy {s.get('dy_um')} um "
                f"(grid {rep.get('grid_um')} um), GDS polygons {s.get('gds_polygons')}"
            )
            out.append(
                {
                    "message": f"symmetry pair {s['pair']} not met: {why}",
                    "hint": "declared symmetry is honoured only with the automatic floorplan; "
                    "remove rows/order/fixed/align hints or place the pair mirrored",
                    "ref": "symmetry.pairs",
                }
            )
    for g in rep.get("guards") or []:
        if not g.get("present"):
            out.append(
                {
                    "message": f"guard ring around {g['devices']} not closed in the GDS: "
                    f"{g.get('side_coverage') or g.get('reason')}",
                    "hint": "check the guard entry (devices, kind, margin) and the tap layer coverage",
                    "ref": f"guard[{g['index']}]",
                }
            )
    return out


def write(rep: Dict[str, Any], run_dir) -> Path:
    p = Path(run_dir) / "constraint_report.json"
    p.write_text(json.dumps(rep, indent=1, default=str))
    return p
