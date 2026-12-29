"""The disk floor must reach the work that writes files, not only the work that claims jobs.

``should_defer`` holds a job from starting, and the paced batch refuses a scan, but neither
of them sees a pass that writes inside the sync process itself: the artwork derivative
prewarm encodes variants in the daemon, and a scheduled backup or restore test is a job
whose whole purpose is a multi-gigabyte write. This file pins the four properties the
release needs from that gate - it holds the automatic run, it names the reason, it leaves
the pass to be retried on its own, and it never touches an operator's own request or the
cleanup that lifts a floor.
"""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from common import adaptive_throttle, db, system_schedules, transfer_priority
from common.transfer_priority import DiskFloorDeferred
from sync import duplicate_job_external_handlers as handlers

FLOOR = "low_space"  # the governor's own reason string for a byte floor that holds
NOW = dt.datetime(2026, 12, 29, 4, 30, tzinfo=ZoneInfo("Europe/Warsaw"))


class FakeCursor:
    def __init__(self, fetchone_result=None, rowcount=0):
        self._fetchone_result = fetchone_result
        self.rowcount = rowcount

    def fetchone(self):
        return self._fetchone_result

    def fetchall(self):
        return []


class FakeConnection:
    """Query-pattern keyed connection, the same shape test_backup_scheduler drives."""

    def __init__(self, queries=None):
        self.queries = queries or {}
        self.executed: list[tuple[str, tuple]] = []
        self.committed = False

    def execute(self, query: str, params: tuple = ()):
        self.executed.append((query, params))
        for pattern, result in self.queries.items():
            if pattern in query:
                return FakeCursor(fetchone_result=result)
        return FakeCursor()

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def due_schedule_row(*, last_result="done"):
    """The nine-column row a due ``database-backup`` schedule reads back."""
    return (
        True,                 # enabled
        "30 4 * * *",         # cron_expression
        None,                 # legacy_interval_minutes
        "04:30",              # legacy_daily_at
        False,                # needs_conversion
        1,                    # revision
        NOW - dt.timedelta(minutes=1),   # next_run_at: due
        last_result,          # last_result
        NOW - dt.timedelta(days=1),      # last_finished_at
        None,                 # last_job_id
    )


def request_row():
    """The shorter row the operator-triggered ``_request_backup_run`` reads back."""
    return (True, "30 4 * * *", None, "04:30", False, 1,
            NOW - dt.timedelta(minutes=1), "done", None)


def inserts(conn):
    return [call for call in conn.executed if "INSERT INTO video_duplicate_jobs" in call[0]]


class ScheduledBackupIsHeld(unittest.TestCase):
    """Dispatch: no job row at all while the floor holds, so nothing churns."""

    def dispatch(self, *, blocked):
        conn = FakeConnection({"SELECT enabled,cron_expression": due_schedule_row()})
        with patch.object(db, "connect", return_value=conn), \
                patch.object(adaptive_throttle, "background_blocked_by_disk",
                             return_value=blocked):
            dispatched = system_schedules.dispatch_due_system_schedules(
                "postgresql://fixture/db", now=NOW)
        return dispatched, conn

    def test_a_due_backup_is_not_queued_while_the_floor_holds(self):
        dispatched, conn = self.dispatch(blocked=True)
        self.assertEqual(0, dispatched)
        self.assertEqual([], inserts(conn),
                         "a queued dump that cannot run is one more claim cycle per pass")
        self.assertFalse([c for c in conn.executed if "UPDATE system_schedules" in c[0]],
                         "the slot stays owed, so the backup starts on its own later")

    def test_a_due_backup_is_queued_once_the_space_returns(self):
        dispatched, conn = self.dispatch(blocked=False)
        self.assertEqual(1, dispatched)
        self.assertEqual(1, len(inserts(conn)))

    def test_a_held_slot_is_still_due_on_the_next_look(self):
        # Two consecutive passes under the floor must not accumulate jobs or advance the
        # row: this is the "no job storm" half of a safe deferral.
        first, conn_one = self.dispatch(blocked=True)
        second, conn_two = self.dispatch(blocked=True)
        self.assertEqual((0, 0), (first, second))
        self.assertEqual([], inserts(conn_one) + inserts(conn_two))

    def test_an_operator_run_of_the_same_schedule_is_not_held(self):
        conn = FakeConnection({"SELECT enabled,cron_expression": request_row()})
        with patch.object(db, "connect", return_value=conn), \
                patch.object(adaptive_throttle, "background_blocked_by_disk",
                             return_value=True):
            outcome = system_schedules.request_system_run("postgresql://fixture/db",
                                                          "database-backup", now=NOW)
        self.assertEqual("queued", outcome["outcome"])
        params = inserts(conn)[0][1]
        payload = next(value for value in params
                       if isinstance(value, str) and value.startswith("{"))
        self.assertTrue(json.loads(payload)["_manual"])

    def test_the_space_that_lifts_a_floor_is_never_held(self):
        # Pruning and cleanup are how a full volume gets away from its floor; gating them
        # would keep the reading low forever. Only the two byte-adding actions wait.
        self.assertEqual({"backup_create", "backup_restore_test"},
                         set(system_schedules._DISK_WRITING_SCHEDULED_ACTIONS))


