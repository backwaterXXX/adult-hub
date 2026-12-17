"""Backup recovery contracts: pair publication, history, safety policy, weekly test and alerts."""

from __future__ import annotations

import datetime as dt
import errno
import gzip
import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.pg_helper import PgTestCase
from tests.test_video_duplicate_jobs import BaseVideoDuplicateJobsTestCase, sync

from common import backup, backup_state, db, system_schedules
from common.job_queue import enqueue_job
from resolver import admin_v2_backups
from resolver.admin_v2_issue_backup import collect_backup_issues


def _gzip_archive(path: Path, payload: bytes = b"DUMP"):
    with gzip.open(path, "wb") as archive:
        archive.write(payload)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    Path(str(path) + ".sha256").write_text(f"{digest}  {path.name}\n", encoding="ascii")
    return path


def _fake_pg_run(payload: bytes = b"DUMP"):
    def fake_run(cmd, *args, **kwargs):
        if "pg_dump" in cmd[0]:
            Path(cmd[cmd.index("--file") + 1]).write_bytes(payload)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        if "pg_restore" in cmd[0]:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"TABLE DATA public.test\n", stderr=b"")
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"unknown")
    return fake_run


class TestArchivePublication(unittest.TestCase):
    def test_sidecar_failure_leaves_no_new_archive_and_keeps_existing_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            existing = _gzip_archive(directory / f"adulthub-job-{'a' * 32}.dump.gz", b"OLD")
            old_bytes = existing.read_bytes()
            old_sidecar = Path(str(existing) + ".sha256").read_text()
            with patch("shutil.which", side_effect=lambda binary: f"/usr/bin/{binary}"), \
                 patch("subprocess.run", side_effect=_fake_pg_run()), \
                 patch.object(backup, "_prepare_checksum_sidecar", side_effect=OSError("No space left on device")):
                with self.assertRaises(OSError):
                    backup.pg_backup("postgresql://u:p@db:5432/x", directory, job_id="b" * 32)
            self.assertEqual(existing.read_bytes(), old_bytes)
            self.assertEqual(Path(str(existing) + ".sha256").read_text(), old_sidecar)
            self.assertEqual(sorted(p.name for p in directory.glob(".*")), [])

    def test_sidecar_link_failure_rolls_back_new_archive_and_restores_old_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            job_id = "c" * 32
            destination = directory / f"adulthub-job-{job_id}.dump.gz"
            destination.write_bytes(b"OLD-ARCHIVE")
            Path(str(destination) + ".sha256").write_text("old sidecar", encoding="ascii")
            original_link = os.link
            calls = {"n": 0}
            def flaky_link(src, dst):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return original_link(src, dst)
            with patch("shutil.which", side_effect=lambda binary: f"/usr/bin/{binary}"), \
                 patch("subprocess.run", side_effect=_fake_pg_run(b"NEW")), \
                 patch.object(os, "link", side_effect=flaky_link):
                with self.assertRaises(OSError):
                    backup.pg_backup("postgresql://u:p@db:5432/x", directory, job_id=job_id)
            self.assertEqual(destination.read_bytes(), b"OLD-ARCHIVE")
            self.assertEqual(Path(str(destination) + ".sha256").read_text(), "old sidecar")

    def test_collision_keeps_previous_archive_and_sidecar_aside_instead_of_deleting(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            job_id = "d" * 32
            destination = directory / f"adulthub-job-{job_id}.dump.gz"
            destination.write_bytes(b"FOREIGN-ARCHIVE")
            Path(str(destination) + ".sha256").write_text("foreign-sidecar", encoding="ascii")
            with patch("shutil.which", side_effect=lambda binary: f"/usr/bin/{binary}"), \
                 patch("subprocess.run", side_effect=_fake_pg_run(b"FRESH")):
                result = backup.pg_backup("postgresql://u:p@db:5432/x", directory, job_id=job_id)
            self.assertEqual(result, destination)
            collisions = sorted(directory.glob("adulthub-job-*.collision-*"))
            self.assertEqual(len(collisions), 2)
            texts = []
            blobs = []
            for path in collisions:
                data = path.read_bytes()
                blobs.append(data)
                try:
                    texts.append(data.decode("ascii"))
                except UnicodeDecodeError:
                    pass
            self.assertIn(b"FOREIGN-ARCHIVE", blobs)
            self.assertIn("foreign-sidecar", texts)
            self.assertEqual(backup._sha256_file(destination),
                             Path(str(destination) + ".sha256").read_text().split()[0])

    def test_existing_pair_check_requires_exact_sidecar_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            archive = directory / ("adulthub-job-" + "e" * 32 + ".dump.gz")
            with gzip.open(archive, "wb") as handle:
                handle.write(b"X")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            sidecar = Path(str(archive) + ".sha256")
            sidecar.write_text(f"{digest}  other.dump.gz\n", encoding="ascii")
            self.assertFalse(backup._existing_job_backup_is_valid(
                archive, directory, "/usr/bin/pg_restore"))
            sidecar.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
            self.assertTrue(backup._existing_job_backup_is_valid(
                archive, directory, "/bin/true"))


class TestBackupStateHistory(PgTestCase):
    def test_version_token_changes_when_archive_or_sidecar_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = _gzip_archive(Path(tmp) / "adulthub-v.dump.gz", b"one")
            first = backup_state.archive_version(archive)
            time.sleep(0.01)
            archive.write_bytes(archive.read_bytes() + b"x")
            second = backup_state.archive_version(archive)
            self.assertNotEqual(first["version_token"], second["version_token"])
            Path(str(archive) + ".sha256").write_text("changed sidecar\n", encoding="ascii")
            third = backup_state.archive_version(archive)
            self.assertNotEqual(second["version_token"], third["version_token"])

    def test_verification_and_restore_history_are_persisted_and_version_bound(self):
        backup_state.record_verification(
            self.db_url, filename="adulthub-a.dump.gz", version_token="v1:tok",
            archive_size_bytes=10, archive_sha256="a" * 64,
            checksum_status="valid", archive_status="valid", verified_ok=True,
        )
        backup_state.record_verification(
            self.db_url, filename="adulthub-a.dump.gz", version_token="v1:tok",
            archive_size_bytes=10, archive_sha256="b" * 64,
            checksum_status="mismatch", archive_status="valid", verified_ok=False,
            failure_code="checksum_mismatch",
        )
        conn = db.connect(self.db_url)
        self.addCleanup(conn.close)
        backup_state.record_restore_test(
            conn, job_id="job-1", filename="adulthub-a.dump.gz", version_token="v1:tok",
            archive_sha256="a" * 64, outcome="passed", duration_ms=321,
            catalog_rows=4, schema_version=48,
            validation={"schema_version": 48, "catalog_rows": 4, "write_test": True},
            trigger_source="scheduled", started_at=100, finished_at=200,
        )
        backup_state.record_restore_test(
            conn, job_id="job-2", filename="adulthub-a.dump.gz", version_token="v1:old",
            archive_sha256=None, outcome="failed", failure_code="restore_failed",
            cleanup_failed=True, duration_ms=5,
            validation={"secret": "must-not-be-stored"},
            trigger_source="manual", started_at=300, finished_at=400,
        )
        state = backup_state.load_backup_state(self.db_url)
        self.assertTrue(state["available"])
        latest_ver = state["latest_verifications"]["adulthub-a.dump.gz"]
        self.assertEqual(latest_ver["failure_code"], "checksum_mismatch")
        self.assertFalse(backup_state.verification_is_valid(latest_ver, "v1:tok"))
        latest_restore = state["latest_restore_tests"]["adulthub-a.dump.gz"]
        self.assertEqual(latest_restore["failure_code"], "restore_failed")
        self.assertTrue(latest_restore["cleanup_failed"])
        self.assertNotIn("secret", latest_restore["validation"])
        self.assertEqual(state["restore_tests"][0]["job_id"], "job-2")

    def test_a_fresh_verification_read_back_from_the_database_stays_valid(self):
        """The database layer hands timestamps back as epoch seconds.

        A verification recorded a moment ago has to reach the panel as a valid
        one: otherwise the newest archive always reads as expired and the manual
        restore test can never be queued for it.
        """
        backup_state.record_verification(
            self.db_url, filename="adulthub-live.dump.gz", version_token="v1:live",
            archive_size_bytes=10, archive_sha256="c" * 64,
            checksum_status="valid", archive_status="valid", verified_ok=True,
        )
        state = backup_state.load_backup_state(self.db_url)
        record = state["latest_verifications"]["adulthub-live.dump.gz"]
        self.assertIsInstance(record["verified_at"], str,
                              "history timestamps must leave the database layer as ISO text")
        self.assertTrue(
            backup_state.verification_is_valid(
                record, "v1:live", now=int(time.time()),
                max_age_seconds=backup_state.max_verification_age_seconds()),
            "a verification recorded seconds ago is valid",
        )


class TestLatestBackupAndIssueHistory(unittest.TestCase):
    def test_latest_backup_selects_newest_without_falling_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            older = _gzip_archive(directory / "adulthub-old.dump.gz")
            newer = _gzip_archive(directory / "adulthub-new.dump.gz")
            os.utime(older, (100, 100))
            os.utime(newer, (200, 200))
            selected = backup.latest_backup_for_restore_test(directory, now=250, max_age_seconds=1000)
            self.assertEqual(selected.name, newer.name)

    def test_latest_backup_reports_missing_and_too_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, "No PostgreSQL backup"):
                backup.latest_backup_for_restore_test(directory)
            archive = _gzip_archive(directory / "adulthub-old.dump.gz")
            os.utime(archive, (100, 100))
            with self.assertRaisesRegex(RuntimeError, "too old"):
                backup.latest_backup_for_restore_test(directory, now=1000, max_age_seconds=10)

    def test_issue_history_groups_repeated_failures_and_marks_resolution(self):
        history = {
            "verifications": [
                {"filename": "a.dump.gz", "verified_ok": True, "verified_at": "2026-12-17T10:05:00Z",
                 "checksum_status": "valid", "archive_status": "valid"},
                {"filename": "a.dump.gz", "verified_ok": False, "failure_code": "archive_invalid",
                 "verified_at": "2026-12-17T10:02:00Z"},
                {"filename": "a.dump.gz", "verified_ok": False, "failure_code": "archive_invalid",
                 "verified_at": "2026-12-17T10:01:00Z"},
            ],
            "restore_tests": [
                {"filename": "a.dump.gz", "outcome": "failed", "failure_code": "restore_failed",
                 "cleanup_failed": False, "finished_at": "2026-12-17T10:03:00Z"},
            ],
        }
        issues = admin_v2_backups._issue_history(history, int(time.time()))
        verification = next(issue for issue in issues if issue["kind"] == "verification")
        self.assertEqual(verification["occurrences"], 2)
        self.assertEqual(verification["status"], "resolved")
        self.assertIsNotNone(verification["resolved_at"])
        restore = next(issue for issue in issues if issue["kind"] == "restore_test")
        self.assertEqual(restore["status"], "open")
        self.assertEqual(restore["occurrences"], 1)


