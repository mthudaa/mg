"""Analog matching: circuit symmetry, unit-cell patterns and their scoring.

``symmetry``  half-circuit symmetry of a netlist (pairs, axis devices)
``patterns``  unit-cell assignment grids (interdigitated, common centroid)
``scoring``   gradient-induced mismatch of a pattern, and of a placed pair

All three are pure Python — no layout, no EDA tool — so every rule in them is
covered by a unit test that runs in milliseconds.
"""

from mg.matching.symmetry import SymPair, SymmetryPlan, extract_symmetry, from_context
from mg.matching.patterns import (
    DUMMY,
    candidates,
    clustered,
    common_centroid_1d,
    common_centroid_2d,
    interdigitated,
    render,
    unit_counts,
    with_dummies,
)
from mg.matching.scoring import (
    PatternScore,
    best_pattern,
    centroid_error,
    centroids,
    gradient_mismatch,
    pair_symmetry_error,
    rank_patterns,
    score_pattern,
    second_moment_error,
)

__all__ = [
    "SymPair",
    "SymmetryPlan",
    "extract_symmetry",
    "from_context",
    "DUMMY",
    "candidates",
    "clustered",
    "common_centroid_1d",
    "common_centroid_2d",
    "interdigitated",
    "render",
    "unit_counts",
    "with_dummies",
    "PatternScore",
    "best_pattern",
    "centroid_error",
    "centroids",
    "gradient_mismatch",
    "pair_symmetry_error",
    "rank_patterns",
    "score_pattern",
    "second_moment_error",
]
