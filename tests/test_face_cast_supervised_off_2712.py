"""Targeted tests for ``--supervised-off``: closing AUTO without clobbering a person.

Gap A2 was that nothing in the product let a supervisor turn the cast mode and the
write consent off *and* keep a newer operator decision intact: the ops script checked
the row with one query, then called the unconditional ``--off``, so it either raced or
refused and left the writer armed. These tests are therefore about the refusal, not
about the happy path: an unauthorised actor, a statement that no longer matches, a
change that lands inside the critical section, an unfinished wave, a repeat that must
add no history, and the ``--off`` contract staying exactly as narrow as it was.

Fakes only: no database, no docker, no network. ``SettingsConn`` models the one thing
a fake must not fake badly - that the row can move between the lock and the write.
"""

from __future__ import annotations

import inspect
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from common import db, face_cast_control
from pg_helper import PgTestCase
from tools import face_cast_control as cli

PILOT = "qoder-guard-r3-2712"
OPEN_GATES = {
    "ADULT_HUB_BIOMETRIC_ENABLED": "true",
    "PHASH_FACE_SHADOW_ENABLED": "true",
    "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
    "FACE_CAST_AUTO_APPLY_ENABLED": "true",
    "FACE_CAST_AUTO_MODE": "auto",
}
CLOSED_GATES = dict.fromkeys(OPEN_GATES, "")


class SettingsConn:
    """The settings row, its history and the two job queues, with a movable row.

    ``on_lock`` runs the moment the row is locked, which is how a second operator
    writing between the supervisor's capture and its close is reproduced exactly: the
    close must see the new value because it compares after the lock, not before it.
    """

    def __init__(self, *, row=None, events=None, phash=None, face=None, ignore_writes=False,
                 on_lock=None, fail_on=""):
        self.row = list(row) if row else None
        self.events = [list(event) for event in (events or [])]
        self.phash = list(phash or [])
        self.face = list(face or [])
        self.ignore_writes = ignore_writes
        self.on_lock = on_lock
        self.fail_on = fail_on
        self.statements: list[str] = []
        self.params: dict[str, list] = {}
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.next_event_id = 1

    def execute(self, sql, params=None):  # noqa: C901 - a statement dispatcher reads best flat
        flat = " ".join(str(sql).split())
        self.statements.append(flat)
        self.params.setdefault(flat, []).append(params)
        if self.fail_on and self.fail_on in flat:
            raise RuntimeError("database is not available")
        if flat.endswith("FOR UPDATE"):
            if self.on_lock:
                self.row, self.on_lock = list(self.on_lock(self.row)), None
            return _Cursor([(1,)] if self.row else [])
        if flat.startswith("SELECT schedule_analysis_enabled"):
            return _Cursor([tuple(self.row)] if self.row else [])
        if flat.startswith("SELECT column_name FROM information_schema.columns"):
            return _Cursor([])  # pre-0056 world: read_pilot_state answers from this probe
        if flat.startswith("INSERT INTO face_cast_settings"):
            if not self.ignore_writes:
                self.row = [bool(params[0]), bool(params[1]), str(params[2]),
                            "2026-12-27 10:00", str(params[3])]
            return _Cursor([], rowcount=1)
        if flat.startswith("INSERT INTO face_cast_setting_events"):
            self.events.append([params[0], params[3]])
            self.next_event_id += 1
            return _Cursor([], rowcount=1)
        if flat.startswith("SELECT event_id"):
            rows = [(index + 1, event[0], "{}", "{}", event[1], "2026-12-27 10:00")
                    for index, event in enumerate(self.events)]
            return _Cursor(list(reversed(rows)))
        if "run_id LIKE" in flat:
            rows = self.phash if "video_phash_jobs" in flat else self.face
            prefix, states = params[0], params[1]
            counts: dict[str, int] = {}
            for run_id, state in rows:
                if state in states and _like(run_id, prefix):
                    counts[state] = counts.get(state, 0) + 1
            return _Cursor(sorted(counts.items()))
        if "FROM video_phash_jobs" in flat or "FROM video_face_analysis_jobs" in flat:
            rows = self.phash if "video_phash_jobs" in flat else self.face
            counts = {}
            for _run_id, state in rows:
                counts[state] = counts.get(state, 0) + 1
            return _Cursor(sorted(counts.items()))
        if "FROM admin_schedules" in flat:
            return _Cursor([])
        raise AssertionError(f"unexpected statement: {flat}")

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class _Cursor:
    def __init__(self, rows=None, rowcount=1):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


