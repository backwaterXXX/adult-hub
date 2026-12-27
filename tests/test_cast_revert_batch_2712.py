"""Targeted tests for the unattended ``--revert-batch`` entry point.

The CLI gains one option and nothing else, so the tests are about the four things a
pilot depends on: an exact batch identifier with no fallback, preview unless
``--apply`` is given, the existing undo protections staying in force (a cast a person
changed later must survive untouched), and a repeat that changes nothing. The wiring
tests use stubs so the delegation itself is visible; the database tests run the real
undo path through the command line against PostgreSQL (skipped without
``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout

from common import db, face_cast_auto
from common.face_cast_auto import AUTO_CAST_ACTOR
from pg_helper import PgTestCase
from tools import face_cast_control as cli

BATCH = "run-823-wave-a"
OTHER = "run-823-wave-b"


class StubConn:
    """Records the transaction decisions the CLI makes; owns no SQL of its own."""

    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


def _summary(**over):
    payload = {"batch_id": BATCH, "known": True, "rows": 2, "revertible": 2,
               "reverted": 0, "outcomes": {"applied": 2}, "decided_by": [AUTO_CAST_ACTOR]}
    payload.update(over)
    return payload


def _report(conflicts=0, **over):
    items = over.pop("items", None)
    payload = {"batch_id": BATCH, "dry_run": True, "total": 2,
               "reverted": 2 - conflicts, "conflicts": conflicts,
               "items": items if items is not None else [{"decision_id": 1, "video_id": "v1",
                                                          "status": "would_revert"}]}
    payload.update(over)
    return payload


def _run_cli(argv, conn=None, connect_error=None):
    out, err = io.StringIO(), io.StringIO()

    def connect():
        if connect_error:
            raise connect_error
        return conn

    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, connect=connect)
    return code, out.getvalue(), err.getvalue()


class RevertBatchWiringTest(unittest.TestCase):
    """What the CLI asks the domain to do, and what it refuses to ask."""

    def setUp(self):
        self.conn = StubConn()
        describe = mock.patch.object(face_cast_auto, "describe_cast_batch",
                                     return_value=_summary())
        self.describe = describe.start()
        self.addCleanup(describe.stop)
        revert = mock.patch.object(face_cast_auto, "revert_face_cast_batch",
                                   return_value=_report())
        self.revert = revert.start()
        self.addCleanup(revert.stop)
        # A revert must never be a disguised settings change.
        for name in ("stop", "apply_settings", "apply_stop"):
            patcher = mock.patch.object(cli.face_cast_control, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def _run(self, argv):
        return _run_cli(argv, conn=self.conn)

    def test_preview_is_the_default_and_writes_nothing(self):
        code, out, _ = self._run(["--revert-batch", BATCH, "--actor", "alice"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertEqual(self.describe.call_args[0][1], BATCH)
        self.assertTrue(self.revert.call_args.kwargs["dry_run"])
        self.assertEqual(self.revert.call_args.kwargs["actor"], "alice")
        self.assertEqual(self.conn.commits, 0)
        self.assertEqual(self.conn.rollbacks, 1)
        self.assertIn("preview (dry-run)", out)

    def test_apply_is_the_only_way_to_write(self):
        self.revert.return_value = _report(dry_run=False,
                                           items=[{"decision_id": 1, "video_id": "v1",
                                                   "status": "reverted"}])
        code, out, _ = self._run(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertFalse(self.revert.call_args.kwargs["dry_run"])
        self.assertEqual(self.conn.commits, 1)
        self.assertIn("APPLIED", out)

    def test_the_batch_is_named_exactly_and_untouched_flags_stay_untouched(self):
        self._run(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(self.revert.call_args[0][1], BATCH)
        self.assertEqual(self.revert.call_count, 1)
        self.assertEqual(self.describe.call_count, 1)
        self.stop.assert_not_called()
        self.apply_settings.assert_not_called()
        self.apply_stop.assert_not_called()

    def test_a_blank_or_pattern_batch_never_reaches_the_database(self):
        for bad in ("", "   ", "run-*", "%", "run?823", "x" * 300):
            with self.subTest(bad=bad):
                self.describe.reset_mock()
                code, _, err = _run_cli(
                    ["--revert-batch", bad, "--actor", "alice"],
                    connect_error=AssertionError("the database must not be opened"))
                self.assertEqual(code, cli.EXIT_REVERT_REFUSED)
                self.assertIn("batch id", err)
                self.assertIn("Nothing was changed", err)
                self.describe.assert_not_called()

    def test_revert_without_an_operator_is_refused(self):
        code, _, err = _run_cli(["--revert-batch", BATCH],
                                connect_error=AssertionError("no operator, no database"))
        self.assertEqual(code, cli.EXIT_REVERT_REFUSED)
        self.assertIn("--actor", err)
        self.revert.assert_not_called()

    def test_an_unknown_batch_is_refused_instead_of_falling_back(self):
        self.describe.return_value = _summary(known=False, rows=0, revertible=0,
                                              reverted=0, outcomes={}, decided_by=[])
        code, out, _ = self._run(["--revert-batch", "no-such-run", "--actor", "alice",
                                  "--apply"])
        self.assertEqual(code, cli.EXIT_REVERT_REFUSED)
        self.assertIn("REFUSED", out)
        self.assertIn("no other batch was taken instead", out)
        self.revert.assert_not_called()
        self.assertEqual(self.conn.commits, 0)
        self.assertEqual(self.conn.rollbacks, 1)

    def test_a_batch_that_applied_nothing_is_reported_without_touching_cast(self):
        self.describe.return_value = _summary(revertible=0, reverted=0,
                                              outcomes={"blocked": 3}, rows=3)
        code, out, _ = self._run(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("nothing to revert", out)
        self.revert.assert_not_called()
        self.assertEqual(self.conn.commits, 0)

    def test_a_repeat_after_a_successful_revert_is_a_clean_no_op(self):
        self.describe.return_value = _summary(revertible=0, reverted=2,
                                              outcomes={"reverted": 2}, rows=2)
        code, out, _ = self._run(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("already reverted", out)
        self.assertIn("Re-running is safe", out)
        self.revert.assert_not_called()

    def test_conflicts_exit_non_zero_and_say_a_person_decides(self):
        self.revert.return_value = _report(
            conflicts=1, items=[
                {"decision_id": 2, "video_id": "v2", "status": "conflict",
                 "reason": "cast_modified_since_apply"},
                {"decision_id": 1, "video_id": "v1", "status": "reverted"},
            ])
        code, out, _ = self._run(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_REVERT_INCOMPLETE)
        self.assertIn("cast_modified_since_apply", out)
        self.assertIn("A human has to decide", out)
        self.assertIn("1 left untouched as conflicts", out)

    def test_a_database_failure_reports_that_nothing_was_changed(self):
        self.describe.side_effect = RuntimeError("connection lost")
        code, _, err = self._run(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_DATABASE)
        self.assertIn("Nothing was changed", err)
        self.assertEqual(self.conn.commits, 0)

    def test_json_output_carries_the_audit_facts(self):
        code, out, _ = self._run(["--revert-batch", BATCH, "--actor", "alice", "--json"])
        self.assertEqual(code, cli.EXIT_OK, out)
        payload = json.loads(out)
        self.assertEqual(payload["mode"], "revert_batch")
        self.assertEqual(payload["batch_id"], BATCH)
        self.assertEqual(payload["actor"], "alice")
        self.assertFalse(payload["apply"])
        self.assertFalse(payload["flags_changed"])
        self.assertEqual(payload["batch"]["decided_by"], [AUTO_CAST_ACTOR])

    def test_revert_and_off_are_exclusive_and_nothing_bypasses_the_vetoes(self):
        for argv in (["--off", "--revert-batch", BATCH, "--actor", "alice"],
                     ["--status", "--revert-batch", BATCH, "--actor", "alice"],
                     ["--revert-batch", BATCH, "--actor", "alice", "--force"],
                     ["--revert-batch", BATCH, "--actor", "alice", "--no-verify"],
                     ["--revert-all", "--actor", "alice"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    cli.main(argv)
        source = Path(cli.__file__).read_text(encoding="utf-8")
        for flag in ('"--force"', '"--no-verify"', '"--all"', '"--on"', '"--enable"'):
            self.assertNotIn(flag, source)


class RevertBatchDatabaseTest(PgTestCase):
    """The real undo path, entered through the command line."""

    def _seed(self, batch_id, video_id, name):
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO videos (id, provider, title, performers) VALUES (%s,'telegram',%s,"
                    " %s::jsonb)", (video_id, f"film {video_id}", json.dumps([name])))
                row = conn.execute(
                    "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id,"
                    " performer_id, performer_name, mode, outcome, reason, cast_before,"
                    " cast_after, added_names, decided_by) "
                    "VALUES (%s, %s, %s, %s, %s, 'auto', 'applied', 'wave', '[]'::jsonb,"
                    " %s::jsonb, %s::jsonb, %s) RETURNING decision_id",
                    (batch_id, f"job-{video_id}", video_id, f"p-{name}", name,
                     json.dumps([name]), json.dumps([name]), AUTO_CAST_ACTOR)).fetchone()
                return int(row[0])
        finally:
            conn.close()

    def _cast(self, video_id):
        conn = db.connect(self.db_url)
        try:
            row = conn.execute("SELECT performers FROM videos WHERE id = %s",
                               (video_id,)).fetchone()
            return json.loads(row[0] or "[]")
        finally:
            conn.close()

    def _audit(self, decision_id):
        conn = db.connect(self.db_url)
        try:
            row = conn.execute(
                "SELECT outcome, reverted_at IS NOT NULL, reverted_by, revert_note "
                "FROM face_cast_decisions_audit WHERE decision_id = %s", (decision_id,)).fetchone()
            return (str(row[0]), bool(row[1]), str(row[2] or ""), str(row[3] or ""))
        finally:
            conn.close()

    def _cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv, connect=lambda: db.connect(self.db_url))
        return code, out.getvalue(), err.getvalue()

    def test_wrong_identifier_reverts_nothing_and_leaves_the_named_cast(self):
        first = self._seed(BATCH, "v1", "Ann")
        code, out, _ = self._cli(["--revert-batch", "no-such-run", "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_REVERT_REFUSED, out)
        self.assertIn("REFUSED", out)
        self.assertEqual(self._cast("v1"), ["Ann"])
        self.assertEqual(self._audit(first)[:2], ("applied", False))

    def test_only_the_named_batch_is_reverted(self):
        mine = self._seed(BATCH, "v1", "Ann")
        theirs = self._seed(OTHER, "v2", "Bo")
        code, out, _ = self._cli(["--revert-batch", BATCH, "--actor", "alice", "--apply",
                                  "--reason", "wave_stopped"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertEqual(self._cast("v1"), [])
        self.assertEqual(self._audit(mine)[:3], ("reverted", True, "alice"))
        self.assertIn("wave_stopped", self._audit(mine)[3])
        self.assertEqual(self._cast("v2"), ["Bo"], "a second batch is never touched")
        self.assertEqual(self._audit(theirs)[:2], ("applied", False))

    def test_preview_leaves_the_cast_and_the_audit_exactly_as_they_were(self):
        mine = self._seed(BATCH, "v1", "Ann")
        code, out, _ = self._cli(["--revert-batch", BATCH, "--actor", "alice"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("would revert", out)
        self.assertEqual(self._cast("v1"), ["Ann"])
        self.assertEqual(self._audit(mine), ("applied", False, "", ""))

    def test_a_later_manual_cast_survives_and_only_the_conflict_is_recorded(self):
        mine = self._seed(BATCH, "v1", "Ann")
        theirs = self._seed(OTHER, "v2", "Bo")
        clean = self._seed(BATCH, "v3", "Cy")
        conn = db.connect(self.db_url)
        try:
            with conn:  # a person widens the cast of v1 after the wave wrote it
                conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = 'v1'",
                             (json.dumps(["Ann", "Zed"]),))
        finally:
            conn.close()
        code, out, _ = self._cli(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_REVERT_INCOMPLETE, out)
        self.assertEqual(self._cast("v1"), ["Ann", "Zed"], "the manual work stays intact")
        outcome, reverted, _, note = self._audit(mine)
        self.assertEqual((outcome, reverted), ("applied", False))
        self.assertTrue(note.startswith("revert_conflict:"), note)
        self.assertEqual(self._cast("v3"), [], "the untouched decision of the batch reverts")
        self.assertEqual(self._audit(clean)[:2], ("reverted", True))
        self.assertEqual(self._cast("v2"), ["Bo"])
        self.assertEqual(self._audit(theirs)[:2], ("applied", False))

        # Repeating the command cannot overwrite the person's cast either.
        again, out_again, _ = self._cli(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(again, cli.EXIT_REVERT_INCOMPLETE, out_again)
        self.assertEqual(self._cast("v1"), ["Ann", "Zed"])
        self.assertEqual(self._audit(mine)[:3], ("applied", False, "alice"))

    def test_a_reverted_batch_repeats_as_a_clean_no_op(self):
        mine = self._seed(BATCH, "v1", "Ann")
        code, out, _ = self._cli(["--revert-batch", BATCH, "--actor", "alice", "--apply"])
        self.assertEqual(code, cli.EXIT_OK, out)
        before = (self._cast("v1"), self._audit(mine))
        code, out, _ = self._cli(["--revert-batch", BATCH, "--actor", "bob", "--apply"])
        self.assertEqual(code, cli.EXIT_OK, out)
        self.assertIn("Re-running is safe", out)
        self.assertEqual((self._cast("v1"), self._audit(mine)), before)
        conn = db.connect(self.db_url)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM face_cast_decisions_audit WHERE batch_id = %s",
                                (BATCH,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(int(rows[0]), 1, "a repeat must not append to the history")


if __name__ == "__main__":
    unittest.main()
