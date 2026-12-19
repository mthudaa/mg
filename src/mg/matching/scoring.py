"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Score a matched-device pattern by the mismatch it leaves.

The model is the one every matching text uses. A process parameter (oxide
thickness, doping, stress) varies slowly across the die; over the few tens of
microns of one matched group it is well described by

    p(x, y) = p0 * (1 + gx*x + gy*y + qxx*x^2 + qxy*x*y + qyy*y^2)

A device made of several units sees the *mean* of ``p`` over its units, and
the systematic mismatch between two devices is the difference of those means.

* A linear gradient is cancelled exactly when the devices' centroids
  coincide (common centroid). ``centroid_error`` measures that directly.
* A quadratic gradient is not cancelled by a common centroid; it is reduced
  by dispersion — spreading each device's units over the whole array.
  ``second_moment_error`` measures it.

All numbers are in the units the caller's pitch is in (microns when the pitch
is, unit pitches when it is 1). Nothing here is fitted to silicon: the score
ranks patterns against each other, it does not predict an offset in volts.
"""

import math
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from mg.matching.patterns import DUMMY, Grid, candidates

#: Gradient directions a pattern is tested against, in degrees.
DIRECTIONS = (0.0, 45.0, 90.0, 135.0)


def unit_positions(
    grid: Grid, pitch_x: float = 1.0, pitch_y: float = 1.0
) -> Dict[str, List[Tuple[float, float]]]:
    """Unit-cell centres per device, with the array centre at the origin.

    Dummies occupy a slot (they shift their neighbours) but belong to no
    device, so they are not returned.
    """
    rows = len(grid)
    cols = max((len(r) for r in grid), default=0)
    x0 = (cols - 1) / 2.0
    y0 = (rows - 1) / 2.0
    out: Dict[str, List[Tuple[float, float]]] = {}
    for r, row in enumerate(grid):
        for c, label in enumerate(row):
            if label == DUMMY:
                continue
            out.setdefault(label, []).append(((c - x0) * pitch_x, (y0 - r) * pitch_y))
    return out


def centroids(grid: Grid, pitch_x: float = 1.0, pitch_y: float = 1.0) -> Dict[str, Tuple[float, float]]:
    """Centroid of each device's units."""
    return {
        label: (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        for label, pts in unit_positions(grid, pitch_x, pitch_y).items()
    }


def centroid_error(grid: Grid, pitch_x: float = 1.0, pitch_y: float = 1.0) -> float:
    """Largest distance between any two devices' centroids. Zero means a
    linear gradient in any direction is cancelled exactly."""
    cs = list(centroids(grid, pitch_x, pitch_y).values())
    worst = 0.0
    for i in range(len(cs)):
        for j in range(i + 1, len(cs)):
            worst = max(worst, math.hypot(cs[i][0] - cs[j][0], cs[i][1] - cs[j][1]))
    return worst


def _moments(pts: Sequence[Tuple[float, float]]) -> Tuple[float, float, float]:
    n = float(len(pts))
    return (sum(x * x for x, _ in pts) / n, sum(x * y for x, y in pts) / n, sum(y * y for _, y in pts) / n)


def second_moment_error(grid: Grid, pitch_x: float = 1.0, pitch_y: float = 1.0) -> float:
    """Largest difference between two devices' second moments (xx, xy, yy).

    This is what a quadratic gradient couples to. It is zero only when the
    devices are dispersed identically, which interleaving approaches and
    clustering never does.
    """
    ms = [_moments(pts) for pts in unit_positions(grid, pitch_x, pitch_y).values()]
    worst = 0.0
    for i in range(len(ms)):
        for j in range(i + 1, len(ms)):
            worst = max(worst, max(abs(a - b) for a, b in zip(ms[i], ms[j])))
    return worst


def directional_curvature(grid: Grid, pitch_x: float = 1.0, pitch_y: float = 1.0) -> float:
    """Worst pair response to (x cos θ + y sin θ)² over all directions.

    The largest absolute eigenvalue of the difference of two symmetric
    moment matrices includes diagonal gradients invisible to the trace.
    """
    moments = [_moments(pts) for pts in unit_positions(grid, pitch_x, pitch_y).values()]
    worst = 0.0
    for i, left in enumerate(moments):
        for right in moments[i + 1 :]:
            xx, xy, yy = (a - b for a, b in zip(left, right))
            worst = max(worst, (abs(xx + yy) + math.hypot(xx - yy, 2 * xy)) / 2)
    return worst


def gradient_mismatch(
    grid: Grid,
    linear: float = 0.0,
    quadratic: float = 0.0,
    angle_deg: float = 0.0,
    pitch_x: float = 1.0,
    pitch_y: float = 1.0,
) -> float:
    """Worst relative mismatch between two devices under one gradient.

    ``linear`` is the fractional change per unit length along ``angle_deg``;
    ``quadratic`` is the fractional change per unit length squared, radially
    from the array centre. Returns ``max |p_a - p_b| / p0`` over device pairs.
    """
    a = math.radians(angle_deg)
    ux, uy = math.cos(a), math.sin(a)
    means = []
    for pts in unit_positions(grid, pitch_x, pitch_y).values():
        vals = [1.0 + linear * (x * ux + y * uy) + quadratic * (x * x + y * y) for x, y in pts]
        means.append(sum(vals) / len(vals))
    return max((abs(p - q) for i, p in enumerate(means) for q in means[i + 1 :]), default=0.0)


def adjacency(grid: Grid) -> int:
    """Horizontally adjacent unit pairs that belong to the same device —
    the units that can share a source/drain diffusion."""
    n = 0
    for row in grid:
        for a, b in zip(row, row[1:]):
            if a == b and a != DUMMY:
                n += 1
    return n


def edge_exposed(grid: Grid) -> int:
    """Real units on the left/right end of a row, with no dummy beside them.
    An exposed gate etches differently from an inner one."""
    n = 0
    for row in grid:
        if row and row[0] != DUMMY:
            n += 1
        if len(row) > 1 and row[-1] != DUMMY:
            n += 1
    return n


@dataclass
class PatternScore:
    """How one pattern fares, component by component."""

    name: str
    grid: Grid
    centroid_error: float
    second_moment_error: float
    linear_mismatch: float  # worst over DIRECTIONS, for the test gradient
    quadratic_mismatch: float
    adjacency: int
    edge_exposed: int
    rows: int
    cols: int
    total: float = 0.0
    components: Dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "grid": [" ".join(r) for r in self.grid],
            "centroid_error": round(self.centroid_error, 6),
            "second_moment_error": round(self.second_moment_error, 6),
            "linear_mismatch": round(self.linear_mismatch, 9),
            "quadratic_mismatch": round(self.quadratic_mismatch, 9),
            "adjacency": self.adjacency,
            "edge_exposed": self.edge_exposed,
            "rows": self.rows,
            "cols": self.cols,
            "total": round(self.total, 9),
        }


