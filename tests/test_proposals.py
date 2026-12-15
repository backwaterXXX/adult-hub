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
    decide_proposal_group,
    dedupe_key,
    list_proposal_groups,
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
        """A source may declare a kind before anybody wrote the code that applies it."""
        self._video()
        self.conn.execute(
            "INSERT INTO proposal_kinds (kind, subject, apply_path, human_only)"
            " VALUES ('duplicate', 'video', 'apply_duplicate_set', TRUE)"
            " ON CONFLICT (kind) DO NOTHING")
        proposal_id = upsert_proposal(
            self.conn, kind="duplicate", source="phash", video_id=VIDEO,
            payload={"candidate": "two films"}, claim={"pair": "a|b"})["proposal_id"]
        decide_proposal(self.conn, proposal_id, status="approved")
        self.conn.commit()

        with self.assertRaises(NotApplicable):
            apply_proposal(self.conn, proposal_id)

    def test_a_rejected_claim_is_not_queued_again(self):
        self._video()
        first = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        decide_proposal(self.conn, first["proposal_id"], status="rejected", actor="reviewer")
        self.conn.commit()

        again = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        self.conn.commit()

        self.assertFalse(again["created"], "the re-run does not create a second row")
        self.assertTrue(again.get("suppressed"), "the decision is remembered")
        self.assertEqual(again["proposal_id"], first["proposal_id"])
        self.assertEqual(list_proposals(self.conn, status="pending"), [])
        self.assertEqual(len(list_proposals(self.conn, status="rejected")), 1)

    def test_withdrawing_a_decision_lets_the_claim_come_back(self):
        self._video()
        first = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        decide_proposal(self.conn, first["proposal_id"], status="skipped", actor="reviewer")
        self.conn.commit()
        revert_proposal(self.conn, first["proposal_id"], actor="reviewer")
        self.conn.commit()

        again = upsert_proposal(self.conn, **self._claim("stashdb:a"))
        self.conn.commit()

        self.assertFalse(again["created"], "the withdrawn row is reused")
        pending = list_proposals(self.conn, status="pending")
        self.assertEqual([row["proposal_id"] for row in pending], [first["proposal_id"]])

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


class ProposalGroupTest(PgTestCase):
    """One claim, many films: the reviewer decides the claim, not each film."""

    def _film(self, video_id: str) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename)"
            " VALUES (%s, 'telegram', 'A Film', 'a-film.mp4')"
            " ON CONFLICT (id) DO NOTHING", (video_id,))

    def _name_claim(self, video_id: str, candidate: str, normalized: str,
                    source: str = "caption"):
        self._film(video_id)
        return upsert_proposal(
            self.conn, kind="performer_name", source=source, video_id=video_id,
            payload={"candidate": candidate, "normalized": normalized,
                     "matched_text": candidate, "source_field": source,
                     "reason": "name in media"},
            evidence={"source_field": source, "matched_text": candidate},
            claim={"normalized": normalized},
        )

    def test_one_name_across_many_films_is_one_group(self):
        for index in range(3):
            self._name_claim(f"telegram:-100:1:{index}", "Kink", "kink")
        self._name_claim("telegram:-100:1:9", "Adam", "adam")
        self.conn.commit()

        groups = list_proposal_groups(self.conn, kind="performer_name", status="pending")
        self.assertEqual([group["claim"] for group in groups], ["kink", "adam"])
        largest = groups[0]
        self.assertEqual(largest["proposals"], 3)
        self.assertEqual(largest["videos"], 3)
        self.assertEqual(largest["sources"], ["caption"])

    def test_a_group_decision_records_an_event_per_film(self):
        for index in range(2):
            self._name_claim(f"telegram:-100:1:{index}", "Kink", "kink")
        self.conn.commit()

        outcome = decide_proposal_group(self.conn, kind="performer_name", claim="kink",
                                       status="rejected", actor="reviewer")
        self.conn.commit()

        self.assertEqual(outcome["changed"], 2)
        self.assertFalse(outcome["truncated"])
        self.assertEqual(list_proposals(self.conn, kind="performer_name", status="pending"), [])
        rejected = list_proposals(self.conn, kind="performer_name", status="rejected")
        self.assertEqual(len(rejected), 2)
        self.assertEqual({row["decided_by"] for row in rejected}, {"reviewer"})

    def test_a_group_decision_leaves_a_different_claim_pending(self):
        self._name_claim("telegram:-100:1:1", "Kink", "kink")
        self._name_claim("telegram:-100:1:2", "Adam", "adam")
        self.conn.commit()

        decide_proposal_group(self.conn, kind="performer_name", claim="kink",
                             status="approved", actor="reviewer")
        self.conn.commit()

        remaining = list_proposals(self.conn, kind="performer_name", status="pending")
        self.assertEqual([row["payload"]["normalized"] for row in remaining], ["adam"])

    def test_a_group_can_be_withdrawn_back_to_the_queue(self):
        self._name_claim("telegram:-100:1:1", "Kink", "kink")
        self._name_claim("telegram:-100:1:2", "Kink", "kink")
        self.conn.commit()
        decide_proposal_group(self.conn, kind="performer_name", claim="kink",
                             status="skipped", actor="reviewer")
        self.conn.commit()

        outcome = decide_proposal_group(self.conn, kind="performer_name", claim="kink",
                                       status="pending", actor="reviewer")
        self.conn.commit()

        self.assertEqual(outcome["changed"], 2)
        self.assertEqual(len(list_proposals(self.conn, kind="performer_name",
                                            status="pending")), 2)
        self.assertEqual(list_proposals(self.conn, kind="performer_name", status="skipped"), [])

    def test_the_queue_can_be_narrowed_to_one_source(self):
        self._name_claim("telegram:-100:1:1", "Kink", "kink", source="caption")
        self._name_claim("telegram:-100:1:2", "Adam", "adam", source="filename")
        self.conn.commit()

        rows = list_proposals(self.conn, kind="performer_name", source="filename")
        self.assertEqual([row["payload"]["normalized"] for row in rows], ["adam"])
        groups = list_proposal_groups(self.conn, kind="performer_name", source="caption")
        self.assertEqual([group["claim"] for group in groups], ["kink"])

    def test_a_group_is_refused_for_a_kind_without_a_claim_expression(self):
        with self.assertRaises(ValueError):
            list_proposal_groups(self.conn, kind="astrology")



