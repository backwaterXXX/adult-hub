"""One queue, four decisions: what the automation may do, and what it may not.

The tests here are the contract the owner asked for: close what is already true,
wait without creating work, refuse to overwrite a manual edit, never assign a
person to a film, never repeat an analysis whose inputs did not change, and be
able to take back what was written.
"""

from __future__ import annotations

import json
import threading
import unittest

from common import admin_audit_events, automation, db, lost_cast
from common.proposals import upsert_proposal
from pg_helper import PgTestCase, TEST_URL


def cast(*names: str) -> str:
    return json.dumps(list(names))


class Fixture(PgTestCase):
    def video(self, video_id: str = "test:v1", **fields) -> None:
        columns = {"id": video_id, "provider": "test", "title": "Film One"}
        columns.update(fields)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (" + ", ".join(columns) + ")"
                " VALUES (" + ", ".join(["%s"] * len(columns)) + ")",
                tuple(columns.values()))

    def performer(self, performer_id: str, name: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name)"
                " VALUES (%s, 'test', %s, %s)", (performer_id, performer_id, name))

    def cast_proposal(self, video_id: str = "test:v1", name: str = "Jane Doe",
                      performer_id: str | None = None, **extra) -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id=video_id,
                performer_id=performer_id,
                payload={"performer_name": name}, evidence=extra.pop("evidence", {}),
                claim={"performer": name})
        return created["proposal_id"]

    def name_proposal(self, video_id: str = "test:v1", name: str = "Jane Doe",
                      **extra) -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind="performer_name", source="ocr", video_id=video_id,
                payload={"candidate": name, "normalized": name.lower()},
                evidence=extra.pop("evidence", {}), claim={"name": name})
        return created["proposal_id"]

    def metadata_proposal(self, video_id: str = "test:v1", changes=None,
                          expected_revision: int = 0, evidence=None) -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind="metadata", source="stashdb", video_id=video_id,
                payload={"changes": changes or {"plot": "A scene."},
                         "expected_revision": expected_revision},
                evidence=evidence or {}, claim={"changes": changes or {"plot": "A scene."}})
        return created["proposal_id"]

    def run_automation(self, **kwargs) -> dict:
        with self.conn:
            return automation.run(self.conn, **kwargs)

    def status(self, proposal_id: str) -> dict:
        row = self.conn.execute(
            "SELECT status, applied_at, decided_by FROM video_proposals"
            " WHERE proposal_id = %s", (proposal_id,)).fetchone()
        return {"status": row[0], "applied_at": row[1], "decided_by": row[2]}

    def decisions(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT rule_id, decision, outcome, changed, cast_first, video_id"
            " FROM automation_decisions ORDER BY decision_id").fetchall()
        return [{"rule_id": row[0], "decision": row[1], "outcome": row[2],
                 "changed": bool(row[3]), "cast_first": bool(row[4]), "video_id": row[5]}
                for row in rows]


