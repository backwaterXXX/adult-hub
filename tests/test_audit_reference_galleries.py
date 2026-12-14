"""The gallery audit separates lookalikes from profiles that may be one person."""

from __future__ import annotations

import unittest

import numpy as np

from tools.audit_reference_galleries import _separation


def _centroid(*values: float) -> bytes:
    vector = np.asarray(values, dtype="<f4")
    return vector.tobytes()


class SeparationTest(unittest.TestCase):
    def _galleries(self):
        return [
            ("stashdb:a", "Drake Von", _centroid(1.0, 0.0), 2),
            ("stashdb:b", "Silas Brooks", _centroid(0.8, 0.6), 2),
            ("stashdb:c", "Adam Awbride", _centroid(-1.0, 0.0), 2),
        ]

    def test_a_pair_that_scores_like_one_face_is_reported_apart_from_lookalikes(self):
        report = _separation(None, self._galleries())

        self.assertEqual(report["above_alias_threshold"], 1)
        self.assertEqual([pair["performers"] for pair in report["alias_pairs"]],
                         [["Drake Von", "Silas Brooks"]])
        self.assertAlmostEqual(report["maximum"], 0.80, places=3)
        # The lookalike count is a different question from an alias: the pair of
        # strangers sits near zero here, so only the alias counts in this fixture.
        self.assertEqual(report["above_intra_gallery_threshold"], 1)

    def test_the_threshold_is_configurable_and_the_buckets_are_counted(self):
        report = _separation(None, self._galleries(), alias_threshold=0.90)

        self.assertEqual(report["above_alias_threshold"], 0)
        self.assertEqual(report["alias_pairs"], [])
        self.assertEqual(report["pairs_by_threshold"]["0.8"], 1)
        self.assertEqual(report["pairs_by_threshold"]["0.5"], 1)

    def test_a_single_gallery_reports_nothing_to_compare(self):
        report = _separation(None, self._galleries()[:1])

        self.assertIsNone(report["maximum"])
        self.assertEqual(report["top_pairs"], [])


if __name__ == "__main__":
    unittest.main()
