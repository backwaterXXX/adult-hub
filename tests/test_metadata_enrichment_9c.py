"""Etap 9C: matched-gap diagnostics and attempts-retention boundaries (real PG).

Reproduces the 9B/9D production anomalies on synthetic data:
- Group A (legacy negative cache: date without a full identifier pair) must not
  count as matched and must not appear in the reason totals.
- Group B (pair without a date, merge bug) counts as matched with a separately
  reported missing date.
- Attempt rows from media-inspection sources (phash/codec/oshash/artwork) must
  not produce ``mapping_error``/``missing_at_provider``/``lookup_error``.
- Every matched film with a gap contributes exactly one reason; sums are closed.
- Missing attempt history (pruned or never written by an older path) is not
  positive proof that no lookup ran, so ``not_fetched_yet`` stays reserved at 0.
- ``scene_identify`` skipped markers are ordered by timestamp against the latest
  identifying attempt; ties and incomparable dates prefer concrete attempts.

Run ONLY on a disposable PostgreSQL database::

    PYTHONPATH=".:tests" ADULT_HUB_REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=... \
        python -m unittest -v tests.test_metadata_enrichment_9c
"""

from __future__ import annotations

import unittest

from psycopg.types.json import Jsonb

from common import metadata_enrichment as me
from tests.pg_helper import PgTestCase


class _GapSeedMixin:
    def _seed_video(self, vid: str, *, source: str | None, ext: str | None,
                    matched_days_ago: int | None, plot: str = "",
                    performers: list | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, plot, studio, categories, performers, "
                "tags, thumbnail, duration, scene_match_source, scene_match_external_id, scene_matched_at) "
                "VALUES (%s, 'telegram', 'T', %s, 'S', '[]'::jsonb, %s::jsonb, '[]'::jsonb, "
                "'https://cdn.example/t.jpg', 1800, %s, %s, "
                "CASE WHEN %s::int IS NULL THEN NULL ELSE CURRENT_TIMESTAMP - make_interval(days => %s::int) END)",
                (vid, plot, Jsonb(performers if performers is not None else []), source, ext,
                 matched_days_ago, matched_days_ago),
            )

    def _attempt(self, vid: str, source: str, outcome: str, *, days_ago: int = 1,
                 next_days: int = 30, error_code: str = "") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO external_metadata_attempts (entity_type, entity_key, source, outcome, "
                "attempt_count, error_streak, last_attempt_at, next_attempt_at, last_error_code, "
                "last_error_detail, updated_at) "
                "VALUES ('video', %s, %s, %s, 1, %s, CURRENT_TIMESTAMP - make_interval(days => %s), "
                "CURRENT_TIMESTAMP + make_interval(days => %s), %s, '', "
                "CURRENT_TIMESTAMP - make_interval(days => %s))",
                (vid, source, outcome, int(outcome == "error"), days_ago, next_days,
                 error_code, days_ago),
            )

    def _ledger(self, vid: str, *, outcome: str, reason: str | None,
                days_ago: int) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO processing_state (video_id, stage, input_version, algorithm_version, "
                "outcome, reason, attempt_count, error_streak, last_attempt_at, next_attempt_at, updated_at) "
                "VALUES (%s, 'scene_identify', 'iv-1', 'v1', %s, %s, 1, 0, "
                "CURRENT_TIMESTAMP - make_interval(days => %s), NULL, "
                "CURRENT_TIMESTAMP - make_interval(days => %s))",
                (vid, outcome, reason, days_ago, days_ago),
            )


