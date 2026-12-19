"""Actionable DRC feedback: where each violation is, which net it touches.

The sign-off verdict (``mg.drc``) only counts violations per rule.  This
module reads the engines' own reports again and returns individual entries -
engine, rule id and description, physical layer, bbox in um (the layout
coordinates ``layout view`` and the placement hints use) - and, when the
router's segment records are available, the nets and route segments whose
shapes touch the bbox.  It never changes a verdict or a count.

Sources: the KLayout ``.lyrdb`` (items / categories / values) and the Magic
``<stem>.magic.drc.rpt`` (rule description line, then one ``x1 y1 x2 y2`` box
per error tile, in um).
"""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

REPORT_NAME = "drc_violations.json"
DEFAULT_LIMIT = 20
_TOL = 0.005  # um: shapes that merely touch the violation box still count

_NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_PAIR = re.compile(rf"({_NUM}),({_NUM})")
_MAGIC_BOX = re.compile(rf"^\s*({_NUM})(?:um)?\s+({_NUM})(?:um)?\s+({_NUM})(?:um)?\s+({_NUM})(?:um)?\s*$")
_LAYER_WORD = re.compile(r"\b(li1|met[1-9]|metal[1-9]|mcon|via[1-9]?)\b", re.I)


def _round(v: float) -> float:
    return round(float(v), 4)


def _bbox_of(points) -> Optional[List[float]]:
    if not points:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [_round(min(xs)), _round(min(ys)), _round(max(xs)), _round(max(ys))]