def _like(value: str, pattern: str) -> bool:
    """``LIKE ... ESCAPE '\\'`` for the prefixes these tests use."""
    body = pattern[:-1]  # drop the trailing wildcard
    out, skip = [], False
    for index, char in enumerate(body):
        if skip:
            skip = False
            continue
        if char == "\\" and index + 1 < len(body):
            skip = True
            out.append(body[index + 1])
            continue
        out.append(char)
    return value.startswith("".join(out))


ARMED = [True, True, "auto", "2026-12-27 09:00", PILOT]
CLOSED_BY_PILOT = [False, False, "off", "2026-12-27 09:00", PILOT]


def _authorized(**environ):
    env = {**CLOSED_GATES, face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT, **environ}
    return mock.patch.dict(os.environ, env)


def _run(argv, conn, *, environ=None, connect_error=None):
    out, err = io.StringIO(), io.StringIO()

    def connect():
        if connect_error:
            raise connect_error
        return conn

    env = {**CLOSED_GATES, face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT,
           **(environ or {})}
    with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, connect=connect)
    return code, out.getvalue(), err.getvalue()


class AuthorizationTest(unittest.TestCase):
    """Who may write: the owner's list decides, and an empty list decides nobody."""

    def test_an_unlisted_actor_changes_nothing(self):
        conn = SettingsConn(row=list(ARMED))
        code, out, _ = _run(["--supervised-off", "--actor", "whoever", "--reason", "done",
                             "--expect-actor", "whoever"], conn)
        self.assertEqual(code, cli.EXIT_CLOSE_REFUSED, out)
        self.assertIn("not authorised", out)
        self.assertEqual(conn.row, ARMED)
        self.assertEqual(conn.events, [])
        self.assertFalse(conn.commits)
        self.assertTrue(conn.rollbacks)

    def test_no_actor_is_authorised_until_the_owner_lists_one(self):
        self.assertEqual(face_cast_control.supervisor_actors({}), [])
        self.assertEqual(face_cast_control.supervisor_actors(
            {face_cast_control.SUPERVISOR_ALLOWLIST_ENV: " "}), [])
        self.assertEqual(face_cast_control.supervisor_actors(
            {face_cast_control.SUPERVISOR_ALLOWLIST_ENV: f" {PILOT} , bob ,{PILOT} "}),
            sorted([PILOT, "bob"]))

    def test_the_emergency_off_does_not_need_the_list(self):
        """Luk A2 stays closed for an incident: a config typo must not block a stop."""
        conn = SettingsConn(row=list(ARMED))
        code, _, _ = _run(["--off", "--actor", "whoever"], conn,
                          environ={face_cast_control.SUPERVISOR_ALLOWLIST_ENV: ""})
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(conn.row[0:3], [False, False, "off"])

    def test_a_close_that_states_nothing_is_refused_before_the_database_opens(self):
        for argv in (["--supervised-off", "--actor", PILOT, "--reason", "done"],
                     ["--supervised-off", "--actor", PILOT],
                     ["--supervised-off", "--actor", PILOT, "--reason", "done",
                      "--expect-mode", "nope"],
                     ["--supervised-off", "--actor", PILOT, "--reason", "done",
                      "--expect-apply", "maybe"],
                     ["--supervised-off", "--actor", PILOT, "--reason", "done",
                      "--expect-actor", PILOT, "--allow-active-jobs"]):
            with self.subTest(argv=argv):
                conn = SettingsConn(row=list(ARMED))
                code, _, err = _run(argv, conn,
                                    connect_error=AssertionError("no database without arguments"))
                self.assertEqual(code, cli.EXIT_CLOSE_REFUSED, err)
                self.assertIn("Nothing was changed", err)
                self.assertEqual(conn.statements, [])

    def test_a_run_prefix_is_a_name_and_not_a_pattern(self):
        for bad in ("", "   ", "run-*", "run?823", "x" * 300):
            with self.subTest(bad=bad):
                conn = SettingsConn(row=list(ARMED))
                code, _, err = _run(
                    ["--supervised-off", "--actor", PILOT, "--reason", "done",
                     "--expect-actor", PILOT, "--run-prefix", bad], conn,
                    connect_error=AssertionError("the database must not be opened"))
                self.assertEqual(code, cli.EXIT_CLOSE_REFUSED, err)
                self.assertEqual(conn.statements, [])