class MatchedGapDiagnostics9cTest(_GapSeedMixin, PgTestCase):
    def setUp(self):
        super().setUp()
        self._seed_catalog()

    def _seed_catalog(self) -> None:
        # Group A: legacy negative cache (date only) / partial identifier.
        self._seed_video("gA-legacy", source=None, ext=None, matched_days_ago=0)
        self._seed_video("gA-partial", source="stashdb:oshash", ext=None, matched_days_ago=None)
        # Group B: full pair, missing date (merge-copy bug from raport 9D).
        self._seed_video("gB-nodate", source="stashdb:oshash", ext="s-b", matched_days_ago=None)
        # Real matches with gaps and distinct evidence shapes.
        self._seed_video("plot-nomatch", source="stashdb:oshash", ext="s-1", matched_days_ago=5,
                         performers=["Jane Doe"])
        self._attempt("plot-nomatch", "telegram_fingerprint", "no_match")
        self._seed_video("perf-phash-err", source="stashdb:oshash", ext="s-2", matched_days_ago=0,
                         plot="P", performers=[])
        self._attempt("perf-phash-err", "telegram_phash_gen", "error", error_code="RuntimeError", next_days=1)
        self._seed_video("both-stale", source="theporndb:phash", ext="s-3", matched_days_ago=100)
        self._seed_video("found-gap", source="stashdb:phash", ext="s-4", matched_days_ago=10,
                         performers=["Jane Doe"])
        self._attempt("found-gap", "telegram_fingerprint", "found", days_ago=5, next_days=175)
        self._seed_video("tie-a", source="fansdb:oshash", ext="s-5", matched_days_ago=5,
                         performers=["Jane Doe"])
        # Complete match and override-protected complete match.
        self._seed_video("complete", source="stashdb:oshash", ext="s-6", matched_days_ago=0,
                         plot="P", performers=["Jane Doe"])
        self._seed_video("ovr-complete", source="theporndb:oshash", ext="s-7", matched_days_ago=0)
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_metadata_overrides (video_id, fields) VALUES ('ovr-complete', %s::jsonb)",
                (Jsonb({"plot": "Override plot", "performers": ["Overrider"]}),),
            )
        # Deterministic tie: identical attempt timestamps, different sources.
        with self.conn:
            self.conn.execute(
                "INSERT INTO external_metadata_attempts (entity_type, entity_key, source, outcome, "
                "attempt_count, error_streak, last_attempt_at, next_attempt_at, updated_at) "
                "VALUES ('video', 'tie-a', 'telegram_caption_title_exact_v1', 'no_match', 1, 0, "
                "CURRENT_TIMESTAMP - INTERVAL '2 days', CURRENT_TIMESTAMP + INTERVAL '28 days', "
                "CURRENT_TIMESTAMP - INTERVAL '2 days'), "
                "('video', 'tie-a', 'telegram_fingerprint', 'error', 1, 1, "
                "CURRENT_TIMESTAMP - INTERVAL '2 days', CURRENT_TIMESTAMP + INTERVAL '1 days', "
                "CURRENT_TIMESTAMP - INTERVAL '2 days')"
            )
        # Skipped during sync marker (pair, both fields missing).
        self._seed_video("skipped-1", source="stashdb:title_exact", ext="s-8", matched_days_ago=0)
        with self.conn:
            self.conn.execute(
                "INSERT INTO processing_state (video_id, stage, input_version, algorithm_version, outcome, reason) "
                "VALUES ('skipped-1', 'scene_identify', 'iv-1', 'v1', 'skipped', 'skipped for budget')"
            )

    def test_group_a_excluded_and_health_counts_reported(self):
        report = me.compute_gap_report(self.conn, scan_limit=5)
        health = report["global_counts"]["match_identifier_health"]
        self.assertEqual(health["date_only_legacy"], 1)   # gA-legacy
        self.assertEqual(health["partial_identifiers"], 1)  # gA-partial
        self.assertEqual(health["matched_missing_date"], 1)  # gB-nodate
        # Nine pair matches: gB + five evidence-shape videos + complete + ovr-complete + skipped-1.
        self.assertEqual(report["global_counts"]["matched_videos"], 9)
        self.assertEqual(report["global_counts"]["total_videos"], 11)
        self.assertEqual(report["global_counts"]["unrecognized_videos"], 2)  # the two Group A rows

    def test_reason_totals_are_disjoint_and_complete(self):
        diag = me._classify_matched_gap_reasons(self.conn)
        reasons = diag["reasons"]
        split = diag["gap_split"]
        by_gap = diag["reasons_by_gap"]
        # 9B false positives must be gone; no stored evidence may claim mapping errors.
        self.assertEqual(reasons["mapping_error"], 0)
        self.assertEqual(reasons["lookup_error"], 0)
        self.assertEqual(split, {"plot_only": 3, "perf_only": 1, "both": 3, "total": 7})
        self.assertEqual(sum(reasons.values()), split["total"])
        for cls in ("plot_only", "perf_only", "both"):
            self.assertEqual(sum(by_gap[cls].values()), split[cls])
        self.assertEqual(
            {key: sum(by_gap[cls][key] for cls in by_gap) for key in reasons}, reasons)
        self.assertEqual(reasons["missing_at_provider"], 2)   # plot-nomatch + tie-a
        # Missing attempt history is not proof of no lookup: perf-phash-err has
        # only a filtered media-inspection attempt, so it joins unknown rather
        # than the reserved not_fetched_yet bucket.
        self.assertEqual(reasons["not_fetched_yet"], 0)
        self.assertEqual(reasons["unknown"], 4)  # gB-nodate, both-stale, found-gap, perf-phash-err
        self.assertEqual(reasons["skipped_during_sync"], 1)

    def test_media_inspection_errors_are_not_provider_or_mapping_evidence(self):
        # perf-phash-err: the only attempt is telegram_phash_gen -> it must not
        # produce missing_at_provider (9B: 99.4% of complete films hit it) nor
        # mapping_error; with no identifying attempt the history is simply
        # unknown (absence is not positive proof that no lookup ran).
        diag = me._classify_matched_gap_reasons(self.conn)
        perf = diag["reasons_by_gap"]["perf_only"]
        self.assertEqual(perf["not_fetched_yet"], 0)
        self.assertEqual(perf["unknown"], 1)
        self.assertEqual(sum(perf.values()), 1)

    def test_found_attempt_does_not_prove_missing_field_at_provider(self):
        diag = me._classify_matched_gap_reasons(self.conn)
        self.assertEqual(diag["reasons_by_gap"]["plot_only"]["unknown"], 1)  # found-gap
        self.assertNotEqual(diag["reasons_by_gap"]["plot_only"]["missing_at_provider"], 3)

    def test_tie_resolution_and_pre_match_attempts_are_deterministic(self):
        # Same last_attempt_at: ORDER BY source ASC wins -> caption no_match
        # outranks the fingerprint error for 'tie-a'.
        diag = me._classify_matched_gap_reasons(self.conn)
        self.assertEqual(diag["reasons_by_gap"]["plot_only"]["missing_at_provider"], 2)
        self.assertEqual(diag["reasons_by_gap"]["plot_only"]["lookup_error"], 0)
        # Repeat: the classification is stable across calls (no row-order lottery).
        again = me._classify_matched_gap_reasons(self.conn)
        self.assertEqual(again["reasons"], diag["reasons"])

        # Attempts that pre-date the current match are ignored entirely.
        self._seed_video("fresh-match", source="stashdb:phash", ext="s-9", matched_days_ago=1,
                         performers=["Jane Doe"])
        self._attempt("fresh-match", "telegram_fingerprint", "error", days_ago=40, next_days=1)
        diag2 = me._classify_matched_gap_reasons(self.conn)
        self.assertEqual(diag2["reasons"]["lookup_error"], 0)
        self.assertEqual(diag2["reasons_by_gap"]["plot_only"]["not_fetched_yet"], 0)
        # fresh-match has no attempt since the match; that still cannot prove
        # no lookup happened, so it joins plot_only unknown (found-gap + fresh-match).
        self.assertEqual(diag2["reasons_by_gap"]["plot_only"]["unknown"], 2)

    def test_gap_report_contract_is_backward_compatible(self):
        report = me.compute_gap_report(self.conn, scan_limit=5)
        for key in ("total_videos", "matched_videos", "unrecognized_videos", "missing",
                    "missing_matched_only", "videos_with_manual_overrides",
                    "junk_studio_matches_channel", "pending_review_proposals"):
            self.assertIn(key, report["global_counts"])
        for key in ("missing_at_provider", "not_fetched_yet", "mapping_error",
                    "skipped_during_sync", "unknown", "lookup_error"):
            self.assertIsInstance(report["matched_gap_reasons"].get(key), int)
        self.assertEqual(report["matched_gap_reasons"]["not_fetched_yet"], 0)
        self.assertIn("matched_gap_breakdown", report)
        split = report["global_counts"]["matched_gap_split"]
        self.assertEqual(split["complete"], 2)  # complete + ovr-complete
        self.assertEqual(split["plot_only"] + split["perf_only"] + split["both"] + split["complete"],
                         report["global_counts"]["matched_videos"])
        self.assertEqual(report["global_counts"]["videos_with_manual_overrides"], 1)
        self.assertEqual(sum(report["matched_gap_reasons"].values()),
                         split["plot_only"] + split["perf_only"] + split["both"])

    def test_top_unrecognized_groups_exclude_legacy_cohort(self):
        # gA-legacy/gA-partial have scene_matched_at or partial ids but are not
        # matched; they must not inflate channel groups that still wait for a
        # first identification pass (gA rows have provider='telegram', no source
        # rows seeded here).
        report = me.compute_gap_report(self.conn, scan_limit=5)
        groups = report["top_unrecognized_groups"]
        # gA-legacy (date marker, negative cache) is excluded; gA-partial (no
        # date, half identifier) is genuinely unrecognized. Both share one group
        # label, so count==1 proves the legacy row did not leak in.
        self.assertEqual(sum(g["count"] for g in groups), 1)


