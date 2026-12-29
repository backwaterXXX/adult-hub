"""How the visual queue files a failure: the reason, the retry budget, the evidence.

The night of 29.12 left 26 terminal rows whose only diagnostic was the name of the
exception class (``RuntimeError`` for nine of them, ``ValueError`` for four) and an
``error_detail`` column that nothing ever wrote. A queue that files a work order as
``RuntimeError`` cannot say whether the film is broken, the resolver answered wrong, or
the source was simply away, so it cannot decide whether a second attempt can help.

These tests pin the decision down: a failure that names a cause the queue understands is
filed under that cause and stopped, a failure that only looks transient is retried with a
wait, and every one of them leaves the reason behind in ``error_detail``.
"""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

from pg_helper import PgTestCase

from common import video_visual_jobs
from common.telegram_transfer_budget import DailyTelegramTransferBudgetExceeded
from common.transfer_priority import PlaybackDeferred, SourceUnavailableDeferred
from sync.fingerprint_mp4 import (MediaAllowanceExhausted, IncompleteMediaRead,
                                 MediaLayoutUnreadable, _top_level_layout)
from sync.video_fingerprints import (FingerprintBudgetExceeded, FrameDecodeFailed,
                                     RangeBlockError)


class VisualFailureFilingTest(PgTestCase):
    """One claimed signature job, driven through the worker's failure path."""

    def setUp(self):
        super().setUp()
        video_id = "telegram:-100200200:900001:900002"
        self.conn.execute(
            "INSERT INTO videos (id,provider,title,duration,first_seen,last_seen)"
            " VALUES (%s,'telegram',%s,600,1,1)", (video_id, "synthetic film"))
        self.conn.execute(
            """INSERT INTO video_visual_jobs
               (id,dedupe_key,kind,video_id,algorithm_version,state,priority,attempts,available_at)
               VALUES ('vs-contract','dk-contract','signature',%s,'visual-sequence-v1','queued',30,0,%s)""",
            (video_id, int(time.time()) - 10))
        self.conn.commit()

    def _row(self, job_id: str = "vs-contract") -> dict:
        row = self.conn.execute(
            "SELECT state,attempts,error_code,error_detail,available_at,finished_at"
            " FROM video_visual_jobs WHERE id=%s", (job_id,)).fetchone()
        return dict(zip(("state", "attempts", "error_code", "error_detail", "available_at",
                         "finished_at"), row))

    def _claim_and_run(self, failure: BaseException | None = None, *, succeeds: bool = False) -> dict:
        """Claim the job the way the worker does and let it fail (or finish) once.

        The wait a filing recorded is asserted from the row, not waited out here: the
        tests below run the whole retry ladder in a second, so the clock is stepped past
        the backoff instead of sleeping through it.
        """
        from resolver import video_visual_worker as worker

        def _signature(job):
            if succeeds:
                video_visual_jobs.finish_signature(
                    self.db_url, job, source_key=job["source_key"], duration=600.0,
                    signature={"frames": []}, contact_sheet=None)
                return
            raise failure

        self.conn.execute("UPDATE video_visual_jobs SET available_at=%s WHERE id='vs-contract'",
                          (int(time.time()) - 1,))
        self.conn.commit()
        with patch.object(worker, "DB_URL", self.db_url), \
                patch.object(worker, "heartbeat", return_value=True), \
                patch.object(worker, "_signature", side_effect=_signature), \
                patch.object(worker, "transfer_priority") as priority:
            priority.priority_enabled.return_value = False
            priority.playback_active.return_value = False
            job = video_visual_jobs.claim_next(self.db_url)
            self.assertIsNotNone(job, "the job was not claimable")
            worker._process_claimed_job(job)
        return self._row()

    # -- which cause each failure is filed under ------------------------------

    def test_source_away_is_a_deferral_and_not_a_death_sentence(self):
        row = self._claim_and_run(SourceUnavailableDeferred("source unavailable"))
        self.assertEqual(row["error_code"], "source_unavailable")
        self.assertEqual(row["state"], "queued",
                         "a source that is merely away was condemned on one sighting")
        self.assertGreaterEqual(row["available_at"], int(time.time()) + 60,
                                "a cooldown was retried at once instead of after a wait")

    def test_a_source_that_comes_back_finishes_without_a_third_run(self):
        """The full recovery cycle: deferred, then the source returns, then done."""
        self._claim_and_run(SourceUnavailableDeferred("source unavailable"))
        row = self._claim_and_run(succeeds=True)
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["attempts"], 2)

    def test_a_bad_range_answer_is_the_resolver_not_the_film(self):
        row = self._claim_and_run(RangeBlockError("Resolver answered 404 for bytes 0-65535"))
        self.assertEqual(row["error_code"], "range_rejected")
        self.assertEqual(row["state"], "failed")

    def test_a_spent_byte_budget_cannot_be_unspent_by_retrying(self):
        """The ledger is cumulative per job, so a second run reserves nothing new."""
        row = self._claim_and_run(FingerprintBudgetExceeded("pHash job exhausted its budget"))
        self.assertEqual(row["error_code"], "byte_budget_exhausted")
        self.assertEqual(row["state"], "failed")

    def test_an_allowance_that_is_too_small_says_so_once(self):
        row = self._claim_and_run(MediaAllowanceExhausted("window smaller than the film"))
        self.assertEqual(row["error_code"], "byte_budget_exhausted")
        self.assertEqual(row["state"], "failed")

    def test_a_broken_container_is_invalid_video_not_a_mystery(self):
        row = self._claim_and_run(MediaLayoutUnreadable("Could not find MP4 media data header"))
        self.assertEqual(row["error_code"], "invalid_video")
        self.assertEqual(row["state"], "failed")

    def test_a_film_ffmpeg_cannot_decode_is_named_as_such(self):
        row = self._claim_and_run(FrameDecodeFailed("ffmpeg could not extract pHash frame (1): "
                                                   "[NULL @ 0x1] Invalid NAL unit size"))
        self.assertEqual(row["error_code"], "decode_failed")
        self.assertEqual(row["state"], "failed")

    def test_a_day_spent_transfer_budget_is_filed_as_the_budget(self):
        row = self._claim_and_run(DailyTelegramTransferBudgetExceeded("daily budget spent"))
        self.assertEqual(row["error_code"], "daily_transfer_budget_exhausted")
        self.assertEqual(row["state"], "failed")

    def test_a_viewer_still_gets_priority_without_costing_a_run(self):
        row = self._claim_and_run(PlaybackDeferred("visual signature deferred for active playback"))
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        self.assertIsNone(row["error_code"])

    def test_an_unrecognised_failure_keeps_its_type_and_its_retry(self):
        """Nothing is condemned for a reason the queue has never seen."""
        row = self._claim_and_run(ZeroDivisionError("synthetic unexpected failure"))
        self.assertEqual(row["error_code"], "ZeroDivisionError")
        self.assertEqual(row["state"], "queued")

    # -- the retry budget -----------------------------------------------------

    def test_a_transient_cause_waits_before_it_is_offered_again(self):
        row = self._claim_and_run(IncompleteMediaRead("the structure read stopped early"))
        self.assertEqual(row["state"], "queued")
        self.assertGreater(row["available_at"], int(time.time()),
                           "a retried job became claimable again with no wait")

    def test_attempts_are_capped_so_no_job_loops_forever(self):
        """A cause that never heals stops being offered: the ladder has a top rung."""
        for _ in range(video_visual_jobs.MAX_ATTEMPTS):
            self._claim_and_run(IncompleteMediaRead("the structure read stopped early"))
        row = self._row()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["attempts"], video_visual_jobs.MAX_ATTEMPTS)
        self.assertIsNone(video_visual_jobs.claim_next(self.db_url))

    def test_the_wait_between_attempts_grows_and_stays_bounded(self):
        waits = []
        for _ in range(video_visual_jobs.MAX_ATTEMPTS):
            self._claim_and_run(IncompleteMediaRead("the structure read stopped early"))
            waits.append(self._row()["available_at"])
        self.assertEqual(waits, sorted(waits))
        self.assertLessEqual(waits[-1] - int(time.time()), 3600)

    def test_a_terminal_row_stays_terminal_for_the_queue(self):
        """A failed row must never be handed back out by ``claim_next``."""
        self._claim_and_run(MediaAllowanceExhausted("no allowance left for this film"))
        self.assertEqual(self._row()["state"], "failed")
        self.assertIsNone(video_visual_jobs.claim_next(self.db_url))

    # -- the evidence ---------------------------------------------------------

    def test_the_reason_is_kept_and_carries_no_secret(self):
        """error_detail exists to hold the signature that error_code cannot."""
        message = ("ffmpeg could not extract pHash frame (1): Invalid NAL unit size "
                   "for /data/cache/phash-ranges/deadbeef/0.range "
                   "(range bytes=9, requests=[(0, 9)], transfer_error=Authorization: Bearer abcdef "
                   "https://private.example/inner)")
        row = self._claim_and_run(RuntimeError(message))
        self.assertTrue(row["error_detail"], "the queue filed a failure with no evidence at all")
        self.assertNotIn("private.example", row["error_detail"])
        self.assertNotIn("Bearer abcdef", row["error_detail"])
        self.assertNotIn("/data/cache", row["error_detail"])

    def test_the_inner_class_of_a_wrapped_failure_is_kept(self):
        """Nine rows said ``RuntimeError``; the byte-range one says which block and why."""
        row = self._claim_and_run(RuntimeError(
            "pHash range block 0-1048575 failed after 2 attempt(s): "
            "RetryableRangeBlockError: Resolver returned 3 of 1048576 bytes"))
        self.assertIn("1048575", row["error_detail"])

    # -- idempotency ----------------------------------------------------------

    def test_a_lease_that_died_cannot_rewrite_the_row_it_lost(self):
        row = self._claim_and_run(IncompleteMediaRead("first"))
        stale = {"id": "vs-contract", "lease_token": "not-the-current-lease", "kind": "signature",
                 "attempts": row["attempts"]}
        self.assertFalse(video_visual_jobs.finish_failure(
            self.db_url, stale, "someone_elses_error", retryable=False))
        self.assertEqual(self._row()["error_code"], row["error_code"])

    def test_filing_the_same_failure_twice_does_not_burn_an_attempt(self):
        job = video_visual_jobs.claim_next(self.db_url)
        self.assertIsNotNone(job)
        video_visual_jobs.finish_failure(self.db_url, job, "incomplete_media_read", retryable=True)
        video_visual_jobs.finish_failure(self.db_url, dict(job), "incomplete_media_read",
                                         retryable=True)
        self.assertEqual(self._row()["attempts"], 1)

    def test_requeueing_a_terminal_row_starts_from_an_empty_file(self):
        """The documented revival path: a fresh enqueue clears the old verdict.

        This is what makes a selective resumption safe to run twice. The queue is not
        reset by hand; the automatic pass that still wants the film re-files it, and the
        new run begins with no attempt charged and no reason on the row.
        """
        video_id = "telegram:-100200200:900001:900002"
        self._claim_and_run(MediaAllowanceExhausted("no allowance left for this film"))
        self.conn.execute("UPDATE videos SET duration=601 WHERE id=%s", (video_id,))
        # The setup row holds the only active slot, so it has to close before the
        # enqueue this test is about can open its own.
        self.conn.execute("UPDATE video_visual_jobs SET state='cancelled',lease_token=NULL,"
                          "lease_until=NULL WHERE id='vs-contract'")
        self.conn.commit()
        job_id = video_visual_jobs.enqueue_signature(self.db_url, video_id)
        self.assertIsNotNone(job_id)
        self.conn.execute("UPDATE video_visual_jobs SET state='failed',attempts=3,"
                          "error_code='byte_budget_exhausted',error_detail='stale verdict' "
                          "WHERE id=%s", (job_id,))
        self.conn.commit()
        self.assertIsNotNone(video_visual_jobs.enqueue_signature(self.db_url, video_id))
        row = self._row(job_id)
        self.assertEqual((row["state"], row["attempts"], row["error_code"], row["error_detail"]),
                         ("queued", 0, None, ""))


class Mp4LayoutIsDeterministic(unittest.TestCase):
    """Why the MP4 layout failure is permanent: the same bytes give the same answer."""

    def test_a_box_running_past_the_end_fails_the_same_way_every_time(self):
        oversized = ((8).to_bytes(4, "big") + b"ftyp" + b"isom" + b"\x00" * 4)
        oversized += (10 * 1024 * 1024).to_bytes(4, "big") + b"free" + b"\x00" * 8
        outcomes = set()
        for _ in range(3):
            try:
                _top_level_layout(oversized)
                outcomes.add("accepted")
            except ValueError as exc:
                outcomes.add(str(exc))
        self.assertEqual(outcomes, {"Could not find MP4 media data header"})


if __name__ == "__main__":
    unittest.main()
