"""AUT01-AUT04 behaviour contract: policy history, confirmed spelling, dry runs."""

from __future__ import annotations

import json
import threading
import unittest
from unittest import mock

from common import automation, automation_attention, cast_merge
from common.autonomy_analysis import (
    analyze_corrected_typos,
    analyze_exact_copy_candidates,
    analyze_profile_merge_candidates,
    dry_run_summary,
)
from common.cast_corrections import correct_confirmed_cast_spellings, undo_cast_correction
from common.performer_catalog import (
    _closest_typo_record,
    _edit_distance_one,
    normalize_name,
    prepare_catalog,
)
from common.proposal_policy import policy_summary, revert_archived_batch, triage_old_suggestions
from common.proposals import decide_proposal, upsert_proposal
from common.video_cast_proposals import upsert_proposal as upsert_legacy_cast
from pg_helper import PgTestCase


class ContractTest(unittest.TestCase):
    def test_the_contract_has_one_disposition_for_every_decision(self):
        self.assertEqual(
            automation_attention.policy_disposition(
                "auto_apply.published_metadata", "auto_apply"),
            automation_attention.DISPOSITION_AUTOMATIC,
        )
        self.assertEqual(
            automation_attention.policy_disposition(
                "review.identity_assignment", "review"),
            automation_attention.DISPOSITION_ARCHIVE,
        )
        self.assertEqual(
            automation_attention.policy_disposition(
                "review.manual_override", "review"),
            automation_attention.DISPOSITION_REQUIRED,
        )
        self.assertEqual(
            automation_attention.policy_disposition(
                "defer.name_unknown_in_catalog", "defer"),
            automation_attention.DISPOSITION_WAIT,
        )

    def test_edit_distance_one_handles_equal_length_substitution(self):
        self.assertTrue(_edit_distance_one("christopheralexandar", "christopheralexander"))
        self.assertTrue(_edit_distance_one("abcdefghij", "abcdefghijk"))
        self.assertTrue(_edit_distance_one("abcdefghij", "abcdefghj"))
        self.assertTrue(_edit_distance_one("abcdefghij", "bacdefghij"))
        self.assertFalse(_edit_distance_one("abcdefghij", "abcxefghik"))
        self.assertFalse(_edit_distance_one("abcdefghij", "abcdefghij"))

    def test_production_typo_matcher_stays_isolated_from_the_widened_rule(self):
        records = [{"id": "p1", "name": "Christopher Alexander", "aliases": []}]
        prepared = prepare_catalog(records)
        key = normalize_name("Christopher Alexandar")
        self.assertIsNone(_closest_typo_record(key, prepared, prepared["index"]))
        corrected = _closest_typo_record(
            key, prepared, prepared["index"], matcher=_edit_distance_one)
        self.assertEqual(corrected["id"], "p1")


