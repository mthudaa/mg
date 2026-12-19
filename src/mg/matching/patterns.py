"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Unit-cell assignment patterns for matched devices.

A matched group is drawn as an array of identical unit cells; *which* unit
belongs to which device is the pattern. This module only produces the
assignment — a grid of device labels — and never geometry, so every pattern
can be scored (``mg.matching.scoring``) and tested without an EDA tool.

A grid is a list of rows, each row a list of labels. ``DUMMY`` marks a unit
that is drawn for its neighbours' sake and connected to nothing.

Patterns:

``interdigitated``      A B A B ...   devices alternate; centroids differ by
                                      a fraction of a pitch unless the row is
                                      also mirror-symmetric
``common_centroid_1d``  A B B A       mirror-symmetric row: every device's
                                      centroid is the row centre
``common_centroid_2d``  A B / B A     point-symmetric grid: centroids coincide
                                      in both axes (the cross-coupled quad)
``balanced_1d``         A B B A B A A B   the row with the least linear, then
                                      least quadratic, residual — found by
                                      search, not by symmetry
``clustered``           A A B B       the baseline a placer produces when it
                                      knows nothing about matching
"""

from typing import Dict, List, Mapping, Optional, Sequence

DUMMY = "-"

Grid = List[List[str]]


def _check_counts(counts: Mapping[str, int]) -> Dict[str, int]:
    out = {}
    for label, n in counts.items():
        if label == DUMMY:
            raise ValueError(f"{DUMMY!r} is reserved for dummy units")
        if int(n) != n or n < 1:
            raise ValueError(f"device {label!r} needs a positive whole number of units, got {n!r}")
        out[str(label)] = int(n)
    if len(out) < 1:
        raise ValueError("a pattern needs at least one device")
    return out


def _dispersed(counts: Mapping[str, int]) -> List[str]:
    """Spread each label as evenly as possible along a line.

    Each of a label's ``n`` units is given the ideal position ``(k + 0.5)/n``
    and the units are sorted by it. For 1:1 that is A B A B; for 1:3 it is
    B A B B rather than A B B B — the single unit goes to the middle.
    Ties go to the device with fewer units, then to label order, so the
    result is deterministic.
    """
    slots = []
    for label, n in counts.items():
        for k in range(n):
            slots.append(((k + 0.5) / n, n, label))
    slots.sort()
    return [s[2] for s in slots]


def clustered(counts: Mapping[str, int]) -> Grid:
    """A A ... B B ...: all units of one device, then the next."""
    c = _check_counts(counts)
    return [[label for label, n in c.items() for _ in range(n)]]


def interdigitated(counts: Mapping[str, int]) -> Grid:
    """A B A B ...: devices alternate along one row."""
    return [_dispersed(_check_counts(counts))]


def common_centroid_1d(counts: Mapping[str, int]) -> Optional[Grid]:
    """A mirror-symmetric row, or None when no such row exists.

    A row is mirror-symmetric only if at most one device has an odd number of
    units — that device takes the centre slot. Two odd devices cannot both be
    centred, so no exact 1-D common-centroid pattern exists for them and the
    caller must pick another pattern (or accept a residual, which
    ``scoring`` will report rather than hide).
    """
    c = _check_counts(counts)
    odd = [label for label, n in c.items() if n % 2]
    if len(odd) > 1:
        return None
    half = _dispersed({label: n // 2 for label, n in c.items() if n // 2})
    # the half nearest the centre is reversed so the row reads ... B A | A B ...
    return [list(reversed(half)) + odd + half]


def balanced_pair_2d(ua: int, ub: int) -> Optional[Grid]:
    """Two complete MOS rows with matching first and second spatial moments.

    Complementary columns give identical x distributions. Each four-column
    tile puts two units of each label in each row with equal x sums, so
    the y, yy and xy terms also cancel at arbitrary uniform pitches.
    Preserve the rotational construction for other ratios and the quad.
    """
    if ua == ub and ua > 0 and ua % 4 == 0:
        return [list(tile * (ua // 4)) for tile in ("ABBA", "BAAB")]
    return common_centroid_2d({"A": ua, "B": ub})


def common_centroid_2d(counts: Mapping[str, int], rows: int = 2) -> Optional[Grid]:
    """A point-symmetric ``rows`` x N grid, or None when none exists.

    Point symmetry about the array centre puts every device's centroid on the
    centre in both axes at once, which cancels a linear gradient in *any*
    direction. With one unit per device and two rows this is the classic
    cross-coupled quad, A B over B A.
    """
    c = _check_counts(counts)
    total = sum(c.values())
    if rows < 2 or total % rows:
        return None
    cols = total // rows
    odd = [label for label, n in c.items() if n % 2]
    cells = rows * cols
    if cells % 2 == 0 and odd:
        return None  # no centre cell for an odd device
    if cells % 2 == 1 and len(odd) != 1:
        return None
    half = _dispersed({label: n // 2 for label, n in c.items() if n // 2})
    grid: Grid = [[""] * cols for _ in range(rows)]
    # Fill the first half in a serpentine so that vertically adjacent cells
    # differ (A B over B A, not A B over A B), then mirror through the centre.
    order = []
    for r in range(rows):
        cs = range(cols) if r % 2 == 0 else range(cols - 1, -1, -1)
        order += [(r, col) for col in cs]
    k = 0
    for r, col in order:
        if grid[r][col]:
            continue
        mr, mc = rows - 1 - r, cols - 1 - col
        if (mr, mc) == (r, col):
            grid[r][col] = odd[0]
            continue
        grid[r][col] = grid[mr][mc] = half[k]
        k += 1
    return grid


#: Above this many distinct arrangements ``balanced_1d`` stops enumerating
#: and improves a seed by swaps instead. 8+8 units is 12,870 arrangements.
EXHAUSTIVE_LIMIT = 200_000


def _row_cost(row: Sequence[str]) -> tuple:
    """(first-moment spread, second-moment spread) between devices, exactly.

    Positions are doubled and centred (``2i - (N-1)``) so every quantity is
    an integer or an exact fraction — two arrangements that tie really tie,
    and the choice between them is never decided by float noise.
    """
    from fractions import Fraction

    n = len(row)
    s1: Dict[str, int] = {}
    s2: Dict[str, int] = {}
    cnt: Dict[str, int] = {}
    for i, label in enumerate(row):
        x = 2 * i - (n - 1)
        s1[label] = s1.get(label, 0) + x
        s2[label] = s2.get(label, 0) + x * x
        cnt[label] = cnt.get(label, 0) + 1
    m1 = [Fraction(s1[k], cnt[k]) for k in cnt]
    m2 = [Fraction(s2[k], cnt[k]) for k in cnt]
    return (max(m1) - min(m1), max(m2) - min(m2))


def _row_key(row: Sequence[str]) -> tuple:
    """Total order used to pick between arrangements: least linear residual,
    then least quadratic residual, then mirror-symmetric, then the most
    shareable diffusion, then label order — so the result is unique."""
    adjacent = sum(1 for a, b in zip(row, row[1:]) if a == b)
    return _row_cost(row) + (0 if list(row) == list(row)[::-1] else 1, -adjacent, tuple(row))


def _arrangements(counts: Mapping[str, int]) -> int:
    import math

    total = math.factorial(sum(counts.values()))
    for n in counts.values():
        total //= math.factorial(n)
    return total


def balanced_1d(counts: Mapping[str, int]) -> Grid:
    """The row that leaves the least gradient mismatch, linear then quadratic.

    A mirror-symmetric row (A B B A) cancels a linear gradient but puts one
    device nearer the centre than the other, so a quadratic gradient still
    separates them. With four units each, A B B A B A A B cancels both: the
    two devices have the same centroid *and* the same second moment. Such
    rows are not mirror-symmetric, so ``common_centroid_1d`` cannot find
    them; this searches for them directly.

    Every arrangement is tried when there are few enough
    (``EXHAUSTIVE_LIMIT``); beyond that a common-centroid seed is improved by
    swapping units until no swap helps. Either way the result is the best
    row *found*, and ``scoring`` reports what residual it leaves.
    """
    c = _check_counts(counts)
    labels = sorted(c)
    if _arrangements(c) <= EXHAUSTIVE_LIMIT:
        best_row, best_key = None, None
        remaining = dict(c)
        row: List[str] = []
        total = sum(c.values())

        def walk():
            nonlocal best_row, best_key
            if len(row) == total:
                key = _row_key(row)
                if best_key is None or key < best_key:
                    best_row, best_key = list(row), key
                return
            for label in labels:
                if remaining[label]:
                    remaining[label] -= 1
                    row.append(label)
                    walk()
                    row.pop()
                    remaining[label] += 1

        walk()
        return [best_row]

    seed = common_centroid_1d(c) or interdigitated(c)
    row = list(seed[0])
    key = _row_key(row)
    improved = True
    while improved:
        improved = False
        best_swap = None
        for i in range(len(row)):
            for j in range(i + 1, len(row)):
                if row[i] == row[j]:
                    continue
                row[i], row[j] = row[j], row[i]
                k = _row_key(row)
                if k < key and (best_swap is None or k < best_swap[0]):
                    best_swap = (k, i, j)
                row[i], row[j] = row[j], row[i]
        if best_swap is not None:
            key, i, j = best_swap
            row[i], row[j] = row[j], row[i]
            improved = True
    return [row]


def with_dummies(grid: Grid, ring: bool = False) -> Grid:
    """Add dummy units so every real unit sees the same neighbourhood.

    The default adds one dummy at each end of every row — what an edge
    device needs so its outermost gate etches like an inner one. ``ring``
    also adds a dummy row above and below, for a 2-D array.
    """
    out = [[DUMMY] + list(row) + [DUMMY] for row in grid]
    if ring:
        width = len(out[0]) if out else 0
        out = [[DUMMY] * width] + out + [[DUMMY] * width]
    return out


def unit_counts(grid: Grid) -> Dict[str, int]:
    """Real units per device in a grid (dummies are not counted)."""
    counts: Dict[str, int] = {}
    for row in grid:
        for label in row:
            if label != DUMMY:
                counts[label] = counts.get(label, 0) + 1
    return counts


def render(grid: Grid) -> str:
    """The grid as text, one row per line — for logs and reports."""
    return "\n".join(" ".join(row) for row in grid)


def candidates(counts: Mapping[str, int], max_rows: int = 2) -> Dict[str, Grid]:
    """Every pattern that exists for these unit counts, by name."""
    c = _check_counts(counts)
    found = [
        ("clustered", clustered(c)),
        ("interdigitated", interdigitated(c)),
        ("common_centroid_1d", common_centroid_1d(c)),
        ("balanced_1d", balanced_1d(c)),
    ]
    for rows in range(2, max(2, max_rows) + 1):
        found.append((f"common_centroid_2d_{rows}row", common_centroid_2d(c, rows)))
    if max_rows >= 2 and len(c) == 2:
        a, b = c
        if c[a] == c[b] and c[a] % 4 == 0:
            labels = {"A": a, "B": b}
            tile = balanced_pair_2d(c[a], c[b])
            found.append(("balanced_2d", [[labels[x] for x in row] for row in tile]))
    out: Dict[str, Grid] = {}
    for name, grid in found:
        # the same grid under two names is one candidate, not two
        if grid is not None and grid not in out.values():
            out[name] = grid
    return out
