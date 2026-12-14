"""Database tests for the stored shadow face decisions."""

from __future__ import annotations

import unittest

from common.video_face_decisions import (
    FaceDecisionRecord,
    decision_summary,
    record_decision,
)
from pg_helper import PgTestCase


class FaceDecisionRecordTest(unittest.TestCase):
    def test_builds_from_a_decide_result(self):
        record = FaceDecisionRecord.from_decision(
            job_id="p-1", video_id="telegram:1:2:3", model_version="yunet:v1",
            threshold=0.6, required_margin=0.1,
            decision={"level": "auto", "reason": "unambiguous",
                      "performer_id": "stashdb:abc", "score": 0.8123,
                      "margin": 0.31, "support": 2},
            frames={"frames_in": 25, "frames_without_face": 9, "frames_multiple_faces": 2,
                    "frames_small_face": 3, "frames_invalid": 0, "faces_usable": 11},
        )
        self.assertEqual(record.level, "auto")
        self.assertEqual(record.performer_id, "stashdb:abc")
        self.assertEqual(record.score, 0.8123)
        self.assertEqual(record.score_margin, 0.31)
        self.assertEqual(record.faces_usable, 11)
        self.assertEqual(record.frames_multiple_faces, 2)

    def test_missing_numbers_become_none_not_zero(self):
        record = FaceDecisionRecord.from_decision(
            job_id="p-2", video_id="telegram:1:2:4", model_version="yunet:v1",
            threshold=0.6, required_margin=0.1,
            decision={"level": "no_result", "reason": "below_threshold",
                      "score": None, "margin": None},
            frames={},
        )
        self.assertIsNone(record.score)
        self.assertIsNone(record.score_margin)
        self.assertIsNone(record.performer_id)
        self.assertEqual(record.support, 0)


class RecordDecisionTest(PgTestCase):
    def _job(self, conn, job_id: str, video_id: str) -> None:
        conn.execute(
            "INSERT INTO videos (id, provider, duration, file_size_bytes) "
            "VALUES (%s, 'telegram', 1200, 1000) ON CONFLICT (id) DO NOTHING",
            (video_id,),
        )
        conn.execute(
            """
            INSERT INTO video_phash_jobs
                (id, video_id, algorithm_version, decoder_profile, duration_us,
                 submitted_by_user_id, job_kind, state)
            VALUES (%s, %s, 'test-v2', 'resolver-ffmpeg-stash-v2', 1200000000, 'admin', 'phash', 'done')
            ON CONFLICT (id) DO NOTHING
            """,
            (job_id, video_id),
        )

    def _record(self, job_id: str, video_id: str, **overrides) -> FaceDecisionRecord:
        values = {
            "job_id": job_id, "video_id": video_id, "model_version": "yunet:v1",
            "threshold": 0.6, "required_margin": 0.1, "level": "auto",
            "reason": "unambiguous", "performer_id": None, "score": 0.8,
            "score_margin": 0.3, "support": 2, "frames_in": 25,
            "frames_without_face": 9, "frames_multiple_faces": 0,
            "frames_small_face": 3, "frames_invalid": 0, "faces_usable": 13,
        }
        values.update(overrides)
        return FaceDecisionRecord(**values)

    def test_records_a_decision_once_per_job(self):
        job_id, video_id = "p-face-1", "telegram:-1:2:3"
        self._job(self.conn, job_id, video_id)

        self.assertTrue(record_decision(self.conn, self._record(job_id, video_id)))
        self.assertFalse(record_decision(self.conn, self._record(
            job_id, video_id, level="no_result", reason="below_threshold")))

        row = self.conn.execute(
            "SELECT level, reason, support FROM video_face_decisions WHERE job_id=%s",
            (job_id,)).fetchone()
        self.assertEqual(tuple(row), ("auto", "unambiguous", 2))

    def test_rejects_an_unknown_level(self):
        job_id, video_id = "p-face-2", "telegram:-1:2:4"
        self._job(self.conn, job_id, video_id)
        with self.assertRaises(ValueError):
            record_decision(self.conn, self._record(job_id, video_id, level="maybe"))

    def test_summary_counts_levels_and_reasons(self):
        self._job(self.conn, "p-face-3", "telegram:-1:2:5")
        self._job(self.conn, "p-face-4", "telegram:-1:2:6")
        record_decision(self.conn, self._record("p-face-3", "telegram:-1:2:5"))
        record_decision(self.conn, self._record(
            "p-face-4", "telegram:-1:2:6", level="no_result", reason="below_threshold",
            performer_id=None, score=0.51, score_margin=0.05, support=0))

        summary = decision_summary(self.conn, since_days=1)

        levels = {row["level"]: row for row in summary["by_level"]}
        self.assertEqual(levels["auto"]["decisions"], 1)
        self.assertEqual(levels["no_result"]["decisions"], 1)
        self.assertAlmostEqual(levels["no_result"]["mean_score"], 0.51, places=3)
        reasons = {row["reason"]: row["decisions"] for row in summary["by_reason"]}
        self.assertEqual(reasons["below_threshold"], 1)


if __name__ == "__main__":
    unittest.main()
