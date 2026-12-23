"""Choose the rows of the symmetric floorplan by score.

:func:`mg.placement_engine._plan_symmetric` gives every critical pair and every
shared device a row of its own. That is the best arrangement for matching, but
nothing in it looks at the height of the result. This module keeps it as the
first candidate, adds wider ones and picks one by score.

A wider candidate merges rows of one device type:

* two pairs go side by side, each still adjacent about its own axis. One pair
  is never nested inside another;
* a shared or unpaired device moves to the flank of a pair that has a row.

Matched devices, their orientation, the order of the device types from top to
bottom and the well spacing are not part of the score: no candidate changes
them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Tuple

#: id of the arrangement with one axis for the whole circuit
ONE_AXIS = "one-axis"

#: rows that hold the same kind of device, by ``placement_engine._row_of``
_DEVICE_TYPE = {0: "pmos", 1: "nmos", 2: "nmos", 3: "passive", 4: "bjt"}


def enabled(cfg) -> bool:
    """May this run leave the one-axis rows?

    Hints, the placement optimizer and the unified deep n-well start from the
    one-axis rows, so their results stay as they were. A manual edit that was
    made on merged rows names them, and :func:`choose` builds the same ones.
    """
    if not cfg.row_packing or getattr(cfg, "isolation_mode", None) == "unified_dnwell":
        return False
    hints = cfg.hints or {}
    saved = hints.get("interactive")
    if isinstance(saved, dict):
        return "row_packing" in saved
    return not hints and not getattr(cfg, "optimization_capture", False)


@dataclass
class _Candidate:
    groups: Tuple[Tuple[int, ...], ...]  # which one-axis rows were merged
    rows: list
    width: float
    height: float
    hpwl: float
    axis: float
    terms: Dict[str, float] | None = None
    score: float = 0.0

    @property
    def aspect(self) -> float:
        return self.width / self.height

    def report(self, name: str) -> dict:
        return {
            "id": name,
            "rows": [describe(row) for row in self.rows],
            "merges": [list(group) for group in self.groups],
            "width_um": round(self.width, 3),
            "height_um": round(self.height, 3),
            "aspect_ratio": round(self.aspect, 4),
            "area_um2": round(self.width * self.height, 1),
            "weighted_hpwl": round(self.hpwl, 3),
            "terms": {k: round(v, 4) for k, v in self.terms.items()},
            "score": round(self.score, 4),
        }


def describe(row) -> str:
    """One row as text; ``||`` separates pairs that have their own axes."""
    return " || ".join(band.describe() for band in row)


def _level(row) -> int:
    """Device type of a row, from the top of the layout (0) to the bottom."""
    return min(band.type_row for band in row)


def shared_axes(ctx, plan, axes: Dict[str, float]) -> Dict[str, float]:
    """The axis every shared device belongs to: that of the pairs it is wired to."""

    def signals(names):
        nets = {n for d in names for n in ctx.devices[d].terminals.values()}
        return {n for n in nets if not ctx.is_power_or_ground(n)}

    pairs = [p for p in plan.pairs if f"{p.left}/{p.right}" in axes]
    out = {}
    for d in plan.on_axis:
        near = [p for p in pairs if signals(p) & signals([d])] or pairs
        values = [axes[f"{p.left}/{p.right}"] for p in near]
        out[d] = sum(values) / len(values) if values else 0.0
    return out


class _Search:
    def __init__(self, ctx, sizes, cfg, plan, bands):
        self.ctx, self.sizes, self.cfg, self.plan = ctx, sizes, cfg, plan
        self.bands = bands
        self.frame = cfg.frame_margin() if cfg.frame_margin else 0.0
        self.shared = [d for d in plan.on_axis if d in sizes]

    # ── measuring ──
    def _hpwl(self, rows) -> float:
        from mg.placement_engine import _hpwl_of_order, _layout_rows

        return _hpwl_of_order(self.ctx, self._centres(_layout_rows(self.ctx, self.sizes, self.cfg, rows)[0]))

    def _centres(self, placements):
        return {
            d: (p.x + self.sizes[d][0] / 2.0, p.y + self.sizes[d][1] / 2.0) for d, p in placements.items()
        }

    def measure(self, groups, rows) -> _Candidate:
        from mg.placement_engine import _hpwl_of_order, _layout_rows

        placements, axes = _layout_rows(self.ctx, self.sizes, self.cfg, rows)
        centres = self._centres(placements)
        core = max(p.x + self.sizes[d][0] for d, p in placements.items()) - min(
            p.x for p in placements.values()
        )
        tall = max(p.y + self.sizes[d][1] for d, p in placements.items()) - min(
            p.y for p in placements.values()
        )
        own = shared_axes(self.ctx, self.plan, axes)
        off = [abs(centres[d][0] - own[d]) / (core / 2.0) for d in self.shared]
        return _Candidate(
            groups,
            rows,
            core + 2.0 * self.frame,
            tall + 2.0 * self.frame,
            _hpwl_of_order(self.ctx, centres),
            sum(off) / len(off) if off else 0.0,
        )

    def score(self, c: _Candidate, base: _Candidate) -> _Candidate:
        cfg = self.cfg
        aspect_penalty = 0.0
        if cfg.row_aspect is not None:
            low, high = cfg.row_aspect
            aspect_penalty = max(0.0, math.log(low / c.aspect), math.log(c.aspect / high))
        c.terms = {
            "wirelength": c.hpwl / base.hpwl if base.hpwl else 1.0,
            "area": (c.width * c.height) / (base.width * base.height),
            "aspect": aspect_penalty,
            "axis": c.axis,
        }
        c.score = (
            cfg.w_row_wirelength * c.terms["wirelength"]
            + cfg.w_row_area * c.terms["area"]
            + cfg.w_row_aspect * c.terms["aspect"]
            + cfg.w_row_axis * c.terms["axis"]
        )
        return c

    # ── building ──
    def saved(self, merges):
        """The row merges a manual edit was made on, refused if this circuit has other rows."""
        from mg.placement_engine import HintError

        try:
            groups = tuple(sorted(tuple(sorted(group)) for group in merges))
            types = [{_DEVICE_TYPE[self.bands[i].type_row] for i in group} for group in groups]
            fits = sorted(i for group in groups for i in group) == list(range(len(self.bands)))
        except (TypeError, IndexError):
            fits = False
        if not fits or any(len(t) != 1 for t in types):
            raise HintError("HINT_EDIT_STALE", "made on rows this circuit does not have", "interactive")
        return groups

    def merges(self, groups):
        """Every way to join two rows that hold the same type of device."""
        for i, a in enumerate(groups):
            for b in groups[i + 1 :]:
                if _DEVICE_TYPE[self.bands[a[0]].type_row] == _DEVICE_TYPE[self.bands[b[0]].type_row]:
                    yield tuple(sorted([g for g in groups if g not in (a, b)] + [tuple(sorted(a + b))]))

    def build(self, groups) -> _Candidate:
        rows, loose = [], []
        for group in groups:
            bands = [self.bands[i].copy() for i in group]
            hosts = [b for b in bands if b.pairs] or [next((b for b in bands if b.center), bands[0])]
            for guest in (b for b in bands if not any(b is h for h in hosts)):
                if hosts[0].pairs:
                    loose += [(hosts, [d], True) for d in guest.center]
                else:
                    hosts[0].center += guest.center
                loose += [(hosts, cl, False) for cl in guest.left + guest.right + guest.plain]
            rows.append(hosts)
        rows.sort(key=_level)
        for hosts, cluster, shared in loose:
            self._attach(rows, hosts, cluster, shared)
        self._improve(rows)
        return self.measure(groups, rows)

    def _attach(self, rows, hosts, cluster, shared):
        """Put one cluster on the cheapest flank; a shared device goes next to the pair."""
        best = None
        for host in hosts:
            for side in ("left", "right") if host.symmetric else ("plain",):
                flank = getattr(host, side)
                at = 0 if shared else len(flank)
                flank.insert(at, cluster)
                cost = self._hpwl(rows)
                del flank[at]
                if best is None or cost < best[0] - 1e-9:
                    best = (cost, flank, at)
        best[1].insert(best[2], cluster)

    def _improve(self, rows):
        """Swap rows of one type, pairs inside a row and flank clusters while wire gets shorter."""
        best = self._hpwl(rows)
        for _ in range(self.cfg.refine_passes):
            improved = False
            runs = [rows] + rows + [s for row in rows for b in row for s in (b.plain, b.left, b.right)]
            for run in runs:
                for i in range(len(run)):
                    for j in range(i + 1, len(run)):
                        if run is rows and _level(run[i]) != _level(run[j]):
                            continue
                        run[i], run[j] = run[j], run[i]
                        cost = self._hpwl(rows)
                        if cost < best - 1e-9:
                            best, improved = cost, True
                        else:
                            run[i], run[j] = run[j], run[i]
            if not improved:
                return


def choose(ctx, sizes, cfg, plan, rows: List[list]) -> List[list]:
    """The rows to place, given the one-axis ``rows`` (top to bottom, one band each).

    Best-first search over row merges, at most ``cfg.row_max_candidates``
    candidates including the first. Ties keep the earlier candidate, so the
    result depends only on the netlist and the settings. Every candidate, its
    score and the reason for the choice go to ``ctx.metrics["row_packing"]``.

    A manual edit is not searched again: its offsets only fit the rows it was
    made on, whatever the frame or the weights are by now.
    """
    bands = [row[0] for row in rows]
    search = _Search(ctx, sizes, cfg, plan, bands)
    base = search.measure(tuple((i,) for i in range(len(bands))), rows)
    found = [search.score(base, base)]
    edit = (cfg.hints or {}).get("interactive")
    if edit:
        best = search.score(search.build(search.saved(edit["row_packing"])), base)
        found.append(best)
        reason = "the rows the manual edit was made on"
    else:
        best, reason = _search_merges(cfg, search, found)

    names = {id(c): ONE_AXIS if c is base else f"packed-{i}" for i, c in enumerate(found)}
    ctx.metrics["row_packing"] = {
        "selected": names[id(best)],
        "source": "edit" if edit else "search",
        "reason": reason,
        "aspect_target": list(cfg.row_aspect) if cfg.row_aspect else None,
        "frame_margin_um": round(search.frame, 3),
        "weights": {
            "wirelength": cfg.w_row_wirelength,
            "area": cfg.w_row_area,
            "aspect": cfg.w_row_aspect,
            "axis": cfg.w_row_axis,
        },
        "margin": cfg.row_packing_margin,
        "candidates": [c.report(names[id(c)]) for c in found],
    }
    cfg.log(1, f"  [PLACEMENT] rows: {names[id(best)]} of {len(found)} candidates, {reason}")
    return best.rows


def _search_merges(cfg, search, found):
    """Add the merged candidates to ``found`` and return the best one and why it is the best."""
    base = found[0]
    seen, waiting = {base.groups}, [base]
    while waiting and len(found) < cfg.row_max_candidates:
        node = min(waiting, key=lambda c: c.score)
        waiting.remove(node)
        for groups in search.merges(node.groups):
            if groups in seen or len(found) >= cfg.row_max_candidates:
                continue
            seen.add(groups)
            found.append(search.score(search.build(groups), base))
            waiting.append(found[-1])

    choices = found
    if cfg.row_aspect is None and cfg.w_row_axis and len(search.shared) == 1 and base.axis < 1e-9:
        # Keep a centred shared device on the symmetry axis of its pairs.
        # A shorter peripheral route alone need not displace the tail source.
        choices = [candidate for candidate in found if candidate.axis < 1e-9]
    best = min(choices, key=lambda c: c.score)
    inside = cfg.row_aspect is None or cfg.row_aspect[0] <= base.aspect <= cfg.row_aspect[1]
    needed = base.score * (1.0 - cfg.row_packing_margin) if inside else base.score
    if best is base and len(choices) < len(found):
        reason = "kept the shared device on the pair axis"
    elif best is base:
        reason = "no wider arrangement scores better"
    elif best.score > needed:
        reason = (
            "the best alternative "
            f"scores {best.score:.3f}, above the {needed:.3f} needed to replace {base.score:.3f}"
        )
        best = base
    else:
        reason = (
            f"score {best.score:.3f} against {base.score:.3f}, "
            f"aspect ratio {base.aspect:.2f} becomes {best.aspect:.2f}"
        )
    return best, reason


def withdrawn(record: dict, why: str) -> dict:
    """The selection record after the chosen rows were given up for the one-axis rows."""
    reason = f"{record['selected']} {why}, so the one-axis rows were used"
    return {**record, "selected": ONE_AXIS, "withdrawn": record["selected"], "reason": reason}


def replaced(ctx) -> bool:
    """Did the last placement leave the one-axis rows?"""
    return (ctx.metrics.get("row_packing") or {}).get("selected", ONE_AXIS) != ONE_AXIS


def proposed(ctx) -> bool:
    """Did the search merge the rows? Those of a manual edit are not for MG to give up."""
    return replaced(ctx) and ctx.metrics["row_packing"].get("source") != "edit"


def merges(ctx) -> List[List[int]]:
    """Which one-axis rows, numbered from the top, each row of the last placement holds."""
    record = ctx.metrics["row_packing"]
    return next(c["merges"] for c in record["candidates"] if c["id"] == record["selected"])


def local_compensation(ctx, rows, plan):
    """Move a single series-RC load next to its driving mirror branch.

    Only a plain resistor can move. Keep every matched group intact, and
    leave the capacitor in the outer band. Face the resistor's driven end
    towards the MOS row. Never run this on an edited or fixed placement.
    """
    resistors = [d for d in ctx.devices.values() if d.kind == "res"]
    if len(resistors) != 1:
        return None
    resistor = resistors[0]
    source = next((band for row in rows for band in row
                   if any(resistor.name in cluster for cluster in band.plain)), None)
    if not source:
        return None
    for terminal, other in (("p", "n"), ("n", "p")):
        driven = resistor.terminals.get(terminal)
        series = resistor.terminals.get(other)
        if not driven or not series or plan.net_image.get(driven, driven) == driven:
            continue
        peers = [d for d in ctx.devices.values() if d is not resistor and series in d.terminals.values()]
        if len(peers) != 1 or peers[0].kind != "cap":
            continue
        for row in rows:
            for band in row:
                if band is source or not band.pairs or band.type_row != 0:
                    continue
                for flank in (band.left, band.right):
                    if not any(ctx.devices[n].terminals.get("gate") == driven for cl in flank for n in cl):
                        continue
                    source.plain = [[n for n in cl if n != resistor.name] for cl in source.plain]
                    source.plain = [cl for cl in source.plain if cl]
                    flank.insert(0, [resistor.name])
                    return resistor.name, "R180" if terminal == "p" else "R0"
    return None
