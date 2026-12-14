"""Database tests for the shared cast proposal queue."""

from __future__ import annotations

import unittest

from common.video_cast_proposals import (
    STATUSES,
    approved_performers,
    decide_proposal,
    list_proposals,
    proposal_stats,
    proposals_needing_review,
    revert_proposal,
    upsert_proposal,
    withdraw_proposals,
)
from pg_helper import PgTestCase

VIDEO = "telegram:-100:1:9001"


class ProposalValidationTest(unittest.TestCase):
    def test_unknown_source_is_refused(self):
        with self.assertRaises(ValueError):
            upsert_proposal(None, video_id=VIDEO, performer_name="A", source="astrology")

    def test_blank_name_or_video_is_refused(self):
        with self.assertRaises(ValueError):
            upsert_proposal(None, video_id="", performer_name="A", source="phash")
        with self.assertRaises(ValueError):
            upsert_proposal(None, video_id=VIDEO, performer_name="   ", source="phash")

    def test_confidence_outside_the_unit_range_is_refused(self):
        with self.assertRaises(ValueError):
            upsert_proposal(None, video_id=VIDEO, performer_name="A", source="phash",
                            confidence=1.4)

    def test_a_decision_is_approved_rejected_or_skipped(self):
        with self.assertRaises(ValueError):
            decide_proposal(None, "prop-1", status="pending")
        self.assertIn("skipped", STATUSES)


