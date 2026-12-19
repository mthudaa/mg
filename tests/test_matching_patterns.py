"""Unit-cell patterns and their gradient scoring (mg.matching).

Every claim a pattern makes — "this cancels a linear gradient" — is checked
here against the gradient model directly, not asserted from its name.
"""
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg.matching import patterns as P  # noqa: E402
from mg.matching import scoring as S  # noqa: E402

RATIOS = [{"A": 1, "B": 1}, {"A": 2, "B": 2}, {"A": 4, "B": 4}, {"A": 8, "B": 8},
          {"A": 2, "B": 4}, {"A": 2, "B": 8}, {"A": 1, "B": 2}, {"A": 1, "B": 4},
          {"A": 2, "B": 2, "C": 2}, {"A": 2, "B": 4, "C": 8}]


class Patterns(unittest.TestCase):

    def test_named_shapes(self):
        self.assertEqual(P.clustered({"A": 2, "B": 2}), [["A", "A", "B", "B"]])
        self.assertEqual(P.interdigitated({"A": 2, "B": 2}), [["A", "B", "A", "B"]])
        self.assertEqual(P.common_centroid_1d({"A": 2, "B": 2}), [["B", "A", "A", "B"]])
        self.assertEqual(P.common_centroid_2d({"A": 2, "B": 2}), [["A", "B"], ["B", "A"]])

    def test_single_unit_goes_to_the_middle(self):
        self.assertEqual(P.interdigitated({"A": 1, "B": 3}), [["B", "A", "B", "B"]])
        self.assertEqual(P.common_centroid_1d({"A": 1, "B": 4}), [["B", "B", "A", "B", "B"]])

    def test_every_pattern_preserves_unit_counts(self):
        for counts in RATIOS:
            for name, grid in P.candidates(counts, max_rows=4).items():
                self.assertEqual(P.unit_counts(grid), counts, f"{name} {counts}")

    def test_one_d_common_centroid_is_mirror_symmetric(self):
        for counts in RATIOS:
            grid = P.common_centroid_1d(counts)
            if grid is None:
                continue
            self.assertEqual(grid[0], grid[0][::-1], counts)

    def test_two_d_common_centroid_is_point_symmetric(self):
        for counts in RATIOS:
            for rows in (2, 3, 4):
                grid = P.common_centroid_2d(counts, rows)
                if grid is None:
                    continue
                flipped = [row[::-1] for row in grid[::-1]]
                self.assertEqual(grid, flipped, f"{counts} rows={rows}")
                self.assertTrue(all(len(r) == len(grid[0]) for r in grid))

    def test_impossible_patterns_return_none_instead_of_an_approximation(self):
        # two odd devices cannot both be centred on one row
        self.assertIsNone(P.common_centroid_1d({"A": 1, "B": 1}))
        self.assertIsNone(P.common_centroid_1d({"A": 3, "B": 5}))
        # one unit each cannot fill a 2-row point-symmetric grid
        self.assertIsNone(P.common_centroid_2d({"A": 1, "B": 1}))
        # 6 units do not divide into 4 rows
        self.assertIsNone(P.common_centroid_2d({"A": 2, "B": 4}, rows=4))

    def test_nine_unit_array_puts_the_odd_device_in_the_centre(self):
        grid = P.common_centroid_2d({"Q1": 1, "Q2": 8}, rows=3)
        self.assertEqual(grid[1][1], "Q1")
        self.assertEqual(P.unit_counts(grid), {"Q1": 1, "Q2": 8})

    def test_dummies(self):
        grid = P.with_dummies([["A", "B", "B", "A"]])
        self.assertEqual(grid, [["-", "A", "B", "B", "A", "-"]])
        self.assertEqual(P.unit_counts(grid), {"A": 2, "B": 2})
        ring = P.with_dummies([["A", "B"], ["B", "A"]], ring=True)
        self.assertEqual(len(ring), 4)
        self.assertEqual(ring[0], ["-"] * 4)
        self.assertEqual(S.edge_exposed(ring), 0)

    def test_bad_counts_are_rejected(self):
        for bad in ({"A": 0, "B": 2}, {"A": 1.5, "B": 2}, {"-": 2, "B": 2}, {}):
            with self.assertRaises(ValueError):
                P.interdigitated(bad)

    def test_deterministic(self):
        for counts in RATIOS:
            self.assertEqual(P.candidates(counts), P.candidates(dict(counts)))


