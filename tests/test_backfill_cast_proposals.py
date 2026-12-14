"""Backfill of proposals from recorded shadow decisions."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from tools import backfill_cast_proposals

DECISION = ("p-1", "telegram:1:2:3", "auto", "unambiguous", "stashdb:a", 0.81, 0.29, 2,
            25, 11, 0.6, 0.1)
ANONYMOUS = ("p-2", "telegram:1:2:4", "no_result", "no_usable_face", None, None, None, 0,
             25, 0, 0.6, 0.1)


class _Cursor:
    def __init__(self, rows=()) -> None:
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, decisions=(), names=None) -> None:
        self.decisions = list(decisions)
        self.names = names if names is not None else {"stashdb:a": "Adam Awbride"}
        self.proposals: list[dict] = []
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def execute(self, sql, params=None) -> _Cursor:
        statement = " ".join(sql.split())
        if "FROM video_face_decisions" in statement:
            return _Cursor(self.decisions)
        if "FROM performer_catalog" in statement:
            name = self.names.get(params[0])
            return _Cursor([(name,)] if name else [])
        return _Cursor()

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


class BackfillCastProposalsTests(unittest.TestCase):
    def _run(self, argv: list[str], conn: _Conn) -> dict:
        out = io.StringIO()
        with mock.patch.object(backfill_cast_proposals.db, "connect", return_value=conn), \
                redirect_stdout(out):
            code = backfill_cast_proposals.main(argv)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_dry_run_writes_nothing(self):
        conn = _Conn([DECISION, ANONYMOUS])
        report = self._run(["--since-days", "3"], conn)
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["decisions"], 2)
        self.assertEqual(report["proposals"], 1)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)

    def test_apply_turns_named_decisions_into_phash_proposals(self):
        conn = _Conn([DECISION, ANONYMOUS])
        with mock.patch.object(backfill_cast_proposals, "upsert_proposal") as upsert:
            report = self._run(["--since-days", "3", "--apply"], conn)

        self.assertEqual(report["mode"], "apply")
        self.assertEqual(report["proposals"], 1)
        self.assertTrue(conn.committed)
        kwargs = upsert.call_args.kwargs
        self.assertEqual(kwargs["source"], "phash")
        self.assertEqual(kwargs["performer_name"], "Adam Awbride")
        self.assertEqual(kwargs["performer_id"], "stashdb:a")
        self.assertEqual(kwargs["confidence"], 0.81)
        self.assertEqual(kwargs["evidence"]["support"], 2)

    def test_decisions_for_unknown_performers_are_counted_not_written(self):
        unknown = ("p-3", "telegram:1:2:5", "candidate", "single_moment_support",
                   "stashdb:gone", 0.65, 0.18, 1, 25, 7, 0.6, 0.1)
        conn = _Conn([unknown])
        with mock.patch.object(backfill_cast_proposals, "upsert_proposal") as upsert:
            report = self._run(["--since-days", "1", "--apply"], conn)

        self.assertEqual(report["proposals"], 0)
        self.assertEqual(report["unknown_performers"], 1)
        upsert.assert_not_called()

    def test_window_and_limit_are_clamped(self):
        conn = _Conn([])
        report = self._run(["--since-days", "99999", "--limit", "99999"], conn)
        self.assertEqual(report["since_days"], 3650)


if __name__ == "__main__":
    unittest.main()