class ProposalQueueTest(PgTestCase):
    def test_one_row_per_claim_and_a_created_event(self):
        first = upsert_proposal(self.conn, video_id=VIDEO, performer_name="Adam Awbride",
                                source="phash", performer_id="stashdb:a", confidence=0.7,
                                evidence={"score": 0.7, "support": 2})
        second = upsert_proposal(self.conn, video_id=VIDEO, performer_name="adam awbride",
                                 source="phash", performer_id="stashdb:a", confidence=0.8,
                                 evidence={"score": 0.8, "support": 3})
        self.conn.commit()

        self.assertEqual(first, second)
        rows = list_proposals(self.conn, video_id=VIDEO)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["confidence"], 0.8)
        self.assertEqual(rows[0]["status"], "pending")

        events = self.conn.execute(
            "SELECT action FROM video_cast_proposal_events WHERE proposal_id = %s",
            (first,),
        ).fetchall()
        self.assertEqual([row[0] for row in events], ["created"])

    def test_evidence_comes_back_as_a_mapping(self):
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="Magnus Loki",
                        source="phash", confidence=0.67,
                        evidence={"score": 0.6745, "support": 1, "reason": "single_moment_support"})
        self.conn.commit()

        row = list_proposals(self.conn, video_id=VIDEO)[0]

        self.assertIsInstance(row["evidence"], dict)
        self.assertEqual(row["evidence"]["score"], 0.6745)
        self.assertEqual(row["evidence"]["reason"], "single_moment_support")

    def test_review_decisions_are_recorded_and_revertible(self):
        proposal_id = upsert_proposal(self.conn, video_id=VIDEO, performer_name="Nick Floyd",
                                      source="experiment", confidence=0.67)
        self.conn.commit()

        self.assertTrue(decide_proposal(self.conn, proposal_id, status="approved",
                                       actor="reviewer@local", note="twarz zgodna"))
        self.conn.commit()
        row = self.conn.execute(
            "SELECT status, decided_by FROM video_cast_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()
        self.assertEqual(tuple(row), ("approved", "reviewer@local"))
        self.assertFalse(decide_proposal(self.conn, proposal_id, status="rejected"))

        self.assertTrue(revert_proposal(self.conn, proposal_id, actor="reviewer@local"))
        self.conn.commit()
        self.assertEqual(list_proposals(self.conn, status="pending")[0]["proposal_id"],
                         proposal_id)
        actions = [row[0] for row in self.conn.execute(
            "SELECT action FROM video_cast_proposal_events WHERE proposal_id = %s"
            " ORDER BY event_id", (proposal_id,)).fetchall()]
        self.assertEqual(actions, ["created", "approved", "reverted"])

    def test_withdrawal_removes_pending_claims_of_one_source(self):
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="A", source="phash")
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="B", source="phash")
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="C", source="manual")
        self.conn.commit()

        withdrawn = withdraw_proposals(self.conn, VIDEO, source="phash")
        self.conn.commit()

        self.assertEqual(withdrawn, 2)
        remaining = list_proposals(self.conn, video_id=VIDEO, status="pending")
        self.assertEqual([row["performer_name"] for row in remaining], ["C"])

    def test_only_approved_claims_are_available_to_cast_writes(self):
        pending = upsert_proposal(self.conn, video_id=VIDEO, performer_name="A", source="phash")
        approved = upsert_proposal(self.conn, video_id=VIDEO, performer_name="B", source="manual")
        decide_proposal(self.conn, approved, status="approved", actor="reviewer")
        self.conn.commit()

        names = [row["performer_name"] for row in approved_performers(self.conn, VIDEO)]
        self.assertEqual(names, ["B"])
        self.assertNotIn("A", names)
        self.assertTrue(pending)

    def test_review_queue_keeps_the_sources_a_person_must_look_at(self):
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="A", source="stashdb")
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="B", source="phash")
        self.conn.commit()

        queue = proposals_needing_review(self.conn)
        self.assertEqual([row["performer_name"] for row in queue], ["B"])

    def test_a_reviewer_can_skip_a_proposal_and_take_it_back(self):
        # "Not sure" is neither approval nor rejection: the claim leaves the queue
        # and never reaches the cast, but the decision stays in the history.
        proposal_id = upsert_proposal(self.conn, video_id=VIDEO, performer_name="Skips A Lot",
                                      source="phash", confidence=0.51)
        self.conn.commit()

        self.assertTrue(decide_proposal(self.conn, proposal_id, status="skipped",
                                       actor="reviewer@local"))
        self.conn.commit()
        self.assertEqual(list_proposals(self.conn, status="pending"), [])
        skipped = list_proposals(self.conn, status="skipped")
        self.assertEqual([row["proposal_id"] for row in skipped], [proposal_id])
        self.assertEqual(skipped[0]["decided_by"], "reviewer@local")
        self.assertEqual(approved_performers(self.conn, VIDEO), [])

        self.assertTrue(revert_proposal(self.conn, proposal_id, actor="reviewer@local"))
        self.conn.commit()
        self.assertEqual(list_proposals(self.conn, status="pending")[0]["proposal_id"], proposal_id)
        actions = [row[0] for row in self.conn.execute(
            "SELECT action FROM video_cast_proposal_events WHERE proposal_id = %s"
            " ORDER BY event_id", (proposal_id,)).fetchall()]
        self.assertEqual(actions, ["created", "skipped", "reverted"])

    def test_the_queue_names_the_film_and_falls_back_to_the_file_name(self):
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="Named Film", source="phash")
        upsert_proposal(self.conn, video_id="telegram:-100:1:9002", performer_name="No Row",
                        source="phash")
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title", (VIDEO, "telegram",
                                                                     "Brother Crush 8", "bc8.mp4"))
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title",
            ("telegram:-100:1:9003", "telegram", "  ", "unnamed-scene.mkv"))
        upsert_proposal(self.conn, video_id="telegram:-100:1:9003", performer_name="No Title",
                        source="phash")
        self.conn.commit()

        titles = {row["performer_name"]: row["video_title"]
                  for row in list_proposals(self.conn, status="pending")}
        self.assertEqual(titles["Named Film"], "Brother Crush 8")
        self.assertEqual(titles["No Title"], "unnamed-scene.mkv")
        self.assertIsNone(titles["No Row"])

    def test_stats_report_sources_and_history(self):
        first = upsert_proposal(self.conn, video_id=VIDEO, performer_name="A", source="ocr")
        upsert_proposal(self.conn, video_id=VIDEO, performer_name="B", source="ocr")
        decide_proposal(self.conn, first, status="rejected", actor="reviewer")
        self.conn.commit()

        stats = proposal_stats(self.conn, since_hours=24)
        self.assertEqual(stats["totals"]["pending"], 1)
        self.assertEqual(stats["totals"]["rejected"], 1)
        self.assertEqual(stats["totals"]["skipped"], 0)
        self.assertEqual(stats["totals"]["videos"], 1)
        sources = {(row["source"], row["status"]): row["proposals"] for row in stats["by_source"]}
        self.assertEqual(sources[("ocr", "pending")], 1)
        self.assertEqual(sources[("ocr", "rejected")], 1)
        actions = {row["action"]: row["events"] for row in stats["history"]}
        self.assertEqual(actions["created"], 2)
        self.assertEqual(actions["rejected"], 1)


if __name__ == "__main__":
    unittest.main()