class ExpectationTest(unittest.TestCase):
    """The close only writes the state the supervisor actually saw."""

    def test_a_matching_statement_closes_mode_and_write_consent_together(self):
        conn = SettingsConn(row=list(ARMED))
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="wave finished",
                expect={"updated_by": PILOT, "auto_mode": "auto", "auto_apply_enabled": True})
        self.assertEqual(payload["outcome"], "stopped", payload["problems"])
        self.assertEqual(payload["changed"], True)
        self.assertEqual(payload["writer_armed"], False)
        self.assertEqual(conn.row[0:3], [False, False, "off"])
        self.assertEqual(conn.events, [[PILOT, "wave finished"]])

    def test_a_newer_operator_decision_is_refused_not_overwritten(self):
        conn = SettingsConn(row=[True, True, "auto", "2026-12-27 09:30", "alice"])
        code, out, _ = _run(["--supervised-off", "--actor", PILOT, "--reason", "wave finished",
                             "--expect-actor", PILOT, "--expect-mode", "auto"], conn)
        self.assertEqual(code, cli.EXIT_CLOSE_REFUSED, out)
        self.assertIn("was last written by alice", out)
        self.assertIn("--off", out)
        self.assertEqual(conn.row, [True, True, "auto", "2026-12-27 09:30", "alice"])
        self.assertEqual(conn.events, [])
        self.assertIn("still armed", out)

    def test_the_row_is_compared_after_the_lock_is_held(self):
        """The race that made A2 unsafe: a person writes between the capture and the close."""

        def operator_writes_under_the_lock(row):
            return [True, True, "auto", "2026-12-27 09:31", "alice"]

        conn = SettingsConn(row=list(ARMED), on_lock=operator_writes_under_the_lock)
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="wave finished",
                expect={"updated_by": PILOT, "auto_mode": "auto"})
        self.assertEqual(payload["outcome"], "refused")
        self.assertEqual(payload["refusals"], [face_cast_control.REFUSAL_ROW_CHANGED])
        self.assertEqual(payload["stored_row"]["updated_by"], "alice")
        self.assertEqual(conn.row, [True, True, "auto", "2026-12-27 09:31", "alice"])
        self.assertEqual(conn.events, [])

    def test_the_lock_is_taken_before_any_write(self):
        conn = SettingsConn(row=list(ARMED))
        with _authorized():
            face_cast_control.supervised_close(conn, actor=PILOT, reason="done",
                                               expect={"updated_by": PILOT})
        lock = next(i for i, sql in enumerate(conn.statements) if sql.endswith("FOR UPDATE"))
        write = next(i for i, sql in enumerate(conn.statements)
                     if sql.startswith("INSERT INTO face_cast_settings"))
        self.assertLess(lock, write)

    def test_an_empty_expected_actor_means_the_row_has_no_owner_yet(self):
        conn = SettingsConn(row=None)
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="first close",
                expect={"updated_by": "", "auto_mode": "off", "auto_apply_enabled": False})
        self.assertEqual(payload["outcome"], "stopped", payload["problems"])
        self.assertEqual(conn.row[0:3], [False, False, "off"])

        conn_wrong = SettingsConn(row=list(ARMED))
        with _authorized():
            refused = face_cast_control.supervised_close(
                conn_wrong, actor=PILOT, reason="first close", expect={"updated_by": ""})
        self.assertEqual(refused["outcome"], "refused")
        self.assertEqual(conn_wrong.row, ARMED)