class QueuedBackupIsHeldToo(unittest.TestCase):
    """Execution: space can disappear after a job was queued, so the handler asks again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.services = SimpleNamespace(logger=MagicMock())
        self.conn = MagicMock()

    def create(self, payload, *, reason=None):
        """Call the backup action with the floor answering ``reason``."""
        with patch.object(adaptive_throttle, "disk_floor_reason", return_value=reason), \
                patch.object(handlers._core.db, "pg_backup",
                             return_value="/data/backups/adulthub-x.dump.gz") as dump, \
                patch.object(handlers._core, "_record_job_progress"):
            try:
                result = handlers._action_backup_create(
                    self.conn, "job-1", payload, Path(self.tmp.name), self.services)
                return None, result, dump
            except DiskFloorDeferred as exc:
                return exc, None, dump

    def test_a_cron_backup_waits_and_names_the_gate(self):
        exc, _result, dump = self.create({"_system_schedule_id": "database-backup"},
                                         reason=FLOOR)
        self.assertIsInstance(exc, DiskFloorDeferred)
        self.assertEqual("disk_floor", exc.code)
        self.assertIn(FLOOR, str(exc))
        dump.assert_not_called()

    def test_the_same_backup_writes_when_the_floor_is_clear(self):
        exc, result, dump = self.create({"_system_schedule_id": "database-backup"}, reason=None)
        self.assertIsNone(exc)
        self.assertTrue(result[0]["backup_created"])
        dump.assert_called_once()

    def test_an_admin_backup_writes_under_the_floor(self):
        # The direct Admin request carries no schedule id at all: it is the operator
        # deciding they need an archive now, and an archive is what makes a full volume
        # recoverable instead of stuck.
        exc, result, dump = self.create({}, reason=FLOOR)
        self.assertIsNone(exc)
        self.assertTrue(result[0]["backup_created"])
        dump.assert_called_once()

    def test_an_operator_run_now_writes_under_the_floor(self):
        payload = {"_system_schedule_id": "database-backup", "_manual": True}
        exc, _result, dump = self.create(payload, reason=FLOOR)
        self.assertIsNone(exc)
        dump.assert_called_once()


class RestoreTestIsHeld(unittest.TestCase):
    def setUp(self):
        self.services = SimpleNamespace(logger=MagicMock())
        self.conn = MagicMock()

    def test_a_cron_restore_test_waits_before_it_touches_anything(self):
        payload = {"_system_schedule_id": "backup-restore-test", "automatic": True}
        with patch.object(adaptive_throttle, "disk_floor_reason", return_value=FLOOR), \
                patch.object(handlers._core, "_record_job_progress") as progress:
            with self.assertRaises(DiskFloorDeferred) as caught:
                handlers._action_backup_restore_test(
                    self.conn, "job-2", payload, Path(tempfile.gettempdir()), self.services)
        self.assertIn("restore test", str(caught.exception))
        progress.assert_not_called()
        self.conn.execute.assert_not_called()

    def test_an_operator_restore_test_is_not_answered_by_the_floor(self):
        # A named archive with a version token is a verification someone asked for. It is
        # still refused here, but by its own check on the missing file - the floor is not
        # what stood between an operator and the answer they wanted.
        with tempfile.TemporaryDirectory() as empty:
            payload = {"filename": "adulthub-2026-12-28.dump.gz", "version_token": "tok"}
            with patch.dict("os.environ", {"BACKUP_DIR": empty}, clear=False), \
                    patch.object(adaptive_throttle, "disk_floor_reason", return_value=FLOOR), \
                    patch.object(handlers._core, "_record_job_progress"):
                with self.assertRaises(Exception) as caught:
                    handlers._action_backup_restore_test(
                        self.conn, "job-3", payload, Path(tempfile.gettempdir()), self.services)
        self.assertNotIsInstance(caught.exception, DiskFloorDeferred)


class TheWorkerHandsTheJobBack(unittest.TestCase):
    """The requeue path: back to 'queued', no attempt burned, no result recorded."""

    def drive(self, failure):
        from sync import duplicate_job_worker as worker

        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None
        claimed = [("job-9", "backup_create", "{}", 1_700_000_000, "lease-9")]

        def claim(*_args, **_kwargs):
            return claimed.pop(0) if claimed else None

        services = SimpleNamespace(logger=MagicMock(), resource_governor=None,
                                   jobs_lock_root=lambda *_a: Path(tempfile.gettempdir()))
        with patch.object(worker, "_claim_next_job", side_effect=claim), \
                patch.object(worker, "_load_job_payload",
                             return_value={"_system_schedule_id": "database-backup"}), \
                patch.object(worker, "_execute_action", side_effect=failure), \
                patch.object(worker, "_handle_system_schedule_start"), \
                patch.object(worker, "_handle_system_schedule_finish") as finish, \
                patch.object(worker._core, "_record_job_progress"), \
                patch.object(worker._core, "_finish_job") as finished, \
                patch.object(worker._core, "_heartbeat_processing_job", lambda *a, **k: None):
            completed = worker.process_video_duplicate_jobs_locked(
                conn, Path(tempfile.gettempdir()), services)
        # The pass opens by requeueing jobs a dead worker left; the deferral is the only
        # other write that returns a job to the queue, and it is the one that must not
        # spend an attempt.
        writes = [call for call in conn.execute.call_args_list
                  if "attempts=GREATEST(attempts-1,0)" in str(call)]
        return completed, writes, finish, finished

    def test_a_floor_deferral_returns_the_job_to_the_queue_without_an_attempt(self):
        completed, writes, finish, finished = self.drive(
            DiskFloorDeferred(f"scheduled database backup deferred ({FLOOR})"))
        self.assertEqual(0, completed)
        self.assertEqual(1, len(writes))
        self.assertIn("attempts=GREATEST(attempts-1,0)", str(writes[0]))
        finished.assert_not_called()
        finish.assert_not_called()

    def test_a_real_failure_is_still_recorded_as_a_failure(self):
        # A held run must not quietly join the deferral path: a broken pg_dump is the one
        # case an operator needs to see, so the gate stays distinguishable from an error.
        completed, writes, finish, finished = self.drive(RuntimeError("pg_dump missing"))
        self.assertEqual(0, completed)
        self.assertEqual([], writes)
        finished.assert_not_called()
        self.assertTrue(finish.called, "the schedule is told the run failed")
        self.assertFalse(finish.call_args.kwargs.get("success", True))


class AutomaticPrewarmIsHeld(unittest.TestCase):
    """The daily artwork pass: the queueing is DB work, the prewarm is the bytes."""

    def sweep(self, *, reason):
        from sync import runner

        queued = {"job_ids": ["a", "b"], "candidates": 2, "artwork_findings_resolved": 0,
                  "repeated_artwork_hashes": 0, "repeated_artwork_clusters": 0}
        prewarm = MagicMock(return_value={"scanned": 3, "generated_files": 2,
                                          "generated_variants": 6, "skipped": 1})
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict("os.environ", {"MEDIA_DIR": tmp}, clear=False), \
                patch("sync.artwork_schedule.queue_artwork_generation_batch",
                      return_value=queued), \
                patch.object(adaptive_throttle, "disk_floor_reason", return_value=reason), \
                patch("resolver.artwork_derivatives.prewarm_directory", prewarm):
            result = runner._dispatch_artwork_batch()
        return result, prewarm

    def test_the_derivative_sweep_does_not_run_under_the_floor(self):
        (success, queued), prewarm = self.sweep(reason=FLOOR)
        self.assertTrue(success, "the artwork jobs that were queued are a finished pass")
        self.assertEqual(2, queued)
        prewarm.assert_not_called()

    def test_the_derivative_sweep_runs_when_there_is_room(self):
        (success, queued), prewarm = self.sweep(reason=None)
        self.assertTrue(success)
        self.assertEqual(2, queued)
        prewarm.assert_called_once()
        self.assertEqual(200, prewarm.call_args.kwargs["limit"])


class TheReasonIsAnswered(unittest.TestCase):
    def test_a_clear_floor_has_no_reason_to_give(self):
        with patch.object(adaptive_throttle.AdaptiveResourceGovernor, "new_background_blocked",
                          return_value=False):
            self.assertIsNone(adaptive_throttle.disk_floor_reason())

    def test_the_held_reason_is_the_ones_the_governor_records(self):
        for reason in (FLOOR, "low_inodes", "probe_failed"):
            with self.subTest(reason=reason), \
                    patch.object(adaptive_throttle.AdaptiveResourceGovernor,
                                 "new_background_blocked", return_value=True), \
                    patch.object(adaptive_throttle.AdaptiveResourceGovernor, "disk_headroom",
                                 return_value={"blocked": True, "reason": reason}):
                self.assertEqual(reason, adaptive_throttle.disk_floor_reason())

    def test_the_deferral_is_its_own_cause(self):
        # Not a PlaybackDeferred: a held backup has no viewer in it, and the two reasons
        # end at different operator actions.
        self.assertFalse(issubclass(DiskFloorDeferred, transfer_priority.PlaybackDeferred))
        self.assertNotEqual(DiskFloorDeferred.code, transfer_priority.PlaybackDeferred.code)


if __name__ == "__main__":
    unittest.main()