def score_pattern(
    name: str,
    grid: Grid,
    *,
    pitch_x: float = 1.0,
    pitch_y: float = 1.0,
    linear: float = 1e-3,
    quadratic: float = 1e-4,
) -> PatternScore:
    """Score one pattern against a linear and a quadratic test gradient.

    ``linear`` and ``quadratic`` are the test gradient's strength per unit
    length (and per unit length squared). Use the worse of radial and
    directional curvature. The total is the sum of the two
    mismatches they cause: a pattern that cancels both scores zero. Because
    both are *relative* mismatches they are commensurable and need no weights.
    """
    lin = max(
        gradient_mismatch(grid, linear=linear, angle_deg=d, pitch_x=pitch_x, pitch_y=pitch_y)
        for d in DIRECTIONS
    )
    radial = gradient_mismatch(grid, quadratic=quadratic, pitch_x=pitch_x, pitch_y=pitch_y)
    quad = max(radial, abs(quadratic) * directional_curvature(grid, pitch_x, pitch_y))
    s = PatternScore(
        name=name,
        grid=grid,
        centroid_error=centroid_error(grid, pitch_x, pitch_y),
        second_moment_error=second_moment_error(grid, pitch_x, pitch_y),
        linear_mismatch=lin,
        quadratic_mismatch=quad,
        adjacency=adjacency(grid),
        edge_exposed=edge_exposed(grid),
        rows=len(grid),
        cols=max((len(r) for r in grid), default=0),
    )
    s.components = {"linear": lin, "quadratic": quad}
    s.total = lin + quad
    return s


def rank_patterns(
    counts: Mapping[str, int],
    *,
    pitch_x: float = 1.0,
    pitch_y: float = 1.0,
    max_rows: int = 2,
    max_aspect: Optional[float] = None,
    linear: float = 1e-3,
    quadratic: float = 1e-4,
) -> List[PatternScore]:
    """Every pattern that exists for ``counts``, best first.

    ``max_aspect`` drops patterns whose width/height (or height/width) in the
    caller's units exceeds it. Ties are broken toward fewer rows (simpler to
    route) and then toward more shareable diffusion, never arbitrarily.
    """
    scored = []
    for name, grid in candidates(counts, max_rows=max_rows).items():
        s = score_pattern(name, grid, pitch_x=pitch_x, pitch_y=pitch_y, linear=linear, quadratic=quadratic)
        if max_aspect is not None:
            w, h = s.cols * pitch_x, s.rows * pitch_y
            if max(w, h) / max(min(w, h), 1e-12) > max_aspect:
                continue
        scored.append(s)
    scored.sort(key=lambda s: (round(s.total, 12), s.rows, -s.adjacency, s.name))
    return scored


def best_pattern(counts: Mapping[str, int], **kw) -> Optional[PatternScore]:
    ranked = rank_patterns(counts, **kw)
    return ranked[0] if ranked else None


# ── measured placement ─────────────────────────────────────────────────


def pair_symmetry_error(
    bbox_left: Tuple[float, float, float, float], bbox_right: Tuple[float, float, float, float], axis_x: float
) -> Dict[str, float]:
    """How far a placed pair is from mirror symmetry about ``x = axis_x``.

    Boxes are ``(xmin, ymin, xmax, ymax)``. ``axis_offset`` is the distance of
    the pair's midpoint from the axis; ``dy`` the vertical misalignment;
    ``size_mismatch`` the difference in footprint. All zero for a pair that
    is exactly symmetric.
    """
    lx = (bbox_left[0] + bbox_left[2]) / 2.0
    rx = (bbox_right[0] + bbox_right[2]) / 2.0
    ly = (bbox_left[1] + bbox_left[3]) / 2.0
    ry = (bbox_right[1] + bbox_right[3]) / 2.0
    lw, lh = bbox_left[2] - bbox_left[0], bbox_left[3] - bbox_left[1]
    rw, rh = bbox_right[2] - bbox_right[0], bbox_right[3] - bbox_right[1]
    return {
        "axis_offset": abs((lx + rx) / 2.0 - axis_x),
        "dy": abs(ly - ry),
        "separation": abs(rx - lx),
        "size_mismatch": abs(lw - rw) + abs(lh - rh),
    }
