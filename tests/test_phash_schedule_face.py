"""Tests for A49 scheduled pHash-generation -> shared ML frames -> face queue."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import resolver.face_analysis_worker as worker
from common.face_analysis_jobs import claim_next
from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
from common.phash_schedule_face import schedule_face_analysis_enabled
from common import db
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
                    "PHASH_ML_FRAMES_DIR": tmpdir,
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




class _QueueSafetyBase(PgTestCase):
    """Shared fixtures for the queue-safety findings F07, F08 and F12."""

    def _insert_video(self, video_id: str) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, performers, categories, tags)"
            " VALUES (%s, 'telegram', %s, 900, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)"
            " ON CONFLICT (id) DO NOTHING",
            (video_id, video_id),
        )

    def _phash_job(self, video_id: str, job_id: str, *, state: str, owner: str,
                   source_kind: str = "queue", leased: bool = False) -> None:
        """A pHash job somebody else queued - manual work, not the schedule's."""
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind, source_kind,"
            " lease_token, lease_until)"
            " VALUES (%s, %s, %s, %s, 900000000, %s, %s, 'phash', %s, %s,"
            " CASE WHEN %s THEN now() + interval '90 seconds' ELSE NULL END)",
            (job_id, video_id, PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE,
             owner, state, source_kind,
             "lease-1" if leased else None, leased),
        )

    def _face_job(self, video_id: str, job_id: str, frames_dir: Path) -> None:
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs"
            " (job_id, video_id, frames_dir, state, source_kind, run_id)"
            " VALUES (%s, %s, %s, 'queued', 'phash-generation', 'run-old')",
            (job_id, video_id, str(frames_dir)),
        )

    def _scheduled_env(self, root: str) -> dict:
        return {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
            "PHASH_ML_FRAMES_DIR": root,
        }

    def _drop_schema_objects(self, *statements: str) -> None:
        """Remove test-only functions and triggers: TRUNCATE does not touch them.

        The test connection is rolled back first: dropping a trigger needs an
        exclusive lock, and an open transaction on the same table would wait for it
        for ever.
        """
        def _cleanup() -> None:
            try:
                self.conn.rollback()
            except Exception:
                pass
            conn = db.connect(self.db_url)
            try:
                conn.execute("SET lock_timeout = '5s'")
                with conn:
                    for statement in statements:
                        conn.execute(statement)
            finally:
                conn.close()

        self.addCleanup(_cleanup)

    def _failing_trigger_on(self, column_value: str) -> None:
        """Make the queue insert fail exactly where the review reproduced it."""
        self._drop_schema_objects(
            "DROP TRIGGER IF EXISTS refuse_busy_frames ON video_face_analysis_jobs",
            "DROP FUNCTION IF EXISTS refuse_busy_frames()",
        )
        refused = column_value.replace("'", "''")
        self.conn.execute(
            f"""
            CREATE FUNCTION refuse_busy_frames() RETURNS trigger AS $$
            BEGIN
                IF NEW.frames_dir = '{refused}' THEN
                    RAISE EXCEPTION 'frames dir refused';
                END IF;
                RETURN NEW;
            END $$ LANGUAGE plpgsql
            """
        )
        self.conn.execute(
            "CREATE TRIGGER refuse_busy_frames BEFORE INSERT OR UPDATE"
            " ON video_face_analysis_jobs FOR EACH ROW"
            " EXECUTE FUNCTION refuse_busy_frames()"
        )
        self.conn.commit()


