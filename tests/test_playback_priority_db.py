"""Targeted PostgreSQL coverage for deferral queue invariants (P15/P18)."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from pg_helper import PgTestCase


class VisualClaimExclusionDbTests(PgTestCase):
    def _insert_job(self, job_id, *, kind, priority, created, **ids):
        import time

        dedupe = f"dedupe-{job_id}"
        available_at = int(time.time()) - 60
        with self.conn:
            self.conn.execute(
                """INSERT INTO video_visual_jobs
                   (id,dedupe_key,kind,video_id,left_id,right_id,algorithm_version,state,
                    priority,available_at,created_at,updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'test-v1','queued',%s,%s,
                           CURRENT_TIMESTAMP + (%s || ' seconds')::interval,
                           CURRENT_TIMESTAMP)""",
                (job_id, dedupe, kind, ids.get("video_id"), ids.get("left_id"),
                 ids.get("right_id"), priority, available_at, created),
            )

    def test_claim_excludes_signature_jobs_but_still_claims_local_comparison(self):
        from common import video_visual_jobs

        with self.conn:
            self.conn.executemany(
                "INSERT INTO videos(id,provider,title) VALUES (%s,'telegram',%s)",
                [("telegram:-100:1:1", "A"), ("telegram:-100:1:2", "B")],
            )
        self._insert_job("sig-old", kind="signature", priority=1, created=-120,
                         video_id="telegram:-100:1:1")
        self._insert_job("pair-new", kind="verify_pair", priority=20, created=-60,
                         left_id="telegram:-100:1:1", right_id="telegram:-100:1:2")

        claimed = video_visual_jobs.claim_next(
            self.db_url, excluded_kinds=("signature",))
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], "pair-new")
        self.assertEqual(claimed["kind"], "verify_pair")
        second = video_visual_jobs.claim_next(
            self.db_url, excluded_kinds=("signature",))
        self.assertIsNone(second, "the signature stays queued while a viewer is active")


class DuplicateWorkerDeferralDbTests(PgTestCase):
    def test_phash_generation_is_deferred_without_attempt_loss_and_backup_runs(self):
        from common import transfer_priority
        from resolver.video_duplicates import enqueue_job
        from sync import sync

        import tempfile
        from pathlib import Path

        media = Path(tempfile.mkdtemp(prefix="playback-db-media-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(media, ignore_errors=True))
        backup_root = media / "backups"
        backup_root.mkdir()
        expected = backup_root / "adulthub-test.dump.gz"
        phash_id = enqueue_job(self.db_url, "phash_generation", {"limit": 1})
        with self.conn:
            self.conn.execute(
                "UPDATE video_duplicate_jobs SET created_at=CURRENT_TIMESTAMP - interval '2 hours', "
                "updated_at=CURRENT_TIMESTAMP - interval '2 hours' WHERE id=%s", (phash_id,),
            )
        backup_id = enqueue_job(self.db_url, "backup_create", {})
        with patch.object(transfer_priority, "priority_enabled", return_value=True), \
             patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.dict(os.environ, {"BACKUP_DIR": str(backup_root), "DATABASE_URL": "not-used"}), \
             patch.object(sync.db, "pg_backup", return_value=str(expected)) as create:
            completed = sync.process_video_duplicate_jobs(
                self.conn, media, include_long_running=True)
            self.assertTrue(transfer_priority.action_deferred("phash_generation"))
        self.assertEqual(completed, 1)
        create.assert_called_once_with(self.db_url, str(backup_root), job_id=backup_id)
        backup_state, backup_result = self.conn.execute(
            "SELECT state,result FROM video_duplicate_jobs WHERE id=%s", (backup_id,)
        ).fetchone()
        self.assertEqual(backup_state, "done")
        self.assertTrue(json.loads(backup_result)["backup_created"])
        phash_state, attempts, lease = self.conn.execute(
            "SELECT state,attempts,lease_token FROM video_duplicate_jobs WHERE id=%s",
            (phash_id,),
        ).fetchone()
        self.assertEqual((phash_state, attempts, lease), ("queued", 0, None))
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT result FROM video_duplicate_jobs WHERE id=%s", (backup_id,)
        ).fetchone()[0])["backup_name"], expected.name)


if __name__ == "__main__":
    unittest.main()