class Scoring(unittest.TestCase):

    def test_abba_cancels_a_linear_gradient_along_the_row(self):
        grid = P.common_centroid_1d({"A": 2, "B": 2})
        self.assertAlmostEqual(S.centroid_error(grid), 0.0)
        self.assertAlmostEqual(S.gradient_mismatch(grid, linear=0.01, angle_deg=0), 0.0)

    def test_abab_does_not(self):
        grid = P.interdigitated({"A": 2, "B": 2})
        self.assertAlmostEqual(S.centroid_error(grid), 1.0)        # one pitch
        self.assertAlmostEqual(S.gradient_mismatch(grid, linear=0.01, angle_deg=0), 0.01)

    def test_clustered_is_worst(self):
        counts = {"A": 4, "B": 4}
        lin = {n: S.gradient_mismatch(g, linear=0.01) for n, g in P.candidates(counts).items()}
        self.assertGreater(lin["clustered"], lin["interdigitated"])
        self.assertGreater(lin["interdigitated"], lin["common_centroid_1d"])
        self.assertAlmostEqual(lin["common_centroid_1d"], 0.0)

    def test_cross_quad_cancels_linear_gradients_in_every_direction(self):
        grid = P.common_centroid_2d({"A": 2, "B": 2})
        for angle in range(0, 360, 15):
            self.assertAlmostEqual(
                S.gradient_mismatch(grid, linear=0.02, angle_deg=angle, pitch_y=3.0), 0.0,
                msg=f"angle {angle}")

    def test_every_common_centroid_pattern_has_zero_centroid_error(self):
        for counts in RATIOS:
            for name, grid in P.candidates(counts, max_rows=4).items():
                if name.startswith("common_centroid"):
                    self.assertAlmostEqual(S.centroid_error(grid, 2.5, 7.0), 0.0,
                                           msg=f"{name} {counts}")

    def test_common_centroid_does_not_cancel_a_quadratic_gradient(self):
        # B A A B: the A units are near the centre, the B units far from it.
        grid = P.common_centroid_1d({"A": 2, "B": 2})
        self.assertGreater(S.gradient_mismatch(grid, quadratic=0.01), 0.0)
        self.assertGreater(S.second_moment_error(grid), 0.0)

    def test_centred_quadratic_alone_does_not_separate_clustered_halves(self):
        # A A A A | B B B B is its own mirror image, so a bowl centred on the
        # array treats both halves alike. It is the *linear* part of an
        # off-centre bowl that ruins a clustered layout — which is why the
        # two terms are scored separately and then added.
        grid = P.clustered({"A": 4, "B": 4})
        self.assertAlmostEqual(S.gradient_mismatch(grid, quadratic=0.01), 0.0)
        self.assertGreater(S.gradient_mismatch(grid, linear=0.01), 0.0)

    def test_balanced_row_cancels_linear_and_quadratic(self):
        grid = P.balanced_1d({"A": 4, "B": 4})
        self.assertEqual(grid, [list("ABBABAAB")])
        self.assertAlmostEqual(S.centroid_error(grid), 0.0)
        self.assertAlmostEqual(S.second_moment_error(grid), 0.0)
        self.assertAlmostEqual(S.gradient_mismatch(grid, linear=0.01), 0.0)
        self.assertAlmostEqual(S.gradient_mismatch(grid, quadratic=0.01), 0.0)

    def test_balanced_row_is_never_worse_than_any_other_single_row(self):
        for counts in RATIOS:
            best = P._row_cost(P.balanced_1d(counts)[0])
            for name in ("clustered", "interdigitated", "common_centroid_1d"):
                grid = getattr(P, name)(counts)
                if grid is not None:
                    self.assertLessEqual(best, P._row_cost(grid[0]), f"{name} {counts}")

    def test_balanced_two_units_each_is_abba(self):
        self.assertEqual(P.balanced_1d({"A": 2, "B": 2}), [list("ABBA")])

    def test_swap_search_is_used_beyond_the_enumeration_limit(self):
        counts = {"A": 4, "B": 4}
        limit = P.EXHAUSTIVE_LIMIT
        try:
            P.EXHAUSTIVE_LIMIT = 1                 # force the swap search
            searched = P.balanced_1d(counts)
        finally:
            P.EXHAUSTIVE_LIMIT = limit
        self.assertEqual(P.unit_counts(searched), counts)
        # a local search may stop short of the optimum, but never above its seed
        self.assertLessEqual(P._row_cost(searched[0]),
                             P._row_cost(P.common_centroid_1d(counts)[0]))
        self.assertGreaterEqual(P._row_cost(searched[0]),
                                P._row_cost(P.balanced_1d(counts)[0]))

    def test_ratioed_mirror_common_centroid(self):
        grid = P.common_centroid_1d({"A": 2, "B": 8})
        self.assertAlmostEqual(S.centroid_error(grid), 0.0)
        self.assertAlmostEqual(S.gradient_mismatch(grid, linear=0.05, angle_deg=0), 0.0)

    def test_dummies_do_not_move_centroids(self):
        grid = P.common_centroid_1d({"A": 2, "B": 2})
        self.assertAlmostEqual(S.centroid_error(P.with_dummies(grid)), 0.0)
        self.assertEqual(S.edge_exposed(grid), 2)
        self.assertEqual(S.edge_exposed(P.with_dummies(grid)), 0)

    def test_pitch_scales_the_error(self):
        grid = P.interdigitated({"A": 1, "B": 1})
        self.assertAlmostEqual(S.centroid_error(grid, pitch_x=4.0), 4.0)

    def test_ranking_prefers_what_cancels_more(self):
        ranked = S.rank_patterns({"A": 4, "B": 4})
        names = [s.name for s in ranked]
        # one row that cancels both terms beats two rows that do the same
        self.assertEqual(names[0], "balanced_1d")
        self.assertAlmostEqual(ranked[0].total, 0.0)
        self.assertEqual(names[-1], "clustered")
        totals = [s.total for s in ranked]
        self.assertEqual(totals, sorted(totals))
        self.assertLess(names.index("common_centroid_1d"), names.index("interdigitated"))

    def test_ranking_respects_the_aspect_limit(self):
        ranked = S.rank_patterns({"A": 8, "B": 8}, pitch_x=1.0, pitch_y=1.0, max_aspect=4.0)
        self.assertTrue(ranked)
        for s in ranked:
            self.assertLessEqual(max(s.cols, s.rows) / min(s.cols, s.rows), 4.0)

    def test_single_unit_pair_has_only_side_by_side(self):
        # nf=1 devices: no array is possible. Every pattern collapses to the
        # same A B row, and it is offered once, not once per name.
        ranked = S.rank_patterns({"A": 1, "B": 1})
        self.assertEqual([s.grid for s in ranked], [[["A", "B"]]])

    def test_adjacency_counts_shareable_diffusion(self):
        self.assertEqual(S.adjacency([["A", "A", "B", "B"]]), 2)
        self.assertEqual(S.adjacency([["B", "A", "A", "B"]]), 1)
        self.assertEqual(S.adjacency([["A", "B", "A", "B"]]), 0)

    def test_pair_symmetry_error(self):
        e = S.pair_symmetry_error((-5.0, 0.0, -1.0, 3.0), (1.0, 0.0, 5.0, 3.0), axis_x=0.0)
        self.assertEqual(e, {"axis_offset": 0.0, "dy": 0.0, "separation": 6.0,
                             "size_mismatch": 0.0})
        e = S.pair_symmetry_error((-5.0, 0.0, -1.0, 3.0), (2.0, 1.0, 6.0, 4.0), axis_x=0.0)
        self.assertAlmostEqual(e["axis_offset"], 0.5)
        self.assertAlmostEqual(e["dy"], 1.0)


if __name__ == "__main__":
    unittest.main()