class QueueSafetyTest(_QueueSafetyBase):
    def test_f07_a_failed_enqueue_keeps_the_previous_frames_and_their_row(self):
        """Files do not roll back: the old frames must outlive the rollback."""
        vid = "telegram:-100:11:1"
        self._insert_video(vid)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_dir = root / "sched-old"
            old_dir.mkdir()
            (old_dir / "frame_00.jpg").write_bytes(b"old")
            new_dir = root / "sched-new"
            new_dir.mkdir()
            (new_dir / "frame_00.jpg").write_bytes(b"new")
            # The scheduled run lands on the same pHash job the queue already knows.
            self._phash_job(vid, "oldjob", state="done", owner="phash-generation")
            self._face_job(vid, "oldjob", old_dir)
            self.conn.commit()
            self._failing_trigger_on(str(new_dir))

            from common.phash_schedule_face import enqueue_scheduled_face_analysis

            with patch.dict(os.environ, self._scheduled_env(tmp), clear=True):
                outcome = enqueue_scheduled_face_analysis(
                    self.conn,
                    video_id=vid,
                    duration=900,
                    phash="0123456789abcdef",
                    phash_bytes=1024,
                    planned_job_id="planned-new",
                    frames_dir=new_dir,
                    ml_stats={"frames_written": 1},
                    run_id="run-new",
                )

            self.assertEqual(outcome.get("error"), "RaiseException")
            self.assertTrue((old_dir / "frame_00.jpg").exists(),
                            "the previous job's frames must survive a rolled-back enqueue")
            self.assertFalse(new_dir.exists(), "the new frames belong to nobody now")
            row = self.conn.execute(
                "SELECT frames_dir, state FROM video_face_analysis_jobs WHERE job_id = 'oldjob'"
            ).fetchone()
            self.assertEqual(row, (str(old_dir), "queued"))

    def test_f07_the_previous_frames_are_removed_only_after_the_commit(self):
        vid = "telegram:-100:11:2"
        self._insert_video(vid)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_dir = root / "sched-old"
            old_dir.mkdir()
            (old_dir / "frame_00.jpg").write_bytes(b"old")
            self._phash_job(vid, "oldjob", state="done", owner="phash-generation")
            self._face_job(vid, "oldjob", old_dir)
            self.conn.commit()
            fresh: list[Path] = []

            def fake_phash(video_id, duration, **kwargs):
                frames = Path(kwargs["ml_frames_dir"])
                fresh.append(frames)
                (frames / "frame_00.jpg").write_bytes(b"new")
                kwargs["ml_stats_sink"]["frames_written"] = 1
                return ("0123456789abcdef", 2048)

            with patch.dict(os.environ, self._scheduled_env(tmp), clear=True), \
                 patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
                stats: dict[str, int] = {}
                checked, generated = generate_telegram_phashes(
                    self.conn, video_ids=[vid], sleep_sec=0, run_id="run-f07", face_stats=stats,
                )

            self.assertEqual((checked, generated), (1, 1))
            self.assertEqual(stats["queued"], 1)
            self.assertFalse(old_dir.exists(), "the replaced frames go once the row is committed")
            row = self.conn.execute(
                "SELECT frames_dir, state FROM video_face_analysis_jobs WHERE job_id = 'oldjob'"
            ).fetchone()
            self.assertEqual(row[0], str(fresh[0]))
            self.assertEqual(row[1], "queued")
            self.assertTrue(Path(row[0]).exists())

    def test_f08_a_busy_manual_phash_job_is_not_taken_over(self):
        """A scheduled run must not finish an operator's running pHash for them."""
        for state, leased in (("processing", True), ("queued", False)):
            with self.subTest(state=state):
                vid = f"telegram:-100:11:3:{state}"
                self._insert_video(vid)
                self._phash_job(vid, f"manual-{state}", state=state, owner="operator", leased=leased)
                self.conn.commit()
                with tempfile.TemporaryDirectory() as tmp:
                    def fake_phash(video_id, duration, **kwargs):
                        (Path(kwargs["ml_frames_dir"]) / "frame_00.jpg").write_bytes(b"new")
                        kwargs["ml_stats_sink"]["frames_written"] = 1
                        return ("fedcba9876543210", 2048)

                    with patch.dict(os.environ, self._scheduled_env(tmp), clear=True), \
                         patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
                        stats: dict[str, int] = {}
                        checked, generated = generate_telegram_phashes(
                            self.conn, video_ids=[vid], sleep_sec=0,
                            run_id="run-f08", face_stats=stats,
                        )
                    self.assertEqual(os.listdir(tmp), [],
                                     "the scheduled run keeps no frames it did not queue")

                self.assertEqual((checked, generated), (1, 1))
                self.assertEqual(stats["busy"], 1)
                row = self.conn.execute(
                    "SELECT state, source_kind, submitted_by_user_id, lease_token, fingerprint, run_id"
                    " FROM video_phash_jobs WHERE id = %s", (f"manual-{state}",)
                ).fetchone()
                self.assertEqual(row[0], state, "the manual job keeps its state")
                self.assertEqual(row[1], "queue")
                self.assertEqual(row[2], "operator")
                self.assertEqual(row[3], "lease-1" if leased else None)
                self.assertIsNone(row[4], "the scheduled run did not write into a foreign job")
                self.assertIsNone(row[5])
                face_rows = self.conn.execute(
                    "SELECT count(*) FROM video_face_analysis_jobs WHERE video_id = %s", (vid,)
                ).fetchone()[0]
                self.assertEqual(face_rows, 0)
                # The fingerprint itself is still stored, so nothing was recomputed.
                stored = self.conn.execute(
                    "SELECT fingerprint FROM video_fingerprints WHERE video_id = %s AND algorithm='PHASH'",
                    (vid,),
                ).fetchone()
                self.assertEqual(stored[0], "fedcba9876543210")

    def test_f08_a_finished_pHash_job_is_taken_over_as_before(self):
        """The guard must not stop the normal scheduled refresh of our own row."""
        vid = "telegram:-100:11:4"
        self._insert_video(vid)
        self._phash_job(vid, "oldjob", state="done", owner="phash-generation")
        self.conn.commit()
        with tempfile.TemporaryDirectory() as tmp:
            def fake_phash(video_id, duration, **kwargs):
                (Path(kwargs["ml_frames_dir"]) / "frame_00.jpg").write_bytes(b"new")
                kwargs["ml_stats_sink"]["frames_written"] = 1
                return ("0123456789abcdef", 2048)

            with patch.dict(os.environ, self._scheduled_env(tmp), clear=True), \
                 patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
                stats: dict[str, int] = {}
                generate_telegram_phashes(self.conn, video_ids=[vid], sleep_sec=0,
                                          run_id="run-f08b", face_stats=stats)
            self.assertEqual(stats["queued"], 1)
        row = self.conn.execute(
            "SELECT state, submitted_by_user_id, fingerprint, run_id"
            " FROM video_phash_jobs WHERE id = 'oldjob'"
        ).fetchone()
        self.assertEqual(row, ("done", "phash-generation", "0123456789abcdef", "run-f08b"))

    def test_f12_a_failed_fingerprint_store_removes_the_extracted_frames(self):
        vid = "telegram:-100:11:5"
        self._insert_video(vid)
        self.conn.commit()

        def fake_phash(video_id, duration, **kwargs):
            (Path(kwargs["ml_frames_dir"]) / "frame_00.jpg").write_bytes(b"new")
            kwargs["ml_stats_sink"]["frames_written"] = 1
            return ("0123456789abcdef", 2048)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, self._scheduled_env(tmp), clear=True), \
             patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash), \
             patch("sync.scene_scrapers._store_video_fingerprint", side_effect=RuntimeError("store")):
            stats: dict[str, int] = {}
            checked, generated = generate_telegram_phashes(
                self.conn, video_ids=[vid], sleep_sec=0, run_id="run-f12", face_stats=stats,
            )
            self.assertEqual(os.listdir(tmp), [],
                             "a store failure must not leave the frames behind")

        self.assertEqual((checked, generated), (1, 0),
                         "the pHash itself is refused, so nothing is reported as generated")
        self.assertEqual(stats.get("queued", 0), 0)

    def test_f12_a_failed_commit_removes_the_extracted_frames(self):
        """A deferred constraint fires at COMMIT, so the store seems to succeed."""
        vid = "telegram:-100:11:6"
        self._insert_video(vid)
        self._drop_schema_objects(
            "DROP TRIGGER IF EXISTS refuse_fingerprint ON video_fingerprints",
            "DROP FUNCTION IF EXISTS refuse_fingerprint()",
        )
        self.conn.execute(
            """
            CREATE FUNCTION refuse_fingerprint() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'fingerprint refused at commit';
            END $$ LANGUAGE plpgsql
            """
        )
        self.conn.execute(
            "CREATE CONSTRAINT TRIGGER refuse_fingerprint AFTER INSERT ON video_fingerprints"
            " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
            " EXECUTE FUNCTION refuse_fingerprint()"
        )
        self.conn.commit()

        def fake_phash(video_id, duration, **kwargs):
            (Path(kwargs["ml_frames_dir"]) / "frame_00.jpg").write_bytes(b"new")
            kwargs["ml_stats_sink"]["frames_written"] = 1
            return ("0123456789abcdef", 2048)

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, self._scheduled_env(tmp), clear=True), \
             patch("sync.video_fingerprints.telegram_phash", side_effect=fake_phash):
            stats: dict[str, int] = {}
            checked, generated = generate_telegram_phashes(
                self.conn, video_ids=[vid], sleep_sec=0, run_id="run-f12c", face_stats=stats,
            )
            self.assertEqual(os.listdir(tmp), [],
                             "a failed commit must not leave the frames behind")
            face_rows = self.conn.execute(
                "SELECT count(*) FROM video_face_analysis_jobs WHERE video_id = %s", (vid,)
            ).fetchone()[0]
            self.assertEqual(face_rows, 0)

        self.assertEqual((checked, generated), (1, 0))
