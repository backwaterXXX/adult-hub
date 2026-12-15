"""Auto-reclaim of orphaned processing jobs and the claim-attempt budget."""
import json
import time
import unittest

from pg_helper import PgTestCase

from resolver.video_duplicates import enqueue_job
from common.job_queue import (
    MAX_IDENTITY_BYTES,
    MAX_JOB_ATTEMPTS,
    claim_job,
    job_identity,
    fail_exhausted_jobs,
    reclaim_stale_processing,
    requeue_processing,
)
from common.admin_job_health import is_stage_stale


class TestJobReclaim(PgTestCase):
    def _state(self, job_id):
        return self.conn.execute(
            "SELECT state FROM video_duplicate_jobs WHERE id=%s", (job_id,)
        ).fetchone()[0]

    def _backdate(self, job_id, seconds=3600):
        with self.conn:
            self.conn.execute(
                "UPDATE video_duplicate_jobs SET updated_at=%s WHERE id=%s",
                (int(time.time()) - seconds, job_id),
            )

    def _set_attempts(self, job_id, attempts):
        with self.conn:
            self.conn.execute(
                "UPDATE video_duplicate_jobs SET attempts=%s WHERE id=%s",
                (attempts, job_id),
            )

    def test_claim_consumes_one_attempt(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        self.assertEqual(
            self.conn.execute("SELECT attempts FROM video_duplicate_jobs WHERE id=%s",
                              (job_id,)).fetchone()[0], 0)
        claimed = claim_job(self.db_url, "sync")
        self.assertEqual(claimed["id"], job_id)
        self.assertEqual(
            self.conn.execute("SELECT attempts FROM video_duplicate_jobs WHERE id=%s",
                              (job_id,)).fetchone()[0], 1)

    def test_claim_skips_job_out_of_budget(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        self._set_attempts(job_id, MAX_JOB_ATTEMPTS)
        self.assertIsNone(claim_job(self.db_url, "sync"))
        self.assertEqual(self._state(job_id), "queued")

    def test_reclaim_requeues_stale_processing_and_voids_old_lease(self):
        from common.job_queue import finish_job

        job_id = enqueue_job(self.db_url, "sync", {})
        claimed = claim_job(self.db_url, "sync")
        self._backdate(job_id)
        self.assertEqual(reclaim_stale_processing(self.db_url, stale_seconds=900), 1)
        self.assertEqual(self._state(job_id), "queued")
        # The dead worker's token no longer finishes the reclaimed job.
        self.assertFalse(finish_job(self.db_url, job_id, "done", {},
                                    lease_token=claimed["lease_token"]))

    def test_reclaim_never_touches_live_heartbeats(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        claim_job(self.db_url, "sync")
        self.assertEqual(reclaim_stale_processing(self.db_url, stale_seconds=900), 0)
        self.assertEqual(self._state(job_id), "processing")

    def test_reclaim_can_be_disabled(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        claim_job(self.db_url, "sync")
        self._backdate(job_id)
        self.assertEqual(reclaim_stale_processing(self.db_url, stale_seconds=0), 0)
        self.assertEqual(self._state(job_id), "processing")

    def test_reclaim_fails_job_out_of_budget_with_failure_code(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        self._set_attempts(job_id, MAX_JOB_ATTEMPTS - 1)
        claim_job(self.db_url, "sync")  # consumes the last attempt
        self.assertEqual(
            self.conn.execute("SELECT attempts FROM video_duplicate_jobs WHERE id=%s",
                              (job_id,)).fetchone()[0], MAX_JOB_ATTEMPTS)
        self._backdate(job_id)
        self.assertEqual(reclaim_stale_processing(self.db_url, stale_seconds=900), 1)
        self.assertEqual(self._state(job_id), "failed")
        result = json.loads(self.conn.execute(
            "SELECT result FROM video_duplicate_jobs WHERE id=%s", (job_id,)
        ).fetchone()[0])
        self.assertEqual(result["failure_code"], "attempts_exhausted")
        self.assertEqual(result["progress"]["stage"], "failed")

    def test_reclaim_retires_exhausted_queued_job(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        self._set_attempts(job_id, MAX_JOB_ATTEMPTS)
        self.assertEqual(reclaim_stale_processing(self.db_url, stale_seconds=900), 1)
        self.assertEqual(self._state(job_id), "failed")

    def test_requeue_processing_leaves_exhausted_jobs_alone(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        claim_job(self.db_url, "sync")
        self._set_attempts(job_id, MAX_JOB_ATTEMPTS)
        self.assertEqual(requeue_processing(self.db_url, "sync"), 0)
        self.assertEqual(self._state(job_id), "processing")

    def test_retry_creates_fresh_job_with_reset_budget(self):
        from common.job_queue import retry_job, read_job

        job_id = enqueue_job(self.db_url, "sync", {})
        self._set_attempts(job_id, MAX_JOB_ATTEMPTS)
        self.assertEqual(reclaim_stale_processing(self.db_url, stale_seconds=900), 1)
        retried = retry_job(self.db_url, job_id)
        self.assertNotEqual(retried, job_id)
        fresh = read_job(self.db_url, retried)
        self.assertEqual(fresh["state"], "queued")
        self.assertEqual(fresh["attempts"], 0)

    def test_fail_exhausted_jobs_respects_action_filter(self):
        job_id = enqueue_job(self.db_url, "sync", {})
        other_id = enqueue_job(self.db_url, "quarantine", {"video_id": "x"})
        for row_id in (job_id, other_id):
            self._set_attempts(row_id, MAX_JOB_ATTEMPTS)
        changed = fail_exhausted_jobs(self.conn, actions=["quarantine"])
        self.assertEqual(changed, 1)
        self.assertEqual(self._state(other_id), "failed")
        self.assertEqual(self._state(job_id), "queued")
        self.conn.rollback()

    def test_attempts_exhausted_has_operator_message(self):
        from common.job_failures import FAILURE_MESSAGES

        self.assertIn("attempts_exhausted", FAILURE_MESSAGES)


class TestStageStalenessSignal(unittest.TestCase):
    def test_only_processing_jobs_can_be_stage_stale(self):
        self.assertFalse(is_stage_stale("queued", 1))
        self.assertFalse(is_stage_stale("done", 1))
        self.assertFalse(is_stage_stale(None, 1))

    def test_fresh_stage_is_not_stale(self):
        now = time.time()
        self.assertFalse(is_stage_stale("processing", int(now) - 60, now=now))

    def test_frozen_stage_is_stale(self):
        now = time.time()
        self.assertTrue(is_stage_stale("processing", int(now) - 7 * 3600, now=now))

    def test_missing_stage_timestamp_is_not_stale(self):
        now = time.time()
        self.assertFalse(is_stage_stale("processing", None, now=now))
        self.assertFalse(is_stage_stale("processing", "not-a-number", now=now))


class JobIdentityTest(unittest.TestCase):
    """The identity is indexed, so it has to stay short whatever the payload holds."""

    def test_a_long_payload_is_identified_by_its_hash(self):
        long_plot = "a" * 9_000
        ident = job_identity("metadata_update", {"video_id": "telegram:1:2:3",
                                                "expected_revision": 4,
                                                "changes": {"plot": long_plot},
                                                "reset_fields": []})
        self.assertLessEqual(len(ident.encode("utf-8")), MAX_IDENTITY_BYTES)
        self.assertTrue(ident.startswith("sha256:"))
        same = job_identity("metadata_update", {"changes": {"plot": long_plot},
                                               "reset_fields": [],
                                               "expected_revision": 4,
                                               "video_id": "telegram:1:2:3"})
        self.assertEqual(ident, same, "the same change keeps one identity")
        other = job_identity("metadata_update", {"video_id": "telegram:1:2:3",
                                                "expected_revision": 4,
                                                "changes": {"plot": "b" * 9_000},
                                                "reset_fields": []})
        self.assertNotEqual(ident, other)

    def test_a_short_payload_keeps_a_readable_identity(self):
        ident = job_identity("metadata_update", {"video_id": "telegram:1:2:3",
                                                "expected_revision": 0,
                                                "changes": {"title": "A film"},
                                                "reset_fields": []})
        self.assertIn("A film", ident)
