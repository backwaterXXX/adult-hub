"""Withdrawal of reference data: what is deleted, and that dry run deletes nothing."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from common.performer_reference_images import purge_reference_data
from tools import purge_performer_reference


class _Cursor:
    def __init__(self, row=None, rowcount: int = 0) -> None:
        self._row = row
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return []


class _Conn:
    def __init__(self, counts=(4, 12, 1)) -> None:
        self.counts = counts
        self.statements: list[str] = []
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def execute(self, sql: str, params=None) -> _Cursor:
        self.statements.append(" ".join(sql.split()))
        if "SELECT" in sql and "count(*)" in sql:
            return _Cursor(self.counts)
        return _Cursor(rowcount=int(str(params[0]).count(",")) + 1)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


class PurgeReferenceDataTests(unittest.TestCase):
    def test_deletes_images_embeddings_and_gallery(self):
        conn = _Conn()
        counts = purge_reference_data(conn, ["stashdb:a"])
        self.assertEqual(counts["performers"], 1)
        tables = " ".join(conn.statements)
        self.assertIn("DELETE FROM performer_reference_images", tables)
        self.assertIn("DELETE FROM performer_reference_embeddings", tables)
        self.assertIn("DELETE FROM performer_reference_galleries", tables)

    def test_duplicate_and_blank_ids_collapse(self):
        conn = _Conn()
        counts = purge_reference_data(conn, [" stashdb:a ", "stashdb:a", ""])
        self.assertEqual(counts["performers"], 1)

    def test_no_ids_issues_no_statement(self):
        conn = _Conn()
        counts = purge_reference_data(conn, [])
        self.assertEqual(counts, {"performers": 0, "images": 0, "embeddings": 0, "galleries": 0})
        self.assertEqual(conn.statements, [])


class PurgeToolTests(unittest.TestCase):
    def _run(self, argv: list[str], conn: _Conn) -> dict:
        out = io.StringIO()
        with mock.patch.object(purge_performer_reference.db, "connect", return_value=conn), \
                redirect_stdout(out):
            code = purge_performer_reference.main(argv)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_dry_run_reports_and_rolls_back(self):
        conn = _Conn(counts=(4, 12, 1))
        report = self._run(["--performer-id", "stashdb:a"], conn)
        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["would_delete"], {"images": 4, "embeddings": 12, "galleries": 1})
        self.assertNotIn("deleted", report)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(conn.committed)

    def test_apply_deletes_and_commits(self):
        conn = _Conn(counts=(4, 12, 1))
        report = self._run(["--performer-id", "stashdb:a", "--apply"], conn)
        self.assertEqual(report["mode"], "apply")
        self.assertEqual(report["deleted"]["performers"], 1)
        self.assertTrue(conn.committed)

    def test_requires_a_performer(self):
        with mock.patch.object(purge_performer_reference, "argparse") as patched:
            patched.ArgumentParser.side_effect = SystemExit(2)
            with self.assertRaises(SystemExit):
                purge_performer_reference.main([])


if __name__ == "__main__":
    unittest.main()