class AttemptsRetention9cTest(PgTestCase):
    """external_metadata_attempts must outlive its own refresh schedule (9C-4)."""

    def _attempt_row(self, key: str, outcome: str, *, updated_days_ago: int,
                     next_days_from_now: int, source: str = "telegram_fingerprint") -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO external_metadata_attempts (entity_type, entity_key, source, outcome, "
                "attempt_count, error_streak, last_attempt_at, next_attempt_at, last_error_code, "
                "last_error_detail, updated_at) "
                "VALUES ('video', %s, %s, %s, 1, 0, CURRENT_TIMESTAMP - make_interval(days => %s), "
                "CURRENT_TIMESTAMP + make_interval(days => %s), '', '', "
                "CURRENT_TIMESTAMP - make_interval(days => %s))",
                (key, source, outcome, updated_days_ago, next_days_from_now, updated_days_ago),
            )

    def test_future_refresh_state_survives_and_overdue_rows_are_pruned(self):
        from common.history_retention import prune_history
        self._attempt_row("keep-nomatch-30d", "no_match", updated_days_ago=40, next_days_from_now=30)
        self._attempt_row("keep-found-180d", "found", updated_days_ago=200, next_days_from_now=100)
        self._attempt_row("prune-overdue", "no_match", updated_days_ago=40, next_days_from_now=-20)
        self._attempt_row("floor-10d", "found", updated_days_ago=5, next_days_from_now=-100)
        self.conn.execute(
            "INSERT INTO admin_action_events (method, route, status_code, outcome, created_at) "
            "VALUES ('POST','/admin/api/v2/x',200,'completed', CURRENT_TIMESTAMP - INTERVAL '40 days')")
        self.conn.commit()

        counts = prune_history(self.conn)

        surviving = {r[0] for r in self.conn.execute(
            "SELECT entity_key FROM external_metadata_attempts").fetchall()}
        self.assertIn("keep-nomatch-30d", surviving, "30-day no_match refresh state must survive")
        self.assertIn("keep-found-180d", surviving, "180-day found refresh state must survive")
        self.assertNotIn("prune-overdue", surviving, "rows overdue past the grace window are removed")
        self.assertIn("floor-10d", surviving, "the previous 10-day minimum retention floor must hold")
        self.assertEqual(counts["external_metadata_attempts"], 1)
        # Unrelated tables keep their own untouched 10-day rule.
        self.assertEqual(counts["admin_action_events"], 1)

    def test_prune_sql_keeps_batching_and_skip_locked(self):
        import inspect
        import common.history_retention as hr
        source = inspect.getsource(hr.prune_history)
        block = source.split('"external_metadata_attempts"')[1].split('"video_availability_checks"')[0]
        self.assertIn("FOR UPDATE SKIP LOCKED", block)
        self.assertIn("LIMIT %s", block)
        self.assertIn("updated_at < now() - interval '10 days'", block)
        self.assertIn("next_attempt_at < now() - interval '10 days'", block)



