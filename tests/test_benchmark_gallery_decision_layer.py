"""Unit tests for the decision-layer benchmark helpers (no database)."""

from __future__ import annotations

import unittest

import numpy as np

from tools.benchmark_gallery_decision_layer import leave_one_out, sample_photos


class SamplePhotosTest(unittest.TestCase):
    def test_keeps_whole_small_galleries(self) -> None:
        photos = {"a": np.ones((2, 4), dtype=np.float32), "b": np.ones((1, 4), dtype=np.float32)}
        sample = sample_photos(photos, 100)
        self.assertEqual(len(sample), 3)
        self.assertEqual(sorted(index for performer_id, index in sample if performer_id == "a"),
                         [0, 1])

    def test_spreads_across_performers(self) -> None:
        photos = {performer_id: np.ones((10, 4), dtype=np.float32) for performer_id in ("a", "b")}
        sample = sample_photos(photos, 6)
        self.assertEqual(len(sample), 6)
        self.assertEqual(len({performer_id for performer_id, _index in sample}), 2)
        self.assertEqual(len({index for performer_id, index in sample if performer_id == "a"}), 3)

    def test_indices_are_unique_per_gallery(self) -> None:
        photos = {"a": np.ones((7, 4), dtype=np.float32)}
        sample = sample_photos(photos, 5)
        self.assertEqual(len(sample), 5)
        self.assertEqual(len({index for _performer_id, index in sample}), 5)


class LeaveOneOutTest(unittest.TestCase):
    def test_removes_only_the_photo(self) -> None:
        vectors = np.asarray([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
        centroid = leave_one_out(vectors, 0)
        self.assertIsNotNone(centroid)
        self.assertAlmostEqual(float(centroid[0]), 0.0, places=5)
        self.assertAlmostEqual(float(centroid[1]), 1.0, places=5)

    def test_single_photo_has_no_centroid(self) -> None:
        self.assertIsNone(leave_one_out(np.asarray([[1.0, 0.0]], dtype=np.float32), 0))

    def test_result_is_normalized(self) -> None:
        vectors = np.asarray([[3.0, 4.0], [1.0, 0.0], [0.0, 2.0]], dtype=np.float32)
        centroid = leave_one_out(vectors, 0)
        self.assertAlmostEqual(float(np.linalg.norm(centroid)), 1.0, places=5)


if __name__ == "__main__":
    unittest.main()
