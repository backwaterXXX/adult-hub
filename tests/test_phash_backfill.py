"""Database tests for planning a pHash backfill batch."""

from __future__ import annotations

import json
import os
import unittest

from common.phash_backfill import (
    PHASH_ALGORITHM_VERSION,
    PHASH_DECODER_PROFILE,
    candidates,
    enqueue,
    estimate,
    history,
    plan,
)
from pg_helper import PgTestCase

GENERATOR = PHASH_ALGORITHM_VERSION + ":" + PHASH_DECODER_PROFILE


class BackfillPlanTest(PgTestCase):
    def _video(self, video_id: str, *, duration: int = 3600, cast=(), size=None):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, performers, categories, tags,"
            " duration, file_size_bytes)"
            " VALUES (%s, 'telegram', %s, %s::jsonb, '[]'::jsonb, '[]'::jsonb, %s, %s)",
            (video_id, video_id, json.dumps(list(cast)), duration, size),
        )

    def _fingerprinted(self, video_id: str, *, generator: str = GENERATOR):
        self.conn.execute(
            "INSERT INTO video_phash_provenance"
            " (video_id, fingerprint, generator_version, decoder_profile, submitted_by_user_id)"
            " VALUES (%s, '0123456789abcdef', %s, %s, 'test')",
            (video_id, generator, PHASH_DECODER_PROFILE),
        )

    def _job(self, video_id: str, *, state: str = "queued", duration_us: int = 3600_000_000):
        self.conn.execute(
            "INSERT INTO video_phash_jobs"
            " (id, video_id, algorithm_version, decoder_profile, duration_us,"
            "  submitted_by_user_id, job_kind, state)"
            " VALUES (%s, %s, %s, %s, %s, 'test', 'phash', %s)",
            ("job-" + video_id, video_id, PHASH_ALGORITHM_VERSION,
             PHASH_DECODER_PROFILE, duration_us, state),
        )

    def test_a_film_with_a_trusted_fingerprint_is_not_a_candidate(self):
        self._video("telegram:1:-100:1")
        self._video("telegram:1:-100:2")
        self._fingerprinted("telegram:1:-100:1")
        self.conn.commit()

        chosen = candidates(self.conn)

        self.assertEqual([film["video_id"] for film in chosen], ["telegram:1:-100:2"])

    def test_a_fingerprint_from_another_generator_still_needs_work(self):
        self._video("telegram:1:-100:1")
        self._fingerprinted("telegram:1:-100:1", generator="stash-phash-old:resolver-ffmpeg-v1")
        self.conn.commit()

        self.assertEqual(len(candidates(self.conn)), 1)

    def test_a_film_with_a_job_in_flight_is_left_alone(self):
        self._video("telegram:1:-100:1")
        self._video("telegram:1:-100:2")
        self._job("telegram:1:-100:1")
        self.conn.commit()

        chosen = candidates(self.conn)

        self.assertEqual([film["video_id"] for film in chosen], ["telegram:1:-100:2"])

    def test_a_finished_job_does_not_hide_a_film(self):
        self._video("telegram:1:-100:1")
        self._job("telegram:1:-100:1", state="failed")
        self.conn.commit()

        self.assertEqual(len(candidates(self.conn)), 1)

    def test_films_with_a_cast_are_planned_only_on_request(self):
        self._video("telegram:1:-100:1", cast=["Adam Awbride"])
        self._video("telegram:1:-100:2")
        self.conn.commit()

        self.assertEqual([film["video_id"] for film in candidates(self.conn)],
                         ["telegram:1:-100:2"])
        both = candidates(self.conn, include_with_cast=True)
        self.assertEqual(len(both), 2)

    def test_the_order_puts_what_people_watch_first(self):
        self._video("telegram:1:-100:1", duration=1800)
        self._video("telegram:1:-100:2", duration=5400)
        self.conn.execute(
            "INSERT INTO client_users (id, username, password_hash)"
            " VALUES ('u1', 'u1', 'x') ON CONFLICT DO NOTHING")
        self.conn.execute(
            "INSERT INTO client_user_favorites (user_id, video_id) VALUES ('u1', %s)",
            ("telegram:1:-100:1",))
        self.conn.commit()

        chosen = candidates(self.conn, order="popularity")
        self.assertEqual(chosen[0]["video_id"], "telegram:1:-100:1")
        self.assertEqual(chosen[0]["favourites"], 1)

        by_duration = candidates(self.conn, order="duration")
        self.assertEqual(by_duration[0]["video_id"], "telegram:1:-100:2")

    def test_the_limit_is_respected_and_validated(self):
        for index in range(3):
            self._video(f"telegram:1:-100:{index}")
        self.conn.commit()

        self.assertEqual(len(candidates(self.conn, limit=2)), 2)
        with self.assertRaises(ValueError):
            candidates(self.conn, order="vibes")

    def test_the_estimate_comes_from_finished_jobs(self):
        self._video("telegram:1:-100:1")
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind, bytes_read,"
            " processing_duration_ms, finished_at)"
            " VALUES ('job-1', 'telegram:1:-100:1', %s, %s, 3600000000, 'test', 'done',"
            "         'phash', 100000, 40000, CURRENT_TIMESTAMP)",
            (PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE))
        self.conn.commit()

        past = history(self.conn)
        self.assertEqual(past["jobs"], 1)
        self.assertEqual(past["avg_bytes"], 100000.0)

        report = estimate(10, past, budget=1_000_000)
        self.assertEqual(report["bytes"], 1_000_000)
        self.assertEqual(report["budget_days"], 1.0)
        self.assertEqual(report["worker_seconds"], 400)

    def test_an_estimate_without_history_says_so(self):
        report = estimate(10, {"jobs": 0, "avg_bytes": None, "avg_seconds": None,
                               "window_days": 30})
        self.assertIsNone(report["bytes"])
        self.assertIn("no finished job", report["basis"])

    def test_the_plan_answers_with_films_and_a_cost(self):
        self._video("telegram:1:-100:1")
        self.conn.commit()

        report = plan(self.conn, limit=5)

        self.assertEqual(report["films"], 1)
        self.assertEqual(report["candidates"][0]["video_id"], "telegram:1:-100:1")
        self.assertIn("estimate", report)

    def test_a_cancelled_film_is_planned_and_queued_again(self):
        from common.phash_jobs import cancel_job

        self._video("telegram:1:-100:1")
        self._job("telegram:1:-100:1")
        self.conn.commit()
        job_id = self.conn.execute(
            "SELECT id FROM video_phash_jobs WHERE video_id = 'telegram:1:-100:1'"
        ).fetchone()[0]
        self.assertEqual(cancel_job(os.environ["TEST_DATABASE_URL"], job_id), "cancelled")
        self.assertEqual(len(candidates(self.conn)), 1)

        report = enqueue(os.environ["TEST_DATABASE_URL"], candidates(self.conn))

        self.assertEqual(report["queued"], 1)
        state = self.conn.execute(
            "SELECT state FROM video_phash_jobs WHERE id = %s", (job_id,)).fetchone()[0]
        self.assertEqual(state, "queued")

    def test_queueing_puts_the_batch_behind_real_work(self):
        self._video("telegram:1:-100:1", duration=3600)
        self._video("telegram:1:-100:2", duration=1200)
        self.conn.commit()
        url = os.environ["TEST_DATABASE_URL"]
        chosen = candidates(self.conn, order="id")

        report = enqueue(url, chosen)

        self.assertEqual(report["queued"], 2)
        self.assertEqual(report["queued_films"][0]["video_id"], "telegram:1:-100:1")
        rows = self.conn.execute(
            "SELECT video_id, job_kind, state, priority, duration_us FROM video_phash_jobs"
            " ORDER BY video_id, job_kind").fetchall()
        self.assertEqual([(row[0], row[1], row[2], row[3]) for row in rows],
                         [("telegram:1:-100:1", "phash", "queued", 200),
                          ("telegram:1:-100:1", "thumbnail", "queued", 200),
                          ("telegram:1:-100:2", "phash", "queued", 200),
                          ("telegram:1:-100:2", "thumbnail", "queued", 200)])
        self.assertEqual(rows[0][4], 3600_000_000)


if __name__ == "__main__":
    unittest.main()