class TestBackupRestoreSchedule(PgTestCase):
    def _row(self):
        return next(item for item in system_schedules.list_system_schedules(self.db_url)
                    if item["id"] == "backup-restore-test")

    def test_schedule_is_seeded_disabled_with_weekly_sunday_window(self):
        system_schedules.ensure_system_schedules(self.db_url)
        row = self._row()
        self.assertFalse(row["enabled"])
        self.assertEqual(row["cron_expression"], "0 6 * * 0")
        next_run = dt.datetime.fromisoformat(row["next_run_at"]).astimezone(ZoneInfo("Europe/Warsaw"))
        self.assertEqual((next_run.weekday(), next_run.hour, next_run.minute), (6, 6, 0))

    def test_disabled_schedule_does_not_enqueue_jobs(self):
        system_schedules.ensure_system_schedules(self.db_url)
        with self.conn:
            self.conn.execute(
                "UPDATE system_schedules SET next_run_at=now() - interval '1 hour' "
                "WHERE id='backup-restore-test'")
        system_schedules.dispatch_due_system_schedules(self.db_url)
        count = self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE action='backup_restore_test'"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_enabled_due_schedule_queues_one_automatic_job(self):
        system_schedules.ensure_system_schedules(self.db_url)
        row = self._row()
        system_schedules.set_system_schedule(
            self.db_url, "backup-restore-test", expression="0 6 * * 0", enabled=True,
            revision=row["revision"])
        with self.conn:
            self.conn.execute(
                "UPDATE system_schedules SET next_run_at=now() - interval '1 hour' "
                "WHERE id='backup-restore-test'")
        system_schedules.dispatch_due_system_schedules(self.db_url)
        jobs = self.conn.execute(
            "SELECT id, state, payload FROM video_duplicate_jobs "
            "WHERE action='backup_restore_test'"
        ).fetchall()
        self.assertEqual(len(jobs), 1)
        payload = json.loads(jobs[0][2])
        self.assertTrue(payload["automatic"])
        self.assertEqual(payload["_system_schedule_id"], "backup-restore-test")
        system_schedules.dispatch_due_system_schedules(self.db_url)
        again = self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE action='backup_restore_test'"
        ).fetchone()[0]
        self.assertEqual(again, 1)

    def test_weekly_sunday_window_keeps_warsaw_local_time_across_dst(self):
        from common import admin_schedules
        winter = admin_schedules.next_cron(
            "0 6 * * 0",
            after=dt.datetime(2026, 3, 15, 12, 0, tzinfo=dt.timezone.utc),
        ).astimezone(ZoneInfo("Europe/Warsaw"))
        summer = admin_schedules.next_cron(
            "0 6 * * 0",
            after=dt.datetime(2026, 4, 1, 12, 0, tzinfo=dt.timezone.utc),
        ).astimezone(ZoneInfo("Europe/Warsaw"))
        self.assertEqual((winter.weekday(), winter.hour, winter.minute), (6, 6, 0))
        self.assertEqual((summer.weekday(), summer.hour, summer.minute), (6, 6, 0))
        self.assertNotEqual(winter.utcoffset(), summer.utcoffset())

    def test_failed_weekly_test_advances_to_next_slot_instead_of_five_minute_retry(self):
        now = dt.datetime(2026, 12, 20, 6, 10, tzinfo=ZoneInfo("Europe/Warsaw"))
        class FakeConn:
            def __init__(self):
                self.updated = []
            def execute(self, query, params=()):
                self.updated.append((query, params))
                class Cursor:
                    def fetchone(self_inner):
                        return ("0 6 * * 0", None, None, False, True, 1)
                return Cursor()
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
        fake = FakeConn()
        payload = {"_system_schedule_id": "backup-restore-test", "_system_schedule_revision": 1,
                   "_manual": False, "_slot_due": True}
        system_schedules.finish_system_schedule_job(fake, "job-1", payload, success=False, now=now)
        update = [item for item in fake.updated if "UPDATE system_schedules" in item[0]][0]
        self.assertIn("next_run_at=%s", update[0])
        self.assertEqual(update[1][0], "failed")
        self.assertGreater(update[1][2], now)

    def test_recovery_of_interrupted_weekly_test_marks_failed_and_advances_slot(self):
        system_schedules.ensure_system_schedules(self.db_url)
        row = self._row()
        system_schedules.set_system_schedule(
            self.db_url, "backup-restore-test", expression="0 6 * * 0", enabled=True,
            revision=row["revision"])
        with self.conn:
            self.conn.execute(
                "UPDATE system_schedules SET last_result='processing', last_job_id='gone', "
                "next_run_at=now() - interval '1 hour' WHERE id='backup-restore-test'")
        system_schedules.recover_system_schedules(self.db_url)
        recovered = self._row()
        self.assertEqual(recovered["last_result"], "failed")
        self.assertGreater(dt.datetime.fromisoformat(recovered["next_run_at"]), dt.datetime.now(dt.timezone.utc))

    def test_manual_request_conflicts_with_active_job(self):
        system_schedules.ensure_system_schedules(self.db_url)
        with self.conn:
            self.conn.execute(
                "UPDATE system_schedules SET last_result='processing', last_job_id='active' "
                "WHERE id='backup-restore-test'")
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs (id,action,state,payload,created_at,updated_at) "
                "VALUES ('active','backup_restore_test','processing','{}',1,1)")
        result = system_schedules.request_system_run(self.db_url, "backup-restore-test")
        self.assertEqual(result["outcome"], "conflict")