class ActiveJobsTest(unittest.TestCase):
    """The supervisor's own wave has to be finished, and an override has to be auditable."""

    def test_open_rows_of_the_named_run_refuse_the_close(self):
        conn = SettingsConn(row=list(ARMED), face=[("run-823a-1", "queued")])
        code, out, _ = _run(["--supervised-off", "--actor", PILOT, "--reason", "done",
                             "--expect-actor", PILOT, "--run-prefix", "run-823a"], conn)
        self.assertEqual(code, cli.EXIT_CLOSE_REFUSED, out)
        self.assertIn("1 row(s) of run 'run-823a' are still open", out)
        self.assertEqual(conn.row, ARMED)
        self.assertEqual(conn.events, [])

    def test_rows_of_another_run_do_not_wedge_the_close(self):
        conn = SettingsConn(row=list(ARMED), face=[("run-other-1", "queued"),
                                                   ("run-823a-1", "processing")])
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="done", expect={"updated_by": PILOT},
                run_id_prefix="run-823a")
        self.assertEqual(payload["run_jobs"]["open"], 1)
        self.assertEqual(payload["outcome"], "refused")

        other = SettingsConn(row=list(ARMED), face=[("run-other-1", "queued")])
        with _authorized():
            payload = face_cast_control.supervised_close(
                other, actor=PILOT, reason="done", expect={"updated_by": PILOT},
                run_id_prefix="run-823a")
        self.assertEqual(payload["outcome"], "stopped", payload["problems"])

    def test_an_override_is_written_into_the_history_reason(self):
        conn = SettingsConn(row=list(ARMED), phash=[("run-823a-9", "processing")])
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="wave aborted", expect={"updated_by": PILOT},
                run_id_prefix="run-823a", allow_active_jobs=True)
        self.assertEqual(payload["outcome"], "stopped", payload["problems"])
        self.assertIn("open rows of run run-823a accepted by", conn.events[0][1])

    def test_an_unreadable_queue_refuses_rather_than_guesses(self):
        conn = SettingsConn(row=list(ARMED), fail_on="run_id LIKE")
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="done", expect={"updated_by": PILOT},
                run_id_prefix="run-823a")
        self.assertEqual(payload["outcome"], "refused")
        self.assertEqual(conn.row, ARMED)

    def test_without_a_prefix_the_close_still_disarms_the_writer(self):
        conn = SettingsConn(row=list(ARMED), face=[("whoever-1", "queued")] * 3)
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="done", expect={"updated_by": PILOT})
        self.assertEqual(payload["outcome"], "stopped")
        self.assertIsNone(payload["run_jobs"])
        self.assertEqual(payload["jobs"]["total_active"], 3)


class IdempotencyAndHistoryTest(unittest.TestCase):
    def test_a_second_close_records_no_new_history_and_keeps_the_holder(self):
        conn = SettingsConn(row=list(CLOSED_BY_PILOT), events=[[PILOT, "wave finished"]])
        with _authorized():
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="wave finished",
                expect={"updated_by": PILOT, "auto_mode": "off", "auto_apply_enabled": False})
        self.assertEqual(payload["outcome"], "already_stopped", payload["problems"])
        self.assertFalse(payload["changed"])
        self.assertTrue(payload["stopped"])
        self.assertEqual(conn.events, [[PILOT, "wave finished"]])
        self.assertEqual([s for s in conn.statements if s.startswith("INSERT")], [])

    def test_a_row_that_is_off_but_not_in_force_is_written_down(self):
        """A stored off is not an off: with no owner recorded the environment decides."""
        conn = SettingsConn(row=[False, False, "off", "2026-12-27 09:00", None])
        environ = {**OPEN_GATES, face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}
        with mock.patch.dict(os.environ, environ):
            payload = face_cast_control.supervised_close(
                conn, actor=PILOT, reason="make the off real", expect={"auto_mode": "off"})
        self.assertEqual(payload["outcome"], "stopped", payload["problems"])
        self.assertEqual(conn.row[4], PILOT)
        self.assertFalse(payload["writer_armed"])

    def test_the_history_keeps_every_earlier_entry(self):
        conn = SettingsConn(row=list(ARMED), events=[["alice", "armed it"], [PILOT, "wave 1"]])
        with _authorized():
            face_cast_control.supervised_close(conn, actor=PILOT, reason="wave 2",
                                               expect={"updated_by": PILOT})
        self.assertEqual([event[0] for event in conn.events], ["alice", PILOT, PILOT])

    def test_a_write_that_did_not_take_effect_is_not_reported_as_closed(self):
        conn = SettingsConn(row=list(ARMED), ignore_writes=True)
        code, out, _ = _run(["--supervised-off", "--actor", PILOT, "--reason", "done",
                             "--expect-actor", PILOT], conn, environ=dict(OPEN_GATES))
        self.assertEqual(code, cli.EXIT_NOT_STOPPED, out)
        self.assertIn("still enabled", out)
        self.assertIn("Outcome: WRITTEN BUT NOT CLOSED", out)
        environ = {**OPEN_GATES, face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}
        with mock.patch.dict(os.environ, environ):
            payload = face_cast_control.supervised_close(
                SettingsConn(row=list(ARMED), ignore_writes=True), actor=PILOT, reason="done",
                expect={"updated_by": PILOT})
        self.assertEqual(payload["outcome"], "written_not_in_force")
        self.assertTrue(payload["changed"])
        self.assertTrue(payload["writer_armed"])


