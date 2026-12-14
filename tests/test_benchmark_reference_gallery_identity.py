"""Threshold-sweep tests for the gallery identity benchmark."""

from __future__ import annotations

import unittest

from tools.benchmark_reference_gallery_identity import split_for, summarize


def _record(top1, top2, *, performer_id="stashdb:abc", labelled=True,
            faces=1, split="development"):
    return {
        "video_id": f"v-{top1}-{top2}",
        "performer_id": performer_id,
        "split": split,
        "labelled": labelled,
        "faces": faces,
        "top1": top1,
        "top2": top2,
        "top1_performer": performer_id if labelled else "stashdb:other",
    }


class SummarizeTests(unittest.TestCase):
    def test_claims_need_both_threshold_and_margin(self):
        records = [
            _record(0.70, 0.40),   # confident
            _record(0.70, 0.68),   # high score, no separation
            _record(0.30, 0.10),   # below threshold
        ]

        result = summarize(records, thresholds=(0.60,), margins=(0.10,))

        row = result["operating_points"]["development"][0]
        self.assertEqual((row["claimed"], row["correct"], row["precision"]), (1, 1, 1.0))
        self.assertAlmostEqual(row["coverage"], round(1 / 3, 4))

    def test_negative_samples_price_a_guess_as_wrong(self):
        records = [
            _record(0.80, 0.20),
            _record(0.80, 0.20, performer_id=None, labelled=False),
        ]

        result = summarize(records, thresholds=(0.60,), margins=(0.10,))

        row = result["operating_points"]["development"][0]
        self.assertEqual((row["claimed"], row["correct"]), (2, 1))
        self.assertEqual(row["precision"], 0.5)

    def test_mislabelled_claim_is_not_credited(self):
        record = _record(0.80, 0.10)
        record["top1_performer"] = "stashdb:someone-else"

        result = summarize([record], thresholds=(0.60,), margins=(0.10,))

        row = result["operating_points"]["development"][0]
        self.assertEqual((row["claimed"], row["correct"], row["precision"]), (1, 0, 0.0))

    def test_thumbnails_without_a_face_never_count(self):
        records = [_record(0.90, 0.10, faces=0), _record(0.90, 0.10)]

        result = summarize(records, thresholds=(0.60,), margins=(0.0,))

        self.assertEqual(result["videos_with_face"], 1)
        self.assertEqual(result["videos_without_face"], 1)
        row = result["operating_points"]["development"][0]
        self.assertEqual(row["claimed"], 1)
        self.assertEqual(row["coverage"], 1.0)

    def test_splits_are_reported_separately(self):
        records = [_record(0.90, 0.10),
                   _record(0.90, 0.10, split="holdout")]

        result = summarize(records, thresholds=(0.60,), margins=(0.0,))

        self.assertEqual(result["operating_points"]["development"][0]["claimed"], 1)
        self.assertEqual(result["operating_points"]["holdout"][0]["claimed"], 1)

    def test_empty_sample_reports_nothing_claimed(self):
        result = summarize([], thresholds=(0.5,), margins=(0.0,))

        self.assertEqual(result["videos"], 0)
        self.assertEqual(result["operating_points"], {})

    def test_split_assignment_is_stable_and_performer_based(self):
        self.assertEqual(split_for("stashdb:abc"), split_for("stashdb:abc"))
        splits = {split_for(f"stashdb:{index}") for index in range(200)}
        self.assertEqual(splits, {"development", "holdout"})


if __name__ == "__main__":
    unittest.main()