class ProposalMetadataWriteTest(PgTestCase):
    """An approved metadata change goes through the revision-checked writer."""

    VIDEO = "telegram:-100:1:55"

    def _film(self, title: str = "Source title", revision: int = 0):
        """One film, and an override row only when a revision has been saved."""
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, plot, performers, categories, tags)"
            " VALUES (%s, 'telegram', %s, 'Source plot', '[]', '[]', '[]')"
            " ON CONFLICT (id) DO NOTHING", (self.VIDEO, title))
        if revision:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision, updated_at)"
                " VALUES (%s, '{}'::jsonb, %s, CURRENT_TIMESTAMP)"
                " ON CONFLICT (video_id) DO UPDATE SET fields='{}'::jsonb,"
                " revision=EXCLUDED.revision, updated_at=CURRENT_TIMESTAMP",
                (self.VIDEO, revision))

    def _approved(self, changes, expected_revision):
        proposal = upsert_proposal(
            self.conn, kind="metadata", source="stashdb", video_id=self.VIDEO,
            payload={"changes": changes, "expected_revision": expected_revision},
            evidence={"external_id": "scene-1"}, claim={"expected_revision": expected_revision})
        decide_proposal(self.conn, proposal["proposal_id"], status="approved", actor="reviewer")
        self.conn.commit()
        return proposal["proposal_id"]

    def test_a_current_revision_is_queued_for_the_metadata_writer(self):
        self._film()
        proposal_id = self._approved({"title": "Corrected title"}, 0)

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertTrue(outcome["changed"])
        self.assertEqual(outcome["reason"], "queued")
        self.assertTrue(outcome["job_id"])
        payload = json.loads(self.conn.execute(
            "SELECT payload FROM video_duplicate_jobs WHERE id = %s",
            (outcome["job_id"],)).fetchone()[0])
        self.assertEqual(payload["changes"], {"title": "Corrected title"})
        self.assertEqual(payload["expected_revision"], 0)
        applied = list_proposals(self.conn, kind="metadata")[0]
        self.assertIsNotNone(applied["applied_at"])
        self.assertEqual(applied["applied_by"], "reviewer")

    def test_a_stale_revision_is_reported_and_closed_without_writing(self):
        self._film(revision=3)
        proposal_id = self._approved({"title": "Old proposal"}, 0)

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertFalse(outcome["changed"])
        self.assertEqual(outcome["reason"], "stale_revision")
        self.assertEqual(outcome["revision"], 3)
        queued = self.conn.execute("SELECT count(*) FROM video_duplicate_jobs").fetchone()[0]
        self.assertEqual(queued, 0, "nothing is queued against a stale revision")
        self.assertIsNotNone(list_proposals(self.conn, kind="metadata")[0]["applied_at"],
                             "the proposal stops being offered")

    def test_a_change_the_film_already_holds_is_closed_as_current(self):
        self._film(title="Corrected title")
        proposal_id = self._approved({"title": "Corrected title"}, 0)

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertFalse(outcome["changed"])
        self.assertEqual(outcome["reason"], "already_current")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM video_duplicate_jobs").fetchone()[0], 0)

    def test_a_field_the_editor_cannot_change_is_refused(self):
        self._film()
        proposal_id = self._approved({"source_filename": "a.mp4"}, 0)

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertFalse(outcome["changed"])
        self.assertEqual(outcome["reason"], "invalid_change")

    def test_a_dry_run_reports_the_fields_without_queueing(self):
        self._film()
        proposal_id = self._approved({"title": "Corrected title"}, 0)

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer", dry_run=True)

        self.assertEqual(outcome["reason"], "would_queue")
        self.assertEqual(outcome["fields"]["title"], {"before": "Source title",
                                                      "after": "Corrected title"})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM video_duplicate_jobs").fetchone()[0], 0)

    def test_the_queue_says_which_kinds_can_be_applied(self):
        self._film()
        self._approved({"title": "Corrected title"}, 0)
        rows = list_proposals(self.conn, kind="metadata")
        self.assertTrue(rows[0]["has_writer"], "a metadata change has a writer")
        cast = upsert_proposal(self.conn, kind="cast", source="phash",
                               video_id=self.VIDEO, performer_id="stashdb:a",
                               payload={"performer_name": "Adam"}, claim={"performer_id": "stashdb:a"})
        self.conn.commit()
        rows = list_proposals(self.conn, kind="cast")
        self.assertTrue(rows[0]["has_writer"], "a cast claim has a writer")
        self.assertEqual(cast["status"], "pending")