class TestBackupIssueRules(unittest.TestCase):
    def _admin(self, status, history):
        return type("Admin", (), {
            "_backup_status": staticmethod(lambda: status),
            "HUB_DB_URL": "postgresql://test.invalid/db",
            "BACKUP_RESTORE_DATABASE_URL": "postgresql://restore.invalid/maintenance",
        })()

    def _collect(self, status, history, now=1000, monitor=True):
        issues, health = [], {"available": {}, "freshness": {},
                              "thresholds": {"backup_warning_seconds": 129600}}
        with patch.object(backup_state, "load_backup_state", return_value=history):
            collect_backup_issues(self._admin(status, history), now, health, issues,
                                  monitor_freshness=monitor)
        return issues, health

    def test_checksum_failure_restore_failure_cleanup_and_target_are_distinct(self):
        status = {"inventory_available": True, "available": True,
                  "latest": {"name": "a.dump.gz", "modified_at": 990},
                  "files": [{"name": "a.dump.gz"}]}
        history = {
            "available": True,
            "latest_verifications": {"a.dump.gz": {
                "filename": "a.dump.gz", "verified_ok": False,
                "failure_code": "checksum_mismatch", "verified_at": "1970-01-01T00:16:30Z"}},
            "latest_restore_tests": {
                "a.dump.gz": {"filename": "a.dump.gz", "outcome": "failed",
                              "failure_code": "cleanup_failed", "cleanup_failed": True,
                              "finished_at": "1970-01-01T00:16:35Z"},
                "b.dump.gz": {"filename": "b.dump.gz", "outcome": "failed",
                              "failure_code": "target_shares_cluster", "cleanup_failed": False,
                              "finished_at": "1970-01-01T00:16:36Z"},
            },
            "verifications": [
                {"filename": "a.dump.gz", "verified_ok": False,
                 "failure_code": "checksum_mismatch", "verified_at": "1970-01-01T00:16:30Z"},
                {"filename": "a.dump.gz", "verified_ok": False,
                 "failure_code": "checksum_mismatch", "verified_at": "1970-01-01T00:15:30Z"},
            ],
            "restore_tests": [],
            "restore_schedule": {"enabled": False, "updated_at": "1970-01-01T00:00:00Z"},
        }
        issues, _ = self._collect(status, history)
        titles = {issue["title"] for issue in issues}
        self.assertIn("Database backup checksum is invalid", titles)
        self.assertIn("Restore test cleanup failed", titles)
        self.assertIn("Restore test target is not safe", titles)
        checksum = next(issue for issue in issues if issue["title"] == "Database backup checksum is invalid")
        self.assertEqual(checksum["count"], 2)
        self.assertNotIn("secret", json.dumps(issues))

    def test_disabled_restore_schedule_does_not_create_weekly_alarm(self):
        status = {"inventory_available": True, "available": True,
                  "latest": {"name": "a.dump.gz", "modified_at": 990}, "files": []}
        history = {"available": True, "latest_verifications": {}, "latest_restore_tests": {},
                   "verifications": [], "restore_tests": [],
                   "restore_schedule": {"enabled": False, "updated_at": "1970-01-01T00:00:00Z"}}
        issues, _ = self._collect(status, history)
        self.assertEqual(issues, [])

    def test_enabled_restore_schedule_alarms_after_overdue_or_unsafe_target(self):
        status = {"inventory_available": True, "available": True,
                  "latest": {"name": "a.dump.gz", "modified_at": 990}, "files": []}
        history = {"available": True, "latest_verifications": {}, "latest_restore_tests": {},
                   "verifications": [], "restore_tests": [],
                   "restore_schedule": {"enabled": True, "cron_expression": "0 6 * * 0",
                                        "updated_at": "1970-01-01T00:00:00Z"}}
        with patch("resolver.admin_v2_issue_backup.db.restore_test_target_available", return_value=False):
            issues, _ = self._collect(status, history, now=10 * 86400)
        titles = {issue["title"] for issue in issues}
        self.assertIn("Weekly backup restore test is overdue", titles)
        self.assertIn("Restore test target is not configured safely", titles)


