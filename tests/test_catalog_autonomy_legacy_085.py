"""AUT06-AUT09: legacy queues, 0052 migration and emergency stop."""

from __future__ import annotations

import json
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from pathlib import Path

from common import (
    automation,
    automation_schedule,
    catalog_automation_control as control,
    db,
    face_cast_auto,
    legacy_proposal_policy as legacy,
)
from common.metadata_review import (
    list_metadata_review_proposals,
    store_metadata_review_proposal,
)
from common.performer_catalog import normalize_name
from common.proposal_backfill import backfill
from common.proposal_policy import policy_summary, revert_archived_batch, triage_old_suggestions
from common.proposals import list_proposals, upsert_proposal
from pg_helper import PgTestCase


class LegacyFixture(PgTestCase):
    def video(self, video_id: str = "test:v1", performers=None, **fields) -> None:
        columns = {"id": video_id, "provider": "test", "title": "Film One",
                   "performers": json.dumps(performers or [])}
        columns.update(fields)
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (" + ", ".join(columns) + ") VALUES ("
                + ", ".join(["%s"] * len(columns)) + ")",
                tuple(columns.values()),
            )

    def performer(self, performer_id: str = "perf-1", name: str = "Jane Doe") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active)"
                " VALUES (%s, 'test', %s, %s, TRUE) ON CONFLICT (id) DO NOTHING",
                (performer_id, performer_id, name),
            )

    def override(self, video_id: str, **fields) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields, revision)"
                " VALUES (%s, %s::jsonb, 1) ON CONFLICT (video_id) DO UPDATE SET"
                " fields = EXCLUDED.fields, revision = video_metadata_overrides.revision + 1",
                (video_id, json.dumps(fields)),
            )

    def performer_proposal(self, *, video_id: str = "test:v1", candidate: str = "Jane Doe",
                           reason: str = "uncatalogued_credit",
                           source_field: str = "caption", status: str = "pending",
                           performer_id: str | None = None) -> int:
        normalized = normalize_name(candidate)
        with self.conn:
            row = self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, matched_text, source_field, reason,"
                "  status, performer_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (video_id, candidate, normalized, candidate, source_field, reason, status,
                 performer_id),
            ).fetchone()
        return int(row[0])

    def metadata_proposal(self, *, video_id: str = "test:v1", changes=None,
                          source: str = "fansdb:title", external_id: str = "ext-1") -> int:
        from common.video_metadata import load_metadata_state, metadata_source_fingerprint

        state = load_metadata_state(self.conn, video_id)
        revision = int(state["revision"]) if state else 0
        fingerprint = metadata_source_fingerprint(state["source"]) if state else ""
        with self.conn:
            row = self.conn.execute(
                "INSERT INTO metadata_review_proposals"
                " (video_id, candidate_fingerprint, changes, source, external_id,"
                "  expected_revision, expected_source_fingerprint, status)"
                " VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, 'pending') RETURNING id",
                (video_id, f"fp-{source}-{external_id}", json.dumps(changes or {"plot": "New"}),
                 source, external_id, revision, fingerprint),
            ).fetchone()
        return int(row[0])

    def row(self, table: str, row_id: int):
        columns = ("status", "deferred_by", "policy_reason", "policy_token",
                   "policy_batch_id", "policy_history")
        return self.conn.execute(
            "SELECT " + ", ".join(columns) + f" FROM {table} WHERE id = %s", (row_id,)
        ).fetchone()

    def history(self, table: str, row_id: int) -> list[dict]:
        raw = self.row(table, row_id)[5]
        return raw if isinstance(raw, list) else json.loads(raw or "[]")


