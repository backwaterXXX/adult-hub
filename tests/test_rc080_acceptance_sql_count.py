from __future__ import annotations

import unittest

from tools.rc080_acceptance import CountingConnection, timed


class _DummyConn:
    def __init__(self) -> None:
        self.row_factory = None
        self.autocommit = True

    def execute(self, statement, params=None):
        return []


class TestRc080AcceptanceSqlCount(unittest.TestCase):
    def test_timed_records_per_request_sql_counts_not_five_repeat_sum(self) -> None:
        conn = CountingConnection(_DummyConn())
        clear_calls = 0

        def clear_cache() -> None:
            nonlocal clear_calls
            clear_calls += 1

        def operation(c: CountingConnection) -> str:
            c.execute("SAVEPOINT sp_1")
            c.execute("SELECT set_config('app.user_id', %s, true)", ("u1",))
            c.execute("SELECT id, title FROM videos WHERE hidden = FALSE LIMIT 24")
            c.execute("SELECT count(*) FROM videos WHERE hidden = FALSE")
            c.execute("RELEASE SAVEPOINT sp_1")
            return "ok"

        _median, _p95, result = timed(
            lambda: operation(conn),
            repeats=5,
            conn=conn,
            warmup=True,
            clear_before_each=clear_cache,
        )

        self.assertEqual(result, "ok")
        self.assertEqual(clear_calls, 6)  # 1 warmup + 5 repeats
        self.assertEqual(len(conn.run_counts), 5)
        self.assertEqual(conn.run_counts, [(2, 3)] * 5)
        self.assertEqual(conn.sql_counts(), (2, 3))
        self.assertEqual(len(conn.statements), 5)
        widest = conn.widest_statement()
        self.assertIsNotNone(widest)
        self.assertEqual(widest[0], "SELECT id, title FROM videos WHERE hidden = FALSE LIMIT 24")


if __name__ == "__main__":
    unittest.main()