class ReviewFixes9cTest(_GapSeedMixin, PgTestCase):
    """P3-1 and INFO-1 regressions from the independent 9C review."""

    def test_pruned_error_evidence_becomes_unknown_not_not_fetched_yet(self):
        from common.history_retention import prune_history
        # Match 25d ago, error 20d ago, next attempt 7d after the error
        # (13d ago) -> overdue more than 10d, so prune_history removes the row.
        self._seed_video("pruned-error", source="stashdb:oshash", ext="p-1",
                         matched_days_ago=25, performers=["Jane Doe"])
        self._attempt("pruned-error", "telegram_fingerprint", "error", days_ago=20,
                      next_days=-13, error_code="RuntimeError")
        before = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(before["lookup_error"], 1)
        self.assertEqual(before["unknown"], 0)
        self.assertEqual(before["not_fetched_yet"], 0)

        counts = prune_history(self.conn)
        self.assertEqual(counts["external_metadata_attempts"], 1)
        remaining = self.conn.execute(
            "SELECT count(*) FROM external_metadata_attempts WHERE entity_key = 'pruned-error'"
        ).fetchone()[0]
        self.assertEqual(remaining, 0)

        after = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(after["lookup_error"], 0)
        self.assertEqual(after["unknown"], 1)
        self.assertEqual(after["not_fetched_yet"], 0)

    def test_missing_attempt_history_is_never_positive_evidence(self):
        # Fresh match (1d), old match (100d), pair without a date, and a fresh
        # match whose only attempt is a filtered phash failure: none of these
        # can prove that no lookup ran, so all are unknown with not_fetched_yet=0.
        self._seed_video("fresh", source="stashdb:oshash", ext="h-1",
                         matched_days_ago=1, performers=["Jane Doe"])
        self._seed_video("old", source="stashdb:oshash", ext="h-2",
                         matched_days_ago=100, performers=["Jane Doe"])
        self._seed_video("nodate", source="stashdb:oshash", ext="h-3",
                         matched_days_ago=None, performers=["Jane Doe"])
        self._seed_video("fresh-phash", source="stashdb:oshash", ext="h-4",
                         matched_days_ago=1)
        self._attempt("fresh-phash", "telegram_phash_gen", "error", days_ago=0,
                      next_days=1, error_code="RuntimeError")

        diag = me._classify_matched_gap_reasons(self.conn)
        self.assertEqual(diag["reasons"]["not_fetched_yet"], 0)
        self.assertEqual(diag["reasons"]["unknown"], 4)
        self.assertEqual(diag["reasons"]["lookup_error"], 0)
        self.assertEqual(diag["reasons"]["missing_at_provider"], 0)
        self.assertEqual(diag["reasons"]["skipped_during_sync"], 0)

    def test_error_row_survives_while_next_attempt_is_within_grace(self):
        from common.history_retention import prune_history
        # updated 12d ago (past the 10d floor) but next_attempt only 5d overdue
        # (inside the 10d grace), so the row is kept and stays lookup_error.
        self._seed_video("grace-error", source="stashdb:oshash", ext="g-1",
                         matched_days_ago=25, performers=["Jane Doe"])
        self._attempt("grace-error", "telegram_fingerprint", "error", days_ago=12,
                      next_days=-5, error_code="RuntimeError")
        counts = prune_history(self.conn)
        self.assertEqual(counts["external_metadata_attempts"], 0)
        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["lookup_error"], 1)
        self.assertEqual(reasons["unknown"], 0)

    def test_old_skip_does_not_shadow_newer_concrete_attempts(self):
        for vid, outcome, extra in (
            ("old-skip-nomatch", "no_match", {}),
            ("old-skip-error", "error", {"error_code": "RuntimeError"}),
            ("old-skip-found", "found", {"next_days": 175}),
        ):
            self._seed_video(vid, source="stashdb:oshash", ext=f"o-{vid}",
                             matched_days_ago=20, performers=["Jane Doe"])
            self._ledger(vid, outcome="skipped", reason="skipped for budget", days_ago=10)
            self._attempt(vid, "telegram_fingerprint", outcome, days_ago=2, **extra)

        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["skipped_during_sync"], 0)
        self.assertEqual(reasons["missing_at_provider"], 1)
        self.assertEqual(reasons["lookup_error"], 1)
        self.assertEqual(reasons["unknown"], 1)
        self.assertEqual(reasons["not_fetched_yet"], 0)

    def test_newer_credible_skip_is_visible_in_both_attempt_orders(self):
        # Newer skipped marker wins whether the older attempt was no_match/error;
        # the marker is the structured outcome, so free-text reason is irrelevant.
        for vid, attempt_outcome, reason in (
            ("new-skip-nomatch", "no_match", "skipped for budget"),
            ("new-skip-error", "error", None),
            ("new-skip-other-text", "no_match", "deferred"),
        ):
            self._seed_video(vid, source="stashdb:oshash", ext=f"n-{vid}",
                             matched_days_ago=20, performers=["Jane Doe"])
            self._attempt(vid, "telegram_fingerprint", attempt_outcome, days_ago=10,
                          next_days=-5 if attempt_outcome == "error" else 20,
                          error_code="RuntimeError" if attempt_outcome == "error" else "")
            self._ledger(vid, outcome="skipped", reason=reason, days_ago=2)

        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["skipped_during_sync"], 3)
        self.assertEqual(reasons["missing_at_provider"], 0)
        self.assertEqual(reasons["lookup_error"], 0)

    def test_skip_tie_prefers_concrete_identification_result(self):
        self._seed_video("tie-skip-attempt", source="stashdb:oshash", ext="t-1",
                         matched_days_ago=20, performers=["Jane Doe"])
        # One transaction -> identical CURRENT_TIMESTAMP for ledger and attempt.
        with self.conn:
            self.conn.execute(
                "INSERT INTO processing_state (video_id, stage, input_version, algorithm_version, "
                "outcome, reason, attempt_count, error_streak, last_attempt_at, next_attempt_at, "
                "updated_at) VALUES ('tie-skip-attempt', 'scene_identify', 'iv-1', 'v1', "
                "'skipped', 'skipped for budget', 1, 0, CURRENT_TIMESTAMP - INTERVAL '2 days', "
                "NULL, CURRENT_TIMESTAMP - INTERVAL '2 days')"
            )
            self.conn.execute(
                "INSERT INTO external_metadata_attempts (entity_type, entity_key, source, "
                "outcome, attempt_count, error_streak, last_attempt_at, next_attempt_at, "
                "last_error_code, last_error_detail, updated_at) VALUES "
                "('video', 'tie-skip-attempt', 'telegram_fingerprint', 'no_match', 1, 0, "
                "CURRENT_TIMESTAMP - INTERVAL '2 days', CURRENT_TIMESTAMP + INTERVAL '28 days', "
                "'', '', CURRENT_TIMESTAMP - INTERVAL '2 days')"
            )
        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["missing_at_provider"], 1)
        self.assertEqual(reasons["skipped_during_sync"], 0)

    def test_skip_marker_before_match_is_ignored(self):
        # No attempt: pre-match skipped could not have produced the current match,
        # so it must not classify the film; absence of newer evidence is unknown.
        self._seed_video("prematch-skip", source="stashdb:oshash", ext="m-1",
                         matched_days_ago=5, performers=["Jane Doe"])
        self._ledger("prematch-skip", outcome="skipped", reason="skipped for budget",
                     days_ago=10)
        # With a newer attempt since the match, the ignored pre-match skip must
        # not shadow the concrete identification result either.
        self._seed_video("prematch-skip-attempt", source="stashdb:oshash", ext="m-2",
                         matched_days_ago=5, performers=["Jane Doe"])
        self._ledger("prematch-skip-attempt", outcome="skipped",
                     reason="skipped for budget", days_ago=10)
        self._attempt("prematch-skip-attempt", "telegram_fingerprint", "no_match",
                      days_ago=2)
        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["unknown"], 1)
        self.assertEqual(reasons["missing_at_provider"], 1)
        self.assertEqual(reasons["skipped_during_sync"], 0)
        self.assertEqual(reasons["not_fetched_yet"], 0)

    def test_dated_skip_markers_work_for_pairs_without_match_date(self):
        # Match date missing: neither event can be filtered as pre-match, so the
        # skip-vs-attempt timestamp order still decides.
        self._seed_video("nodate-skip-newer", source="stashdb:oshash", ext="d-1",
                         matched_days_ago=None, performers=["Jane Doe"])
        self._attempt("nodate-skip-newer", "telegram_fingerprint", "error", days_ago=10,
                      next_days=-5, error_code="RuntimeError")
        self._ledger("nodate-skip-newer", outcome="skipped", reason="budget", days_ago=2)

        self._seed_video("nodate-skip-older", source="stashdb:oshash", ext="d-2",
                         matched_days_ago=None, performers=["Jane Doe"])
        self._attempt("nodate-skip-older", "telegram_fingerprint", "no_match", days_ago=2)
        self._ledger("nodate-skip-older", outcome="skipped", reason="budget", days_ago=10)

        self._seed_video("nodate-skip-only", source="stashdb:oshash", ext="d-3",
                         matched_days_ago=None, performers=["Jane Doe"])
        self._ledger("nodate-skip-only", outcome="skipped", reason="budget", days_ago=2)

        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["skipped_during_sync"], 2)
        self.assertEqual(reasons["missing_at_provider"], 1)
        self.assertEqual(reasons["lookup_error"], 0)
        self.assertEqual(reasons["not_fetched_yet"], 0)

    def test_multiple_sources_keep_deterministic_latest_and_skip_order(self):
        # Skip 5d ago vs newer identifying error 2d ago; an even newer filtered
        # phash source must be ignored, so lookup_error wins deterministically.
        self._seed_video("multi", source="stashdb:oshash", ext="x-1",
                         matched_days_ago=20, performers=["Jane Doe"])
        self._attempt("multi", "telegram_fingerprint", "no_match", days_ago=10)
        self._attempt("multi", "telegram_caption_title_exact_v1", "error", days_ago=2,
                      next_days=-5, error_code="RuntimeError")
        self._attempt("multi", "telegram_phash_gen", "found", days_ago=1, next_days=175)
        self._ledger("multi", outcome="skipped", reason="skipped for budget", days_ago=5)
        first = me._classify_matched_gap_reasons(self.conn)["reasons"]
        second = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(first["lookup_error"], 1)
        self.assertEqual(first["missing_at_provider"], 0)
        self.assertEqual(first["skipped_during_sync"], 0)
        self.assertEqual(first, second)

    def test_irrelevant_phash_and_artwork_errors_are_not_identification_evidence(self):
        self._seed_video("irrelevant-phash", source="stashdb:oshash", ext="i-1",
                         matched_days_ago=2, plot="P")
        self._attempt("irrelevant-phash", "telegram_phash_gen", "error", days_ago=1,
                      next_days=1, error_code="RuntimeError")
        self._seed_video("irrelevant-artwork", source="stashdb:oshash", ext="i-2",
                         matched_days_ago=2, performers=["Jane Doe"])
        self._attempt("irrelevant-artwork", "telegram_linked_scene_artwork_by_id_v1",
                      "error", days_ago=1, next_days=1, error_code="RuntimeError")
        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["unknown"], 2)
        self.assertEqual(reasons["lookup_error"], 0)
        self.assertEqual(reasons["not_fetched_yet"], 0)

    def test_reason_text_false_positives_do_not_set_skipped_during_sync(self):
        # processing_state.reason is free text; only outcome='skipped' is authoritative.
        self._seed_video("reason-done-skipped-text", source="stashdb:oshash", ext="r-1",
                         matched_days_ago=20, performers=["Jane Doe"])
        self._attempt("reason-done-skipped-text", "telegram_fingerprint", "no_match",
                      days_ago=5)
        self._ledger("reason-done-skipped-text", outcome="done",
                     reason="skipped: budget", days_ago=2)

        self._seed_video("reason-done-not-skipped", source="stashdb:oshash", ext="r-2",
                         matched_days_ago=20, performers=["Jane Doe"])
        self._attempt("reason-done-not-skipped", "telegram_fingerprint", "error",
                      days_ago=5, next_days=-1, error_code="RuntimeError")
        self._ledger("reason-done-not-skipped", outcome="done",
                     reason="not_skipped", days_ago=2)

        self._seed_video("reason-skipped-other-text", source="stashdb:oshash", ext="r-3",
                         matched_days_ago=20, performers=["Jane Doe"])
        self._attempt("reason-skipped-other-text", "telegram_fingerprint", "no_match",
                      days_ago=5)
        self._ledger("reason-skipped-other-text", outcome="skipped",
                     reason="deferred", days_ago=2)

        reasons = me._classify_matched_gap_reasons(self.conn)["reasons"]
        self.assertEqual(reasons["missing_at_provider"], 1)
        self.assertEqual(reasons["lookup_error"], 1)
        self.assertEqual(reasons["skipped_during_sync"], 1)
        self.assertEqual(reasons["unknown"], 0)


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, params=None):
        return _FakeCursor(self._rows)