class LegacyClassificationTest(LegacyFixture):
    def test_metadata_queue_separates_optional_manual_trusted_and_unknown(self):
        self.video("test:optional", title="Old", plot="Old plot")
        self.video("test:manual", title="Old", plot="Manual plot")
        self.override("test:manual", plot="Manual plot")
        self.video("test:trusted", title="Old", plot="Old plot",
                   scene_match_source="stashdb:phash", scene_match_external_id="scene-1")
        self.video("test:error", title="Old", plot="Old plot")
        self.video("test:unknown", title="Old", plot="Old plot")
        optional = self.metadata_proposal(video_id="test:optional",
                                          changes={"plot": "Suggested plot"})
        manual = self.metadata_proposal(video_id="test:manual",
                                        changes={"plot": "Conflicting plot"})
        trusted = self.metadata_proposal(video_id="test:trusted", source="stashdb:phash",
                                         changes={"plot": "Trusted plot"})
        error = self.metadata_proposal(video_id="test:error", changes={"plot": "Retry plot"})
        with self.conn:
            self.conn.execute(
                "UPDATE metadata_review_proposals SET attempt_count=1, last_error='Timeout'"
                " WHERE id=%s", (error,))
            self.conn.execute(
                "INSERT INTO metadata_review_proposals"
                " (video_id, candidate_fingerprint, changes, source, external_id, status)"
                " VALUES ('test:unknown', 'fp-bad', '{\"not_a_field\": 1}'::jsonb,"
                "         'fansdb:title', 'bad', 'pending')")

        with self.conn:
            preview = triage_old_suggestions(
                self.conn, dry_run=True, source="metadata_review_proposals",
                batch_id="meta-preview")
        self.assertEqual(preview["archived"], 2)
        self.assertEqual(self.row("metadata_review_proposals", optional)[0], "pending")

        with self.conn:
            applied = triage_old_suggestions(
                self.conn, dry_run=False, source="metadata_review_proposals",
                batch_id="meta-batch-1")
        self.assertEqual(applied["archived"], 2)
        self.assertEqual(applied["sources"]["metadata_review_proposals"]["deferred"], 2)
        self.assertEqual(applied["sources"]["metadata_review_proposals"]["skipped_automation"], 1)
        self.assertEqual(applied["sources"]["metadata_review_proposals"]["skipped_errors"], 1)
        self.assertEqual(applied["sources"]["metadata_review_proposals"]["skipped_unknown"], 1)

        opt = self.row("metadata_review_proposals", optional)
        self.assertEqual((opt[0], opt[1], opt[2], opt[4]),
                         ("deferred", "policy:triage:meta-batch-1",
                          "optional_metadata", "meta-batch-1"))
        self.assertEqual(self.history("metadata_review_proposals", optional)[-1]["action"],
                         "policy_deferred")
        man = self.row("metadata_review_proposals", manual)
        self.assertEqual((man[0], man[2]), ("deferred", "manual_override"))
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT fields FROM video_metadata_overrides WHERE video_id='test:manual'"
        ).fetchone()[0]), {"plot": "Manual plot"})
        for row_id in (trusted, error):
            self.assertEqual(self.row("metadata_review_proposals", row_id)[0], "pending")
        bad = self.conn.execute(
            "SELECT status FROM metadata_review_proposals WHERE candidate_fingerprint='fp-bad'"
        ).fetchone()[0]
        self.assertEqual(bad, "pending", "an unknown change is never auto-closed")
        self.assertEqual(list_metadata_review_proposals(self.db_url)["total"], 3,
                         "deferred metadata proposals are not open work")

        summary = policy_summary(self.conn)["queues"]
        self.assertEqual(summary["metadata_review_deferred"], 2)
        self.assertEqual(summary["metadata_review_automation_pending"], 1)
        self.assertEqual(summary["metadata_review_error_pending"], 1)

    def test_trusted_metadata_proposal_remains_available_to_automation(self):
        from sync.scene_scraper_backfill import apply_pending_fingerprint_proposals

        self.video("test:trusted", title="Old", plot="Old plot", studio="Old",
                   scene_match_source="stashdb:phash", scene_match_external_id="scene-1")
        proposal_id = self.metadata_proposal(
            video_id="test:trusted", source="stashdb:phash",
            external_id="scene-1", changes={"plot": "New plot"})
        with self.conn:
            legacy.run_legacy_policy(self.conn, dry_run=False)
        self.assertEqual(self.row("metadata_review_proposals", proposal_id)[0], "pending")
        with mock.patch("sync.scene_scrapers._update_media_files"):
            processed, changed = apply_pending_fingerprint_proposals(
                self.conn, Path("/tmp"))
        self.assertEqual((processed, changed), (1, 1))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM metadata_review_proposals WHERE id=%s", (proposal_id,)
        ).fetchone()[0], "accepted")
        self.assertEqual(self.conn.execute(
            "SELECT plot FROM videos WHERE id='test:trusted'").fetchone()[0], "New plot")

    def test_telegram_producer_reopens_deferred_only_on_changed_fields(self):
        from sync.video_persistence import persist_prepared_video

        prepared = {
            "comp_id": "telegram:-100123:90:9001", "provider": "telegram",
            "video": {"title": "Producer Film", "duration": 600,
                      "performer_proposals": [{
                          "candidate": "New Name", "matched_text": "New Name",
                          "source_field": "title", "reason": "uncatalogued_credit",
                      }]},
            "genres": set(), "tags": [], "title": "Producer Film", "studio": "",
        }
        with self.conn:
            persist_prepared_video(self.conn, prepared)
        row_id = self.conn.execute(
            "SELECT id FROM telegram_performer_proposals WHERE video_id=%s",
            (prepared["comp_id"],)).fetchone()[0]
        with self.conn:
            legacy.triage_pending_legacy(
                self.conn, legacy.PERFORMER_SOURCE, dry_run=False, batch_id="prod-1")
        self.assertEqual(self.row("telegram_performer_proposals", row_id)[0], "deferred")
        history_before = len(self.history("telegram_performer_proposals", row_id))

        with self.conn:
            persist_prepared_video(self.conn, prepared)
        self.assertEqual(self.row("telegram_performer_proposals", row_id)[0], "deferred")
        self.assertEqual(len(self.history("telegram_performer_proposals", row_id)),
                         history_before, "unchanged sync does not reopen the row")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals WHERE video_id=%s",
            (prepared["comp_id"],)).fetchone()[0], 1)

        changed = {
            **prepared,
            "video": {
                **prepared["video"],
                "performer_proposals": [{
                    **prepared["video"]["performer_proposals"][0],
                    "matched_text": "New Name (caption)",
                }],
            },
        }
        with self.conn:
            persist_prepared_video(self.conn, changed)
        self.assertEqual(self.row("telegram_performer_proposals", row_id)[0], "pending")
        history = self.history("telegram_performer_proposals", row_id)
        self.assertIn("policy_reopened", [entry["action"] for entry in history])
        with self.conn:
            legacy.triage_pending_legacy(
                self.conn, legacy.PERFORMER_SOURCE, dry_run=False, batch_id="prod-2")
        self.assertEqual(self.row("telegram_performer_proposals", row_id)[0], "deferred")
        self.assertEqual(self.row("telegram_performer_proposals", row_id)[4], "prod-2")

    def test_performer_queue_defers_known_suggestions_and_keeps_unknown_and_manual_safe(self):
        self.performer()
        self.video("test:normal", performers=[])
        self.video("test:manual", performers=["Manual Name"])
        self.override("test:manual", performers=["Manual Name"])
        self.video("test:unknown", performers=[])
        self.video("test:has", performers=["Jane Doe"])
        normal = self.performer_proposal(video_id="test:normal")
        manual = self.performer_proposal(video_id="test:manual")
        unknown = self.performer_proposal(video_id="test:unknown", reason="mystery_reason")
        already = self.performer_proposal(video_id="test:has", candidate="Jane Doe")
        human = self.performer_proposal(video_id="test:normal", candidate="Other Name",
                                        reason="possible_typo", status="rejected")
        approved = self.performer_proposal(video_id="test:normal", candidate="Approved Name",
                                           reason="ambiguous_catalog_alias", status="approved")

        with self.conn:
            report = triage_old_suggestions(
                self.conn, dry_run=False, source="telegram_performer_proposals",
                batch_id="name-batch-1")
        self.assertEqual(report["archived"], 3)
        detail = report["sources"]["telegram_performer_proposals"]
        self.assertEqual(detail["skipped_unknown"], 1)
        self.assertEqual(self.row("telegram_performer_proposals", normal)[0], "deferred")
        self.assertEqual(self.row("telegram_performer_proposals", normal)[2], "optional_identity")
        self.assertEqual(self.row("telegram_performer_proposals", manual)[2],
                         "manual_cast_override")
        self.assertEqual(self.row("telegram_performer_proposals", already)[2], "already_in_cast")
        self.assertEqual(self.row("telegram_performer_proposals", unknown)[0], "pending")
        self.assertEqual(self.row("telegram_performer_proposals", human)[0], "rejected")
        self.assertEqual(self.row("telegram_performer_proposals", approved)[0], "approved")
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id='test:normal'").fetchone()[0]), [],
            "the policy never adds a performer")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_catalog").fetchone()[0], 1)
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT fields FROM video_metadata_overrides WHERE video_id='test:manual'"
        ).fetchone()[0]), {"performers": ["Manual Name"]})

    def test_same_sync_and_producer_changes_reopen_only_on_new_data(self):
        self.performer()
        self.video("test:v1", performers=[])
        with self.conn:
            first = store_metadata_review_proposal(
                self.conn, "test:v1", {"plot": "Suggested"}, source="fansdb:title",
                external_id="ext-1", source_url="", confidence=0.5)
            second = store_metadata_review_proposal(
                self.conn, "test:v1", {"plot": "Suggested"}, source="fansdb:title",
                external_id="ext-1", source_url="", confidence=0.5)
        self.assertTrue(first)
        self.assertFalse(second, "same sync keeps one metadata candidate")
        row_id = self.conn.execute(
            "SELECT id FROM metadata_review_proposals").fetchone()[0]
        with self.conn:
            triage_old_suggestions(self.conn, dry_run=False,
                                   source="metadata_review_proposals",
                                   batch_id="same-meta")
        self.assertEqual(self.row("metadata_review_proposals", row_id)[0], "deferred")

        with self.conn:
            row = self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, matched_text, source_field, reason)"
                " VALUES ('test:v1', 'Jane Doe', 'janedoe', 'Jane Doe', 'caption',"
                "         'uncatalogued_credit') RETURNING id").fetchone()
        name_id = int(row[0])
        with self.conn:
            legacy.triage_pending_legacy(
                self.conn, legacy.PERFORMER_SOURCE, dry_run=False,
                batch_id="same-name")
        self.assertEqual(self.row("telegram_performer_proposals", name_id)[0], "deferred")

        # The unchanged producer conflict leaves the deferred row and history alone.
        with self.conn:
            upsert_proposal(self.conn, kind="performer_name", source="title",
                            video_id="test:v1",
                            payload={"candidate": "Jane Doe", "normalized": "janedoe"},
                            claim={"normalized": "janedoe"})
        self.assertEqual(self.row("telegram_performer_proposals", name_id)[0], "deferred")
        self.assertEqual(len(self.history("telegram_performer_proposals", name_id)), 1)

        # Removing the manual override is a substantive data change: one reopen
        # evaluation, no new open row.
        self.video("test:manual", performers=["Manual Name"])
        self.override("test:manual", performers=["Manual Name"])
        manual_id = self.performer_proposal(video_id="test:manual")
        with self.conn:
            legacy.triage_pending_legacy(
                self.conn, legacy.PERFORMER_SOURCE, dry_run=False, batch_id="manual-batch")
        self.assertEqual(self.row("telegram_performer_proposals", manual_id)[2],
                         "manual_cast_override")
        with self.conn:
            self.conn.execute(
                "DELETE FROM video_metadata_overrides WHERE video_id='test:manual'")
        with self.conn:
            reopened = legacy.reopen_deferred_legacy(self.conn, actor="test")
        self.assertGreaterEqual(reopened["reopened"], 1)
        self.assertEqual(self.row("telegram_performer_proposals", manual_id)[0], "deferred")
        self.assertEqual(self.row("telegram_performer_proposals", manual_id)[2],
                         "optional_identity")
        history = self.history("telegram_performer_proposals", manual_id)
        self.assertIn("policy_reopened", [entry["action"] for entry in history])

        # A policy rule-version change opens one fresh evaluation, still as history.
        before_history = len(self.history("telegram_performer_proposals", name_id))
        with mock.patch.object(legacy, "LEGACY_RULE_VERSION", 2):
            with self.conn:
                revealed = legacy.reopen_deferred_legacy(self.conn, actor="test")
        self.assertGreaterEqual(revealed["reopened"], 1)
        self.assertEqual(len(self.history("telegram_performer_proposals", name_id)),
                         before_history + 1)
        self.assertEqual(self.row("telegram_performer_proposals", name_id)[0], "deferred")


