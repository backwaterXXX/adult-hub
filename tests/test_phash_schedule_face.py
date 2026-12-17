"""Tests for A49 scheduled pHash-generation -> shared ML frames -> face queue."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import resolver.face_analysis_worker as worker
from common.face_analysis_jobs import claim_next
from common.phash_schedule_face import schedule_face_analysis_enabled
from pg_helper import PgTestCase
from sync.duplicate_job_external_handlers import _action_phash_generation
from sync.scene_scrapers import generate_telegram_phashes


class ScheduledPhashFaceAnalysisTest(PgTestCase):
    def _insert_video(self, video_id: str, *, with_phash: bool = False) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, performers, categories, tags)"
            " VALUES (%s, 'telegram', %s, 900, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)"
            " ON CONFLICT (id) DO NOTHING",
            (video_id, video_id),
        )
        if with_phash:
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                " VALUES (%s, 'PHASH', '0000111122223333')"
                " ON CONFLICT DO NOTHING",
                (video_id,),
            )

    def test_schedule_switch_defaults_off_and_requires_biometric_gates(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(schedule_face_analysis_enabled(self.conn))
        with patch.dict(
            os.environ,
            {"PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true", "PHASH_FACE_SHADOW_ENABLED": "true"},
            clear=True,
        ):
            self.assertFalse(schedule_face_analysis_enabled(self.conn))
        with patch.dict(
            os.environ,
            {
                "ADULT_HUB_BIOMETRIC_ENABLED": "true",
                "PHASH_FACE_SHADOW_ENABLED": "true",
                "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
            },
            clear=True,
        ):
            self.assertTrue(schedule_face_analysis_enabled(self.conn))

    def test_disabled_schedule_preserves_legacy_phash_only_behavior(self):
        vid = "telegram:-100:10:1"
        self._insert_video(vid)
        self.conn.commit()
        seen_kwargs: list[dict] = []

        def fake_phash(video_id, duration, **kwargs):
            seen_kwargs.append(kwargs)
            return ("abcdef0123456789", 1024)

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"PHASH_ML_FRAMES_DIR": tmpdir}, clear=True), \
             patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
            result, done = _action_phash_generation(
                self.conn, "run-off-1", {"limit": 5, "video_ids": [vid]}, tmpdir, None,
            )
            self.assertEqual(os.listdir(tmpdir), [])

        self.assertFalse(done)
        self.assertEqual(result["phash_generated"], 1)
        self.assertEqual(result["face_analysis_queued"], 0)
        self.assertEqual(result["face_analysis_skipped"], 1)
        self.assertNotIn("ml_frames_dir", seen_kwargs[0])
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM video_face_analysis_jobs").fetchone()[0], 0,
        )

    def test_enabled_schedule_extracts_frames_once_commits_phash_and_enqueues_job(self):
        vid_new = "telegram:-100:10:2"
        vid_hist = "telegram:-100:10:99"
        self._insert_video(vid_new, with_phash=False)
        self._insert_video(vid_hist, with_phash=True)
        self.conn.commit()

        calls: list[str] = []

        def fake_phash(video_id, duration, **kwargs):
            calls.append(video_id)
            ml_dir = Path(kwargs["ml_frames_dir"])
            self.assertTrue(kwargs["ml_keep_frames"])
            (ml_dir / "frame_001.jpg").write_bytes(b"fake-jpeg")
            kwargs["ml_stats_sink"]["frames_written"] = 1
            return ("1122334455667788", 4096)

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(
                     os.environ,
                     {
                         "ADULT_HUB_BIOMETRIC_ENABLED": "true",
                         "PHASH_FACE_SHADOW_ENABLED": "true",
                         "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
                         "PHASH_ML_FRAMES_DIR": tmpdir,
                     },
                     clear=True,
                 ), \
                 patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
                result, _ = _action_phash_generation(
                    self.conn, "run-on-42", {"limit": 10}, tmpdir, None,
                )

            # Never touches already-pHashed historical film, single stream read per new film
            self.assertEqual(calls, [vid_new])
            self.assertEqual(result["videos_checked"], 1)
            self.assertEqual(result["phash_generated"], 1)
            self.assertEqual(result["face_analysis_queued"], 1)
            self.assertEqual(result["face_analysis_errors"], 0)

            fp = self.conn.execute(
                "SELECT fingerprint FROM video_fingerprints WHERE video_id=%s AND algorithm='PHASH'",
                (vid_new,),
            ).fetchone()
            self.assertEqual(fp[0], "1122334455667788")

            job_row = self.conn.execute(
                "SELECT j.id, j.source_kind, j.run_id, j.state, f.state, f.source_kind, f.run_id, f.trigger_mode, f.frames_dir "
                "FROM video_phash_jobs j JOIN video_face_analysis_jobs f ON f.job_id = j.id "
                "WHERE j.video_id = %s",
                (vid_new,),
            ).fetchone()
            self.assertIsNotNone(job_row)
            self.assertEqual(job_row[1], "phash-generation")
            self.assertEqual(job_row[2], "run-on-42")
            self.assertEqual(job_row[3], "done")
            self.assertEqual(job_row[4], "queued")
            self.assertEqual(job_row[5], "phash-generation")
            self.assertEqual(job_row[6], "run-on-42")
            self.assertEqual(job_row[7], "scheduled")
            self.assertTrue(Path(job_row[8]).is_dir())

            # Immediate stop when flag is toggled OFF before worker scores the queued job
            with patch.dict(
                os.environ,
                {
                    "ADULT_HUB_BIOMETRIC_ENABLED": "true",
                    "PHASH_FACE_SHADOW_ENABLED": "true",
                    "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "false",
                },
                clear=True,
            ):
                claimed = claim_next(self.conn)
                self.conn.commit()
                with patch.object(worker, "analyse_frames") as mocked_analyse:
                    outcome = worker.process_one(self.conn, claimed)
                    self.conn.commit()
                mocked_analyse.assert_not_called()

            self.assertEqual(outcome["state"], "skipped")
            self.assertEqual(outcome["reason"], "disabled_while_queued")
            self.assertFalse(Path(job_row[8]).exists())

    def test_zero_frames_or_failure_cleans_up_shared_directory_without_losing_phash(self):
        vid_zero = "telegram:-100:10:3"
        vid_err = "telegram:-100:10:4"
        self._insert_video(vid_zero)
        self._insert_video(vid_err)
        self.conn.commit()

        def fake_zero(video_id, duration, **kwargs):
            kwargs["ml_stats_sink"]["frames_written"] = 0
            return ("aaaa1111bbbb2222", 512)

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(
                 os.environ,
                 {
                     "ADULT_HUB_BIOMETRIC_ENABLED": "true",
                     "PHASH_FACE_SHADOW_ENABLED": "true",
                     "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
                     "PHASH_ML_FRAMES_DIR": tmpdir,
                 },
                 clear=True,
             ):
            with patch("sync.video_fingerprints.telegram_phash", side_effect=fake_zero):
                stats: dict[str, int] = {}
                checked, generated = generate_telegram_phashes(
                    self.conn, video_ids=[vid_zero], sleep_sec=0, run_id="run-zero", face_stats=stats,
                )
            self.assertEqual((checked, generated), (1, 1))
            self.assertEqual(stats["no_frames"], 1)
            self.assertEqual(os.listdir(tmpdir), [])
            state_row = self.conn.execute(
                "SELECT state, reason FROM video_face_analysis_jobs WHERE video_id=%s",
                (vid_zero,),
            ).fetchone()
            self.assertEqual(state_row, ("skipped", "no_frames_extracted"))

            with patch("sync.video_fingerprints.telegram_phash", side_effect=RuntimeError("boom")):
                stats_err: dict[str, int] = {}
                checked_e, generated_e = generate_telegram_phashes(
                    self.conn, video_ids=[vid_err], sleep_sec=0, run_id="run-err", face_stats=stats_err,
                )
            self.assertEqual((checked_e, generated_e), (1, 0))
            self.assertEqual(os.listdir(tmpdir), [])

    def test_enqueue_db_error_still_keeps_committed_phash_and_cleans_frames(self):
        vid = "telegram:-100:10:5"
        self._insert_video(vid)
        self.conn.commit()

        def fake_phash(video_id, duration, **kwargs):
            (Path(kwargs["ml_frames_dir"]) / "frame_001.jpg").write_bytes(b"img")
            kwargs["ml_stats_sink"]["frames_written"] = 1
            return ("deadbeef12345678", 2048)

        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(
                 os.environ,
                 {
                     "ADULT_HUB_BIOMETRIC_ENABLED": "true",
                     "PHASH_FACE_SHADOW_ENABLED": "true",
                     "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
                     "PHASH_ML_FRAMES_DIR": tmpdir,
                 },
                 clear=True,
             ), \
             patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash), \
             patch("common.phash_schedule_face._upsert_scheduled_phash_job", side_effect=RuntimeError("queue-down")):
            stats: dict[str, int] = {}
            checked, generated = generate_telegram_phashes(
                self.conn, video_ids=[vid], sleep_sec=0, run_id="run-db-err", face_stats=stats,
            )
            self.assertEqual(os.listdir(tmpdir), [])

        self.assertEqual((checked, generated), (1, 1))
        self.assertEqual(stats["errors"], 1)
        fp = self.conn.execute(
            "SELECT fingerprint FROM video_fingerprints WHERE video_id=%s AND algorithm='PHASH'",
            (vid,),
        ).fetchone()
        self.assertEqual(fp[0], "deadbeef12345678")