class IncomparableDates9cTest(unittest.TestCase):
    """Fake-connection unit test for timestamp ordering edge cases."""

    def test_incomparable_and_missing_dates_are_handled_conservatively(self):
        # Row shape matches the aggregate query:
        # id, gap_plot, gap_perf, matched_at, latest_outcome, latest_attempt_at,
        # ledger_outcome, ledger_attempt_at.
        rows = [
            ("skip-newer", True, False, 1000, "error", 2000, "skipped", 3000),
            ("skip-older", True, False, 1000, "no_match", 2000, "skipped", 1500),
            ("skip-tie", True, False, 1000, "error", 2000, "skipped", 2000),
            ("skip-before-match", True, False, 3000, None, None, "skipped", 2000),
            ("skip-missing-ledger-date", True, False, 3000, None, None, "skipped", None),
            ("skip-missing-match-date", True, False, None, "no_match", 3000, "skipped", 2000),
            ("skip-absent-match-date", True, False, None, None, None, "skipped", 2000),
            ("skip-match-unparseable", True, False, "bad", "no_match", 2000, "skipped", 3000),
            ("skip-attempt-unparseable", True, False, 1000, "error", None, "skipped", 3000),
            ("skip-ledger-unparseable", True, False, None, "error", 3000, "skipped", "bad"),
            ("no-attempt-fresh", True, False, 9999999999, None, None, None, None),
            ("found-no-skip", True, False, 1000, "found", 2000, None, None),
            ("no-match-ledger-done", True, False, 1000, "no_match", 2000, "done", 3000),
            ("skip-match-ledger-incomparable", True, False, 1000, "no_match", 2000,
             "skipped", "bad"),
        ]
        diag = me._classify_matched_gap_reasons(_FakeConn(rows))
        reasons = diag["reasons"]
        self.assertEqual(reasons["skipped_during_sync"], 2)
        self.assertEqual(reasons["missing_at_provider"], 5)
        self.assertEqual(reasons["lookup_error"], 3)
        self.assertEqual(reasons["unknown"], 4)
        self.assertEqual(reasons["not_fetched_yet"], 0)
        self.assertEqual(reasons["mapping_error"], 0)
        self.assertEqual(sum(reasons.values()), 14)
        self.assertEqual(diag["gap_split"], {
            "plot_only": 14, "perf_only": 0, "both": 0, "total": 14,
        })
        self.assertEqual(diag["reasons_by_gap"]["plot_only"], reasons)
        self.assertEqual(sum(diag["reasons_by_gap"]["perf_only"].values()), 0)
        self.assertEqual(sum(diag["reasons_by_gap"]["both"].values()), 0)
