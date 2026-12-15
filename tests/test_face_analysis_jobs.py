"""The face analysis queue: one row per job, a claim nobody can double-take."""

from __future__ import annotations

import unittest

import os
import tempfile
import time

from common.face_analysis_jobs import (
    abandon,
    claim_next,
    enqueue,
    finish,
    orphan_dirs,
    pending_rows,
    queue_stats,
    stale_dirs,
)
from pg_helper import PgTestCase

VIDEO = "telegram:-100:3:9301"


class FaceAnalysisQueueTest(PgTestCase):
    def _video(self, video_id: str = VIDEO) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename)"
            " VALUES (%s, 'telegram', 'A Film', 'a-film.mp4')"
            " ON CONFLICT (id) DO NOTHING", (video_id,))

    def _job(self, job_id: str = "p-1", *, video_id: str = VIDEO) -> None:
        self._video(video_id)
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind)"
            " VALUES (%s, %s, 'stash-v1', 'default', 600000000, 'test', 'done', 'phash')"
            " ON CONFLICT (id) DO NOTHING", (job_id, video_id))

    def test_enqueue_files_one_row_and_a_repeat_replaces_it(self):
        self._job()
        first = enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames-a")
        second = enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames-b")
        self.conn.commit()

        self.assertEqual(first["state"], "queued")
        self.assertEqual(second["state"], "queued")
        rows = pending_rows(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["frames_dir"], "/tmp/frames-b",
                         "the newest attempt is the one that owns the frames")

    def test_a_claim_moves_the_row_and_counts_the_attempt(self):
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames")
        self.conn.commit()

        claimed = claim_next(self.conn)
        self.conn.commit()
        self.assertEqual(claimed["job_id"], "p-1")
        self.assertEqual(claimed["attempts"], 1)
        self.assertIsNone(claim_next(self.conn), "a claimed row is not handed out twice")

        row = self.conn.execute(
            "SELECT state, started_at IS NOT NULL FROM video_face_analysis_jobs"
            " WHERE job_id = 'p-1'").fetchone()
        self.assertEqual((row[0], bool(row[1])), ("processing", True))

    def test_a_claim_is_stamped_when_it_happens_not_when_the_poll_began(self):
        """A worker holds one transaction open, so CURRENT_TIMESTAMP would lie.

        The claim runs two seconds into a poll; its start must be that moment, or
        a farmer-looking ``started_at`` in the past would make the queue's own
        history unreadable.
        """
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames")
        self.conn.commit()

        self.conn.execute("SELECT pg_sleep(2)")
        claim_next(self.conn)
        row = self.conn.execute(
            "SELECT clock_timestamp() - started_at FROM video_face_analysis_jobs"
            " WHERE job_id = 'p-1'").fetchone()
        self.assertLess(row[0].total_seconds(), 0.5,
                        "started_at is the statement's clock, not the poll's")

    def test_finishing_records_the_decision_and_is_terminal(self):
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames")
        self.conn.commit()
        claim_next(self.conn)
        self.conn.commit()

        self.assertTrue(finish(self.conn, "p-1", state="done", level="auto",
                               reason="unambiguous"))
        self.conn.commit()
        self.assertFalse(finish(self.conn, "p-1", state="done", level="auto"),
                         "a closed row cannot be closed twice")
        row = self.conn.execute(
            "SELECT state, level, reason, finished_at IS NOT NULL"
            " FROM video_face_analysis_jobs WHERE job_id = 'p-1'").fetchone()
        self.assertEqual((row[0], row[1], row[2], bool(row[3])),
                         ("done", "auto", "unambiguous", True))

    def test_a_finished_state_must_be_one_of_the_terminal_ones(self):
        self._job()
        with self.assertRaises(ValueError):
            finish(self.conn, "p-1", state="processing")

    def test_an_abandoned_claim_returns_to_the_queue_with_its_reason(self):
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames")
        self.conn.commit()
        claim_next(self.conn)
        self.conn.commit()

        abandon(self.conn, "p-1", error="OSError")
        self.conn.commit()
        rows = pending_rows(self.conn)
        self.assertEqual(rows[0]["state"], "queued")
        self.assertEqual(rows[0]["error"], "OSError")

    def test_stale_directories_are_the_ones_left_behind(self):
        other = "telegram:-100:3:9302"
        self._job("p-old", video_id=VIDEO)
        self._job("p-new", video_id=other)
        enqueue(self.conn, job_id="p-old", video_id=VIDEO, frames_dir="/tmp/old")
        enqueue(self.conn, job_id="p-new", video_id=other, frames_dir="/tmp/new")
        self.conn.execute(
            "UPDATE video_face_analysis_jobs SET updated_at = CURRENT_TIMESTAMP"
            " - interval '48 hours' WHERE job_id = 'p-old'")
        self.conn.commit()

        self.assertEqual(stale_dirs(self.conn, hours=24), ["/tmp/old"])

    def test_a_directory_no_row_ever_named_is_an_orphan(self):
        """A worker killed before filing its row leaves a directory nobody owns."""
        root = tempfile.mkdtemp(prefix="ml-root-")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        self._job()
        known = os.path.join(root, "ml-job-known")
        orphan = os.path.join(root, "ml-job-orphan")
        fresh = os.path.join(root, "ml-job-fresh")
        for path in (known, orphan, fresh):
            os.makedirs(path)
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir=known)
        self.conn.commit()
        old = time.time() - 48 * 3600
        for path in (known, orphan):
            os.utime(path, (old, old))

        found = orphan_dirs(self.conn, root, hours=24)
        self.assertEqual(found, [orphan], "the referenced and the fresh one stay")

    def test_stats_count_every_state(self):
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames")
        self.conn.commit()
        stats = queue_stats(self.conn)
        self.assertEqual(stats["queued"], 1)
        self.assertEqual(stats["done"], 0)


if __name__ == "__main__":
    unittest.main()