class AlreadySatisfiedTest(Fixture):
    def test_a_claim_the_film_already_holds_is_closed_instead_of_queued(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Jane Doe"))
        proposal_id = self.cast_proposal(performer_id="perf-1")

        report = self.run_automation()

        self.assertEqual(report["closed"], 1)
        self.assertEqual(report["changes"], 0)
        state = self.status(proposal_id)
        self.assertEqual(state["status"], "approved")
        self.assertIsNotNone(state["applied_at"])
        self.assertIn("automation:auto_apply.already_satisfied", state["decided_by"])
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v1'").fetchone()[0])
        self.assertEqual(cast_now, ["Jane Doe"])

    def test_a_second_pass_does_not_decide_again(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Jane Doe"))
        self.cast_proposal(performer_id="perf-1")

        self.run_automation()
        before = len(self.decisions())
        again = self.run_automation()

        self.assertEqual(again["considered"], 0)
        self.assertEqual(len(self.decisions()), before)

    def test_a_formatting_only_difference_is_a_deterministic_cleanup(self):
        # The claim differs from the stored value only in spacing, so the decision
        # is a cleanup rather than a judgement - and the writer still goes through
        # the revision-checked metadata path instead of editing the row here.
        self.video(plot="A  scene.")
        proposal_id = self.metadata_proposal(changes={"plot": "A scene."})

        report = self.run_automation()

        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(report["changes"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "approved")
        self.assertEqual(self.decisions()[0]["rule_id"], "auto_apply.formatting_only")
        jobs = self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE action = 'metadata_update'").fetchone()
        self.assertEqual(int(jobs[0]), 1)


class DeferTest(Fixture):
    def test_a_name_the_catalog_does_not_know_waits_instead_of_asking(self):
        self.video()
        proposal_id = self.name_proposal(name="Nobody Known")

        report = self.run_automation()

        self.assertEqual(report["deferred"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(self.status(proposal_id)["status"], "pending")
        state = self.conn.execute(
            "SELECT rule_id, decision, next_attempt_at, defer_count"
            " FROM automation_proposal_state WHERE proposal_id = %s",
            (proposal_id,)).fetchone()
        self.assertEqual(state[0], "defer.name_unknown_in_catalog")
        self.assertEqual(state[1], automation.DECISION_DEFER)
        self.assertIsNotNone(state[2])
        self.assertEqual(int(state[3]), 1)

    def test_the_same_deferral_is_not_re_evaluated_before_its_time(self):
        self.video()
        self.name_proposal(name="Nobody Known")
        self.run_automation()
        first = len(self.decisions())

        again = self.run_automation()

        # The row is not even selected: its conclusion still stands, so it is held
        # back instead of being read and dismissed again.
        self.assertEqual(again["considered"], 0)
        self.assertEqual(again["held_back"], 1)
        self.assertEqual(again["deferred"], 0)
        self.assertEqual(len(self.decisions()), first)

    def test_a_deferral_is_revisited_when_its_retry_comes_due(self):
        """Waiting costs nothing, but a wait that is due is looked at again.

        The claim here waits for a *source* that could not answer, which is what a
        retry is for: the evidence carries its own answer next time. A claim waiting
        for a name the catalog does not have is the documented exception - it is
        looked at when a name arrives instead, and says so in
        ``tests/test_night_robustness.py``.
        """
        import time as _time

        self.video()
        proposal_id = self.metadata_proposal(
            evidence={"provider_unavailable": "stashdb timeout"})
        self.run_automation()
        first = len(self.decisions())

        later = self.run_automation(now=_time.time() + 2 * 24 * 3600)

        self.assertEqual(later["deferred"], 1)
        self.assertEqual(len(self.decisions()), first + 1)
        second_state = self.conn.execute(
            "SELECT next_attempt_at, defer_count FROM automation_proposal_state"
            " WHERE proposal_id = %s", (proposal_id,)).fetchone()
        self.assertGreater(int(second_state[1]), 1)

    def test_an_unreachable_source_is_retried_hourly_and_then_once_a_month(self):
        """A provider can be down for weeks; asking it weekly forever is pointless.

        The first attempts stay hourly (a blip costs nothing), the ladder keeps
        doubling, and only the ceiling moves: a month for an unreachable metadata
        provider, a week for every other deferral.
        """
        self.video()
        proposal_id = self.metadata_proposal(
            evidence={"provider_unavailable": "stashdb timeout"})
        self.run_automation()
        with self.conn:
            self.conn.execute(
                "UPDATE automation_proposal_state SET defer_count = 40,"
                " next_attempt_at = CURRENT_TIMESTAMP - interval '1 minute'"
                " WHERE proposal_id = %s", (proposal_id,))

        self.run_automation()

        state = self.conn.execute(
            "SELECT defer_count, next_attempt_at - CURRENT_TIMESTAMP, details->>'retry_in_seconds'"
            " FROM automation_proposal_state WHERE proposal_id = %s",
            (proposal_id,)).fetchone()
        retry_seconds = float(state[2])
        self.assertEqual(retry_seconds, 30 * 24 * 3600)
        self.assertGreater(state[1].total_seconds(), 29 * 24 * 3600)

    def test_the_first_attempts_of_an_unreachable_source_stay_quick(self):
        delays = [automation._defer_seconds(step, "defer.source_unavailable")
                  for step in range(4)]
        self.assertEqual(delays, [3600, 7200, 14400, 28800])

    def test_other_deferrals_keep_the_week_ceiling(self):
        self.assertEqual(automation._defer_seconds(20, "defer.name_unknown_in_catalog"),
                         7 * 24 * 3600)
        self.assertEqual(automation._defer_seconds(20), 7 * 24 * 3600)

    def test_a_source_that_returns_is_answered_without_waiting_for_the_timer(self):
        """The reaction to a recovering source is the refiled claim, not the timer."""
        self.video(plot="An old plot.")
        proposal_id = self.metadata_proposal(
            evidence={"provider_unavailable": "stashdb timeout"})
        self.run_automation()
        with self.conn:
            self.conn.execute(
                "UPDATE automation_proposal_state"
                " SET defer_count = 40, next_attempt_at = CURRENT_TIMESTAMP + interval '20 days'"
                " WHERE proposal_id = %s", (proposal_id,))

        # The provider is back and files the same claim with real evidence.
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET evidence = '{\"provider\": \"stashdb\","
                " \"relation\": \"identical\"}'::jsonb WHERE proposal_id = %s",
                (proposal_id,))
        report = self.run_automation()

        self.assertEqual(report["considered"], 1, "a refiled claim waited for its timer")
        self.assertNotEqual(self.decisions()[-1]["rule_id"], "defer.source_unavailable",
                            "the claim was deferred again instead of decided")

    def test_a_source_that_is_unavailable_defers(self):
        self.video()
        proposal_id = self.metadata_proposal(
            evidence={"provider_unavailable": "stashdb timeout"})

        report = self.run_automation()

        self.assertEqual(report["deferred"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "pending")
        self.assertEqual(self.decisions()[0]["rule_id"], "defer.source_unavailable")


class ReviewTest(Fixture):
    def test_naming_a_performer_is_never_automatic(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast())
        proposal_id = self.cast_proposal(performer_id="perf-1")

        report = self.run_automation()

        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(report["auto_applied"], 0)
        state = self.status(proposal_id)
        self.assertEqual(state["status"], "skipped")
        self.assertTrue(state["decided_by"].startswith("policy:"))
        self.assertEqual(self.decisions()[0]["rule_id"], "review.identity_assignment")
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v1'").fetchone()[0])
        self.assertEqual(cast_now, [])

    def test_a_non_latin_name_is_found_in_the_catalog(self):
        self.performer("perf-1", "Анна")
        self.video()
        proposal_id = self.name_proposal(name="анна")

        report = self.run_automation()

        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(report["deferred"], 0)
        self.assertEqual(self.status(proposal_id)["status"], "skipped")
        self.assertEqual(self.decisions()[0]["rule_id"], "review.identity_assignment")

    def test_an_ambiguous_name_stays_for_a_person_with_its_candidates(self):
        self.performer("perf-1", "Cory")
        self.performer("perf-2", "Co-Ry")
        self.video()
        proposal_id = self.name_proposal(name="Cory")

        report = self.run_automation()

        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(self.status(proposal_id)["status"], "skipped")
        row = self.conn.execute(
            "SELECT rule_id, details FROM automation_decisions WHERE proposal_id = %s",
            (proposal_id,)).fetchone()
        self.assertEqual(row[0], "review.name_ambiguous")
        details = row[1] if isinstance(row[1], dict) else json.loads(row[1])
        self.assertEqual(sorted(details["candidates"]), ["Co-Ry", "Cory"])
        self.assertTrue(details["conflict"])

    def test_a_manual_override_is_reported_not_overwritten(self):
        self.video(studio="Source Studio")
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision)"
                " VALUES ('test:v1', %s, 1)", (json.dumps({"studio": "Manual Studio"}),))
        proposal_id = self.metadata_proposal(
            changes={"studio": "Other Studio"}, expected_revision=1,
            evidence={"scene_match_source": "stashdb:title_exact",
                      "scene_match_external_id": "abc", "relation": "identical"})

        report = self.run_automation()

        self.assertEqual(report["review"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "pending")
        row = self.conn.execute(
            "SELECT rule_id, details FROM automation_decisions WHERE proposal_id = %s",
            (proposal_id,)).fetchone()
        self.assertEqual(row[0], "review.manual_override")
        details = row[1] if isinstance(row[1], dict) else json.loads(row[1])
        self.assertEqual(details["fields"], ["studio"])
        stored = self.conn.execute(
            "SELECT fields FROM video_metadata_overrides WHERE video_id = 'test:v1'").fetchone()[0]
        stored = stored if isinstance(stored, dict) else json.loads(stored)
        self.assertEqual(stored["studio"], "Manual Studio")
        jobs = self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE action = 'metadata_update'").fetchone()
        self.assertEqual(int(jobs[0]), 0)


class PublishedMetadataTest(Fixture):
    def test_an_empty_field_of_proven_identical_material_is_filled(self):
        self.video(scene_match_source="stashdb:title_exact", scene_match_external_id="abc")
        proposal_id = self.metadata_proposal(
            changes={"plot": "Published plot."},
            evidence={"scene_match_source": "stashdb:title_exact",
                      "scene_match_external_id": "abc", "relation": "identical"})

        report = self.run_automation()

        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(report["changes"], 1)
        state = self.status(proposal_id)
        self.assertEqual(state["status"], "approved")
        self.assertIsNotNone(state["applied_at"])
        jobs = self.conn.execute(
            "SELECT count(*) FROM video_duplicate_jobs WHERE action = 'metadata_update'").fetchone()
        self.assertEqual(int(jobs[0]), 1)
        details = self.conn.execute(
            "SELECT details FROM automation_decisions WHERE proposal_id = %s",
            (proposal_id,)).fetchone()[0]
        details = details if isinstance(details, dict) else json.loads(details)
        self.assertEqual(details["filled_fields"], ["plot"])

    def test_a_value_already_present_is_not_replaced(self):
        self.video(plot="Hand written plot", scene_match_source="stashdb:title_exact",
                   scene_match_external_id="abc")
        proposal_id = self.metadata_proposal(
            changes={"plot": "Published plot."},
            evidence={"scene_match_source": "stashdb:title_exact",
                      "scene_match_external_id": "abc", "relation": "identical"})

        report = self.run_automation()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(self.status(proposal_id)["status"], "skipped")

    def test_a_claim_about_a_different_scene_is_not_published_metadata(self):
        self.video(scene_match_source="stashdb:title_exact", scene_match_external_id="abc")
        proposal_id = self.metadata_proposal(
            changes={"plot": "Another scene."},
            evidence={"scene_match_source": "stashdb:title_exact",
                      "scene_match_external_id": "different", "relation": "similar"})

        report = self.run_automation()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(self.decisions()[0]["rule_id"], "review.metadata_decision")
        self.assertEqual(self.status(proposal_id)["status"], "skipped")


class PublishedMetadataByIdenticalCopyTest(Fixture):
    """A claim about the same material, proven by the other row, not by an id."""

    def test_a_confirmed_identical_copy_makes_the_claim_publishable(self):
        self.video(scene_match_source="stashdb:phash", scene_match_external_id="scene-7")
        self.video(video_id="test:v2", scene_match_source="stashdb:phash",
                   scene_match_external_id="scene-7")
        proposal_id = self.metadata_proposal(
            video_id="test:v2", changes={"plot": "Published plot."},
            evidence={"identical_video_id": "test:v1"})

        report = self.run_automation()

        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "approved")
        details = self.conn.execute(
            "SELECT details FROM automation_decisions WHERE proposal_id = %s",
            (proposal_id,)).fetchone()[0]
        details = details if isinstance(details, dict) else json.loads(details)
        self.assertEqual(details["relation"], "identical")

    def test_a_merely_similar_copy_is_not_proof(self):
        self.video(scene_match_source="stashdb:phash", scene_match_external_id="scene-7")
        self.video(video_id="test:v2", scene_match_source="stashdb:phash",
                   scene_match_external_id="scene-8", duration=600)
        proposal_id = self.metadata_proposal(
            video_id="test:v2", changes={"plot": "Published plot."},
            evidence={"identical_video_id": "test:v1"})

        report = self.run_automation()

        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "skipped")


class StaleAuditTest(Fixture):
    """A stale gallery audit is not proof of safety, so it cannot be leaned on."""

    def _stale_audit(self) -> None:
        self.performer("perf-1", "Jane Doe")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_lookalike_audits (audit_key, gallery_count,"
                " group_count, member_count, centroid_threshold, individual_threshold,"
                " computed_at) VALUES ('latest', 3, 0, 0, 0.6, 0.45,"
                " CURRENT_TIMESTAMP - interval '2 days')")
            # A gallery built after the audit was never compared with its peers.
            self.conn.execute(
                "INSERT INTO performer_reference_galleries (performer_id, model_version,"
                " status, embedding_dimensions, reference_image_count, unique_image_count,"
                " single_face_count, accepted_reference_count, excluded_reference_count,"
                " consensus_threshold, minimum_support, minimum_coverage,"
                " reference_set_updated_at, built_at)"
                " VALUES ('perf-1', 'test-v1', 'incomplete', NULL, 0, 0, 0, 0, 0,"
                " 0.6, 1, 0.9, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")

    def test_a_claim_that_leans_on_a_stale_audit_waits(self):
        self.video()
        self._stale_audit()
        proposal_id = self.name_proposal(
            name="Jane Doe", evidence={"basis": "lookalike_exclusion"})

        report = self.run_automation()

        self.assertEqual(report["deferred"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "pending")
        self.assertEqual(self.decisions()[0]["rule_id"], "defer.stale_audit")

    def test_a_current_audit_lets_the_claim_through(self):
        self.video()
        self._stale_audit()
        with self.conn:
            self.conn.execute(
                "UPDATE performer_lookalike_audits SET computed_at = CURRENT_TIMESTAMP +"
                " interval '1 hour'")
        self.name_proposal(name="Jane Doe", evidence={"basis": "lookalike_exclusion"})

        report = self.run_automation()

        self.assertEqual(report["deferred"], 0)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(self.decisions()[0]["rule_id"], "review.identity_assignment")


class RejectTest(Fixture):
    def _catalog(self) -> dict:
        with self.conn:
            automation.ensure_rules(self.conn)
            return automation.load_rules(self.conn)

    def test_a_claim_about_a_missing_film_is_rejected(self):
        rules = self._catalog()
        verdict = automation.evaluate(
            self.conn, {"proposal_id": "p", "kind": "cast", "video_id": "test:gone",
                        "payload": {"performer_name": "Jane"}, "evidence": {},
                        "dedupe_key": "k"}, rules=rules)
        self.assertEqual(verdict.decision, automation.DECISION_REJECT)
        self.assertEqual(verdict.rule_id, "reject.unknown_video")

    def test_a_claim_without_a_claim_is_rejected(self):
        self.video()
        rules = self._catalog()
        verdict = automation.evaluate(
            self.conn, {"proposal_id": "p", "kind": "cast", "video_id": "test:v1",
                        "payload": {}, "evidence": {}, "dedupe_key": "k"}, rules=rules)
        self.assertEqual(verdict.rule_id, "reject.invalid_claim")

    def test_a_claim_a_person_already_rejected_is_not_filed_again(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast())
        first = self.cast_proposal(performer_id="perf-1")
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET status = 'rejected', decided_by = 'reviewer',"
                " decided_at = CURRENT_TIMESTAMP WHERE proposal_id = %s", (first,))
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_proposals (proposal_id, kind, video_id, performer_id,"
                " source, payload, evidence, status, dedupe_key)"
                " SELECT 'second', kind, video_id, performer_id, source, payload, evidence,"
                "        'pending', dedupe_key FROM video_proposals WHERE proposal_id = %s",
                (first,))

        report = self.run_automation()

        self.assertEqual(report["rejected"], 1)
        self.assertEqual(self.status("second")["status"], "rejected")
        self.assertEqual(self.decisions()[0]["rule_id"], "reject.repeated_rejection")


class SwitchTest(Fixture):
    def test_a_rule_that_is_off_leaves_the_claim_for_a_person(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Jane Doe"))
        proposal_id = self.cast_proposal(performer_id="perf-1")
        with self.conn:
            automation.ensure_rules(self.conn)
            self.assertTrue(
                automation.set_rule_enabled(self.conn, "auto_apply.already_satisfied", False)["found"])

        report = self.run_automation()

        self.assertEqual(report["closed"], 0)
        self.assertEqual(self.status(proposal_id)["status"], "skipped")
        # Without the safe rule the claim is not closed; it falls through to an
        # optional identity suggestion, which the policy archives as history.
        self.assertEqual(self.decisions()[0]["rule_id"], "review.identity_assignment")
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)

    def test_an_unknown_rule_cannot_be_switched(self):
        with self.conn:
            automation.ensure_rules(self.conn)
            self.assertEqual(
                automation.set_rule_enabled(self.conn, "nope.nope", False), {"found": False})


class IncrementalTest(Fixture):
    def test_an_unchanged_deferral_is_remembered_not_recomputed(self):
        self.video()
        self.name_proposal(name="Nobody Known")
        self.run_automation()
        hash_before = self.conn.execute(
            "SELECT evaluated_hash FROM automation_proposal_state").fetchone()[0]

        self.run_automation()
        hash_after = self.conn.execute(
            "SELECT evaluated_hash FROM automation_proposal_state").fetchone()[0]

        self.assertEqual(hash_before, hash_after)

    def test_a_changed_claim_is_evaluated_again(self):
        self.video()
        proposal_id = self.name_proposal(name="Nobody Known")
        self.run_automation()
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET payload = %s WHERE proposal_id = %s",
                (json.dumps({"candidate": "Jane Doe", "normalized": "jane doe"}), proposal_id))
        self.performer("perf-1", "Jane Doe")

        report = self.run_automation()

        self.assertEqual(report["unchanged"], 0)
        self.assertEqual(report["archived"], 1)


class ConcurrencyTest(Fixture):
    def test_two_workers_split_the_queue_instead_of_double_deciding(self):
        self.performer("perf-1", "Jane Doe")
        proposals = []
        for index in range(10):
            video_id = f"test:c{index}"
            self.video(video_id=video_id, performers=cast("Jane Doe"))
            proposals.append(self.cast_proposal(video_id=video_id, performer_id="perf-1"))

        reports = []
        errors = []

        def worker():
            conn = db.connect(TEST_URL)
            try:
                with conn:
                    reports.append(automation.run(conn, limit=10))
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertFalse(errors, errors)
        decided = self.conn.execute(
            "SELECT count(*), count(DISTINCT proposal_id) FROM automation_decisions"
            " WHERE outcome = 'closed'").fetchone()
        self.assertEqual(int(decided[0]), 10)
        self.assertEqual(int(decided[1]), 10)
        self.assertEqual(sum(report["closed"] for report in reports), 10)


class StatisticsTest(Fixture):
    def test_the_counts_separate_what_was_decided_from_what_was_written(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Jane Doe"))
        self.cast_proposal(performer_id="perf-1")
        self.video(video_id="test:v2", scene_match_source="stashdb:title_exact",
                   scene_match_external_id="abc")
        self.metadata_proposal(video_id="test:v2", changes={"plot": "Published."},
                               evidence={"scene_match_source": "stashdb:title_exact",
                                         "scene_match_external_id": "abc"})
        self.video(video_id="test:v3")
        self.name_proposal(video_id="test:v3", name="Nobody Known")

        self.run_automation()
        stats = automation.automation_stats(self.conn, hours=24)

        self.assertEqual(stats["closed_without_change"], 1)
        self.assertEqual(stats["applied"], 1)
        self.assertEqual(stats["changes"], 1)
        self.assertEqual(stats["deferred"], 1)
        self.assertEqual(stats["queued_for_review"], 0)
        self.assertEqual(stats["videos_changed"], 1)
        self.assertGreaterEqual(len(stats["by_rule"]), 3)
        self.assertIn("state", stats)

    def test_the_attention_digest_is_empty_when_nothing_needs_a_person(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Jane Doe"))
        self.cast_proposal(performer_id="perf-1")
        self.run_automation()

        digest = automation.attention_digest(self.conn, hours=24)

        self.assertFalse(digest["needs_attention"])
        self.assertEqual(digest["items"], [])
        self.assertEqual(digest["failed"], 0)


class DecisionListTest(Fixture):
    """The rows the Automation panel renders, with the fields it renders them from."""

    def test_a_widened_cast_is_counted_apart_from_a_first_cast(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Ada Lovelace"))
        self.cast_proposal(performer_id="perf-1")
        # The automation would only close a claim that is already true, so this row
        # is a person's decision - and the panel needs the history either way.
        self.run_automation()
        with self.conn:
            decision_id = int(self.conn.execute(
                "SELECT decision_id FROM automation_decisions").fetchone()[0])
            self.conn.execute(
                "UPDATE automation_decisions SET outcome = 'applied', changed = true,"
                " cast_widened = true, cast_first = false WHERE decision_id = %s",
                (decision_id,))

        records = automation.list_decisions(self.conn, limit=10)

        self.assertEqual(len(records), 1)
        record = records[0]
        for field in ("decision_id", "rule_id", "video_id", "decision", "outcome",
                      "changed", "cast_first", "cast_widened", "at", "reverted_at"):
            self.assertIn(field, record)
        self.assertTrue(record["changed"])
        self.assertTrue(record["cast_widened"])
        self.assertFalse(record["cast_first"])
        self.assertIsNone(record["reverted_at"])

    def test_the_history_can_be_narrowed_the_way_the_panel_narrows_it(self):
        self.video()
        self.name_proposal(name="Nobody Known")
        self.run_automation()

        deferred = automation.list_decisions(self.conn, decision="defer", limit=10)
        conflicts = automation.list_decisions(self.conn, conflicts_only=True, limit=10)
        changed = automation.list_decisions(self.conn, changed_only=True, limit=10)

        self.assertEqual(len(deferred), 1)
        self.assertEqual(conflicts, [])
        self.assertEqual(changed, [])


class UndoTest(Fixture):
    def _lost_cast(self) -> str:
        """A film whose rebuild dropped a name, recovered, then undone."""
        run_id = "3f2a6f2e-0000-4000-8000-000000000001"
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, performers)"
                " VALUES ('test:lost', 'telegram', 'Lost Cast', %s)",
                (cast("Kept Name"),))
            self.conn.execute(
                "INSERT INTO telegram_performer_rebuild_backup"
                " (run_id, video_id, old_performers, new_performers)"
                " VALUES (%s, 'test:lost', %s, %s)",
                (run_id, cast("Kept Name", "Dropped Name"), cast("Kept Name")))
            result = lost_cast.restore_lost_cast(self.conn, run_id=run_id, dry_run=False,
                                                 actor="test")
        self.assertEqual(result["restored"], 1, result)
        row = self.conn.execute(
            "SELECT decision_id FROM automation_decisions WHERE video_id = 'test:lost'").fetchone()
        return int(row[0])

    def test_an_automatic_write_can_be_taken_back(self):
        decision_id = self._lost_cast()
        current = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:lost'").fetchone()[0])
        self.assertEqual(current, ["Kept Name", "Dropped Name"])

        preview = automation.revert_decision(self.conn, decision_id, dry_run=True)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["would_restore"], ["Kept Name"])

        report = automation.revert_decision(self.conn, decision_id, dry_run=False,
                                            actor="test")
        self.assertTrue(report["ok"], report)
        restored = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:lost'").fetchone()[0])
        self.assertEqual(restored, ["Kept Name"])
        state = self.conn.execute(
            "SELECT status FROM video_proposals WHERE video_id = 'test:lost'").fetchone()
        self.assertIsNone(state)

    def test_an_undo_cannot_run_twice(self):
        decision_id = self._lost_cast()
        self.assertTrue(automation.revert_decision(self.conn, decision_id,
                                                   dry_run=False)["ok"])

        again = automation.revert_decision(self.conn, decision_id, dry_run=False)

        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "already_reverted")

    def test_a_later_manual_edit_is_a_conflict_not_an_overwrite(self):
        decision_id = self._lost_cast()
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = %s WHERE id = 'test:lost'",
                (cast("Kept Name", "Dropped Name", "Later Name"),))

        report = automation.revert_decision(self.conn, decision_id, dry_run=False)

        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "changed_since_automation")
        self.assertTrue(report["conflict"])
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:lost'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept Name", "Dropped Name", "Later Name"])

        forced = automation.revert_decision(self.conn, decision_id, dry_run=False, force=True)
        self.assertTrue(forced["ok"])
        cast_now = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:lost'").fetchone()[0])
        self.assertEqual(cast_now, ["Kept Name"])

    def test_a_metadata_write_is_reverted_where_it_was_written(self):
        self.video(scene_match_source="stashdb:title_exact", scene_match_external_id="abc")
        self.metadata_proposal(changes={"plot": "Published."},
                               evidence={"scene_match_source": "stashdb:title_exact",
                                         "scene_match_external_id": "abc"})
        self.run_automation()
        decision_id = self.conn.execute(
            "SELECT decision_id FROM automation_decisions").fetchone()[0]

        report = automation.revert_decision(self.conn, int(decision_id), dry_run=False)

        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "revert_through_metadata_history")