def _union(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def _value_bbox(text: str) -> Optional[List[float]]:
    """bbox (um) of one RDB value: polygon, box, edge, edge-pair, path."""
    body = text.split(":", 1)[1] if ":" in text else text
    pts = [(float(x), float(y)) for x, y in _PAIR.findall(body)]
    return _bbox_of(pts)


def violation_layer(rule: str, description: str = "") -> Optional[str]:
    """Physical layer a rule applies to, from its description, else its id.

    Sky130 ids are lower case (``m2.2`` is met2, ``li.3`` is li1); GF180 ids
    are upper case (``M2.2a`` is Metal2).  ``None`` when neither says.
    """
    m = _LAYER_WORD.search(description or "")
    if m:
        return m.group(1)
    m = re.match(r"m(\d)\.", rule or "")
    if m:
        return f"met{m.group(1)}"
    m = re.match(r"M(\d)\.", rule or "")
    if m:
        return f"Metal{m.group(1)}"
    if re.match(r"li\.", rule or ""):
        return "li1"
    return None


_VARIANT = re.compile(r"^(?P<base>.+?):(?P<var>\d+|[rm]\d+)$")


def split_cell_name(raw: str):
    """``("cell", "variant")`` of a KLayout RDB cell name.

    Deep-mode RDBs name cell variants ``<cell>:<n>`` or ``<cell>:r0|m90|...``
    (the orientation the variant was instantiated in); the GDS cell is the
    part before the colon.
    """
    m = _VARIANT.match(raw or "")
    return (m.group("base"), m.group("var")) if m else (raw or "", None)


def parse_lyrdb_items(path: Optional[str]) -> List[Dict[str, Any]]:
    """Individual violations of a KLayout RDB. ``[]`` if unreadable.

    Every marker records the RDB ``cell`` it belongs to.  A marker in the top
    cell has ``frame: "top"`` and ``bbox_um`` in top-level coordinates.  A
    marker in any other cell (a standard cell, a sub-block) has ``frame:
    "cell-local"``: its box is in that cell's own coordinates and is reported
    as ``bbox_cell_um`` only; ``bbox_um`` is ``None`` until
    :func:`locate_cell_markers` maps it through the GDS hierarchy.  A
    cell-local box is never presented as a top-level coordinate.
    """
    if not path or not os.path.isfile(path):
        return []
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return []
    top = (root.findtext("top-cell") or "").strip()
    desc: Dict[str, str] = {}
    for cat in root.iter("category"):
        name = (cat.findtext("name") or "").strip()
        if name:
            desc[name] = (cat.findtext("description") or "").strip()
    out = []
    for index, item in enumerate(root.iter("item")):
        cat = (item.findtext("category") or "").strip().strip("'\"")
        rule = cat.rsplit("/", 1)[-1] or "unnamed"
        raw_cell = (item.findtext("cell") or "").strip()
        box = None
        shape = None
        for v in item.iter("value"):
            text = (v.text or "").strip()
            if not shape and ":" in text:
                shape = text.split(":", 1)[0].strip()
            box = _union(box, _value_bbox(text))
        bbox = [_round(v) for v in box] if box else None
        base, variant = split_cell_name(raw_cell)
        entry = {
            "engine": "klayout",
            "rule": rule,
            "description": desc.get(rule, ""),
            "shape": shape,
            "marker_index": index,
            "rdb_cell": raw_cell,
        }
        if raw_cell and top and base != top:
            entry.update(
                {
                    "cell": base,
                    "cell_variant": variant,
                    "top_cell": top,
                    "frame": "cell-local",
                    "bbox_um": None,
                    "bbox_cell_um": bbox,
                }
            )
        else:
            entry.update(
                {"cell": base or top or None, "top_cell": top or None, "frame": "top", "bbox_um": bbox}
            )
        out.append(entry)
    return out


# ── hierarchy: cell-local markers -> top-level placements ────────────────────

MAX_PLACEMENTS = 8  # listed per marker; the full count is always given
_PLACEMENT_CAP = 5000  # per cell, a bound on the hierarchy walk


def _compose(a, b):
    """Affine ``a`` applied after ``b``; each is ((m00, m01, m10, m11), (tx, ty))."""
    (a00, a01, a10, a11), (ax, ay) = a
    (b00, b01, b10, b11), (bx, by) = b
    return (
        (a00 * b00 + a01 * b10, a00 * b01 + a01 * b11, a10 * b00 + a11 * b10, a10 * b01 + a11 * b11),
        (a00 * bx + a01 * by + ax, a10 * bx + a11 * by + ay),
    )


def _ref_affine(ref, dx=0.0, dy=0.0, scale=1.0):
    import math

    c, s = math.cos(ref.rotation), math.sin(ref.rotation)
    mag = ref.magnification or 1.0
    fy = -1.0 if ref.x_reflection else 1.0
    lin = (c * mag, -s * fy * mag, s * mag, c * fy * mag)
    ox, oy = ref.origin
    return (lin, ((ox + dx) * scale, (oy + dy) * scale))


def _orientation(lin) -> str:
    """KLayout orientation name (r0, r90, ..., m0, m45, ...) of a linear map."""
    import math

    m00, m01, m10, m11 = lin
    ang = math.degrees(math.atan2(m10, m00))
    if m00 * m11 - m01 * m10 >= 0:
        return f"r{int(round(ang)) % 360}"
    return f"m{int(round(ang / 2.0)) % 180}"


def _apply_box(aff, box):
    (m00, m01, m10, m11), (tx, ty) = aff
    pts = [
        (m00 * x + m01 * y + tx, m10 * x + m11 * y + ty) for x in (box[0], box[2]) for y in (box[1], box[3])
    ]
    return _bbox_of(pts)


def _placements(gds_path: str, top: str, targets):
    """``({cell: [(affine, path), ...]}, reason)``: the placements of each target
    cell in ``top`` (um), at most :data:`_PLACEMENT_CAP` per cell (the walk stops
    once every target has reached it); ``(None, reason)`` when the GDS cannot be
    read. A list as long as the cap may be truncated."""
    try:
        import gdstk

        lib = gdstk.read_gds(str(gds_path))
    except Exception as exc:  # noqa: BLE001
        return None, f"GDS hierarchy unreadable ({type(exc).__name__}: {exc})"
    cells = {c.name: c for c in lib.cells}
    if top not in cells:
        return None, f"top cell {top!r} is not in the GDS"
    scale = lib.unit / 1e-6
    # cells that can reach a target: prune the walk everywhere else
    parents: Dict[str, set] = {}
    for c in lib.cells:
        for r in c.references:
            name = r.cell.name if hasattr(r.cell, "name") else str(r.cell)
            parents.setdefault(name, set()).add(c.name)
    reach, todo = set(targets), list(targets)
    while todo:
        for par in parents.get(todo.pop(), ()):
            if par not in reach:
                reach.add(par)
                todo.append(par)
    found: Dict[str, list] = {t: [] for t in targets}
    ident = ((1.0, 0.0, 0.0, 1.0), (0.0, 0.0))

    class _AllCapped(Exception):
        pass

    def walk(name, aff, path, depth):
        if name in found and name != top and len(found[name]) < _PLACEMENT_CAP:
            found[name].append((aff, path))
            if all(len(v) >= _PLACEMENT_CAP for v in found.values()):
                raise _AllCapped
        if depth > 64:
            return
        for r in cells[name].references:
            child = r.cell.name if hasattr(r.cell, "name") else str(r.cell)
            if child not in reach or child not in cells:
                continue
            offsets = [(0.0, 0.0)]
            if r.repetition is not None and r.repetition.size > 0:
                offsets = [(float(o[0]), float(o[1])) for o in r.repetition.get_offsets()]
            for dx, dy in offsets:
                ra = _ref_affine(r, dx, dy, scale)
                walk(child, _compose(aff, ra), path + [f"{child}@({ra[1][0]:.3f},{ra[1][1]:.3f})"], depth + 1)

    try:
        walk(top, ident, [top], 0)
    except _AllCapped:
        pass
    return found, None


def locate_cell_markers(entries: List[Dict[str, Any]], gds_path: Optional[str]) -> None:
    """Map cell-local markers to the top level through the GDS hierarchy.

    Adds ``placements`` (instance chain ``top > parent@(x,y) > cell@(x,y)`` and
    the marker's top-level ``bbox_um``, at most :data:`MAX_PLACEMENTS`) and
    ``placement_count`` (``placement_count_capped: true`` when it reached the
    per-cell walk cap :data:`_PLACEMENT_CAP`, so the real count may be higher).  With exactly one placement ``bbox_top_um`` is also
    set.  ``bbox_um`` stays ``None`` and ``frame`` stays ``"cell-local"``: a
    cell-local box is not a top-level coordinate.  A variant named by
    orientation (``cell:r90``) keeps only placements in that orientation.
    Without a readable GDS the entry says why in ``placements_unavailable``.
    """
    local = [e for e in entries if e.get("frame") == "cell-local" and e.get("bbox_cell_um")]
    if not local:
        return
    by_top: Dict[str, set] = {}
    for e in local:
        by_top.setdefault(e["top_cell"], set()).add(e["cell"])
    maps: Dict[str, Any] = {}
    for top, cells in by_top.items():
        if not gds_path or not os.path.isfile(gds_path):
            maps[top] = (None, "GDS path not recorded in the sign-off result")
        else:
            maps[top] = _placements(gds_path, top, cells)
    for e in local:
        found, why = maps[e["top_cell"]]
        if found is None:
            e["placements_unavailable"] = why
            continue
        plc = found.get(e["cell"]) or []
        var = e.get("cell_variant")
        if var and re.fullmatch(r"[rm]\d+", var):
            keep = [p for p in plc if _orientation(p[0][0]) == var]
            if keep:
                plc = keep
            elif plc:
                e["placements_note"] = (
                    f"no placement has orientation {var}; all placements of the cell are listed"
                )
        if not plc:
            e["placements_unavailable"] = f"{e['cell']} is not instantiated under {e['top_cell']} in this GDS"
            continue
        e["placement_count"] = len(plc)
        if len(found.get(e["cell"]) or []) >= _PLACEMENT_CAP:
            e["placement_count_capped"] = True
        e["placements"] = [
            {"instance_path": " > ".join(path), "bbox_um": _apply_box(aff, e["bbox_cell_um"])}
            for aff, path in plc[:MAX_PLACEMENTS]
        ]
        if len(plc) == 1:
            e["bbox_top_um"] = e["placements"][0]["bbox_um"]


def parse_magic_report(path: Optional[str]) -> List[Dict[str, Any]]:
    """Individual error tiles of a Magic DRC report, bbox in um."""
    if not path or not os.path.isfile(path):
        return []
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return []
    out = []
    rule = desc = None
    for i, line in enumerate(lines):
        s = line.strip()
        box = _MAGIC_BOX.match(line)
        if box:
            if rule is None:
                continue
            x1, y1, x2, y2 = (float(g) for g in box.groups())
            out.append(
                {
                    "engine": "magic",
                    "rule": rule,
                    "description": desc,
                    "shape": "box",
                    "frame": "top",
                    "bbox_um": [
                        _round(min(x1, x2)),
                        _round(min(y1, y2)),
                        _round(max(x1, x2)),
                        _round(max(y1, y2)),
                    ],
                }
            )
            continue
        if not s or s.startswith("-") or s.startswith("[INFO]"):
            continue
        # A rule line sits between two dashed lines; the cell name above the
        # first dashed line is not one.
        prev = lines[i - 1].strip() if i else ""
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if prev.startswith("-") and nxt.startswith("-"):
            m = re.search(r"\(([^()]+)\)\s*$", s)
            rule = m.group(1) if m else s
            desc = s[: m.start()].strip() if m else s
    return out


# ── attribution ───────────────────────────────────────────────────────────


def _hits(bb, x0, y0, x1, y1, tol=_TOL) -> bool:
    return not (x1 < bb[0] - tol or x0 > bb[2] + tol or y1 < bb[1] - tol or y0 > bb[3] + tol)


def _seg_box(s) -> List[float]:
    hw = float(s.get("width", 0.0)) / 2.0
    return [
        min(s["x1"], s["x2"]) - hw,
        min(s["y1"], s["y2"]) - hw,
        max(s["x1"], s["x2"]) + hw,
        max(s["y1"], s["y2"]) + hw,
    ]


def _physical(profile, glayer: str) -> str:
    try:
        return profile.physical_metal_name(glayer) if profile else glayer
    except Exception:  # noqa: BLE001
        return glayer


def _norm(name: str) -> str:
    """Layer key: Magic says ``Metal2`` where the sky130 deck says ``met2``."""
    return re.sub(r"^metal", "met", (name or "").casefold())


def _same_layer(a: str, b: str) -> bool:
    return _norm(a) == _norm(b)


def _canonical_layer(profile, layer: Optional[str]) -> Optional[str]:
    """``layer`` spelled as the PDK spells its physical layers, when known."""
    if not layer or profile is None:
        return layer
    names = [
        m.get("physical") for m in (getattr(profile, "layer_map", {}) or {}).values() if isinstance(m, dict)
    ]
    names += list((profile.data.get("physical_metal_names") or {}).values())
    for n in names:
        if n and _same_layer(n, layer):
            return n
    return layer


def _halo(e: Dict[str, Any]) -> float:
    """Spacing rules fire between two shapes: widen the box by the rule's
    distance so the neighbour (not only the shape the tile sits on) is found."""
    text = f"{e.get('description') or ''}"
    if not re.search(r"spac", text, re.I):
        return 0.0
    m = re.search(rf"({_NUM})\s*um", text)
    return float(m.group(1)) if m else 0.0


def attribute(
    entry: Dict[str, Any], snapshot: Optional[dict], profile=None, reason: Optional[str] = None
) -> Dict[str, Any]:
    """Add ``layer``, ``owner`` and ``nets``/``segments``/``vias``/``devices``.

    Net attribution is by bbox intersection with the router's segment and via
    records, restricted to the violated layer when it is known.  When no routed
    shape intersects, the owner is the placed devices ("device/placement
    geometry").  Without a layout snapshot nothing can be attributed.
    """
    e = dict(entry)
    e["layer"] = _canonical_layer(
        profile, e.get("layer") or violation_layer(e.get("rule", ""), e.get("description", ""))
    )
    bb = e.get("bbox_um")
    if bb is None and e.get("frame") == "cell-local":
        # Only a single placement gives one top-level box to intersect with
        # the router's records; a cell-local box never does.
        bb = e.get("bbox_top_um")
        if bb is None:
            n = e.get("placement_count")
            e["owner"] = (
                f"unavailable (marker is cell-local in {e.get('cell')}"
                + (
                    f", placed {n} times: see placements"
                    if n
                    else f"; {e.get('placements_unavailable', 'placement unresolved')}"
                )
                + ")"
            )
            return e
    if not snapshot or "segments" not in snapshot or bb is None:
        e["owner"] = "unavailable (" + (reason or "no router segment records for this GDS") + ")"
        return e
    layer = e.get("layer")
    h = _halo(e)
    bb = [bb[0] - h, bb[1] - h, bb[2] + h, bb[3] + h]
    segs, vias, nets = [], [], []
    for s in snapshot.get("segments") or []:
        if layer and not _same_layer(_physical(profile, s["layer"]), layer):
            continue
        if _hits(_seg_box(s), *bb):
            segs.append(
                {
                    "id": s["id"],
                    "net": s["net"],
                    "layer": s["layer"],
                    "layer_physical": _physical(profile, s["layer"]),
                    "from": [s["x1"], s["y1"]],
                    "to": [s["x2"], s["y2"]],
                    "width": s.get("width"),
                }
            )
            nets.append(s["net"])
    for v in snapshot.get("vias") or []:
        phys = {_physical(profile, v["lower"]), _physical(profile, v["upper"])}
        # A conductor-layer rule only concerns vias that land on that layer; a
        # cut-layer (via/mcon) rule or an unknown layer matches by position.
        if (
            layer
            and re.fullmatch(r"(?i)met\d|metal\d|li1", layer)
            and not any(_same_layer(p, layer) for p in phys)
        ):
            continue
        vh = float(v.get("size", 0.0)) / 2.0
        if _hits([v["x"] - vh, v["y"] - vh, v["x"] + vh, v["y"] + vh], *bb):
            vias.append(
                {"id": v["id"], "net": v["net"], "at": [v["x"], v["y"]], "between": [v["lower"], v["upper"]]}
            )
            nets.append(v["net"])
    if nets:
        e["owner"] = "router"
        e["nets"] = sorted(set(nets))
        e["segments"] = segs
        if vias:
            e["vias"] = vias
    else:
        devs = [
            n
            for n, d in (snapshot.get("devices") or {}).items()
            if "x" in d and _hits([d["x"], d["y"], d["x"] + d["w"], d["y"] + d["h"]], *bb)
        ]
        e["owner"] = "device/placement geometry"
        e["nets"] = []
        e["devices"] = devs
    return e


# ── collection ────────────────────────────────────────────────────────────


def _reports(res: Dict[str, Any]) -> List[str]:
    paths = [p for p in (res.get("reports") or []) if p]
    if not paths and res.get("report_path"):
        paths = [res["report_path"]]
    return list(dict.fromkeys(paths))


def _marker_key(it: Dict[str, Any]):
    return (
        it.get("engine"),
        it.get("rule"),
        it.get("rdb_cell", it.get("cell")),
        tuple(it.get("bbox_cell_um") or it.get("bbox_um") or ()),
    )


def _merge_reports(groups: List[List[dict]]) -> List[dict]:
    """Markers of one engine's reports, without double counting a rerun.

    Deep and flat KLayout runs report the same error in each report, so a
    marker present in several reports counts once.  Distinct markers of ONE
    report are never merged, even when engine, rule, cell and box coincide:
    each key keeps the largest multiplicity any single report gives it (the
    same ``max`` the deck's per-rule counts use), so totals equal the deck's.
    """
    seen: Dict[Any, int] = {}
    out: List[dict] = []
    for g in groups:
        local: Dict[Any, int] = {}
        for it in g:
            k = _marker_key(it)
            local[k] = local.get(k, 0) + 1
            if local[k] > seen.get(k, 0):
                seen[k] = local[k]
                out.append(it)
    return out


def _interleave(groups: List[List[dict]], limit: int) -> List[dict]:
    out, i = [], 0
    while len(out) < limit and any(i < len(g) for g in groups):
        for g in groups:
            if i < len(g) and len(out) < limit:
                out.append(g[i])
        i += 1
    return out


def collect(
    signoff: Dict[str, Any],
    run_dir,
    snapshot: Optional[dict] = None,
    profile=None,
    limit: Optional[int] = DEFAULT_LIMIT,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Violation detail for a sign-off dict (``DRCSignoff.as_dict()``).

    Returns additive result fields: ``drc_violations`` (up to ``limit``
    entries, engines interleaved), ``drc_violation_count``,
    ``drc_violation_totals`` ({engine: {rule: n}}), ``drc_violations_truncated``
    and ``drc_violations_file`` (every entry, ``drc_violations.json`` in
    ``run_dir``).  ``signoff`` is read, never modified.
    """
    limit = DEFAULT_LIMIT if limit is None else max(0, int(limit))
    per_engine: List[List[dict]] = []
    totals: Dict[str, Dict[str, int]] = {}
    for res in (signoff or {}).get("results") or []:
        engine = res.get("engine")
        groups: List[List[dict]] = []
        for p in _reports(res):
            groups.append(parse_magic_report(p) if engine == "magic" else parse_lyrdb_items(p))
        items = _merge_reports(groups)
        locate_cell_markers(items, res.get("gds"))
        for it in items:
            it.setdefault("engine", engine)
            t = totals.setdefault(it["engine"], {})
            t[it["rule"]] = t.get(it["rule"], 0) + 1
        per_engine.append(items)
    flat = [it for g in per_engine for it in g]
    chosen = [attribute(e, snapshot, profile, reason) for e in _interleave(per_engine, limit)]
    full = [attribute(e, snapshot, profile, reason) for e in flat]
    out: Dict[str, Any] = {
        "drc_violations": chosen,
        "drc_violation_count": len(flat),
        "drc_violation_totals": totals,
        "drc_violations_truncated": len(flat) > len(chosen),
    }
    if flat:
        path = os.path.join(str(run_dir), REPORT_NAME)
        with open(path, "w") as f:
            json.dump(
                {
                    "schema": "mg.drc_violations/1",
                    "units": "um",
                    "totals": totals,
                    "count": len(flat),
                    "violations": full,
                },
                f,
                indent=1,
            )
        out["drc_violations_file"] = path
    return out
