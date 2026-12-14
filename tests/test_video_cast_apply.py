"""Database tests for the deliberate step that writes approved cast to a film."""

from __future__ import annotations

import json
import unittest

from common.video_cast_proposals import (
    UnknownVideo,
    apply_approved_cast,
    decide_proposal,
    list_proposals,
    pending_application,
    upsert_proposal,
)
from pg_helper import PgTestCase

VIDEO = "telegram:-100:7:7001"
OTHER_VIDEO = "telegram:-100:7:7002"


class CastApplicationTest(PgTestCase):
    def setUp(self):
        super().setUp()
        for video_id, performers in ((VIDEO, []), (OTHER_VIDEO, ["Existing Name"])):
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, performers, categories, tags)"
                " VALUES (%s, 'telegram', %s, %s::jsonb, '[]'::jsonb, '[]'::jsonb)",
                (video_id, video_id, json.dumps(performers)),
            )
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES ('stashdb:adam', 'stashdb', 'adam', 'Adam Awbride', true),"
            "        ('stashdb:lok1', 'stashdb', 'lok1', 'Magnus Loki', true)")
        self.conn.commit()

    def _approved(self, video_id, performer_id, name, *, source="phash"):
        proposal_id = upsert_proposal(self.conn, video_id=video_id, performer_name=name,
                                      source=source, performer_id=performer_id, confidence=0.8)
        decide_proposal(self.conn, proposal_id, status="approved", actor="reviewer")
        self.conn.commit()
        return proposal_id

    def _cast(self, video_id=VIDEO) -> list[str]:
        row = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                (video_id,)).fetchone()
        value = row[0]
        if isinstance(value, (str, bytes)):
            value = json.loads(value or "[]")
        return list(value or [])

    def test_a_dry_run_writes_nothing(self):
        self._approved(VIDEO, "stashdb:adam", "Adam Awbride")

        report = apply_approved_cast(self.conn, VIDEO, dry_run=True)
        self.conn.commit()

        self.assertEqual(report["mode"], "dry_run")
        self.assertEqual(report["added"], ["Adam Awbride"])
        self.assertEqual(self._cast(), [])
        self.assertFalse(list_proposals(self.conn, video_id=VIDEO)[0]["applied"])

    def test_approved_claims_reach_the_cast_and_the_film_index(self):
        self._approved(VIDEO, "stashdb:adam", "Adam Awbride")
        self._approved(VIDEO, "stashdb:lok1", "Magnus Loki")

        report = apply_approved_cast(self.conn, VIDEO, actor="reviewer@local")
        self.conn.commit()

        self.assertTrue(report["changed"])
        self.assertEqual(report["added"], ["Adam Awbride", "Magnus Loki"])
        self.assertEqual(self._cast(), ["Adam Awbride", "Magnus Loki"])
        indexed = self.conn.execute(
            "SELECT performer_name FROM video_performers WHERE video_id = %s"
            " ORDER BY position", (VIDEO,)).fetchall()
        self.assertEqual([row[0] for row in indexed], ["Adam Awbride", "Magnus Loki"])
        stored = self.conn.execute(
            "SELECT applied_by FROM video_cast_proposals WHERE video_id = %s LIMIT 1",
            (VIDEO,)).fetchone()
        self.assertEqual(stored[0], "reviewer@local")

    def test_pending_and_rejected_claims_never_reach_the_cast(self):
        waiting = upsert_proposal(self.conn, video_id=VIDEO, performer_name="Adam Awbride",
                                  source="phash", performer_id="stashdb:adam")
        rejected = upsert_proposal(self.conn, video_id=VIDEO, performer_name="Magnus Loki",
                                   source="manual", performer_id="stashdb:lok1")
        decide_proposal(self.conn, rejected, status="rejected", actor="reviewer")
        self.conn.commit()

        report = apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()

        self.assertEqual(report["added"], [])
        self.assertEqual(self._cast(), [])
        self.assertTrue(waiting)

    def test_existing_names_keep_their_order_and_are_never_removed(self):
        self._approved(OTHER_VIDEO, "stashdb:adam", "Adam Awbride")

        report = apply_approved_cast(self.conn, OTHER_VIDEO)
        self.conn.commit()

        self.assertEqual(self._cast(OTHER_VIDEO), ["Existing Name", "Adam Awbride"])
        self.assertEqual(report["added"], ["Adam Awbride"])

    def test_a_name_already_in_the_cast_is_reported_not_duplicated(self):
        self._approved(OTHER_VIDEO, "stashdb:adam", "Adam Awbride")
        self.conn.execute("UPDATE videos SET performers = %s::jsonb WHERE id = %s",
                          (json.dumps(["adam awbride"]), OTHER_VIDEO))
        self.conn.commit()

        report = apply_approved_cast(self.conn, OTHER_VIDEO)
        self.conn.commit()

        self.assertEqual(report["added"], [])
        self.assertEqual(report["already_in_cast"], ["Adam Awbride"])
        self.assertEqual(len(self._cast(OTHER_VIDEO)), 1)
        self.assertTrue(list_proposals(self.conn, video_id=OTHER_VIDEO)[0]["applied"])

    def test_a_performer_the_catalogue_does_not_know_is_reported_not_written(self):
        proposal_id = upsert_proposal(self.conn, video_id=VIDEO, performer_name="Ghost Person",
                                      source="manual")
        decide_proposal(self.conn, proposal_id, status="approved", actor="reviewer")
        self.conn.commit()

        report = apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()

        self.assertEqual(report["added"], [])
        self.assertEqual(report["skipped"], [{"proposal_id": proposal_id,
                                              "performer_name": "Ghost Person",
                                              "reason": "unknown_performer"}])
        self.assertEqual(self._cast(), [])
        self.assertFalse(list_proposals(self.conn, video_id=VIDEO)[0]["applied"])

    def test_a_manual_claim_uses_the_catalogue_spelling(self):
        proposal_id = upsert_proposal(self.conn, video_id=VIDEO, performer_name="adam awbride",
                                      source="manual")
        decide_proposal(self.conn, proposal_id, status="approved", actor="reviewer")
        self.conn.commit()

        report = apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()

        self.assertEqual(report["added"], ["Adam Awbride"])
        self.assertEqual(self._cast(), ["Adam Awbride"])

    def test_a_rerun_writes_nothing_and_keeps_the_first_application(self):
        self._approved(VIDEO, "stashdb:adam", "Adam Awbride")
        apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()
        first = self.conn.execute(
            "SELECT applied_at FROM video_cast_proposals WHERE video_id = %s", (VIDEO,)
        ).fetchone()[0]

        report = apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()

        second = self.conn.execute(
            "SELECT applied_at FROM video_cast_proposals WHERE video_id = %s", (VIDEO,)
        ).fetchone()[0]
        self.assertEqual(report["added"], [])
        self.assertEqual(report["skipped"][0]["reason"], "already_applied")
        self.assertEqual(self._cast(), ["Adam Awbride"])
        self.assertEqual(first, second)

    def test_a_name_removed_by_hand_stays_removed_until_the_decision_is_reverted(self):
        self._approved(VIDEO, "stashdb:adam", "Adam Awbride")
        apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()
        self.conn.execute("UPDATE videos SET performers = '[]'::jsonb WHERE id = %s", (VIDEO,))
        self.conn.commit()

        apply_approved_cast(self.conn, VIDEO)
        self.conn.commit()

        self.assertEqual(self._cast(), [])

    def test_an_unknown_film_is_a_clear_error(self):
        with self.assertRaises(UnknownVideo):
            apply_approved_cast(self.conn, "telegram:missing")

    def test_pending_application_lists_films_with_approved_unwritten_claims(self):
        self._approved(VIDEO, "stashdb:adam", "Adam Awbride")
        self._approved(OTHER_VIDEO, "stashdb:lok1", "Magnus Loki")
        apply_approved_cast(self.conn, OTHER_VIDEO)
        self.conn.commit()

        waiting = pending_application(self.conn)

        self.assertEqual([item["video_id"] for item in waiting], [VIDEO])
        self.assertEqual(waiting[0]["proposals"], 1)


if __name__ == "__main__":
    unittest.main()
