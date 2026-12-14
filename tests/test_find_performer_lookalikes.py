"""Grouping tests for the performer lookalike finder."""

from __future__ import annotations

import unittest

import numpy as np

from tools.find_performer_lookalikes import build_groups, gallery_matrix


def _pair(a, b, centroid, individual=None):
    return {"a": a, "b": b, "centroid_cosine": centroid, "individual_median": individual}


class BuildGroupsTests(unittest.TestCase):
    def test_pair_below_both_thresholds_is_not_grouped(self):
        groups = build_groups(["a", "b"], [_pair("a", "b", 0.40, 0.20)],
                              centroid_threshold=0.60, individual_threshold=0.45)
        self.assertEqual(groups, [])

    def test_centroid_signal_alone_creates_a_group(self):
        groups = build_groups(["a", "b"], [_pair("a", "b", 0.85, 0.10)],
                              centroid_threshold=0.60, individual_threshold=0.45)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["members"], ["a", "b"])
        self.assertEqual(groups[0]["reasons"], ["centroid>=0.6"])

    def test_photo_level_signal_alone_creates_a_group(self):
        groups = build_groups(["a", "b"], [_pair("a", "b", 0.30, 0.55)],
                              centroid_threshold=0.60, individual_threshold=0.45)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["reasons"], ["individual_median>=0.45"])

    def test_missing_individual_median_never_triggers_the_photo_signal(self):
        groups = build_groups(["a", "b"], [_pair("a", "b", 0.30, None)],
                              centroid_threshold=0.60, individual_threshold=0.45)
        self.assertEqual(groups, [])

    def test_transitive_chain_becomes_one_group(self):
        pairs = [_pair("a", "b", 0.70), _pair("b", "c", 0.65), _pair("a", "c", 0.20)]

        groups = build_groups(["a", "b", "c"], pairs,
                              centroid_threshold=0.60, individual_threshold=0.45)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["members"], ["a", "b", "c"])
        self.assertEqual(groups[0]["size"], 3)

    def test_separate_pairs_stay_separate_groups(self):
        pairs = [_pair("a", "b", 0.70), _pair("c", "d", 0.70)]

        groups = build_groups(["a", "b", "c", "d"], pairs,
                              centroid_threshold=0.60, individual_threshold=0.45)

        self.assertEqual([group["members"] for group in groups], [["a", "b"], ["c", "d"]])

    def test_group_reports_the_strongest_signals_in_the_cluster(self):
        pairs = [_pair("a", "b", 0.62, 0.30), _pair("b", "c", 0.85, 0.50)]

        groups = build_groups(["a", "b", "c"], pairs,
                              centroid_threshold=0.60, individual_threshold=0.45)

        self.assertEqual(groups[0]["max_centroid_cosine"], 0.85)
        self.assertEqual(groups[0]["max_individual_median"], 0.5)
        self.assertEqual(groups[0]["reasons"],
                         ["centroid>=0.6", "individual_median>=0.45"])

    def test_larger_groups_sort_first(self):
        pairs = [_pair("a", "b", 0.70), _pair("b", "c", 0.70), _pair("d", "e", 0.95)]

        groups = build_groups(["a", "b", "c", "d", "e"], pairs,
                              centroid_threshold=0.60, individual_threshold=0.45)

        self.assertEqual(groups[0]["size"], 3)
        self.assertEqual(groups[1]["size"], 2)

    def test_empty_input_yields_no_groups(self):
        self.assertEqual(build_groups([], [], centroid_threshold=0.6,
                                      individual_threshold=0.45), [])


class GalleryMatrixTests(unittest.TestCase):
    def test_rows_are_normalized_and_keep_their_dimensions(self):
        vectors = [(np.asarray([3.0, 4.0], dtype="<f4").tobytes(), 2),
                   (np.asarray([0.0, 5.0], dtype="<f4").tobytes(), 2)]

        matrix = gallery_matrix(vectors)

        self.assertEqual(matrix.shape, (2, 2))
        self.assertAlmostEqual(float(matrix[0, 0]), 0.6, places=6)
        self.assertAlmostEqual(float(matrix[0, 1]), 0.8, places=6)
        self.assertAlmostEqual(float(np.linalg.norm(matrix[1])), 1.0, places=6)

    def test_gallery_without_photos_is_empty(self):
        self.assertEqual(gallery_matrix([]).shape, (0, 0))

    def test_zero_vector_does_not_divide_by_zero(self):
        matrix = gallery_matrix([(np.zeros(4, dtype="<f4").tobytes(), 4)])

        self.assertTrue(np.all(np.isfinite(matrix)))


if __name__ == "__main__":
    unittest.main()