class ProposalNameWriteTest(PgTestCase):
    """An approved name claim adds a cast entry only when the catalogue confirms it."""

    VIDEO = "telegram:-100:1:77"

    def _film(self, performers=None):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, performers) VALUES (%s, 'telegram',"
            " 'A Film', %s::jsonb) ON CONFLICT (id) DO NOTHING",
            (self.VIDEO, json.dumps(performers or [])))
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES ('stashdb:woody', 'stashdb', 'woody', 'Woody Fox', TRUE)"
            " ON CONFLICT (id) DO NOTHING")

    def _approved(self, candidate):
        proposal = upsert_proposal(
            self.conn, kind="performer_name", source="caption", video_id=self.VIDEO,
            payload={"candidate": candidate, "normalized": candidate.lower().replace(" ", "")},
            claim={"normalized": candidate.lower().replace(" ", "")})
        decide_proposal(self.conn, proposal["proposal_id"], status="approved", actor="reviewer")
        self.conn.commit()
        return proposal["proposal_id"]

    def _cast(self):
        return json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = %s", (self.VIDEO,)).fetchone()[0])

    def test_a_name_the_catalogue_holds_is_added_in_its_spelling(self):
        self._film()
        proposal_id = self._approved("Woody Fox")

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertTrue(outcome["changed"])
        self.assertEqual(outcome["reason"], "applied")
        self.assertEqual(self._cast(), ["Woody Fox"])

    def test_a_concatenated_claim_resolves_through_the_catalogue(self):
        self._film()
        proposal_id = self._approved("woodyfox")

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertEqual(outcome["performer_name"], "Woody Fox")
        self.assertEqual(self._cast(), ["Woody Fox"])

    def test_a_name_the_catalogue_does_not_know_is_reported_not_written(self):
        self._film()
        proposal_id = self._approved("Pigboy")

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertFalse(outcome["changed"])
        self.assertEqual(outcome["reason"], "unknown_performer")
        self.assertEqual(self._cast(), [])
        pending = list_proposals(self.conn, kind="performer_name")[0]
        self.assertIsNone(pending["applied_at"], "the claim stays available")

    def test_the_same_person_under_another_spelling_is_not_added_twice(self):
        self._film(["Woody  Fox"])
        proposal_id = self._approved("Woody Fox")

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertFalse(outcome["changed"])
        self.assertEqual(outcome["reason"], "already_in_cast")
        self.assertEqual(self._cast(), ["Woody  Fox"], "the existing entry keeps its spelling")

    def test_a_dry_run_writes_nothing(self):
        self._film()
        proposal_id = self._approved("Woody Fox")

        outcome = apply_proposal(self.conn, proposal_id, actor="reviewer", dry_run=True)

        self.assertEqual(outcome["reason"], "applied")
        self.assertEqual(self._cast(), [], "a dry run only reports")
        self.assertIsNone(list_proposals(self.conn, kind="performer_name")[0]["applied_at"])

    def test_an_unknown_name_leaves_the_cast_untouched(self):
        self._film(["Someone Else"])
        proposal_id = self._approved("Nobody Known")

        apply_proposal(self.conn, proposal_id, actor="reviewer")
        self.conn.commit()

        self.assertEqual(self._cast(), ["Someone Else"], "nothing is ever removed")



if __name__ == "__main__":
    unittest.main()