class ContractTest(unittest.TestCase):
    """Nothing here widens what the tool can do."""

    def test_the_off_contract_is_unchanged(self):
        conn = SettingsConn(row=[True, True, "auto", "2026-12-27 09:00", "alice"])
        code, out, _ = _run(["--off", "--actor", PILOT, "--reason", "incident"], conn)
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertEqual(conn.row[0:3], [False, False, "off"])
        self.assertEqual(conn.row[4], PILOT)  # --off asks nothing, and says so

    def test_no_option_turns_anything_on(self):
        for flag in ("--on", "--enable", "--supervised-on", "--arm"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit):
                with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    cli.main([flag])
        for source in (inspect.getsource(cli), inspect.getsource(face_cast_control)):
            for forbidden in ('"--on"', '"--enable"', '"--arm"', '"--resume"'):
                self.assertNotIn(forbidden, source)
        self.assertEqual(face_cast_control.STOPPED_AUTO_MODE, "off")
        self.assertFalse(face_cast_control.STOPPED_AUTO_APPLY)

    def test_the_close_only_writes_the_stopped_triple(self):
        conn = SettingsConn(row=list(ARMED))
        with _authorized():
            face_cast_control.supervised_close(conn, actor=PILOT, reason="done",
                                               expect={"updated_by": PILOT})
        write = next(values[0] for sql, values in conn.params.items()
                     if sql.startswith("INSERT INTO face_cast_settings"))
        self.assertEqual([bool(write[0]), bool(write[1]), str(write[2])],
                         [face_cast_control.STOPPED_SCHEDULE_ANALYSIS,
                          face_cast_control.STOPPED_AUTO_APPLY,
                          face_cast_control.STOPPED_AUTO_MODE])

    def test_missing_operator_or_reason_never_reaches_the_row(self):
        with _authorized():
            for kwargs in ({"actor": "  ", "reason": "done"},
                           {"actor": PILOT, "reason": "  "}):
                with self.subTest(**kwargs), self.assertRaises(ValueError):
                    face_cast_control.supervised_close(SettingsConn(row=list(ARMED)),
                                                       expect={"updated_by": PILOT}, **kwargs)

    def test_json_output_is_machine_readable(self):
        conn = SettingsConn(row=list(ARMED))
        code, out, _ = _run(["--supervised-off", "--actor", PILOT, "--reason", "done",
                             "--expect-actor", PILOT, "--json"], conn)
        self.assertEqual(code, cli.EXIT_OK, out)
        payload = json.loads(out)
        self.assertEqual(payload["outcome"], "stopped")
        self.assertFalse(payload["writer_armed"])
        self.assertEqual(payload["mode"], "supervised_close")

    def test_a_refusal_without_a_commit_leaves_the_transaction_untouched(self):
        conn = SettingsConn(row=[True, True, "auto", "2026-12-27 09:30", "alice"])
        code, _, _ = _run(["--supervised-off", "--actor", PILOT, "--reason", "done",
                           "--expect-actor", PILOT], conn)
        self.assertEqual(code, cli.EXIT_CLOSE_REFUSED)
        self.assertEqual(conn.commits, 0)
        self.assertEqual(conn.rollbacks, 1)
        self.assertTrue(conn.closed)


