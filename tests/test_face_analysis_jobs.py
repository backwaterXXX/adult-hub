"""The face analysis queue: one row per job, a claim nobody can double-take."""

from __future__ import annotations

import unittest

import os
import tempfile
import time

from unittest.mock import patch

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

    def test_f13_only_directories_of_this_application_are_ever_deleted(self):
        """A row's frames_dir is data, not permission to delete a path."""
        from common.phash_schedule_face import allowed_frames_path, drop_frames_dir

        root = tempfile.mkdtemp(prefix="ml-root-")
        outside = tempfile.mkdtemp(prefix="somebody-else-")
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        kept_outside = os.path.join(outside, "keep.txt")
        with open(kept_outside, "w", encoding="utf-8") as handle:
            handle.write("not ours")
        foreign_inside = os.path.join(root, "keep-unrelated")
        os.makedirs(foreign_inside)
        with open(os.path.join(foreign_inside, "keep.txt"), "w", encoding="utf-8") as handle:
            handle.write("also not ours")
        ours = os.path.join(root, "sched-1")
        os.makedirs(ours)
        with open(os.path.join(ours, "frame_00.jpg"), "w", encoding="utf-8") as handle:
            handle.write("jpeg")

        with patch.dict(os.environ, {"PHASH_ML_FRAMES_DIR": root}, clear=False):
            self.assertIsNone(allowed_frames_path(outside), "outside the root is not ours")
            self.assertIsNone(allowed_frames_path(foreign_inside), "a neighbour in the root is not ours")
            self.assertIsNone(allowed_frames_path(os.path.join(root, "..")), "walking up is not ours")
            self.assertFalse(drop_frames_dir(outside))
            self.assertFalse(drop_frames_dir(foreign_inside))
            self.assertTrue(os.path.exists(kept_outside), "an unrelated directory survives")
            self.assertTrue(os.path.exists(os.path.join(foreign_inside, "keep.txt")))
            self.assertTrue(drop_frames_dir(ours), "our own frames still go")
            self.assertFalse(os.path.exists(ours))

    def test_f13_the_worker_purge_never_deletes_a_foreign_path(self):
        from resolver import face_analysis_worker as worker

        root = tempfile.mkdtemp(prefix="ml-root-")
        outside = tempfile.mkdtemp(prefix="outside-")
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        kept = os.path.join(outside, "keep.txt")
        with open(kept, "w", encoding="utf-8") as handle:
            handle.write("not ours")
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir=outside)
        self.conn.execute(
            "UPDATE video_face_analysis_jobs SET state = 'processing',"
            " updated_at = CURRENT_TIMESTAMP - interval '48 hours'")
        # The purge path looks at the state and the age, never at the path only.
        self.conn.commit()

        with patch.dict(os.environ, {"PHASH_ML_FRAMES_DIR": root}, clear=False):
            removed = worker._purge_stale(self.conn)

        self.assertEqual(removed, 0)
        self.assertTrue(os.path.exists(kept), "a path outside the frames root is never removed")

    def test_f14_a_row_left_processing_by_a_dead_worker_comes_back(self):
        from common.face_analysis_jobs import recover_processing

        root = tempfile.mkdtemp(prefix="ml-root-")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        frames = os.path.join(root, "sched-recover")
        os.makedirs(frames)
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir=frames)
        self.conn.commit()
        claimed = claim_next(self.conn)
        self.conn.commit()
        self.assertEqual(claimed["job_id"], "p-1")
        # The worker dies here: the row stays processing and nobody can claim it.
        self.assertIsNone(claim_next(self.conn))
        self.conn.execute(
            "UPDATE video_face_analysis_jobs SET updated_at = CURRENT_TIMESTAMP - interval '3 hours'")
        self.conn.commit()

        recovered = recover_processing(self.conn, hours=1)
        self.conn.commit()

        self.assertEqual(recovered, {"requeued": 1, "failed": 0})
        row = self.conn.execute(
            "SELECT state, error, attempts FROM video_face_analysis_jobs WHERE job_id = 'p-1'"
        ).fetchone()
        self.assertEqual(row[0], "queued")
        self.assertEqual(row[1], "recovered_after_worker_loss")
        self.assertTrue(os.path.isdir(frames), "the frames are kept while they exist")
        again = claim_next(self.conn)
        self.conn.commit()
        self.assertEqual(again["job_id"], "p-1", "the lost job is offered again")

    def test_f14_a_lost_job_without_frames_fails_visibly_instead_of_looping(self):
        from common.face_analysis_jobs import recover_processing

        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO,
                frames_dir=os.path.join(tempfile.gettempdir(), "gone-frames-p-1"))
        self.conn.commit()
        claim_next(self.conn)
        self.conn.execute(
            "UPDATE video_face_analysis_jobs SET updated_at = CURRENT_TIMESTAMP - interval '3 hours'")
        self.conn.commit()

        recovered = recover_processing(self.conn, hours=1)
        self.conn.commit()

        self.assertEqual(recovered, {"requeued": 0, "failed": 1})
        row = self.conn.execute(
            "SELECT state, reason, error FROM video_face_analysis_jobs WHERE job_id = 'p-1'"
        ).fetchone()
        self.assertEqual(row, ("failed", "frames_missing", "frames_missing_after_worker_loss"))
        self.assertIsNone(claim_next(self.conn))

    def test_f14_a_fresh_claim_is_never_stolen_from_a_running_worker(self):
        from common.face_analysis_jobs import recover_processing

        root = tempfile.mkdtemp(prefix="ml-root-")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        frames = os.path.join(root, "sched-live")
        os.makedirs(frames)
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir=frames)
        self.conn.commit()
        claim_next(self.conn)
        self.conn.commit()

        self.assertEqual(recover_processing(self.conn, hours=1), {"requeued": 0, "failed": 0})
        self.conn.commit()
        row = self.conn.execute(
            "SELECT state FROM video_face_analysis_jobs WHERE job_id = 'p-1'"
        ).fetchone()
        self.assertEqual(row[0], "processing", "a worker that is still running keeps its job")

    def test_a_retry_survives_the_death_of_the_worker_that_queued_it(self):
        """raport-review59-2612 B5 (``retry.crash_during_sleep``): the retry outlives its worker.

        The re-queue used to ride on the caller's transaction, so a worker killed after it
        had decided to retry - and that gap used to be a two minute sleep - rolled its own
        retry back and left the row ``processing``, where no claim could see it and only the
        hourly recovery pass could. Here the worker's connection is closed without committing
        anything further, and the row is still queued with its own backoff.
        """
        from common import db
        from common.face_only_analysis import retry_or_exhaust

        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames-crash")
        self.conn.commit()
        self.assertIsNotNone(claim_next(self.conn))
        self.conn.commit()

        worker = db.connect(self.db_url)
        try:
            retry = retry_or_exhaust(worker, {"job_id": "p-1", "attempts": 1},
                                     error="ledger_unwritten:evidence")
            self.assertEqual(retry["state"], "queued")
        finally:
            worker.rollback()  # the process dies with whatever else it had open
            worker.close()

        row = self.conn.execute(
            "SELECT state, error, available_at > clock_timestamp()"
            " FROM video_face_analysis_jobs WHERE job_id = %s", ("p-1",)).fetchone()
        self.assertEqual(
            row[:2], ("queued", "ledger_unwritten:evidence"),
            "the re-queue was committed by the decision itself, not by a caller that may"
            " not live to make one")
        self.assertTrue(row[2], "and the row still carries the delay it was given")
        self.assertIsNone(claim_next(self.conn), "the wait is the row, so it is not claimable yet")
        self.conn.execute("UPDATE video_face_analysis_jobs SET available_at = available_at"
                          " - INTERVAL '40 seconds' WHERE job_id = 'p-1'")
        self.conn.commit()
        again = claim_next(self.conn)
        self.assertIsNotNone(again, "and it comes back on its own once the delay has passed")
        self.assertEqual(again["job_id"], "p-1")

    def test_stats_count_every_state(self):
        self._job()
        enqueue(self.conn, job_id="p-1", video_id=VIDEO, frames_dir="/tmp/frames")
        self.conn.commit()
        stats = queue_stats(self.conn)
        self.assertEqual(stats["queued"], 1)
        self.assertEqual(stats["done"], 0)


if __name__ == "__main__":
    unittest.main()
