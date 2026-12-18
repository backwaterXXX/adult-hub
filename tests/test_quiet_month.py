"""A month of library work with nobody reading the panel.

The owner's target for this round is concrete: leave the library alone for a month and
come back to a handful of real problems, not a month of tasks. These tests drive the
real pass over a month of simulated time with nobody deciding anything, and assert the
two halves of that promise:

* nothing in the panel turns a waiting claim into required work - no failures were
  invented, no conflict appeared, no undo was left half done;
* when something *is* broken, it shows up as required work with the rule and the film
  behind it, so "nothing requires you" keeps meaning something.
"""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from common import automation, automation_attention
from common.proposals import upsert_proposal
from pg_helper import PgTestCase

DAY = 86400.0


class MonthWithoutAnOwner(PgTestCase):
    def setUp(self):
        super().setUp()
        self.start = time.time() - 30 * DAY
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title)"
                " SELECT 'month:' || g, 'test', 'Film ' || g FROM generate_series(1, 40) AS g")
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " SELECT 'perf:' || g, 'test', 'perf-' || g, 'Performer ' || g"
                " FROM generate_series(1, 10) AS g")

    def claim(self, video_id: str, performer_id: str | None, name: str,
              *, kind: str = "cast") -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind=kind, source="phash", video_id=video_id,
                performer_id=performer_id, payload={"performer_name": name},
                evidence={"provider": "phash"}, claim={"performer": name})
        return created["proposal_id"]

    def run_month(self, *, per_day: int = 3) -> dict[str, int]:
        """Thirty days of claims and passes, with nobody deciding anything."""
        totals = {"passes": 0, "considered": 0, "failed": 0, "review": 0, "archived": 0,
                  "changes": 0}
        for day in range(30):
            for index in range(per_day):
                video = f"month:{1 + (day * per_day + index) % 40}"
                if index % 3 == 0:
                    self.claim(video, f"perf:{1 + index % 10}", f"Performer {1 + index % 10}")
                elif index % 3 == 1:
                    # A name the catalog does not have: waiting, never a task.
                    self.claim(video, None, f"Stranger {day}-{index}")
                else:
                    self.claim(video, None, f"Performer {1 + index % 10}", kind="performer_name")
            for step in range(4):
                now = self.start + day * DAY + step * 6 * 3600
                with self.conn:
                    report = automation.run(self.conn, now=now, limit=50)
                totals["passes"] += 1
                for key in ("considered", "failed", "review", "archived", "changes"):
                    totals[key] += int(report[key])
        return totals

    def test_a_month_of_waiting_produces_no_required_work(self):
        totals = self.run_month()
        report = automation_attention.report(self.conn)

        self.assertEqual(report["required"]["total"], 0, report["required"]["groups"])
        self.assertFalse(report["required"]["needs_attention"])
        self.assertEqual(totals["failed"], 0)
        self.assertGreater(totals["archived"], 0, "optional name suggestions become history")
        self.assertEqual(totals["review"], 0, "nothing was left as manual work")
        self.assertEqual(report["optional"]["total"], 0, "archived history is not a queue")
        self.assertGreater(report["waiting"]["total"], 0, "no claim waited for a name")

    def test_the_backlog_grows_only_with_claims_nobody_can_decide(self):
        self.run_month()
        report = automation_attention.report(self.conn)
        pending = int(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE status = 'pending'").fetchone()[0])

        # Every open claim waits for new data; optional suggestions are history.
        self.assertEqual(pending, report["waiting"]["total"])
        self.assertEqual(report["optional"]["total"], 0)

    def test_a_broken_write_is_required_work_with_its_film(self):
        # A claim the film already satisfies is one automation may close by itself,
        # so it is the claim whose write can fail.
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = '[]'::jsonb || to_jsonb('Performer 1'::text)"
                " WHERE id = 'month:1'")
        self.claim("month:1", "perf:1", "Performer 1")
        with mock.patch.object(automation, "_apply_auto",
                               side_effect=RuntimeError("write failed")):
            with self.conn:
                report = automation.run(self.conn, now=self.start, limit=50)
        self.assertEqual(report["failed"], 1)

        attention = automation_attention.report(self.conn)
        self.assertEqual(attention["required"]["total"], 1)
        group = attention["required"]["groups"][0]
        self.assertTrue(group["key"].startswith("failed:"))
        self.assertEqual(group["sample_video_id"], "month:1")

        # A claim that failed is put back with a backoff instead of being retried on
        # the next pass: a poison claim must not fail ninety-six times a day.
        with self.conn:
            again = automation.run(self.conn, now=self.start, limit=50)
        self.assertEqual(again["considered"], 0)
        state = self.conn.execute(
            "SELECT decision, defer_count, details->>'error' FROM automation_proposal_state"
            " WHERE proposal_id = (SELECT proposal_id FROM video_proposals LIMIT 1)").fetchone()
        self.assertEqual(state[0], "defer")
        self.assertGreater(int(state[1]), 0)
        self.assertEqual(state[2], "RuntimeError")

    def test_a_hand_written_value_is_required_work_after_a_day(self):
        self.claim("month:2", "perf:2", "Performer 2")
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision)"
                " VALUES ('month:2', '{\"title\": \"Hand written\"}'::jsonb, 1)")
            created = upsert_proposal(
                self.conn, kind="metadata", source="stashdb", video_id="month:2",
                payload={"changes": {"title": "Source title"}, "expected_revision": 1},
                evidence={"provider": "stashdb"}, claim={"changes": {"title": "Source title"}})
        with self.conn:
            automation.run(self.conn, now=self.start, limit=50)
            self.conn.execute(
                "UPDATE automation_proposal_state SET evaluated_at ="
                " CURRENT_TIMESTAMP - interval '30 hours' WHERE proposal_id = %s",
                (created["proposal_id"],))

        attention = automation_attention.report(self.conn)
        required = {group["key"] for group in attention["required"]["groups"]}
        self.assertIn("conflict:review.manual_override", required)

    def test_the_answer_is_the_same_when_asked_twice(self):
        """Idempotence: a second month of nothing changes neither list nor counts."""
        self.run_month()
        first = automation_attention.report(self.conn)
        with self.conn:
            for _ in range(3):
                automation.run(self.conn, now=self.start + 31 * DAY, limit=50)
        second = automation_attention.report(self.conn)

        self.assertEqual(first["required"]["total"], second["required"]["total"])
        self.assertEqual(first["optional"]["total"], second["optional"]["total"])
        self.assertEqual(json.dumps(first["waiting"]), json.dumps(second["waiting"]))


if __name__ == "__main__":
    unittest.main()