class PolicyFixture(PgTestCase):
    def video(self, video_id: str = "test:v1", performers=None, **fields) -> None:
        columns = {
            "id": video_id, "provider": "test", "title": "Film One",
            "performers": json.dumps(performers or []),
        }
        columns.update(fields)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (" + ", ".join(columns) + ")"
                " VALUES (" + ", ".join(["%s"] * len(columns)) + ")",
                tuple(columns.values()),
            )

    def performer(self, performer_id: str = "perf-1", name: str = "Jane Doe") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                " VALUES (%s, 'test', %s, %s, TRUE)"
                " ON CONFLICT (id) DO NOTHING",
                (performer_id, performer_id, name),
            )

    def claim(self, video_id: str = "test:v1", performer_id: str | None = "perf-1",
              name: str = "Jane Doe", *, kind: str = "cast", evidence=None,
              source: str = "phash", source_ref: str | None = None) -> str:
        with self.conn:
            created = upsert_proposal(
                self.conn, kind=kind, source=source, video_id=video_id,
                performer_id=performer_id,
                payload=({"performer_name": name} if kind == "cast"
                         else {"candidate": name, "normalized": normalize_name(name)}),
                evidence=evidence or {}, confidence=0.5,
                source_ref=source_ref, claim={"name": name},
            )
        return created["proposal_id"]

    def old_review_state(self, proposal_id: str,
                         rule_id: str = "review.identity_assignment") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO automation_proposal_state"
                " (proposal_id, rule_id, decision, evaluated_hash, evaluated_at, details)"
                " VALUES (%s, %s, 'review', 'old-hash', CURRENT_TIMESTAMP, '{}')"
                " ON CONFLICT (proposal_id) DO UPDATE SET rule_id = EXCLUDED.rule_id,"
                " decision = EXCLUDED.decision, evaluated_hash = EXCLUDED.evaluated_hash",
                (proposal_id, rule_id),
            )

    def proposal_row(self, proposal_id: str):
        return self.conn.execute(
            "SELECT status, decided_by FROM video_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()


class OptionalSuggestionPolicyTest(PolicyFixture):
    def test_optional_suggestion_is_history_not_pending_work(self):
        self.performer()
        self.video()
        proposal_id = self.claim(evidence={"score": 0.4})
        before_payload = self.conn.execute(
            "SELECT payload, evidence FROM video_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()

        with self.conn:
            report = automation.run(self.conn)

        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 0)
        self.assertEqual(report["auto_applied"], 0)
        self.assertEqual(report["changes"], 0)
        status, decided_by = self.proposal_row(proposal_id)
        self.assertEqual(status, "skipped")
        self.assertTrue(str(decided_by).startswith("policy:"))
        after_payload = self.conn.execute(
            "SELECT payload, evidence FROM video_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()
        self.assertEqual(before_payload, after_payload)
        events = self.conn.execute(
            "SELECT action, actor, note FROM video_proposal_events"
            " WHERE proposal_id = %s ORDER BY event_id", (proposal_id,),
        ).fetchall()
        self.assertEqual(events[-1][0], "policy_archived")
        self.assertEqual(events[-1][1], "policy")
        self.assertIn('"rule_id": "review.identity_assignment"', events[-1][2])

        attention = automation_attention.report(self.conn)
        self.assertEqual(attention["optional"]["total"], 0)
        self.assertEqual(attention["required"]["total"], 0)
        stats = automation.automation_stats(self.conn, hours=24)
        self.assertEqual(stats["policy_archived"], 1)
        self.assertEqual(stats["closed_without_change"], 0)
        self.assertEqual(stats["queued_for_review"], 0)
        self.assertEqual(stats["changes"], 0)

    def test_same_sync_does_not_recreate_but_new_evidence_reopens(self):
        self.performer()
        self.video()
        first = self.claim(evidence={"score": 0.4})
        with self.conn:
            automation.run(self.conn)

        with self.conn:
            same = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id="test:v1",
                performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                evidence={"score": 0.4}, confidence=0.5, claim={"name": "Jane Doe"},
            )
        self.assertFalse(same["created"])
        self.assertTrue(same.get("suppressed"))
        self.assertEqual(same["proposal_id"], first)
        self.assertEqual(self.proposal_row(first)[0], "skipped")

        with self.conn:
            changed = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id="test:v1",
                performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                evidence={"score": 0.9}, confidence=0.9, claim={"name": "Jane Doe"},
            )
        self.assertTrue(changed.get("reopened"))
        self.assertEqual(changed["proposal_id"], first)
        self.assertEqual(self.proposal_row(first)[0], "pending")
        with self.conn:
            report = automation.run(self.conn)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(self.proposal_row(first)[0], "skipped")

    def test_human_rejection_survives_new_evidence_and_reworded_claims(self):
        self.performer()
        self.video()
        first = self.claim(evidence={"score": 0.4})
        with self.conn:
            decide_proposal(self.conn, first, status="rejected", actor="owner")
        with self.conn:
            again = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id="test:v1",
                performer_id="perf-1",
                payload={"performer_name": "  JANE   DOE "},
                evidence={"score": 0.99}, confidence=0.9, claim={"name": "Jane Doe"},
            )
        self.assertTrue(again.get("suppressed"))
        self.assertEqual(again["proposal_id"], first)
        self.assertEqual(self.proposal_row(first)[0], "rejected")
        with self.conn:
            self.assertEqual(automation.run(self.conn)["considered"], 0)

    def test_rule_change_reevaluates_policy_archive_once(self):
        self.performer()
        self.video()
        proposal_id = self.claim()
        with self.conn:
            automation.run(self.conn)
        with self.conn:
            self.assertEqual(automation.run(self.conn)["considered"], 0)

        with self.conn:
            automation.ensure_rules(self.conn)
            automation.set_rule_enabled(self.conn, "review.identity_assignment", False)
        with self.conn:
            report = automation.run(self.conn)
        self.assertEqual(report["considered"], 1)
        self.assertEqual(report["archived"], 1)
        state = self.conn.execute(
            "SELECT rule_id, decision FROM automation_proposal_state WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()
        self.assertEqual(tuple(state), ("review.unclassified", "review"))
        self.assertEqual(self.proposal_row(proposal_id)[0], "skipped")
        with self.conn:
            self.assertEqual(automation.run(self.conn)["considered"], 0)

        with self.conn:
            automation.set_rule_enabled(self.conn, "review.identity_assignment", True)
        with self.conn:
            again = automation.run(self.conn)
        self.assertEqual(again["considered"], 1)
        state = self.conn.execute(
            "SELECT rule_id FROM automation_proposal_state WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()
        self.assertEqual(state[0], "review.identity_assignment")

    def test_safe_cast_conflict_is_archived_but_lost_cast_stays_required(self):
        self.performer()
        self.video("test:safe", performers=["Jane Doe"])
        self.video("test:lost", performers=[])
        with self.conn:
            safe = cast_merge.file_exception(
                self.conn, "test:safe", loser_ids=["test:dup"],
                outcome={"keeper": ["Jane Doe"], "candidates": ["Mia Park"],
                         "withheld": [], "reasons": [], "origins": {}},
            )
            lost = cast_merge.file_exception(
                self.conn, "test:lost", loser_ids=["test:dup"],
                outcome={"keeper": [], "candidates": ["Mia Park"],
                         "withheld": ["Mia Park"],
                         "reasons": [cast_merge.REASON_REJECTED_NAME], "origins": {}},
            )
        with self.conn:
            report = automation.run(self.conn)
        self.assertEqual(report["archived"], 1)
        self.assertEqual(report["review"], 1)
        self.assertEqual(self.proposal_row(safe["proposal_id"])[0], "skipped")
        self.assertEqual(self.proposal_row(lost["proposal_id"])[0], "pending")
        attention = automation_attention.report(self.conn)
        keys = {group["key"] for group in attention["required"]["groups"]}
        self.assertIn("conflict:review.cast_conflict", keys)

    def test_failed_archive_is_visible_and_retried_without_half_write(self):
        self.performer()
        self.video()
        proposal_id = self.claim()
        with mock.patch("common.proposals.archive_policy_proposal",
                        side_effect=RuntimeError("write failed")):
            with self.conn:
                first = automation.run(self.conn)
        self.assertEqual(first["failed"], 1)
        self.assertEqual(self.proposal_row(proposal_id)[0], "pending")
        attention = automation_attention.report(self.conn)
        self.assertEqual(attention["required"]["total"], 1)
        self.assertIn("failed:", attention["required"]["groups"][0]["key"])

        with self.conn:
            self.conn.execute(
                "UPDATE automation_proposal_state SET next_attempt_at ="
                " CURRENT_TIMESTAMP - interval '1 minute'"
                " WHERE proposal_id = %s", (proposal_id,),
            )
        with self.conn:
            second = automation.run(self.conn)
        self.assertEqual(second["archived"], 1)
        self.assertEqual(second["failed"], 0)
        self.assertEqual(self.proposal_row(proposal_id)[0], "skipped")
        self.assertEqual(automation_attention.report(self.conn)["required"]["total"], 0)


class OldSuggestionBatchTest(PolicyFixture):
    def test_preview_limit_resume_idempotence_and_batch_revert(self):
        self.performer()
        ids = []
        for index in range(3):
            video_id = f"test:batch{index}"
            self.video(video_id)
            pid = self.claim(video_id)
            self.old_review_state(pid)
            ids.append(pid)
        # A human decision that happens to share the old queue is never touched.
        human_video = "test:human"
        self.video(human_video)
        human = self.claim(human_video)
        with self.conn:
            self.conn.execute(
                "UPDATE video_proposals SET status = 'skipped', decided_by = 'owner',"
                " decided_at = CURRENT_TIMESTAMP WHERE proposal_id = %s", (human,),
            )

        with self.conn:
            preview = triage_old_suggestions(
                self.conn, dry_run=True, limit=2, batch_id="batch-test-1",
                source="video_proposals")
        self.assertEqual(preview["archived"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE status = 'pending'"
        ).fetchone()[0], 3, "preview must not write")
        cursor = preview["sources"]["video_proposals"]["next_after"]

        with self.conn:
            first = triage_old_suggestions(
                self.conn, dry_run=False, limit=2, batch_id="batch-test-1",
                source="video_proposals")
            self.assertEqual(first["archived"], 2)
            self.assertTrue(first["sources"]["video_proposals"]["has_more"])
            second = triage_old_suggestions(
                self.conn, dry_run=False, limit=2, batch_id="batch-test-1",
                after=cursor, source="video_proposals")
            self.assertEqual(second["archived"], 1)
            again = triage_old_suggestions(
                self.conn, dry_run=False, limit=2, batch_id="batch-test-1",
                after=second["sources"]["video_proposals"]["next_after"],
                source="video_proposals")
            self.assertEqual(again["archived"], 0)
        self.assertEqual(self.proposal_row(human)[0], "skipped")
        self.assertEqual(self.proposal_row(human)[1], "owner")

        with self.conn:
            revert_preview = revert_archived_batch(
                self.conn, "batch-test-1", dry_run=True)
            self.assertEqual(revert_preview["restored_total"], 3)
            reverted = revert_archived_batch(
                self.conn, "batch-test-1", dry_run=False)
            self.assertEqual(reverted["restored_total"], 3)
        for pid in ids:
            self.assertEqual(self.proposal_row(pid)[0], "pending")
            self.assertIsNone(self.proposal_row(pid)[1])
        self.assertEqual(self.proposal_row(human)[0], "skipped")
        summary = policy_summary(self.conn)
        self.assertEqual(summary["queues"]["video_proposals_policy_archived"], 0)
        with self.conn:
            again = automation.run(self.conn)
        self.assertEqual(again["archived"], 3, "reverted old rows are re-evaluated by the policy")
        self.assertEqual(self.proposal_row(human)[0], "skipped")

    def test_legacy_cast_queue_uses_policy_state_and_reopens_on_new_evidence(self):
        self.performer()
        self.video()
        with self.conn:
            proposal_id = upsert_legacy_cast(
                self.conn, video_id="test:v1", performer_name="Jane Doe",
                source="phash", performer_id="perf-1", confidence=0.4,
                evidence={"score": 0.4})
        with self.conn:
            preview = triage_old_suggestions(
                self.conn, dry_run=True, source="video_cast_proposals",
                batch_id="legacy-batch-1")
            self.assertEqual(preview["archived"], 1)
            applied = triage_old_suggestions(
                self.conn, dry_run=False, source="video_cast_proposals",
                batch_id="legacy-batch-1")
            self.assertEqual(applied["archived"], 1)
        row = self.conn.execute(
            "SELECT status, decided_by FROM video_cast_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()
        self.assertEqual(row[0], "skipped")
        self.assertTrue(str(row[1]).startswith("policy:"))

        with self.conn:
            same_id = upsert_legacy_cast(
                self.conn, video_id="test:v1", performer_name="Jane Doe",
                source="phash", performer_id="perf-1", confidence=0.4,
                evidence={"score": 0.4})
        self.assertEqual(same_id, proposal_id)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM video_cast_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()[0], "skipped")
        with self.conn:
            upsert_legacy_cast(
                self.conn, video_id="test:v1", performer_name="Jane Doe",
                source="phash", performer_id="perf-1", confidence=0.9,
                evidence={"score": 0.9})
        self.assertEqual(self.conn.execute(
            "SELECT status FROM video_cast_proposals WHERE proposal_id = %s",
            (proposal_id,),
        ).fetchone()[0], "pending")
        with self.conn:
            reverted = revert_archived_batch(
                self.conn, "legacy-batch-1", dry_run=False)
        self.assertEqual(reverted["restored"]["video_cast_proposals"], 0,
                         "a reopened row is not a silent policy revert")

    def test_legacy_queues_gain_a_distinct_policy_state(self):
        self.performer()
        self.video()
        with self.conn:
            self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, matched_text, source_field, reason)"
                " VALUES ('test:v1', 'Jane Doe', 'janedoe', 'Jane Doe', 'caption',"
                "         'uncatalogued_credit')")
            self.conn.execute(
                "INSERT INTO metadata_review_proposals"
                " (video_id, candidate_fingerprint, changes, source, external_id)"
                " VALUES ('test:v1', 'fp-1', '{\"plot\": \"Suggested\"}'::jsonb,"
                "         'stashdb', 'scene-1')")
        report = triage_old_suggestions(
            self.conn, dry_run=True, source="all", batch_id="legacy-check")
        self.assertEqual(report["migration_required"], {})
        self.assertEqual(report["archived"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM telegram_performer_proposals"
        ).fetchone()[0], "pending")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM metadata_review_proposals"
        ).fetchone()[0], "pending")
        with self.conn:
            applied = triage_old_suggestions(
                self.conn, dry_run=False, source="all", batch_id="legacy-check")
        self.assertEqual(applied["archived"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT status, policy_batch_id FROM telegram_performer_proposals"
        ).fetchone(), ("deferred", "legacy-check"))
        self.assertEqual(self.conn.execute(
            "SELECT status, policy_batch_id FROM metadata_review_proposals"
        ).fetchone(), ("deferred", "legacy-check"))
        with self.conn:
            reverted = revert_archived_batch(
                self.conn, "legacy-check", dry_run=False)
        self.assertEqual(reverted["restored_total"], 2)


