"""Recovering cast a rebuild dropped, without losing anything that came later.

The rule is additive: only names the rebuild took away are added back, only where
the film still holds what the rebuild left, and never a name a person rejected.
"""

from __future__ import annotations

import json
import unittest

from common import lost_cast
from pg_helper import PgTestCase

RUN = "3f2a6f2e-0000-4000-8000-000000000002"


def cast(*names: str) -> str:
    return json.dumps(list(names))


class LostCastTest(PgTestCase):
    def film(self, video_id: str, performers, old, new, run_id: str = RUN) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, performers)"
                " VALUES (%s, 'telegram', %s, 600, %s)",
                (video_id, f"Film {video_id}", json.dumps(performers)))
            self.conn.execute(
                "INSERT INTO telegram_performer_rebuild_backup"
                " (run_id, video_id, old_performers, new_performers)"
                " VALUES (%s, %s, %s, %s)",
                (run_id, video_id, json.dumps(old), json.dumps(new)))

    def test_a_film_the_rebuild_emptied_is_recoverable(self):
        self.film("test:empty", [], ["Dropped Name"], [])

        report = lost_cast.lost_cast_report(self.conn, run_id=RUN)

        self.assertEqual(report["summary"]["videos_with_lost_cast"], 1)
        self.assertEqual(report["summary"]["recoverable_videos"], 1)
        self.assertEqual(report["videos"][0]["state"], "restorable")
        self.assertEqual(report["videos"][0]["lost_names"], ["Dropped Name"])

    def test_a_film_edited_after_the_rebuild_is_a_conflict(self):
        self.film("test:edited", ["Kept", "Later"], ["Kept", "Dropped"], ["Kept"])

        report = lost_cast.lost_cast_report(self.conn, run_id=RUN)

        self.assertEqual(report["videos"][0]["state"], "changed_since_rebuild")

        preview = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False)

        self.assertEqual(preview["restored"], 0)
        self.assertEqual(preview["skipped"][0]["reason"], "changed_since_rebuild")
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:edited'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept", "Later"])

    def test_force_recovers_even_then(self):
        self.film("test:edited", ["Kept", "Later"], ["Kept", "Dropped"], ["Kept"])

        result = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False, force=True)

        self.assertEqual(result["restored"], 1)
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:edited'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept", "Later", "Dropped"])

    def test_a_dry_run_changes_nothing_and_says_what_it_would_add(self):
        self.film("test:dry", ["Kept"], ["Kept", "Dropped"], ["Kept"])

        result = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=True)

        self.assertEqual(result["restored"], 1)
        self.assertEqual(result["changes"][0]["added"], ["Dropped"])
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:dry'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept"])

    def test_a_name_a_person_rejected_is_never_brought_back(self):
        self.film("test:rejected", ["Kept"], ["Kept", "Dropped"], ["Kept"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_proposals (proposal_id, kind, video_id, source, payload,"
                " evidence, status, dedupe_key, decided_by)"
                " VALUES ('p1', 'performer_name', 'test:rejected', 'ocr', %s, '{}',"
                "         'rejected', 'k1', 'reviewer')",
                (json.dumps({"candidate": "Dropped"}),))

        report = lost_cast.lost_cast_report(self.conn, run_id=RUN)
        result = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False)

        self.assertEqual(report["videos"][0]["rejected_names"], ["Dropped"])
        self.assertEqual(result["restored"], 0)
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:rejected'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept"])

    def test_the_recovery_is_idempotent(self):
        self.film("test:twice", ["Kept"], ["Kept", "Dropped"], ["Kept"])

        first = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False)
        second = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False)

        self.assertEqual(first["restored"], 1)
        self.assertEqual(second["restored"], 0)
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:twice'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept", "Dropped"])

    def test_an_already_restored_film_is_reported_not_rewritten(self):
        self.film("test:done", ["Kept", "Dropped"], ["Kept", "Dropped"], ["Kept"])

        report = lost_cast.lost_cast_report(self.conn, run_id=RUN)
        result = lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False)

        self.assertEqual(report["videos"][0]["state"], "already_restored")
        self.assertEqual(result["restored"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "already_restored")

    def test_the_recovery_is_recorded_as_an_applied_decision(self):
        self.film("test:audit", ["Kept"], ["Kept", "Dropped"], ["Kept"])

        lost_cast.restore_lost_cast(self.conn, run_id=RUN, dry_run=False, actor="tester")

        row = self.conn.execute(
            "SELECT rule_id, outcome, changed, actor, details FROM automation_decisions"
            " WHERE video_id = 'test:audit'").fetchone()
        self.assertEqual(row[0], "recovery.lost_cast")
        self.assertEqual(row[1], "applied")
        self.assertTrue(row[2])
        self.assertEqual(row[3], "tester")
        details = row[4] if isinstance(row[4], dict) else json.loads(row[4])
        self.assertEqual(details["added"], ["Dropped"])

    def test_a_film_without_lost_names_is_not_reported(self):
        self.film("test:fine", ["Kept"], ["Kept"], ["Kept"])

        report = lost_cast.lost_cast_report(self.conn, run_id=RUN)

        self.assertEqual(report["summary"]["videos_with_lost_cast"], 0)


if __name__ == "__main__":
    unittest.main()