class LegacyBatchAndDownstreamTest(LegacyFixture):
    def test_batch_limit_cursor_revert_and_human_conflict(self):
        self.video("test:v1")
        meta_ids = [self.metadata_proposal(video_id="test:v1", external_id=f"ext-{i}")
                    for i in range(2)]
        self.performer()
        name_ids = [self.performer_proposal(video_id="test:v1", candidate=f"Name {i}")
                    for i in range(2)]
        human_rejected = self.performer_proposal(video_id="test:v1", candidate="Rejected Name",
                                                 status="rejected")

        with self.conn:
            preview = triage_old_suggestions(
                self.conn, dry_run=True, limit=1, source="metadata_review_proposals",
                batch_id="legacy-multi-1")
        self.assertEqual(preview["archived"], 1)
        self.assertEqual(self.row("metadata_review_proposals", meta_ids[0])[0], "pending")
        cursor = preview["sources"]["metadata_review_proposals"]["next_after"]
        with self.conn:
            first = triage_old_suggestions(
                self.conn, dry_run=False, limit=1, source="metadata_review_proposals",
                batch_id="legacy-multi-1")
            second = triage_old_suggestions(
                self.conn, dry_run=False, limit=1, source="metadata_review_proposals",
                after=cursor, batch_id="legacy-multi-1")
            names = triage_old_suggestions(
                self.conn, dry_run=False, limit=10, source="telegram_performer_proposals",
                batch_id="legacy-multi-1")
        self.assertEqual((first["archived"], second["archived"], names["archived"]), (1, 1, 2))
        for row_id in meta_ids:
            self.assertEqual(self.row("metadata_review_proposals", row_id)[0], "deferred")
        for row_id in name_ids:
            self.assertEqual(self.row("telegram_performer_proposals", row_id)[0], "deferred")
        self.assertEqual(self.row("telegram_performer_proposals", human_rejected)[0], "rejected")

        # Simulate a later human decision on one deferred row: revert must report it
        # as a conflict and never overwrite it.
        with self.conn:
            self.conn.execute(
                "UPDATE telegram_performer_proposals SET status='rejected' WHERE id=%s",
                (name_ids[0],))
        with self.conn:
            preview_revert = revert_archived_batch(
                self.conn, "legacy-multi-1", dry_run=True)
            self.assertGreaterEqual(preview_revert["restored"]["metadata_review_proposals"], 2)
            reverted = revert_archived_batch(
                self.conn, "legacy-multi-1", dry_run=False)
        self.assertGreaterEqual(reverted["restored"]["metadata_review_proposals"], 2)
        self.assertGreaterEqual(reverted["restored"]["telegram_performer_proposals"], 1)
        self.assertTrue(any(item["proposal_id"] == name_ids[0]
                            for item in reverted["conflicts"]))
        self.assertEqual(self.row("telegram_performer_proposals", name_ids[0])[0], "rejected")
        for row_id in meta_ids:
            self.assertEqual(self.row("metadata_review_proposals", row_id)[0], "pending")
            self.assertIn("policy_reverted",
                          [entry["action"] for entry in self.history(
                              "metadata_review_proposals", row_id)])
        for row_id in name_ids[1:]:
            self.assertEqual(self.row("telegram_performer_proposals", row_id)[0], "pending")
            self.assertIsNone(self.row("telegram_performer_proposals", row_id)[4])

    def test_two_workers_defer_each_legacy_row_once_and_failure_is_retryable(self):
        self.video("test:v1")
        self.performer()
        for i in range(8):
            self.metadata_proposal(video_id="test:v1", external_id=f"worker-{i}")
            self.performer_proposal(video_id="test:v1", candidate=f"Worker Name {i}")
        reports = []
        errors = []

        def worker(name):
            from common import db
            conn = db.connect(self.db_url)
            try:
                with conn:
                    reports.append(triage_old_suggestions(
                        conn, dry_run=False, limit=20, source="all",
                        batch_id=name))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(f"worker-{i}",))
                   for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(errors, errors)
        deferred_meta = self.conn.execute(
            "SELECT count(*) FROM metadata_review_proposals WHERE status='deferred'"
        ).fetchone()[0]
        deferred_name = self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals WHERE status='deferred'"
        ).fetchone()[0]
        self.assertEqual((deferred_meta, deferred_name), (8, 8))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM metadata_review_proposals WHERE jsonb_array_length("
            "policy_history) = 1").fetchone()[0], 8)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals WHERE jsonb_array_length("
            "policy_history) = 1").fetchone()[0], 8)

        self.video("test:retry")
        retry_id = self.performer_proposal(video_id="test:retry", candidate="Retry Name")
        with mock.patch.object(legacy, "_defer_pending_row",
                               side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                with self.conn:
                    triage_old_suggestions(
                        self.conn, dry_run=False,
                        source="telegram_performer_proposals",
                        batch_id="failure-batch")
        self.conn.rollback()
        self.assertEqual(self.row("telegram_performer_proposals", retry_id)[0], "pending")
        with self.conn:
            retried = triage_old_suggestions(
                self.conn, dry_run=False, source="telegram_performer_proposals",
                batch_id="failure-batch")
        self.assertGreaterEqual(retried["archived"], 1)
        self.assertEqual(self.row("telegram_performer_proposals", retry_id)[0], "deferred")

    def test_deferred_history_backfills_as_policy_skipped_and_keeps_downstream_safe(self):
        self.video("test:v1")
        self.metadata_proposal(video_id="test:v1",
                               changes={"performers": ["Jane Doe"]})
        self.performer_proposal(video_id="test:v1")
        with self.conn:
            triage_old_suggestions(self.conn, dry_run=False,
                                   source="metadata_review_proposals",
                                   batch_id="downstream-meta")
            triage_old_suggestions(self.conn, dry_run=False,
                                   source="telegram_performer_proposals",
                                   batch_id="downstream-name")
        with self.conn:
            counts = [backfill(self.conn, kind)
                      for kind in ("performer_name", "metadata")]
        self.assertEqual([item["inserted"] for item in counts], [1, 1])
        rows = list_proposals(self.conn, status="skipped")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertTrue(str(row["decided_by"]).startswith("policy:legacy:"))
        self.assertFalse(face_cast_auto._has_rejected_claim(
            self.conn, "test:v1", "perf-1", {normalize_name("Jane Doe")}),
            "a policy deferral is not a human rejection veto")
        self.assertEqual(face_cast_auto._check_metadata_reviews(
            self.conn, "test:v1", {normalize_name("Jane Doe")}), (None, False),
            "a deferred metadata suggestion is not accepted consent")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM performer_catalog").fetchone()[0], 0)

    def test_sync_catalog_automation_runs_corrections_and_legacy_policy(self):
        from sync import sync as sync_core

        self.video("test:v1", performers=["Robby Long"])
        self.performer("perf-1", "Robert Long")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved)"
                " VALUES ('perf-1', 'Robby Long', 'robbylong', 'reviewed', TRUE)")
            self.conn.execute(
                "INSERT INTO telegram_performer_proposals"
                " (video_id, candidate, normalized, matched_text, source_field, reason)"
                " VALUES ('test:v1', 'New Performer', 'newperformer', 'New Performer',"
                "         'caption', 'uncatalogued_credit')")
            self.metadata_proposal(video_id="test:v1", changes={"plot": "New"})
        report = sync_core.run_catalog_automation(self.conn, limit=50)
        self.assertEqual(report["cast_corrections"]["videos_changed"], 1)
        self.assertEqual(report["legacy_policy"]["deferred"], 2)
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id='test:v1'").fetchone()[0]),
            ["Robert Long"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM metadata_review_proposals WHERE status='deferred'"
        ).fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM telegram_performer_proposals WHERE status='deferred'"
        ).fetchone()[0], 1)

    def test_manual_override_duplicate_and_unknown_are_not_rejected_by_policy(self):
        self.video("test:v1")
        accepted_id = self.metadata_proposal(video_id="test:v1", external_id="accepted")
        rejected_id = self.metadata_proposal(video_id="test:v1", external_id="rejected")
        with self.conn:
            self.conn.execute(
                "UPDATE metadata_review_proposals SET status='accepted' WHERE id=%s",
                (accepted_id,))
            self.conn.execute(
                "UPDATE metadata_review_proposals SET status='rejected' WHERE id=%s",
                (rejected_id,))
        with self.conn:
            triage_old_suggestions(self.conn, dry_run=False,
                                   source="metadata_review_proposals",
                                   batch_id="human-untouched")
        self.assertEqual(self.row("metadata_review_proposals", accepted_id)[0], "accepted")
        self.assertEqual(self.row("metadata_review_proposals", rejected_id)[0], "rejected")
        self.assertEqual(self.row("metadata_review_proposals", accepted_id)[4], None)
        self.assertEqual(self.row("metadata_review_proposals", rejected_id)[4], None)