class ConfirmedCastCorrectionTest(PolicyFixture):
    def add_alias(self, performer_id: str, alias: str,
                  origin: str = "reviewed") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved)"
                " VALUES (%s, %s, %s, %s, TRUE)"
                " ON CONFLICT (performer_id, normalized, origin) DO NOTHING",
                (performer_id, alias, normalize_name(alias), origin),
            )

    def test_confirmed_alias_corrects_existing_slot_and_undo_guards_later_edits(self):
        self.performer("perf-1", "Robert Long")
        self.performer("perf-2", "Dillon Diaz")
        self.add_alias("perf-1", "Robby Long")
        self.video("test:v1", performers=["Robby Long", "Dillon Diaz"])
        self.video("test:v2", performers=["Robby Long"])
        with self.conn:
            preview = correct_confirmed_cast_spellings(self.conn, dry_run=True)
        self.assertEqual(preview["videos_changed"], 2)
        self.assertEqual(preview["corrections"], 2)
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v1'").fetchone()[0]),
            ["Robby Long", "Dillon Diaz"])

        with self.conn:
            applied = correct_confirmed_cast_spellings(self.conn, dry_run=False)
        self.assertEqual(applied["videos_changed"], 2)
        cast_v1 = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v1'").fetchone()[0])
        cast_v2 = json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v2'").fetchone()[0])
        self.assertEqual(cast_v1, ["Robert Long", "Dillon Diaz"])
        self.assertEqual(cast_v2, ["Robert Long"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_catalog").fetchone()[0], 2,
            "correction never creates a performer")
        decisions = self.conn.execute(
            "SELECT decision_id, video_id, details FROM automation_decisions"
            " WHERE rule_id = 'auto_apply.canonical_credit_spelling'"
            " ORDER BY decision_id").fetchall()
        self.assertEqual(len(decisions), 2)
        self.assertEqual(decisions[0][1], "test:v1")
        details = decisions[0][2] if isinstance(decisions[0][2], dict) else json.loads(decisions[0][2])
        self.assertEqual(details["cast"]["after"], ["Robert Long", "Dillon Diaz"])
        decision_v2 = int(decisions[1][0])

        with self.conn:
            again = correct_confirmed_cast_spellings(self.conn, dry_run=False)
        self.assertEqual(again["videos_changed"], 0)

        with self.conn:
            preview_undo = undo_cast_correction(self.conn, decision_v2, dry_run=True)
        self.assertTrue(preview_undo["ok"])
        with self.conn:
            undone = undo_cast_correction(self.conn, decision_v2, dry_run=False)
        self.assertTrue(undone["ok"])
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v2'").fetchone()[0]),
            ["Robby Long"])

        with self.conn:
            reapplied = correct_confirmed_cast_spellings(self.conn, dry_run=False)
        self.assertEqual(reapplied["videos_changed"], 1,
                         "undo does not make a later confirmed correction impossible")
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v2'").fetchone()[0]),
            ["Robert Long"])
        with self.conn:
            self.conn.execute(
                "UPDATE videos SET performers = %s WHERE id = 'test:v1'",
                (json.dumps(["Robert Long", "Dillon Diaz", "Manual Name"]),),
            )
        decision_v1 = int(decisions[0][0])
        with self.conn:
            conflict = undo_cast_correction(self.conn, decision_v1, dry_run=False)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["reason"], "changed_since_automation")
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v1'").fetchone()[0]),
            ["Robert Long", "Dillon Diaz", "Manual Name"])

    def test_correction_guards_manual_rejections_ambiguity_and_no_evidence(self):
        self.performer("perf-1", "Robert Long")
        self.performer("perf-2", "Other Person")
        self.performer("perf-3", "Artyom Wilde")
        self.add_alias("perf-1", "Robby Long")
        self.add_alias("perf-2", "Robby Long")  # collision
        self.video("test:ambiguous", performers=["Robby Long"])
        self.video("test:accent", performers=["Artyóm Wilde"])
        self.video("test:manual", performers=["Robby Long"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision)"
                " VALUES ('test:manual', %s, 1)",
                (json.dumps({"performers": ["Robby Long"]}),),
            )
        self.video("test:rejected", performers=["Robby Long"])
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_proposals (proposal_id, kind, video_id, performer_id,"
                " source, payload, evidence, status, dedupe_key, decided_at, decided_by)"
                " VALUES ('rej-1', 'cast', 'test:rejected', 'perf-1', 'phash',"
                "         %s, '{}', 'rejected', 'rej-key', CURRENT_TIMESTAMP, 'owner')",
                (json.dumps({"performer_name": "Robby Long"}),),
            )
        self.video("test:duplicate-target", performers=["Robby Long", "Robert Long"])
        with self.conn:
            report = correct_confirmed_cast_spellings(self.conn, dry_run=False)
        self.assertEqual(report["videos_changed"], 0)
        for video_id in ("test:ambiguous", "test:accent", "test:manual",
                         "test:rejected", "test:duplicate-target"):
            cast_now = json.loads(self.conn.execute(
                "SELECT performers FROM videos WHERE id = %s", (video_id,)
            ).fetchone()[0])
            expected = (["Robby Long", "Robert Long"]
                        if video_id == "test:duplicate-target"
                        else ["Artyóm Wilde"] if video_id == "test:accent"
                        else ["Robby Long"])
            self.assertEqual(cast_now, expected, video_id)

    def test_disabled_correction_rule_is_a_real_switch(self):
        self.performer("perf-1", "Robert Long")
        self.add_alias("perf-1", "Robby Long", origin="manual")
        self.video("test:v1", performers=["Robby Long"])
        with self.conn:
            automation.ensure_rules(self.conn)
            automation.set_rule_enabled(
                self.conn, "auto_apply.canonical_credit_spelling", False)
            report = correct_confirmed_cast_spellings(self.conn, dry_run=False)
        self.assertEqual(report.get("skipped"), "rule_disabled")
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id = 'test:v1'").fetchone()[0]),
            ["Robby Long"])


