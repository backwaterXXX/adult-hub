"""The pipeline report explains percentiles even for a tiny sample."""

from __future__ import annotations

import unittest

from tools.report_face_pipeline import percentile


class PercentileTest(unittest.TestCase):
    def test_an_empty_sample_has_no_percentile(self):
        self.assertIsNone(percentile([], 0.5))

    def test_a_single_sample_is_its_own_median(self):
        self.assertEqual(percentile([2.8], 0.5), 2.8)
        self.assertEqual(percentile([2.8], 0.9), 2.8)

    def test_the_median_of_an_odd_sample_is_the_middle_value(self):
        self.assertEqual(percentile([5.0, 1.0, 3.0], 0.5), 3.0)

    def test_the_bounds_are_the_smallest_and_largest_values(self):
        values = [128.2, 2.8, 30.0]
        self.assertEqual(percentile(values, 0.0), 2.8)
        self.assertEqual(percentile(values, 1.0), 128.2)

    def test_a_high_share_never_indexes_past_the_sample(self):
        # Two analyses are the production reality today; p90 must not raise.
        self.assertEqual(percentile([2.8, 128.2], 0.9), 128.2)


if __name__ == "__main__":
    unittest.main()
