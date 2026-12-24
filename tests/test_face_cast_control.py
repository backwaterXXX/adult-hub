"""Isolated tests for the operator control of scheduled face analysis.

The tool must be able to say "off" only when the *effective* settings are off, so
most of these tests are about refusing to claim success: a database that cannot be
read, a value that stayed on, a second operator that wrote in between, and a
command run without an operator name. A small fake connection keeps them honest
without a database; the real SQL is covered by ``test_face_cast_control_db``.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from common import face_cast_control
from tools import face_cast_control as cli

CORPUS = "postgresql://unused"


class FakeCursor:
    def __init__(self, rows=None, rowcount=1):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    """Enough of ``common.db.Connection`` for the settings queries under test.

    ``ignore_writes`` models a row that silently keeps its old values (a write that
    did not take effect), and ``fail`` models a database that refuses a statement.
    """

    def __init__(self, *, row=None, ignore_writes=False, fail_on="", events=None,
                 jobs=None, schedules=None):
        self.row = row
        self.ignore_writes = ignore_writes
        self.fail_on = fail_on
        self.statements: list[str] = []
        self.events: list[tuple] = list(events or [])
        self.jobs = jobs or {"video_phash_jobs": [], "video_face_analysis_jobs": []}
        self.schedules = schedules or []
        self.commits = 0
        self.closed = False

    def execute(self, sql, params=None):  # noqa: C901 - a statement dispatcher reads best flat
        flat = " ".join(str(sql).split())
        self.statements.append(flat)
        if self.fail_on and self.fail_on in flat:
            raise RuntimeError("database is not available")
        if flat.startswith("SELECT schedule_analysis_enabled"):
            return FakeCursor([self.row] if self.row else [])
        if flat.startswith("SELECT column_name FROM information_schema.columns"):
            # pilot columns of the 0056 schema: this fake world is pre-0056, and
            # read_pilot_state must get its answer from this probe alone (no
            # pilot SELECT, no poisoned transaction - review-2412 B3)
            return FakeCursor([])
        if flat.startswith("SELECT id FROM face_cast_settings"):
            return FakeCursor([(1,)] if self.row else [])
        if flat.startswith("INSERT INTO face_cast_settings"):
            if not self.ignore_writes and not self.fail_on:
                self.row = (bool(params[0]), bool(params[1]), str(params[2]), "2026-12-18 12:00",
                            params[3])
            return FakeCursor(rowcount=1)
        if flat.startswith("INSERT INTO face_cast_setting_events"):
            self.events.append(tuple(params))
            return FakeCursor(rowcount=1)
        if flat.startswith("SELECT event_id"):
            rows = [(index + 1, event[0], event[1], event[2], event[3], "2026-12-18 12:00")
                    for index, event in enumerate(self.events)]
            return FakeCursor(list(reversed(rows)))
        if "FROM video_phash_jobs" in flat:
            return FakeCursor(self.jobs["video_phash_jobs"])
        if "FROM video_face_analysis_jobs" in flat:
            return FakeCursor(self.jobs["video_face_analysis_jobs"])
        if "FROM admin_schedules" in flat:
            return FakeCursor(self.schedules)
        raise AssertionError(f"unexpected statement: {flat}")

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _open_gates():
    return mock.patch.dict(os.environ, {
        "ADULT_HUB_BIOMETRIC_ENABLED": "true",
        "PHASH_FACE_SHADOW_ENABLED": "true",
        "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
        "FACE_CAST_AUTO_APPLY_ENABLED": "true",
        "FACE_CAST_AUTO_MODE": "auto",
    })


def _closed_gates():
    return mock.patch.dict(os.environ, {
        "ADULT_HUB_BIOMETRIC_ENABLED": "",
        "PHASH_FACE_SHADOW_ENABLED": "",
        "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "",
        "FACE_CAST_AUTO_APPLY_ENABLED": "",
        "FACE_CAST_AUTO_MODE": "",
    })


def _run_cli(argv, conn=None, connect_error=None):
    out, err = io.StringIO(), io.StringIO()

    def connect():
        if connect_error:
            raise connect_error
        return conn

    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, connect=connect, resolver_probe=lambda url: {"state": "ok", "detail": "stub"})
    return code, out.getvalue(), err.getvalue()


class StatusTest(unittest.TestCase):
    def setUp(self):
        patcher = _closed_gates()
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_status_reports_effective_state_and_changes_nothing(self):
        conn = FakeConn()
        payload = face_cast_control.status(conn)
        self.assertFalse(payload["settings"]["schedule_analysis_enabled"])
        self.assertFalse(payload["settings"]["auto_apply_enabled"])
        self.assertEqual(payload["settings"]["auto_mode"], "off")
        self.assertTrue(payload["stopped"])
        self.assertEqual([sql for sql in conn.statements if sql.startswith("INSERT")], [])
        self.assertFalse(conn.commits)

    def test_env_gates_open_and_no_operator_override_reads_as_on(self):
        with _open_gates():
            payload = face_cast_control.status(FakeConn())
        self.assertTrue(payload["settings"]["schedule_analysis_enabled"])
        self.assertTrue(payload["settings"]["auto_apply_enabled"])
        self.assertEqual(payload["settings"]["auto_mode"], "auto")
        self.assertFalse(payload["stopped"])

    def test_status_survives_an_unreadable_history(self):
        conn = FakeConn(row=(False, False, "off", "2026-12-18 12:00", "alice"),
                        fail_on="SELECT event_id")
        payload = face_cast_control.status(conn)
        self.assertTrue(payload["errors"])
        self.assertIn("event history unreadable", payload["errors"][0])
        self.assertEqual(payload["stored_row"]["updated_by"], "alice")

    def test_status_reports_jobs_and_schedules(self):
        conn = FakeConn(jobs={"video_phash_jobs": [("queued", 2)], "video_face_analysis_jobs": []},
                        schedules=[("phash-generation", "pHash", "phash_generation", True,
                                    "2026-12-18 13:00", None, "ok")])
        payload = face_cast_control.status(conn)
        self.assertEqual(payload["jobs"]["active"], {"video_phash_jobs:queued": 2})
        self.assertEqual(payload["jobs"]["total_active"], 2)
        self.assertEqual(payload["schedules"][0]["id"], "phash-generation")


class StopTest(unittest.TestCase):
    def setUp(self):
        patcher = _closed_gates()
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stop_writes_off_and_verifies(self):
        conn = FakeConn()
        payload = face_cast_control.stop(conn, actor="alice", reason="wrong cast")
        self.assertTrue(payload["stopped"], payload["problems"])
        self.assertEqual(conn.row[0:3], (False, False, "off"))
        self.assertEqual(conn.row[4], "alice")
        self.assertEqual(len(conn.events), 1)
        self.assertEqual(conn.events[0][0], "alice")
        self.assertEqual(conn.events[0][3], "wrong cast")

    def test_stop_is_idempotent_and_keeps_every_event(self):
        conn = FakeConn()
        face_cast_control.stop(conn, actor="alice")
        first_row = conn.row
        payload = face_cast_control.stop(conn, actor="bob", reason="again")
        self.assertTrue(payload["stopped"], payload["problems"])
        self.assertEqual(conn.row[0:3], first_row[0:3])
        self.assertEqual([event[0] for event in conn.events], ["alice", "bob"])
        self.assertEqual(conn.statements.count(
            "SELECT id FROM face_cast_settings WHERE id = 1 FOR UPDATE"), 2)

    def test_stop_overrides_open_environment_gates(self):
        with _open_gates():
            conn = FakeConn()
            self.assertFalse(face_cast_control.status(conn)["stopped"])
            payload = face_cast_control.stop(conn, actor="alice")
            self.assertTrue(payload["stopped"], payload["problems"])
            self.assertEqual(payload["settings"]["settings_source"], "database")
            self.assertEqual(payload["settings"]["auto_mode"], "off")
            self.assertFalse(payload["settings"]["schedule_analysis_enabled"])

    def test_stop_refuses_to_claim_success_when_values_stay_on(self):
        conn = FakeConn(row=(True, True, "auto", "2026-12-18 12:00", "someone"), ignore_writes=True)
        with _open_gates():
            payload = face_cast_control.stop(conn, actor="alice")
        self.assertFalse(payload["stopped"])
        self.assertTrue(payload["problems"])
        self.assertIn("scheduled face analysis is still enabled", " ".join(payload["problems"]))

    def test_stop_reports_an_unavailable_database(self):
        conn = FakeConn()
        conn.fail_on = "INSERT INTO face_cast_settings"
        with self.assertRaises(RuntimeError):
            face_cast_control.stop(conn, actor="alice")

    def test_stop_requires_an_operator(self):
        with self.assertRaises(ValueError):
            face_cast_control.stop(FakeConn(), actor="   ")

    def test_settings_row_is_locked_before_the_update(self):
        conn = FakeConn()
        face_cast_control.stop(conn, actor="alice")
        lock = conn.statements.index("SELECT id FROM face_cast_settings WHERE id = 1 FOR UPDATE")
        insert = next(index for index, sql in enumerate(conn.statements)
                      if sql.startswith("INSERT INTO face_cast_settings"))
        self.assertLess(lock, insert)

    def test_unknown_auto_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            face_cast_control.apply_settings(
                FakeConn(), schedule_analysis_enabled=True, auto_apply_enabled=True,
                auto_mode="yolo", actor="alice", reason=None)


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        patcher = _closed_gates()
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_off_without_actor_writes_nothing(self):
        conn = FakeConn()
        code, out, err = _run_cli(["--off"], conn=conn)
        self.assertEqual(code, cli.EXIT_NOT_STOPPED)
        self.assertIn("--actor", err)
        self.assertEqual([sql for sql in conn.statements if sql.startswith("INSERT")], [])

    def test_off_with_actor_reports_and_exits_zero(self):
        conn = FakeConn()
        code, out, err = _run_cli(["--off", "--actor", "alice", "--reason", "drill"], conn=conn)
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("Result: face analysis is off.", out)
        self.assertEqual(conn.row[4], "alice")

    def test_off_exits_non_zero_when_not_stopped(self):
        conn = FakeConn(row=(True, True, "auto", "2026-12-18 12:00", "someone"), ignore_writes=True)
        with _open_gates():
            code, out, _ = _run_cli(["--off", "--actor", "alice"], conn=conn)
        self.assertEqual(code, cli.EXIT_NOT_STOPPED)
        self.assertIn("NOT stopped", out)

    def test_unreachable_database_exits_with_its_own_code(self):
        code, _, err = _run_cli(["--status"], connect_error=RuntimeError("connection refused"))
        self.assertEqual(code, cli.EXIT_DATABASE)
        self.assertIn("Nothing was changed", err)

    def test_status_json_is_machine_readable(self):
        conn = FakeConn()
        code, out, _ = _run_cli(["--status", "--json"], conn=conn)
        self.assertEqual(code, cli.EXIT_OK)
        payload = json.loads(out)
        self.assertTrue(payload["stopped"])
        self.assertEqual(payload["errors"], [])

    def test_status_notes_that_environment_keeps_the_feature_off(self):
        code, out, _ = _run_cli(["--status"], conn=FakeConn())
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("only the environment decides", out)

    def test_there_is_no_option_that_enables_anything(self):
        for flag in ("--on", "--enable", "--auto", "--shadow"):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                cli.main([flag])
        source = __import__("inspect").getsource(cli)
        self.assertNotIn('"--on"', source)
        self.assertNotIn('"--enable"', source)


if __name__ == "__main__":
    unittest.main()