class TestWorkerAutomaticRestore(BaseVideoDuplicateJobsTestCase):
    def test_automatic_worker_runs_newest_backup_and_records_scheduled_history(self):
        from common import backup_state
        backup_root = self.root / "backups"
        backup_root.mkdir()
        older = _gzip_archive(backup_root / "adulthub-old.dump.gz")
        newer = _gzip_archive(backup_root / "adulthub-new.dump.gz")
        now = time.time()
        os.utime(older, (now - 20, now - 20))
        os.utime(newer, (now - 10, now - 10))
        token = backup_state.archive_version(newer)["version_token"]
        job_id = enqueue_job(self.db_path, "backup_restore_test", {"automatic": True})
        with patch.dict(os.environ, {"BACKUP_DIR": str(backup_root),
                                     "BACKUP_RESTORE_DATABASE_URL": "postgresql://u:p@t:5433/postgres",
                                     "BACKUP_RESTORE_TEST_MAX_BACKUP_AGE_SECONDS": str(10 * 365 * 86400)}), \
             patch.object(sync.db, "pg_restore_test", return_value={
                 "outcome": "passed", "catalog_rows": 3, "schema_version": 48,
                 "validation": {"schema_version": 48, "catalog_rows": 3},
                 "version_token": token, "archive_sha256": "b" * 64,
             }) as restore:
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 1)
        restore.assert_called_once()
        self.assertEqual(restore.call_args.args[0], newer.resolve())
        self.assertEqual(restore.call_args.kwargs["expected_version_token"], token)
        history = self.conn.execute(
            "SELECT filename, outcome, trigger_source, catalog_rows FROM backup_restore_test_history "
            "WHERE job_id=%s", (job_id,)
        ).fetchone()
        self.assertEqual(tuple(history), (newer.name, "passed", "scheduled", 3))

    def test_automatic_worker_does_not_mask_newest_failure_with_older_backup(self):
        from common.backup import BackupRestoreTestError
        backup_root = self.root / "backups"
        backup_root.mkdir()
        older = _gzip_archive(backup_root / "adulthub-old.dump.gz")
        newer = _gzip_archive(backup_root / "adulthub-new.dump.gz")
        now = time.time()
        os.utime(older, (now - 20, now - 20))
        os.utime(newer, (now - 10, now - 10))
        job_id = enqueue_job(self.db_path, "backup_restore_test", {"automatic": True})
        with patch.dict(os.environ, {"BACKUP_DIR": str(backup_root),
                                     "BACKUP_RESTORE_DATABASE_URL": "postgresql://u:p@t:5433/postgres",
                                     "BACKUP_RESTORE_TEST_MAX_BACKUP_AGE_SECONDS": str(10 * 365 * 86400)}), \
             patch.object(sync.db, "pg_restore_test", side_effect=BackupRestoreTestError(
                 "restore_failed", "Backup restore into the disposable database failed.")) as restore:
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 0)
        restore.assert_called_once()
        self.assertEqual(restore.call_args.args[0], newer.resolve())
        state, result = self.conn.execute(
            "SELECT state,result FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()
        self.assertEqual(state, "failed")
        self.assertIn("restore into the disposable database failed", result)
        history = self.conn.execute(
            "SELECT filename, outcome, failure_code FROM backup_restore_test_history WHERE job_id=%s",
            (job_id,)).fetchone()
        self.assertEqual(tuple(history), (newer.name, "failed", "restore_failed"))

    def test_automatic_worker_refuses_when_no_backup_or_backup_is_running(self):
        backup_root = self.root / "backups"
        backup_root.mkdir()
        job_id = enqueue_job(self.db_path, "backup_restore_test",
                             {"automatic": True, "probe": "missing"})
        with patch.dict(os.environ, {"BACKUP_DIR": str(backup_root),
                                     "BACKUP_RESTORE_DATABASE_URL": "postgresql://u:p@t:5433/postgres"}), \
             patch.object(sync.db, "pg_restore_test") as restore:
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 0)
        restore.assert_not_called()
        history = self.conn.execute(
            "SELECT outcome, failure_code FROM backup_restore_test_history WHERE job_id=%s",
            (job_id,)).fetchone()
        self.assertEqual(tuple(history), ("failed", "no_backup"))

        _gzip_archive(backup_root / "adulthub-new.dump.gz")
        active_id = enqueue_job(self.db_path, "backup_create", {"probe": "active"})
        job2 = enqueue_job(self.db_path, "backup_restore_test",
                           {"automatic": True, "probe": "busy"})
        with self.conn:
            self.conn.execute(
                "UPDATE video_duplicate_jobs SET created_at=to_timestamp(1) WHERE id=%s", (job2,))
            self.conn.execute(
                "UPDATE video_duplicate_jobs SET created_at=to_timestamp(999), state='queued', "
                "lease_token=NULL WHERE id=%s", (active_id,))
        with patch.dict(os.environ, {"BACKUP_DIR": str(backup_root),
                                     "BACKUP_RESTORE_DATABASE_URL": "postgresql://u:p@t:5433/postgres"}), \
             patch.object(sync.db, "pg_restore_test") as restore:
            self.assertEqual(sync.process_video_duplicate_jobs(self.conn, self.media), 0)
        restore.assert_not_called()
        history = self.conn.execute(
            "SELECT outcome, failure_code FROM backup_restore_test_history WHERE job_id=%s",
            (job2,)).fetchone()
        self.assertEqual(tuple(history), ("failed", "backup_in_progress"))


if __name__ == "__main__":
    unittest.main()
