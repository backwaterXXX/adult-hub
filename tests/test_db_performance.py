"""Database performance report contract."""

from __future__ import annotations

import unittest

from common.db_performance import read_db_performance
from tests.pg_helper import PgTestCase


class DatabasePerformanceTests(PgTestCase):
    def test_reports_connections_statements_and_tables(self):
        report = read_db_performance(self.db_url, limit=5)
        self.assertTrue(report["available"])
        self.assertGreater(report["database_bytes"], 0)
        self.assertEqual(set(report["connections"]), {"active", "known", "total"})
        self.assertIn("statements_available", report)
        self.assertLessEqual(len(report["tables"]), 5)
        self.assertTrue(any(row["name"] == "videos" for row in read_db_performance(self.db_url, limit=50)["tables"]))

    def test_missing_database_is_unavailable(self):
        self.assertFalse(read_db_performance(None)["available"])


if __name__ == "__main__":
    unittest.main()
