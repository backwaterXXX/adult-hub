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

    def seed_review(self, count: int) -> None:
        """Films with no cast whose claim names a catalogued performer.

        The claim stays pending with a ``review`` conclusion - the kind of row that
        used to occupy the head of the queue forever.
        """
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES ('perf-1', 'test', 'perf-1', 'Jane Doe')"
                " ON CONFLICT (id) DO NOTHING")
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration)"
                " VALUES (%s, 'test', %s, 600)",
                [(f"test:r{index}", f"Film {index}") for index in range(count)])
            for index in range(count):
                upsert_proposal(
                    self.conn, kind="cast", source="phash", video_id=f"test:r{index}",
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

    def test_an_unchanged_queue_costs_no_lookups_and_no_decisions(self):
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
        # The first pass recorded what each conclusion was drawn from, so the claims
        # that came back unchanged are not selected at all - the pass costs one
        # selection and one count, not a decision per row.
        self.assertEqual(report["considered"], 0)
        self.assertEqual(report["held_back"], 100)
        self.assertEqual(after, before)
        self.assertLess(elapsed, 30.0, f"100 unchanged claims took {elapsed:.1f}s")

    def test_a_queue_of_review_rows_does_not_hide_the_rows_behind_them(self):
        # A review row stays pending, so a pass that always read the oldest batch
        # read the same rows forever and never reached the tail of the queue.
        self.seed_review(250)
        passes = []
        while len(passes) < 6:
            with self.conn:
                report = automation.run(self.conn, limit=100)
            passes.append(report["considered"])
            if not report["truncated"]:
                break

        self.assertEqual(sum(passes), 250)
        self.assertEqual(passes, [100, 100, 50])
        with self.conn:
            settled = automation.run(self.conn, limit=100)
        self.assertEqual(settled["considered"], 0)
        self.assertEqual(settled["held_back"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE status = 'pending'"
        ).fetchone()[0], 0)

    def test_a_changed_claim_is_evaluated_again(self):
        self.seed_review(3)
        with self.conn:
            automation.run(self.conn, limit=10)
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET payload = jsonb_set(payload, '{performer_name}',"
                " '\"Jane Doe\"') || '{\"note\": \"re-filed\"}'::jsonb"
                " WHERE proposal_id IN (SELECT proposal_id FROM video_proposals LIMIT 1)")

        with self.conn:
            report = automation.run(self.conn, limit=10)

        self.assertEqual(report["considered"], 1)
        self.assertEqual(report["held_back"], 0)

    def test_a_state_row_from_another_rules_epoch_is_not_trusted(self):
        # The epoch is the sum of the rule versions, and ``ensure_rules`` writes the
        # registry back on every pass - so it moves when a rule's version moves in
        # the code, which is a deploy. A state row from another epoch is therefore a
        # conclusion drawn by older rules and has to be reached again.
        self.seed_review(2)
        with self.conn:
            automation.run(self.conn, limit=10)
        with self.conn:
            self.conn.execute(
                "UPDATE automation_proposal_state SET rules_epoch = rules_epoch - 1")

        with self.conn:
            report = automation.run(self.conn, limit=10)

        self.assertEqual(report["considered"], 2)
        self.assertEqual(report["unchanged"], 2)
        self.assertEqual(report["changes"], 0)
        with self.conn:
            again = automation.run(self.conn, limit=10)
        # The second pass re-evaluated them and refreshed the epoch, so the third
        # one is back to doing nothing: a deploy costs one pass, not every pass.
        self.assertEqual(again["considered"], 0)
        self.assertEqual(again["held_back"], 0)

    def test_an_empty_catalog_is_not_an_error(self):
        with self.conn:
            report = automation.run(self.conn, limit=100)
        self.assertEqual(report["considered"], 0)
        self.assertEqual(report["failed"], 0)


if __name__ == "__main__":
    unittest.main()