class DryRunAndWorkerTest(PolicyFixture):
    def test_r3_r5_dry_run_reports_candidates_without_writing(self):
        self.performer("perf-1", "Robert Long")
        self.performer("perf-2", "Robby Long")
        self.performer("perf-3", "Christopher Alexander")
        self.video("test:typo")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved)"
                " VALUES ('perf-1', 'Robby Long', 'robbylong', 'reviewed', TRUE)")
            self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, matched_text, source_field, reason)"
                " VALUES ('test:typo', 'Christopher Alexandar', 'christopheralexandar',"
                "         'Christopher Alexandar', 'caption', 'uncatalogued_credit')")
        self.video("telegram:-100:5:FILE_A", provider="telegram",
                   performers=[], source_filename="a.mp4")
        self.video("telegram:-100:6:FILE_A", provider="telegram",
                   performers=[], source_filename="a.mp4")
        typos = analyze_corrected_typos(self.conn)
        self.assertEqual(typos["candidates"], 1)
        self.assertEqual(typos["samples"][0]["target_id"], "perf-3")
        profiles = analyze_profile_merge_candidates(self.conn)
        self.assertEqual(profiles["candidates"], 1)
        self.assertEqual(profiles["samples"][0]["alias_profile_id"], "perf-2")
        copies = analyze_exact_copy_candidates(self.conn)
        self.assertEqual(copies["groups"], 1)
        self.assertEqual(copies["conflicting_parts"], 0)
        summary = dry_run_summary(self.conn)
        self.assertEqual(summary["writes"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_duplicate_decisions").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_catalog").fetchone()[0], 3)

    def test_profile_merge_dry_run_blocks_two_profiles_sharing_an_alias(self):
        self.performer("perf-1", "Robert Long")
        self.performer("perf-2", "Robby Long")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved) VALUES"
                " ('perf-1', 'Robby Long', 'robbylong', 'reviewed', TRUE),"
                " ('perf-2', 'Robby Long', 'robbylong', 'reviewed', TRUE)")
        report = analyze_profile_merge_candidates(self.conn)
        self.assertEqual(report["candidates"], 1)
        self.assertEqual(report["blocked"], 1)
        self.assertEqual(report["samples"][0]["blocked_reason"], "alias_collision")
        self.assertFalse(report["samples"][0]["eligible_for_later_dry_run"])

    def test_exact_copy_dry_run_marks_a_part_conflict_and_never_merges(self):
        self.video("telegram:-100:7:PART_FILE", provider="telegram",
                   performers=[], source_text="Scene Part 1")
        self.video("telegram:-100:8:PART_FILE", provider="telegram",
                   performers=[], source_text="Scene Part 2")
        report = analyze_exact_copy_candidates(self.conn)
        self.assertEqual(report["groups"], 1)
        self.assertEqual(report["conflicting_parts"], 1)
        self.assertFalse(report["samples"][0]["only_exact_copy_safe"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_duplicate_decisions").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM videos").fetchone()[0], 2)

    def test_two_workers_split_the_policy_queue_and_archive_each_row_once(self):
        self.performer()
        for index in range(10):
            video_id = f"test:c{index}"
            self.video(video_id)
            self.claim(video_id)
        reports = []
        errors = []

        def worker():
            from common import db
            conn = db.connect(self.db_url)
            try:
                with conn:
                    reports.append(automation.run(conn, limit=10))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors, errors)
        self.assertEqual(sum(report["archived"] for report in reports), 10)
        self.assertEqual(self.conn.execute(
            "SELECT count(DISTINCT proposal_id) FROM automation_decisions"
            " WHERE details->>'policy_archived' = 'true'").fetchone()[0], 10)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM video_proposals WHERE status = 'pending'"
        ).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