class EmergencyStopTest(LegacyFixture):
    def _rule_snapshot(self):
        return self.conn.execute(
            "SELECT rule_id, enabled, rule_version FROM automation_rules"
            " ORDER BY rule_id").fetchall()

    def test_stop_blocks_every_automatic_path_and_resume_preserves_disabled_rules(self):
        self.video("test:v1", performers=["Robby Long"])
        self.performer("perf-1", "Robert Long")
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog_aliases"
                " (performer_id, alias, normalized, origin, approved)"
                " VALUES ('perf-1', 'Robby Long', 'robbylong', 'reviewed', TRUE)")
            automation.ensure_rules(self.conn)
            automation.set_rule_enabled(self.conn, "review.identity_assignment", False)
            automation.set_rule_enabled(self.conn, "auto_apply.canonical_credit_spelling", True)
            self.conn.execute(
                "INSERT INTO system_schedules (id, name, cron_expression, enabled, revision)"
                " VALUES ('library-sync', 'Library sync', '0 * * * *', TRUE, 1)"
                " ON CONFLICT (id) DO UPDATE SET enabled=TRUE, revision=1")
            self.conn.execute(
                "INSERT INTO system_schedules (id, name, cron_expression, enabled, revision)"
                " VALUES ('catalog-automation', 'Catalog automation', '*/30 * * * *',"
                "         TRUE, 4) ON CONFLICT (id) DO UPDATE SET enabled=TRUE, revision=4")
            self.conn.execute(
                "INSERT INTO system_schedule_stages (schedule_id, id, enabled, last_result)"
                " VALUES ('library-sync', 'catalog-automation', TRUE, 'running')"
                " ON CONFLICT (schedule_id, id) DO UPDATE SET enabled=TRUE,"
                " last_result='running'")
            proposal_id = upsert_proposal(
                self.conn, kind="cast", source="phash", video_id="test:v1",
                performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                claim={"performer": "Jane Doe"})["proposal_id"]
            self.conn.commit()
        rules_before = self._rule_snapshot()
        schedule_before = self.conn.execute(
            "SELECT enabled, revision FROM system_schedules"
            " WHERE id='catalog-automation'").fetchone()
        stage_before = self.conn.execute(
            "SELECT enabled FROM system_schedule_stages"
            " WHERE schedule_id='library-sync' AND id='catalog-automation'").fetchone()

        with self.conn:
            state = control.set_stop_state(
                self.conn, True, actor="owner", reason="maintenance")
        self.assertTrue(state["stopped"])
        self.assertEqual(state["actor"], "owner")
        with self.conn:
            self.conn.execute("UPDATE video_proposals SET status='pending'"
                              " WHERE proposal_id=%s", (proposal_id,))
            self.conn.commit()

        self.assertEqual(
            automation_schedule.resolve_mode(
                self.conn, global_enabled=True, independent_flag=True).reason,
            automation_schedule.REASON_STOP_OVERRIDE)
        report = automation.run_with_advisory_lock(self.conn)
        self.assertTrue(report["stopped"])
        self.assertEqual(report["considered"], 0)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM video_proposals WHERE proposal_id=%s",
            (proposal_id,)).fetchone()[0], "pending")
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id='test:v1'").fetchone()[0]),
            ["Robby Long"], "automatic correction did not run while stopped")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM automation_decisions").fetchone()[0], 0)
        from common.cast_corrections import correct_confirmed_cast_spellings

        self.assertEqual(correct_confirmed_cast_spellings(
            self.conn, dry_run=False).get("skipped"), "automation_stopped")
        self.assertTrue(legacy.run_legacy_policy(self.conn, dry_run=False)["stopped"])
        status = control.status_summary(self.conn)
        self.assertTrue(status["effective_stopped"])
        self.assertEqual(status["in_flight"]["stage_state"], "running")
        self.assertEqual(status["in_flight"]["active"], 1)
        self.assertTrue(control.verify_stopped(self.conn)[0])
        stopped_mode = automation_schedule.resolve_mode(
            self.conn, global_enabled=True, independent_flag=True)
        self.assertTrue(stopped_mode.off)
        self.assertFalse(stopped_mode.library_sync)
        from sync import runner, sync as sync_core, sync_orchestration, sync_settings

        self.assertFalse(runner._automation_slot_is_ours(stopped_mode))
        with mock.patch.object(runner, "DB_URL", self.db_url), \
             mock.patch.object(sync_settings, "CATALOG_AUTOMATION_ENABLED", True), \
             mock.patch.object(automation, "run_with_advisory_lock") as run_mock:
            self.assertEqual(runner._run_independent_catalog_automation(),
                             (True, False, None))
            run_mock.assert_not_called()
        with mock.patch.object(sync_core, "CATALOG_AUTOMATION_ENABLED", True), \
             mock.patch.object(sync_core, "run_catalog_automation") as sync_mock:
            sync_orchestration._run_catalog_automation(
                SimpleNamespace(conn=self.conn))
            sync_mock.assert_not_called()

        with self.conn:
            resumed = control.set_stop_state(self.conn, False, actor="owner",
                                             reason="done")
        self.assertFalse(resumed["stopped"])
        mode = automation_schedule.resolve_mode(
            self.conn, global_enabled=True, independent_flag=True)
        self.assertTrue(mode.independent)
        self.assertEqual(self._rule_snapshot(), rules_before,
                         "resume keeps exactly the rules disabled before the stop")
        self.assertEqual(self.conn.execute(
            "SELECT enabled, revision FROM system_schedules"
            " WHERE id='catalog-automation'").fetchone(), schedule_before)
        self.assertEqual(self.conn.execute(
            "SELECT enabled FROM system_schedule_stages"
            " WHERE schedule_id='library-sync' AND id='catalog-automation'").fetchone(),
            stage_before)

        report = automation.run_with_advisory_lock(self.conn)
        self.assertFalse(report["stopped"])
        self.assertEqual(report["cast_corrections"]["videos_changed"], 1)
        self.assertEqual(json.loads(self.conn.execute(
            "SELECT performers FROM videos WHERE id='test:v1'").fetchone()[0]),
            ["Robert Long"])
        self.assertEqual(self.conn.execute(
            "SELECT status FROM video_proposals WHERE proposal_id=%s", (proposal_id,)
        ).fetchone()[0], "skipped", "the previously disabled rule remains disabled")

    def test_stop_read_failure_fails_closed_for_schedule_resolution(self):
        class BrokenMetaConn:
            def execute(self, sql, params=None):
                if "FROM meta" in str(sql):
                    raise RuntimeError("meta unreadable")
                if "FROM system_schedules" in str(sql):
                    return mock.Mock(fetchone=lambda: (True, 4))
                if "FROM system_schedule_stages" in str(sql):
                    return mock.Mock(fetchall=lambda: [])
                return mock.Mock(fetchone=lambda: None, fetchall=lambda: [])

        mode = automation_schedule.resolve_mode(
            BrokenMetaConn(), global_enabled=True, independent_flag=True)
        self.assertEqual(mode.mode, automation_schedule.MODE_OFF)
        self.assertEqual(mode.reason, automation_schedule.REASON_STOP_UNREADABLE)

    def test_stop_during_a_running_pass_prevents_later_writes(self):
        self.performer()
        for index in range(2):
            self.video(f"test:run{index}", performers=[])
            with self.conn:
                upsert_proposal(
                    self.conn, kind="cast", source="phash", video_id=f"test:run{index}",
                    performer_id="perf-1", payload={"performer_name": "Jane Doe"},
                    evidence={"score": 0.5}, claim={"performer": "Jane Doe"})
        original = automation._process_claim_record
        calls = []

        def process_and_stop(conn, record, report, **kwargs):
            calls.append(record["proposal_id"])
            original(conn, record, report, **kwargs)
            other = db.connect(self.db_url)
            try:
                with other:
                    control.set_stop_state(other, True, actor="test", reason="mid-pass")
            finally:
                other.close()

        with mock.patch.object(automation, "_process_claim_record",
                               side_effect=process_and_stop):
            with self.conn:
                report = automation.run(self.conn, limit=10)
        self.assertTrue(report["stopped"])
        self.assertEqual(len(calls), 1)
        statuses = [self.conn.execute(
            "SELECT status FROM video_proposals WHERE video_id=%s", (f"test:run{i}",)
        ).fetchone()[0] for i in range(2)]
        self.assertEqual(statuses, ["skipped", "pending"])


if __name__ == "__main__":
    unittest.main()