class DryRunTest(Fixture):
    def test_a_dry_run_counts_the_decisions_and_writes_nothing(self):
        self.performer("perf-1", "Jane Doe")
        self.video(performers=cast("Jane Doe"))
        proposal_id = self.cast_proposal(performer_id="perf-1")

        report = self.run_automation(dry_run=True)

        self.assertEqual(report["auto_applied"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "pending")
        self.assertEqual(self.decisions(), [])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM automation_proposal_state").fetchone()[0], 0)


class WakeupAndLockTest(Fixture):
    def test_selective_wakeup_on_alias_addition_and_next_attempt_ignored(self):
        self.video("test:v1")
        self.video("test:v2")
        p1 = self.name_proposal("test:v1", "ah_agy_offline_cand_one")
        p2 = self.name_proposal("test:v2", "ah_agy_offline_cand_two")
        first = self.run_automation()
        self.assertEqual(first["deferred"], 2)

        # Even if next_attempt_at is due, neither wakes up without a matching name.
        self.conn.execute("UPDATE automation_proposal_state SET next_attempt_at = now() - interval '1 minute'")
        self.conn.commit()
        idle = self.run_automation()
        self.assertEqual(idle["considered"], 0)

        # Adding an approved alias for cand_one wakes ONLY p1, leaving p2 deferred.
        self.performer("perf-1", "Canonical One")
        self.conn.execute(
            "INSERT INTO performer_catalog_aliases (performer_id, alias, normalized, origin, approved)"
            " VALUES ('perf-1', 'ah_agy_offline_cand_one', %s, 'manual', true)",
            (automation._flatten("ah_agy_offline_cand_one"),),
        )
        self.conn.commit()
        second = self.run_automation()
        self.assertEqual(second["considered"], 1)
        self.assertEqual(second["archived"], 1)
        state1 = self.conn.execute(
            "SELECT rule_id FROM automation_proposal_state WHERE proposal_id = %s", (p1,)
        ).fetchone()[0]
        self.assertEqual(state1, "review.identity_assignment")
        state2 = self.conn.execute(
            "SELECT rule_id FROM automation_proposal_state WHERE proposal_id = %s", (p2,)
        ).fetchone()[0]
        self.assertEqual(state2, "defer.name_unknown_in_catalog")

    def test_advisory_lock_skips_when_already_held(self):
        from common import db
        other = db.connect(self.db_url)
        try:
            with other:
                got = other.execute(
                    "SELECT pg_try_advisory_xact_lock(%s)", (automation.AUTOMATION_RUN_LOCK_ID,)
                ).fetchone()[0]
                self.assertTrue(got)
                with self.conn:
                    rep = automation.run_with_advisory_lock(self.conn)
                self.assertTrue(rep["busy"])
                self.assertEqual(rep["considered"], 0)
        finally:
            other.close()


class ManualCastEditAuditTest(Fixture):
    """The cast-edit last word, executed by PostgreSQL instead of by a faithful fake.

    ``_manual_removal`` is the only guard that keeps a name a person deleted from the cast from
    being written back by the next pass, and the fix this release carries lives inside the SQL
    predicate it sends. Every other test of it drives a hand-built emulator, so the statement
    itself had never been run against a real server: this class writes the audit rows with the
    writer the admin screen uses and reads them through the reader, on the real schema and with
    real ``jsonb``. Synthetic names only.
    """

    def _record(self, name: str = "Jane Doe", video_id: str = "test:v1") -> dict:
        return {"video_id": video_id, "kind": "cast", "payload": {"performer_name": name}}

    def _vetoes(self, record: dict) -> bool:
        return automation._manual_removal(self.conn, record, {"id": record["video_id"]})

    def _audit(self, job_id: str, field: str, before, after, *,
               video_id: str = "test:v1", older_than: float | None = None) -> None:
        """One audit row through :func:`record_metadata_change`, which journals moved fields only."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_jobs (id, action, state, payload, created_at, updated_at)"
                " VALUES (%s, 'metadata_update', 'done', '{}', now(), now())", (job_id,))
            self.assertTrue(admin_audit_events.record_metadata_change(
                self.conn, job_id=job_id, video_id=video_id,
                before={field: before}, after={field: after},
                before_overrides={}, after_overrides={}, fields=[field]))
            if older_than is not None:
                self.conn.execute(
                    "UPDATE admin_audit_events"
                    " SET created_at = created_at - make_interval(secs => %s)"
                    " WHERE event_key = %s", (float(older_than), f"metadata:{job_id}:{video_id}"))

    def test_a_hand_deleted_name_vetoes_through_the_real_column(self):
        self.video(performers=cast())
        self._audit("j-1", "performers", ["Jane Doe"], [])
        self.assertTrue(self._vetoes(self._record()))

    def test_an_unrelated_later_edit_leaves_the_cast_decision_standing(self):
        """The shipped fix: the newest row is not automatically the last word about the cast."""
        self.video(performers=cast("Ada Lovelace"))
        self._audit("j-1", "performers", ["Jane Doe", "Ada Lovelace"], ["Ada Lovelace"],
                    older_than=7200)
        self._audit("j-2", "title", "Film One", "Film One (fixed)", older_than=60)
        newest = self.conn.execute(
            "SELECT changes FROM admin_audit_events WHERE object_id = 'test:v1'"
            " ORDER BY created_at DESC, id DESC LIMIT 1").fetchone()[0]
        newest = newest if isinstance(newest, dict) else json.loads(newest)
        self.assertIn("title", newest)
        self.assertNotIn("performers", newest,
                         "the writer now journals an untouched cast, so the premise is gone")
        self.assertTrue(self._vetoes(self._record()))

    def test_a_later_cast_edit_that_put_the_name_back_releases_the_veto(self):
        """Not an over-broad veto: a person who restored the name has withdrawn the objection."""
        self.video(performers=cast("Ada Lovelace"))
        self._audit("j-1", "performers", ["Jane Doe", "Ada Lovelace"], ["Ada Lovelace"],
                    older_than=7200)
        self._audit("j-2", "performers", ["Ada Lovelace"], ["Ada Lovelace", "Jane Doe"],
                    older_than=60)
        self.assertFalse(self._vetoes(self._record()))

    def test_the_later_of_two_edits_in_the_same_second_has_the_last_word(self):
        """One timestamp on both rows, so only the ``id DESC`` tie-breaker can order them."""
        self.video(performers=cast("Ada Lovelace"))
        self._audit("j-1", "performers", ["Jane Doe", "Ada Lovelace"], ["Ada Lovelace"])
        self._audit("j-2", "performers", ["Ada Lovelace"], ["Ada Lovelace", "Jane Doe"])
        with self.conn:
            self.conn.execute(
                "UPDATE admin_audit_events SET created_at = TIMESTAMPTZ '2027-01-01 00:00:00+00'")
        distinct = self.conn.execute(
            "SELECT count(DISTINCT created_at) FROM admin_audit_events").fetchone()[0]
        self.assertEqual(int(distinct), 1, "the tie this test is about did not happen")
        self.assertFalse(self._vetoes(self._record()))

    def test_another_films_cast_edit_is_not_this_films_veto(self):
        self.video(performers=cast())
        self.video(video_id="test:other", performers=cast())
        self._audit("j-1", "performers", ["Jane Doe"], [], video_id="test:other")
        self.assertFalse(self._vetoes(self._record()))
        self.assertTrue(self._vetoes(self._record(video_id="test:other")))

    def test_the_pass_still_refuses_to_write_a_deleted_name_back_after_an_unrelated_edit(self):
        """The engine, on real rows: the claim stays a person's decision, not a silent rewrite."""
        self.video()
        self.performer("perf-1", "Jane Doe")
        proposal_id = self.name_proposal(name="Jane Doe")
        self._audit("j-1", "performers", ["Jane Doe"], [], older_than=7200)
        self._audit("j-2", "title", "Film One", "Film One (fixed)", older_than=60)

        report = self.run_automation()

        self.assertEqual(report["review"], 1)
        self.assertEqual(self.status(proposal_id)["status"], "pending")
        row = self.conn.execute(
            "SELECT rule_id, details FROM automation_decisions WHERE proposal_id = %s",
            (proposal_id,)).fetchone()
        self.assertEqual(row[0], "review.manual_override")
        details = row[1] if isinstance(row[1], dict) else json.loads(row[1])
        self.assertTrue(details["removed_by_hand"])

    def test_a_preview_says_why_it_wrote_nothing_from_the_real_tables(self):
        """``no_writes`` and ``pending_by_conclusion`` are SQL too, and had never been planned."""
        self.video()
        self.performer("perf-1", "Jane Doe")
        self.name_proposal(name="Jane Doe")

        report = self.run_automation(dry_run=True)

        self.assertEqual(report["considered"], 1)
        self.assertTrue(any(code.startswith("not_a_write|") for code in report["no_writes"]),
                        f"a preview that wrote nothing has to say why: {report['no_writes']}")
        self.assertEqual(report["pending_by_conclusion"], {"unsettled": 1})
        # The per-rule tally the preview used to leave empty: the rule that answered, once.
        self.assertEqual(report["rules"].get("review.identity_assignment"), {"review": 1})


if __name__ == "__main__":
    unittest.main()