class SupervisedCloseDatabaseTest(PgTestCase):
    """The real SQL: the row, the history, the run-name matching and the row lock.

    Synthetic values only, on the disposable database ``TEST_DATABASE_URL`` names
    (skipped when it is not configured).
    """

    def _arm(self, actor=PILOT, mode="auto", apply_enabled=True, schedule=True):
        with self.conn:
            self.conn.execute(
                "INSERT INTO face_cast_settings (id, schedule_analysis_enabled,"
                " auto_apply_enabled, auto_mode, updated_at, updated_by)"
                " VALUES (1, %s, %s, %s, CURRENT_TIMESTAMP, %s)"
                " ON CONFLICT (id) DO UPDATE SET schedule_analysis_enabled = EXCLUDED"
                ".schedule_analysis_enabled,"
                " auto_apply_enabled = EXCLUDED.auto_apply_enabled,"
                " auto_mode = EXCLUDED.auto_mode, updated_at = CURRENT_TIMESTAMP,"
                " updated_by = EXCLUDED.updated_by",
                (schedule, apply_enabled, mode, actor))

    def _row(self):
        with self.conn:
            row = self.conn.execute(
                "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_by"
                " FROM face_cast_settings WHERE id = 1").fetchone()
        return tuple(row) if row else None

    def _events(self):
        with self.conn:
            return [tuple(r) for r in self.conn.execute(
                "SELECT actor, reason FROM face_cast_setting_events ORDER BY event_id").fetchall()]

    def test_the_close_writes_all_three_values_and_one_history_row(self):
        self._arm()
        with mock.patch.dict("os.environ", {**OPEN_GATES,
                                            face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}):
            payload = face_cast_control.supervised_close(
                self.conn, actor=PILOT, reason="wave finished",
                expect={"updated_by": PILOT, "auto_mode": "auto", "auto_apply_enabled": True})
        self.conn.commit()
        self.assertEqual(payload["outcome"], "stopped", payload["problems"])
        self.assertEqual(self._row(), (False, False, "off", PILOT))
        self.assertEqual(self._events(), [(PILOT, "wave finished")])

    def test_a_stale_expectation_leaves_the_row_and_the_history_alone(self):
        self._arm(actor="alice")
        with mock.patch.dict("os.environ", {**OPEN_GATES,
                                            face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}):
            payload = face_cast_control.supervised_close(
                self.conn, actor=PILOT, reason="wave finished",
                expect={"updated_by": PILOT, "auto_mode": "auto"})
        self.conn.rollback()
        self.assertEqual(payload["outcome"], "refused")
        self.assertEqual(self._row(), (True, True, "auto", "alice"))
        self.assertEqual(self._events(), [])

    def test_an_unauthorised_actor_writes_nothing_to_the_real_row(self):
        self._arm()
        with mock.patch.dict("os.environ", {**OPEN_GATES,
                                            face_cast_control.SUPERVISOR_ALLOWLIST_ENV: ""}):
            payload = face_cast_control.supervised_close(
                self.conn, actor=PILOT, reason="wave finished", expect={"updated_by": PILOT})
        self.conn.rollback()
        self.assertEqual(payload["refusals"], [face_cast_control.REFUSAL_UNAUTHORISED])
        self.assertEqual(self._row(), (True, True, "auto", PILOT))
        self.assertEqual(self._events(), [])

    def test_open_rows_are_counted_for_the_named_run_and_underscores_are_literal(self):
        self._arm()
        with self.conn:
            self.conn.execute("INSERT INTO videos (id, provider, title, duration)"
                              " VALUES ('offfix-film', 'telegram', 'Synthetic film', 600)")
            for job, run, state in (("offfix-own-1", "run-823a-1", "queued"),
                                    ("offfix-own-2", "run-823a-2", "processing"),
                                    ("offfix-done", "run-823a-3", "done"),
                                    ("offfix-underscores", "own_823a-1", "queued"),
                                    ("offfix-lookalike", "ownx823a-1", "queued"),
                                    ("offfix-other", "run-9999-1", "queued")):
                self.conn.execute(
                    "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
                    " run_id) VALUES (%s, 'offfix-film', '/tmp/offfix', %s, %s)", (job, state, run))
        counted = face_cast_control.open_run_jobs(self.conn, "run-823a")
        self.assertEqual(counted["open"], 2)
        self.assertEqual(counted["by_state"], {"video_face_analysis_jobs:queued": 1,
                                               "video_face_analysis_jobs:processing": 1})
        # ``_`` is a LIKE wildcard in SQL; a run named own_823a must not claim ownx823a.
        self.assertEqual(face_cast_control.open_run_jobs(self.conn, "own_823a")["open"], 1)
        self.assertEqual(face_cast_control.open_run_jobs(self.conn, "nothing")["open"], 0)

        with mock.patch.dict("os.environ", {**OPEN_GATES,
                                            face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}):
            refused = face_cast_control.supervised_close(
                self.conn, actor=PILOT, reason="wave finished", expect={"updated_by": PILOT},
                run_id_prefix="run-823a")
            self.assertEqual(refused["refusals"], [face_cast_control.REFUSAL_RUN_OPEN])
            self.conn.rollback()
            self.assertEqual(self._row(), (True, True, "auto", PILOT))

            closed = face_cast_control.supervised_close(
                self.conn, actor=PILOT, reason="wave finished", expect={"updated_by": PILOT},
                run_id_prefix="run-823a", allow_active_jobs=True)
            self.conn.commit()
        self.assertEqual(closed["outcome"], "stopped", closed["problems"])
        self.assertIn("open rows of run run-823a accepted by", self._events()[-1][1])

    def test_a_repeated_close_adds_no_history_and_keeps_the_recorded_holder(self):
        self._arm(schedule=False, apply_enabled=False, mode="off")
        with mock.patch.dict("os.environ", {
                **OPEN_GATES,
                face_cast_control.SUPERVISOR_ALLOWLIST_ENV: f"{PILOT},watchdog"}):
            payload = face_cast_control.supervised_close(
                self.conn, actor="watchdog", reason="still finished",
                expect={"updated_by": PILOT, "auto_mode": "off", "auto_apply_enabled": False})
        self.conn.commit()
        self.assertEqual(payload["outcome"], "already_stopped", payload["problems"])
        self.assertEqual(self._row(), (False, False, "off", PILOT))
        self.assertEqual(self._events(), [])

    def test_the_comparison_waits_for_the_row_lock(self):
        """The expectation is read under the lock, so a concurrent writer cannot be missed."""
        self._arm()
        holder = db.connect(self.db_url)
        closer = db.connect(self.db_url)
        try:
            holder.execute("SELECT id FROM face_cast_settings WHERE id = 1 FOR UPDATE")
            closer.execute("SET lock_timeout = '250ms'")
            with mock.patch.dict("os.environ", {**OPEN_GATES,
                                               face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}):
                with self.assertRaises(Exception):
                    face_cast_control.supervised_close(
                        closer, actor=PILOT, reason="wave finished",
                        expect={"updated_by": PILOT})
            closer.rollback()
            self.assertEqual(self._row(), (True, True, "auto", PILOT))
            self.assertEqual(self._events(), [])
        finally:
            holder.rollback()
            holder.close()
            closer.close()

    def test_the_closed_row_is_off_for_a_fresh_connection(self):
        self._arm()
        with mock.patch.dict("os.environ", {**OPEN_GATES,
                                            face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}):
            face_cast_control.supervised_close(
                self.conn, actor=PILOT, reason="wave finished", expect={"updated_by": PILOT})
            self.conn.commit()
        other = db.connect(self.db_url)
        try:
            with mock.patch.dict("os.environ", {**OPEN_GATES,
                                                face_cast_control.SUPERVISOR_ALLOWLIST_ENV: PILOT}):
                report = face_cast_control.status(other)
            self.assertTrue(report["stopped"], report["problems"])
            self.assertFalse(report["settings"]["auto_apply_enabled"])
            self.assertEqual(report["settings"]["settings_source"], "database")
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
