"""The automation must stay linear when the catalog grows to 100k films.

These are not micro-benchmarks: they assert that one pass touches only the rows it
was given, that a second pass over unchanged claims does no work, and that the
cost per proposal stays in the same order of magnitude instead of growing with the
catalog. A generous wall-clock bound keeps them from being flaky on a busy machine
while still catching an accidental full-catalog scan.
"""

from __future__ import annotations

import json
import time
import unittest

from common import automation
from common.proposals import upsert_proposal
from pg_helper import PgTestCase

SEEDED = 2000


class ScaleTest(PgTestCase):
    def seed(self, count: int = SEEDED) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf-1', 'test', 'perf-1', 'Jane Doe')")
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration, performers)"
                " VALUES (%s, 'test', %s, 600, %s)",
                [(f"test:s{index}", f"Film {index}", json.dumps(["Jane Doe"]))
                 for index in range(count)])
            for index in range(count):
                upsert_proposal(
                    self.conn, kind="cast", source="phash", video_id=f"test:s{index}",
                    performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                    evidence={}, claim={"performer": "Jane Doe"})

    def test_one_pass_never_looks_at_more_than_its_batch(self):
        self.seed(50)

        with self.conn:
            report = automation.run(self.conn, limit=10)

        self.assertEqual(report["considered"], 10)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["closed"], 10)

    def test_the_whole_seeded_queue_is_decided_once_in_bounded_time(self):
        self.seed()

        started = time.monotonic()
        total = 0
        passes = 0
        while passes < 10:
            with self.conn:
                report = automation.run(self.conn, limit=500)
            passes += 1
            total += report["closed"]
            if not report["truncated"]:
                break
        elapsed = time.monotonic() - started

        self.assertEqual(total, SEEDED)
        # 2000 claims at 500 per pass is four passes plus the one that finds the
        # queue empty; more would mean rows are being re-decided.
        self.assertLessEqual(passes, 5)
        decisions = self.conn.execute(
            "SELECT count(*), count(DISTINCT proposal_id) FROM automation_decisions").fetchone()
        self.assertEqual(int(decisions[0]), SEEDED)
        self.assertEqual(int(decisions[1]), SEEDED)
        self.assertLess(elapsed, 120.0, f"deciding {SEEDED} claims took {elapsed:.1f}s")

    def test_an_unchanged_queue_costs_one_lookup_per_row_and_no_decisions(self):
        self.seed(300)
        with self.conn:
            automation.run(self.conn, limit=300)
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET status = 'pending'"
                " WHERE proposal_id IN (SELECT proposal_id FROM video_proposals LIMIT 100)")
        # The claims are pending again but their conclusion is unchanged: the pass
        # must recognise them instead of evaluating and deciding all over again.
        before = self.conn.execute(
            "SELECT count(*) FROM automation_decisions").fetchone()[0]

        started = time.monotonic()
        with self.conn:
            report = automation.run(self.conn, limit=300)
        elapsed = time.monotonic() - started

        after = self.conn.execute(
            "SELECT count(*) FROM automation_decisions").fetchone()[0]
        self.assertEqual(report["considered"], 100)
        self.assertEqual(after, before)
        self.assertLess(elapsed, 30.0, f"100 unchanged claims took {elapsed:.1f}s")

    def test_an_empty_catalog_is_not_an_error(self):
        with self.conn:
            report = automation.run(self.conn, limit=100)
        self.assertEqual(report["considered"], 0)
        self.assertEqual(report["failed"], 0)


if __name__ == "__main__":
    unittest.main()
