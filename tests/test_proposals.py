"""Database tests for the shared proposal queue."""

from __future__ import annotations

import json
import unittest

from common.proposals import (
    KINDS,
    STATUSES,
    NotApplicable,
    apply_proposal,
    UnknownKind,
    decide_proposal,
    dedupe_key,
    list_proposals,
    proposal_stats,
    revert_proposal,
    upsert_proposal,
)
from pg_helper import PgTestCase

VIDEO = "telegram:-100:1:9101"


class ProposalKeyTest(unittest.TestCase):
    def test_the_key_is_stable_and_claim_specific(self):
        first = dedupe_key("cast", video_id=VIDEO, performer_id="stashdb:a",
                           claim={"performer_id": "stashdb:a"})
        same = dedupe_key("cast", video_id=VIDEO, performer_id="stashdb:a",
                          claim={"performer_id": "stashdb:a"})
        other = dedupe_key("cast", video_id=VIDEO, performer_id="stashdb:b",
                           claim={"performer_id": "stashdb:b"})
        self.assertEqual(first, same)
        self.assertNotEqual(first, other)

    def test_the_statuses_cover_replacement(self):
        self.assertIn("superseded", STATUSES)


class ProposalQueueTest(PgTestCase):
    def _video(self, video_id: str = VIDEO) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename)"
            " VALUES (%s, 'telegram', 'A Film', 'a-film.mp4')"
            " ON CONFLICT (id) DO NOTHING", (video_id,))

    def _claim(self, performer_id: str, **overrides):
        payload = {"kind": "cast", "source": "phash", "video_id": VIDEO,
                   "performer_id": performer_id,
                   "payload": {"performer_name": "Adam Awbride"},
                   "evidence": {"score": 0.72, "support": 2},
                   "confidence": 0.72,
                   "claim": {"performer_id": performer_id}, "actor": "phash-shadow"}
        payload.update(overrides)
        return payload

    def test_a_claim_becomes_one_pending_proposal_with_a_created_event(self):
        self._video()
        result = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        self.conn.commit()

        self.assertTrue(result["created"])
        rows = list_proposals(self.conn, kind="cast", status="pending")
        self.assertEqual([row["proposal_id"] for row in rows], [result["proposal_id"]])
        self.assertEqual(rows[0]["payload"]["performer_name"], "Adam Awbride")
        events = self.conn.execute(
            "SELECT action, actor FROM video_proposal_events WHERE proposal_id = %s",
            (result["proposal_id"],)).fetchall()
        self.assertEqual(tuple(events[0]), ("created", "phash-shadow"))

    def test_the_same_claim_twice_refreshes_the_row_instead_of_stacking(self):
        self._video()
        first = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        second = upsert_proposal(self.conn, **self._claim("stashdb:a", confidence=0.8,
                                                          evidence={"score": 0.8}))
        self.conn.commit()

        self.assertFalse(second["created"])
        self.assertEqual(first["proposal_id"], second["proposal_id"])
        rows = list_proposals(self.conn, status="pending")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["confidence"], 0.8, places=3)

    def test_an_exclusive_claim_supersedes_its_own_pending_rival(self):
        self._video()
        first = upsert_proposal(self.conn, **self._claim("stashdb:a", exclusive=True))
        second = upsert_proposal(self.conn, **self._claim("stashdb:b", exclusive=True))
        self.conn.commit()

        self.assertEqual(second["superseded"], [first["proposal_id"]])
        pending = list_proposals(self.conn, status="pending")
        self.assertEqual([row["performer_id"] for row in pending], ["stashdb:b"])
        superseded = list_proposals(self.conn, status="superseded")
        self.assertEqual([row["proposal_id"] for row in superseded], [first["proposal_id"]])
        actions = [row[0] for row in self.conn.execute(
            "SELECT action FROM video_proposal_events WHERE proposal_id = %s",
            (first["proposal_id"],)).fetchall()]
        self.assertEqual(actions, ["created", "superseded"])

    def test_claims_about_two_performers_of_one_film_wait_side_by_side(self):
        self._video()
        first = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        second = upsert_proposal(self.conn, **self._claim("stashdb:b"))
        self.conn.commit()

        self.assertEqual(second["superseded"], [])
        pending = sorted(row["performer_id"] for row in list_proposals(self.conn, status="pending"))
        self.assertEqual(pending, ["stashdb:a", "stashdb:b"])
        self.assertNotEqual(first["proposal_id"], second["proposal_id"])

    def test_decisions_are_recorded_with_an_actor_and_are_revertible(self):
        self._video()
        proposal_id = upsert_proposal(self.conn, **self._claim("stashdb:a"))["proposal_id"]
        self.conn.commit()

        self.assertTrue(decide_proposal(self.conn, proposal_id, status="skipped",
                                        actor="reviewer@local", note="nie wiem"))
        self.conn.commit()
        self.assertFalse(decide_proposal(self.conn, proposal_id, status="approved"),
                         "a decided proposal is not decided twice")
        row = self.conn.execute(
            "SELECT status, decided_by FROM video_proposals WHERE proposal_id = %s",
            (proposal_id,)).fetchone()
        self.assertEqual(tuple(row), ("skipped", "reviewer@local"))

        self.assertEqual(revert_proposal(self.conn, proposal_id, actor="reviewer@local"),
                         "skipped")
        self.conn.commit()
        self.assertEqual(list_proposals(self.conn, status="pending")[0]["proposal_id"],
                         proposal_id)
        actions = [row[0] for row in self.conn.execute(
            "SELECT action FROM video_proposal_events WHERE proposal_id = %s ORDER BY event_id",
            (proposal_id,)).fetchall()]
        self.assertEqual(actions, ["created", "skipped", "reverted"])

    def test_a_truncated_kind_registry_restores_itself(self):
        self._video()
        self.conn.execute("DELETE FROM proposal_kinds")
        self.conn.commit()

        result = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        self.conn.commit()
        self.assertTrue(result["created"])
        kinds = {row[0] for row in self.conn.execute("SELECT kind FROM proposal_kinds")}
        self.assertEqual(kinds, {entry["kind"] for entry in KINDS})

    def _cast(self, video_id: str = VIDEO):
        value = self.conn.execute("SELECT performers FROM videos WHERE id = %s",
                                  (video_id,)).fetchone()[0]
        return None if value is None else json.loads(value)

    def _performer(self, performer_id: str = "stashdb:a", name: str = "Adam Awbride") -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name)"
            " VALUES (%s, 'stashdb', %s, %s) ON CONFLICT (id) DO NOTHING",
            (performer_id, performer_id.partition(":")[2] or performer_id, name))

    def _approved_cast(self, performer_id: str = "stashdb:a",
                       name: str = "Adam Awbride") -> str:
        self._video()
        self._performer(performer_id, name)
        proposal_id = upsert_proposal(self.conn, **self._claim(performer_id))["proposal_id"]
        decide_proposal(self.conn, proposal_id, status="approved", actor="konrad")
        self.conn.commit()
        return proposal_id

    def test_an_approved_claim_becomes_one_cast_entry(self):
        proposal_id = self._approved_cast()

        result = apply_proposal(self.conn, proposal_id, actor="konrad")
        self.conn.commit()

        self.assertTrue(result["changed"])
        self.assertEqual(result["reason"], "applied")
        self.assertEqual(result["cast"], ["Adam Awbride"])
        self.assertEqual(self._cast(), ["Adam Awbride"])
        row = self.conn.execute(
            "SELECT applied_at IS NOT NULL, applied_by FROM video_proposals"
            " WHERE proposal_id = %s", (proposal_id,)).fetchone()
        self.assertEqual(tuple(row), (True, "konrad"))
        actions = [r[0] for r in self.conn.execute(
            "SELECT action FROM video_proposal_events WHERE proposal_id = %s ORDER BY event_id",
            (proposal_id,)).fetchall()]
        self.assertEqual(actions, ["created", "approved", "applied"])

    def test_applying_twice_writes_once(self):
        proposal_id = self._approved_cast()
        apply_proposal(self.conn, proposal_id, actor="konrad")
        self.conn.commit()

        again = apply_proposal(self.conn, proposal_id, actor="konrad")
        self.conn.commit()
        self.assertFalse(again["changed"])
        self.assertEqual(again["reason"], "already_applied")
        self.assertEqual(self._cast(), ["Adam Awbride"], "the film keeps one entry")

    def test_a_pending_claim_is_not_applied(self):
        self._video()
        self._performer()
        proposal_id = upsert_proposal(self.conn, **self._claim("stashdb:a"))["proposal_id"]
        self.conn.commit()

        result = apply_proposal(self.conn, proposal_id)
        self.conn.commit()
        self.assertFalse(result["changed"])
        self.assertEqual(result["reason"], "not_approved")
        self.assertIsNone(self._cast())

    def test_a_dry_run_reports_the_cast_and_writes_nothing(self):
        proposal_id = self._approved_cast()

        result = apply_proposal(self.conn, proposal_id, dry_run=True)
        self.conn.commit()

        self.assertTrue(result["changed"])
        self.assertEqual(result["mode"], "dry_run")
        self.assertEqual(result["cast"], ["Adam Awbride"])
        self.assertIsNone(self._cast())
        applied = self.conn.execute(
            "SELECT applied_at FROM video_proposals WHERE proposal_id = %s",
            (proposal_id,)).fetchone()[0]
        self.assertIsNone(applied)

    def test_a_name_already_in_the_cast_is_marked_applied_and_not_duplicated(self):
        proposal_id = self._approved_cast()
        self.conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                          (json.dumps(["Adam Awbride", "Woody Fox"]), VIDEO))
        self.conn.commit()

        result = apply_proposal(self.conn, proposal_id)
        self.conn.commit()

        self.assertFalse(result["changed"])
        self.assertEqual(result["reason"], "already_in_cast")
        self.assertEqual(self._cast(), ["Adam Awbride", "Woody Fox"])
        self.assertIsNotNone(
            self.conn.execute("SELECT applied_at FROM video_proposals WHERE proposal_id = %s",
                              (proposal_id,)).fetchone()[0],
            "the claim is satisfied, so it is not offered again")

    def test_a_name_the_catalogue_does_not_know_is_reported_not_written(self):
        self._video()
        proposal_id = upsert_proposal(self.conn, **self._claim("stashdb:ghost"))["proposal_id"]
        decide_proposal(self.conn, proposal_id, status="approved")
        self.conn.commit()

        result = apply_proposal(self.conn, proposal_id)
        self.conn.commit()
        self.assertEqual(result["reason"], "unknown_performer")
        self.assertIsNone(self._cast())

    def test_a_kind_without_a_writer_says_so_instead_of_guessing(self):
        self._video()
        proposal_id = upsert_proposal(self.conn, kind="metadata", source="stashdb",
                                      video_id=VIDEO, payload={"changes": {}},
                                      claim={"candidate_fingerprint": "x"})["proposal_id"]
        decide_proposal(self.conn, proposal_id, status="approved")
        self.conn.commit()

        with self.assertRaises(NotApplicable):
            apply_proposal(self.conn, proposal_id)

    def test_an_unknown_kind_is_refused(self):
        self._video()
        with self.assertRaises(UnknownKind):
            upsert_proposal(self.conn, **self._claim("stashdb:a", kind="astrology"))

    def test_stats_count_the_queue_by_kind(self):
        self._video()
        decided = upsert_proposal(self.conn, **self._claim("stashdb:a"))["proposal_id"]
        upsert_proposal(self.conn, **self._claim("stashdb:b"))
        decide_proposal(self.conn, decided, status="rejected", actor="reviewer")
        self.conn.commit()

        stats = proposal_stats(self.conn, hours=24)
        self.assertEqual(stats["totals"]["pending"], 1)
        self.assertEqual(stats["totals"]["rejected"], 1)
        self.assertEqual(stats["totals"]["videos"], 1)
        kinds = {(row["kind"], row["status"]): row["proposals"] for row in stats["by_kind"]}
        self.assertEqual(kinds[("cast", "pending")], 1)
        self.assertEqual(kinds[("cast", "rejected")], 1)


if __name__ == "__main__":
    unittest.main()
