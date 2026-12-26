"""ML run statistics aggregates: real schema, synthetic rows, no media.

The panel is only worth trusting if a missing number stays missing, so most of
these tests assert the difference between ``None`` (not measured) and ``0``
(measured as nothing), and that matcher levels never become cast writes.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from common import db
from common.ml_run_stats import (
    LEVELS,
    SCHEDULE_ID,
    ml_run_statistics,
    resolve_window,
)
from pg_helper import PgTestCase

# Rows are placed relative to the clock the panel is asked to read with, so the
# queue ages (measured against the database clock) stay meaningful too.
NOW = datetime.now(timezone.utc).replace(microsecond=0)
MB = 1024 * 1024
EPOCH = NOW.timestamp()


def _at(hours_ago: float) -> float:
    """Epoch seconds for an offset before the fixture clock."""
    return EPOCH - hours_ago * 3600


class WindowResolutionTest(unittest.TestCase):
    """The window is pure arithmetic, so it is tested without a database."""

    def test_presets_are_named_hours(self):
        window = resolve_window("7d", now=NOW)
        self.assertEqual(window["period"], "7d")
        self.assertEqual(window["to"] - window["from"], timedelta(days=7))
        self.assertFalse(window["explicit_range"])

    def test_default_period_is_used_when_nothing_is_given(self):
        self.assertEqual(resolve_window(None, now=NOW)["period"], "24h")

    def test_unknown_period_is_a_caller_error(self):
        with self.assertRaises(ValueError):
            resolve_window("2w", now=NOW)

    def test_custom_range_needs_both_ends(self):
        with self.assertRaises(ValueError):
            resolve_window("24h", date_from="2026-12-19T00:00:00Z", now=NOW)

    def test_custom_range_order_and_span_are_checked(self):
        with self.assertRaises(ValueError):
            resolve_window("24h", date_from="2026-12-20T00:00:00Z",
                           date_to="2026-12-19T00:00:00Z", now=NOW)
        with self.assertRaises(ValueError):
            resolve_window("24h", date_from="2020-01-01T00:00:00Z",
                           date_to="2026-12-20T00:00:00Z", now=NOW)

    def test_naive_and_z_suffix_timestamps_are_accepted(self):
        window = resolve_window("24h", date_from="2026-12-19 10:00:00",
                                date_to="2026-12-20T10:00:00Z", now=NOW)
        self.assertEqual(window["period"], "custom")
        self.assertTrue(window["explicit_range"])
        self.assertEqual(window["from"].utcoffset(), timedelta(0))


class MlRunStatisticsTest(PgTestCase):
    """One fixture, several questions about what the aggregates must not claim."""

    def setUp(self):
        # Queue ages are measured against the database clock, so the fixture
        # clock must be re-anchored right before each seed, not at import time:
        # discovery imports every module first and this class may run minutes
        # later.
        global NOW, EPOCH
        NOW = datetime.now(timezone.utc).replace(microsecond=0)
        EPOCH = NOW.timestamp()
        super().setUp()

    def _video(self, video_id: str) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename) VALUES (%s, 'telegram', %s, %s)",
            (video_id, f"Film {video_id}", f"{video_id}.mp4"))

    def _phash(self, job_id: str, video_id: str, *, created: float, bytes_read=None,
               state: str = "done", source_kind: str = "phash-generation") -> None:
        self.conn.execute(
            """
            INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,
                duration_us, submitted_by_user_id, state, job_kind, created_at, bytes_read, source_kind)
            VALUES (%s, %s, 'stash-v1', 'default', 600000000, 'test', %s, 'phash',
                to_timestamp(%s), %s, %s)
            """,
            (job_id, video_id, state, created, bytes_read, source_kind))

    def _job(self, job_id: str, video_id: str, *, created: float, state: str = "done",
             started: float | None = None, finished: float | None = None, reason=None,
             error=None, attempts: int = 1, source_kind: str = "phash-generation") -> None:
        self.conn.execute(
            """
            INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state, attempts,
                reason, error, created_at, updated_at, started_at, finished_at,
                source_kind, run_id, trigger_mode)
            VALUES (%s, %s, '/tmp/frames/' || %s, %s, %s, %s, %s,
                to_timestamp(%s), to_timestamp(%s), to_timestamp(%s), to_timestamp(%s),
                %s, 'run-1', 'schedule')
            """,
            (job_id, video_id, job_id, state, attempts, reason, error, created, created,
             started, finished, source_kind))

    def _decision(self, job_id: str, video_id: str, *, created: float, level: str, reason: str,
                  score=None, threshold: float = 0.62, frames_in: int = 30,
                  without_face: int = 0, multiple: int = 0, small: int = 0, invalid: int = 0,
                  usable: int = 8, performer_id=None, auto_gate=None,
                  analysis_job_id: str | None = None) -> None:
        self.conn.execute(
            """
            INSERT INTO video_face_decisions (job_id, phash_job_id, analysis_job_id, video_id,
                model_version,
                threshold, required_margin, level, reason, performer_id, score, score_margin,
                support,
                frames_in, frames_without_face, frames_multiple_faces, frames_small_face,
                frames_invalid, faces_usable, created_at, auto_gate, auto_gate_reason)
            VALUES (%s, %s, %s, %s, 'face-v1', %s, 0.05, %s, %s, %s, %s, 0.01, 3,
                %s, %s, %s, %s, %s, %s, to_timestamp(%s), %s,
                CASE WHEN %s THEN 'gate_threshold' ELSE NULL END)
            """,
            (job_id, None if analysis_job_id else job_id, analysis_job_id, video_id,
             threshold, level, reason, performer_id, score,
             frames_in, without_face, multiple, small, invalid, usable, created,
             auto_gate, auto_gate is not None))

    def _audit(self, job_id: str, video_id: str, *, created: float, outcome: str,
               mode: str = "shadow", cast_action=None, source_kind: str = "phash-generation",
               reverted: bool = False) -> None:
        self.conn.execute(
            """
            INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id, performer_id,
                performer_name, source_kind, run_id, mode, outcome, reason, cast_before,
                added_names, cast_action, decided_by, created_at, reverted_at)
            VALUES ('batch-1', %s, %s, 'p-perf', 'A Performer', %s, 'run-1', %s, %s, 'gate',
                '[]'::jsonb, %s::jsonb, %s, 'system', to_timestamp(%s),
                CASE WHEN %s THEN to_timestamp(%s) ELSE NULL END)
            """,
            (job_id, video_id, source_kind, mode, outcome,
             "[]" if outcome != "applied" else '["A Performer"]', cast_action,
             created, reverted, created + 60))

    def _proposal(self, proposal_id: str, video_id: str, *, created: float, status: str,
                  decided: float | None = None, applied: float | None = None) -> None:
        self.conn.execute(
            """
            INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id, performer_name,
                source, status, evidence, created_at, updated_at, decided_at, applied_at)
            VALUES (%s, %s, 'p-perf', 'A Performer', 'phash', %s, '{}'::jsonb,
                to_timestamp(%s), to_timestamp(%s), to_timestamp(%s), to_timestamp(%s))
            """,
            (proposal_id, video_id, status, created, created, decided, applied))

    def _run(self, job_id: str, *, created: float, state: str = "done", result=None) -> None:
        self.conn.execute(
            """
            INSERT INTO video_duplicate_jobs (id, action, state, payload, result,
                created_at, updated_at, attempts)
            VALUES (%s, 'phash_generation', %s, '{}', %s, to_timestamp(%s), to_timestamp(%s), 1)
            """,
            (job_id, state, result, created, created + 60))

    def _schedule(self, *, enabled: bool = True) -> None:
        self.conn.execute(
            """
            INSERT INTO system_schedules (id, name, cron_expression, enabled, revision,
                next_run_at, last_run_at, last_finished_at, updated_at)
            VALUES (%s, 'pHash generation', '*/30 * * * *', %s, 3,
                to_timestamp(%s), to_timestamp(%s), to_timestamp(%s), to_timestamp(%s))
            """,
            (SCHEDULE_ID, enabled, _at(-0.5), _at(2), _at(1.75), _at(1.75)))

    def _read(self, **kwargs):
        return ml_run_statistics(self.db_url, now=NOW, **kwargs)

    # ------------------------------------------------------------------ tests

    def test_empty_database_separates_zero_from_missing(self):
        payload = self._read(period="24h")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["completeness"]["unavailable"], [])
        self.assertEqual(payload["films"]["analyzed"], 0)
        self.assertEqual(payload["decisions"]["total"], 0)
        self.assertIsNone(payload["decisions"]["levels"]["auto"]["decisions"])
        self.assertEqual(payload["transfer"]["jobs"], 0)
        self.assertIsNone(payload["transfer"]["bytes_total"], "nothing measured is not zero transferred")
        self.assertIsNone(payload["frames"]["usable_share"])
        self.assertIsNone(payload["runs"]["films_per_run"])
        self.assertEqual(payload["forecast"]["state"], "unavailable")
        self.assertEqual(payload["forecast"]["reason"], "no_completions_in_period")
        self.assertIsNone(payload["forecast"]["eta_at"])
        self.assertFalse(payload["schedule"]["available"])
        self.assertEqual(payload["schedule"]["reason"], "schedule_row_missing")

    def test_period_boundaries_drop_older_rows(self):
        self._full_fixture()
        day = self._read(period="24h")
        month = self._read(period="30d")
        self.assertEqual(day["films"]["analyzed"], 6)
        self.assertEqual(month["films"]["analyzed"], 7,
                         "the 400 h old film only appears in the 30 day period")
        self.assertEqual(day["transfer"]["measured_jobs"], 3)
        self.assertEqual(month["transfer"]["measured_jobs"], 4)
        self.assertEqual(day["runs"]["count"], 3)
        self.assertEqual(month["runs"]["count"], 4)
        self.assertEqual(month["decisions"]["total"], 5)

    def test_custom_range_is_explicit_and_reported(self):
        self._full_fixture()
        payload = self._read(
            date_from=datetime.fromtimestamp(_at(5), tz=timezone.utc).isoformat(),
            date_to=datetime.fromtimestamp(_at(1), tz=timezone.utc).isoformat())
        self.assertTrue(payload["window"]["explicit_range"])
        self.assertEqual(payload["window"]["period"], "custom")
        self.assertEqual(payload["films"]["analyzed"], 4)
        self.assertTrue(payload["transfer"]["range"]["explicit"])
        self.assertEqual(payload["jobs"]["rows"], 4)

    def test_unique_films_and_repeat_split(self):
        self._full_fixture()
        films = self._read(period="24h")["films"]
        self.assertEqual(films["analyzed"], 6, "six distinct films had an analysis job")
        self.assertEqual(films["repeat"], 1, "the film with an older job is a repeat")
        self.assertEqual(films["first_time"], 5)
        self.assertEqual(films["with_completed_analysis"], 4)
        self.assertEqual(films["with_failed_analysis"], 1)
        self.assertEqual(films["skipped"], 2)
        self.assertEqual([item["channel"] for item in films["by_channel"]],
                         ["phash-generation", "queue"])
        self.assertEqual(films["by_channel"][0]["films"], 5)
        self.assertEqual(films["by_channel"][1]["films"], 3)

    def test_channel_filter_narrows_every_job_based_section(self):
        self._full_fixture()
        scheduled = self._read(period="24h", channel="phash-generation")
        manual = self._read(period="24h", channel="queue")
        self.assertEqual(scheduled["films"]["analyzed"], 5)
        self.assertEqual(manual["films"]["analyzed"], 3)
        self.assertEqual(manual["jobs"]["failed"], 1,
                         "the only failure in the fixture came from the manual queue")
        self.assertEqual(scheduled["jobs"]["failed"], 0)
        self.assertEqual(manual["transfer"]["jobs"], 1)
        self.assertEqual(manual["decisions"]["total"], 1)

    def test_a_face_only_decision_is_counted_under_the_channel_that_ran_it(self):
        """raport-review59-2612 B7: the decisions card has two possible parents.

        A ``fo-…`` id never appears in ``video_phash_jobs`` - a face-only look at a film whose
        fingerprint was already current mints no job - so the channel filter, which reads the
        parent row's ``source_kind``, dropped every one of them. The same card without a
        channel did name those films, which is how the panel came to report fewer decided
        films than it had decided on.
        """
        self._full_fixture()
        scheduled = self._read(period="24h", channel="phash-generation")["decisions"]
        manual = self._read(period="24h", channel="queue")["decisions"]
        everything = self._read(period="24h")["decisions"]["total"]

        self._video("telegram:-100:2612:ml-fo")
        self._job("fo-2612-ml", "telegram:-100:2612:ml-fo", created=_at(1),
                  source_kind="phash-generation")
        self._decision("fo-2612-ml", "telegram:-100:2612:ml-fo", created=_at(1), level="auto",
                       reason="identity", score=0.8, analysis_job_id="fo-2612-ml")
        self.conn.commit()

        after = self._read(period="24h", channel="phash-generation")["decisions"]
        self.assertEqual(after["total"], scheduled["total"] + 1,
                         "the face-only film joins the channel that analysed it")
        self.assertEqual(after["films"], scheduled["films"] + 1)
        self.assertEqual(self._read(period="24h")["decisions"]["total"], everything + 1,
                         "the unfiltered card never hid it in the first place")
        self.assertEqual(self._read(period="24h", channel="queue")["decisions"]["total"],
                         manual["total"], "and it stays out of a channel that did not run it")

    def test_queue_is_the_current_state_not_a_period_sum(self):
        self._full_fixture()
        queue = self._read(period="24h")["queue"]
        self.assertEqual(queue["analysis_queued"], 1)
        self.assertEqual(queue["analysis_processing"], 1)
        self.assertEqual(queue["analysis_backlog"], 2)
        self.assertEqual(queue["analysis_backlog_films"], 2)
        self.assertEqual(queue["phash_queued"], 1)
        self.assertEqual(queue["phash_queued_films"], 1)
        self.assertAlmostEqual(queue["oldest_queued_seconds"], 3600.0, delta=120.0)
        self.assertGreater(queue["oldest_running_seconds"], 0)
        self.assertEqual(queue["analysis_failed_recorded"], 1)

    def test_errors_and_skips_count_rows_exactly_and_label_them(self):
        self._full_fixture()
        payload = self._read(period="24h")
        errors, skips = payload["errors"], payload["skips"]
        self.assertEqual(errors["jobs"], 2, "the failure plus the done row that still carries an error")
        self.assertEqual(errors["films"], 1, "both error rows belong to the same film")
        self.assertEqual(errors["labels"][0]["reason"], "FaceDecoderError")
        self.assertEqual(skips["jobs"], 2)
        self.assertEqual(skips["films"], 2)
        self.assertEqual(sorted(item["reason"] for item in skips["reasons"]), ["no_frames", "unspecified"])
        self.assertFalse(skips["reasons_truncated"])

    def test_decisions_are_levels_and_never_read_as_accuracy(self):
        self._full_fixture()
        decisions = self._read(period="24h")["decisions"]
        self.assertEqual(decisions["total"], 4)
        self.assertEqual(decisions["films"], 4)
        self.assertEqual({name: decisions["levels"][name]["decisions"] for name in LEVELS},
                         {"auto": 2, "candidate": 1, "no_result": 1})
        self.assertEqual(decisions["levels"]["no_result"]["score_missing"], 1,
                         "a no_result row has no score, which is not a score of zero")
        self.assertEqual(decisions["levels"]["candidate"]["with_candidate"], 0)
        self.assertEqual(decisions["levels"]["auto"]["with_candidate"], 2)
        self.assertEqual(decisions["unexpected_levels"], [])
        self.assertEqual(decisions["threshold_range"], {"min": 0.62, "max": 0.7})
        self.assertIn("not accuracy", decisions["meaning"])
        self.assertEqual([item["reason"] for item in decisions["reasons"]][0], "identity")

    def test_frames_and_gate_separate_unrecorded_from_zero(self):
        self._full_fixture()
        payload = self._read(period="24h")
        frames, gate = payload["frames"], payload["auto_gate"]
        self.assertEqual(frames["read"], 105)
        self.assertEqual(frames["usable"], 24)
        self.assertAlmostEqual(frames["usable_share"], 24 / 105, places=4)
        self.assertEqual(frames["without_face"], 20)
        self.assertEqual(frames["small_face"], 19)
        self.assertEqual(gate["would_apply"], 1)
        self.assertEqual(gate["blocked"], 1)
        self.assertEqual(gate["unrecorded"], 2,
                         "two decisions carry no gate answer; that is not the gate declining")

    def test_cast_writes_are_only_audit_rows(self):
        self._full_fixture()
        payload = self._read(period="24h")
        writes = payload["cast_writes"]
        self.assertEqual(payload["decisions"]["levels"]["auto"]["decisions"], 2)
        self.assertEqual(writes["applied"]["rows"], 1)
        self.assertEqual(writes["applied"]["films"], 1)
        self.assertEqual(writes["applied"]["cast_first"], 1)
        self.assertEqual(writes["outcomes"]["shadow_would_apply"]["rows"], 1,
                         "a shadow decision changed nothing")
        self.assertEqual(writes["outcomes"]["reverted"]["rows"], 1)
        self.assertEqual(writes["outcomes"]["applied"]["later_reverted"], 0)
        self.assertIn("video_performers", writes["no_cast_history"])

    def test_proposals_separate_period_movement_from_standing_backlog(self):
        self._full_fixture()
        proposals = self._read(period="24h")["proposals"]
        self.assertEqual(proposals["created"], 3)
        self.assertEqual(proposals["decided"], 2)
        self.assertEqual(proposals["applied"], 1)
        self.assertEqual(proposals["applied_films"], 1)
        self.assertEqual(proposals["awaiting_review_now"], 2,
                         "the standing review queue is not bounded by the period")
        self.assertEqual(proposals["approved_not_applied"], 0)
        self.assertEqual(proposals["skipped_total"], 0)

    def test_run_counters_come_from_the_run_record(self):
        self._full_fixture()
        payload = self._read(period="24h")
        runs, schedule = payload["runs"], payload["schedule"]
        self.assertEqual(runs["count"], 3)
        self.assertEqual(runs["in_flight"], 1)
        self.assertEqual(runs["with_reported_counters"], 2)
        self.assertEqual(runs["counters"]["videos_checked"], 24)
        self.assertEqual(runs["counters"]["face_analysis_queued"], 22)
        self.assertEqual(runs["counters"]["face_analysis_errors"], 0)
        self.assertEqual(runs["counters"]["face_analysis_no_frames"], 1)
        self.assertAlmostEqual(runs["films_per_run"], 12.0)
        self.assertEqual(runs["latest"][0]["state"], "queued")
        self.assertIsNone(runs["latest"][0]["counters"]["videos_checked"],
                          "an in-flight run has not reported a counter yet")
        self.assertEqual(runs["latest"][1]["progress"]["stage"], "face-analysis")
        self.assertEqual(runs["latest"][1]["batch_limit"], 20)
        self.assertEqual(schedule["cron"], "*/30 * * * *")
        self.assertTrue(schedule["enabled"])
        self.assertIsNotNone(schedule["next_run_at"])

    def test_transfer_reports_the_measured_range_and_unmeasured_jobs(self):
        self._full_fixture()
        transfer = self._read(period="24h")["transfer"]
        self.assertEqual(transfer["jobs"], 4)
        self.assertEqual(transfer["measured_jobs"], 3)
        self.assertEqual(transfer["unmeasured_jobs"], 1)
        self.assertEqual(transfer["films"], 4)
        self.assertEqual(transfer["films_without_measurement"], 1,
                         "a film with no recorded byte count is unmeasured, not zero")
        self.assertEqual(transfer["bytes_total"], 800 * MB)
        self.assertEqual(transfer["bytes_max"], 600 * MB)
        self.assertEqual(transfer["range"]["basis"], "video_phash_jobs.created_at")
        self.assertIsNotNone(transfer["range"]["first_job_at"])

    def test_forecast_uses_the_measured_rate_and_states_its_basis(self):
        self._full_fixture()
        payload = self._read(period="24h")
        throughput, forecast = payload["throughput"], payload["forecast"]
        self.assertEqual(throughput["completed_in_window"], 4)
        self.assertTrue(throughput["reliable"])
        self.assertEqual(throughput["basis"], "measured_completion_interval")
        self.assertEqual(forecast["state"], "estimated")
        self.assertEqual(forecast["backlog_jobs"], 2)
        self.assertIsNotNone(forecast["eta_at"])
        self.assertEqual(forecast["rate_basis"], "measured_completion_interval")
        expected = 2 / throughput["rate_per_hour_observed"] * 3600.0
        self.assertAlmostEqual(forecast["seconds_remaining"] / expected, 1.0, places=2)
        self.assertAlmostEqual(throughput["mean_service_seconds"],
                               (30 + 60 + 80 + 60) / 4, delta=1.0)
        self.assertGreaterEqual(throughput["p95_service_seconds"], throughput["mean_service_seconds"])

    def test_a_cleared_queue_is_a_real_zero_not_a_missing_estimate(self):
        self._full_fixture()
        self.conn.execute("UPDATE video_face_analysis_jobs SET state = 'done', finished_at = started_at"
                          " WHERE state IN ('queued', 'processing')")
        self.conn.commit()
        forecast = self._read(period="24h")["forecast"]
        self.assertEqual(forecast["state"], "clear")
        self.assertEqual(forecast["backlog_jobs"], 0)
        self.assertIsNone(forecast["seconds_remaining"])
        self.assertIsNone(forecast["eta_at"])
        self.assertTrue(forecast["available"])

    def test_too_few_completions_means_no_forecast(self):
        self._video("v-solo")
        self._phash("s-1", "v-solo", created=_at(3), bytes_read=10 * MB)
        self._job("s-1", "v-solo", created=_at(3), started=_at(3), finished=_at(3 - 1 / 60))
        self.conn.commit()
        payload = self._read(period="24h")
        self.assertEqual(payload["throughput"]["completed_in_window"], 1)
        self.assertFalse(payload["throughput"]["reliable"])
        self.assertEqual(payload["throughput"]["reason"], "too_few_completions")
        self.assertEqual(payload["forecast"]["state"], "unavailable")
        self.assertEqual(payload["forecast"]["reason"], "too_few_completions")
        self.assertIsNone(payload["forecast"]["rate_per_hour"])
        self.assertIsNone(payload["forecast"]["eta_at"])

    def test_service_time_is_used_when_completion_intervals_are_unusable(self):
        for index, video in enumerate(("u-a", "u-b", "u-c")):
            self._video(video)
            self._phash(f"u-{index}", video, created=_at(4))
            # Every job finished in the same instant: no measurable gap between them.
            self._job(f"u-{index}", video, created=_at(4), started=_at(4), finished=_at(3.5))
        self.conn.commit()
        payload = self._read(period="24h")
        self.assertEqual(payload["throughput"]["completed_in_window"], 3)
        self.assertIsNone(payload["throughput"]["mean_gap_seconds"])
        self.assertIsNone(payload["throughput"]["rate_per_hour_observed"])
        self.assertAlmostEqual(payload["throughput"]["mean_service_seconds"], 1800.0, delta=2.0)
        self.assertEqual(payload["throughput"]["basis"], "measured_mean_service_time")
        self.assertAlmostEqual(payload["throughput"]["rate_per_hour_from_service_time"], 2.0, delta=0.01)
        self.assertEqual(payload["forecast"]["state"], "clear")

    def test_a_broken_section_costs_one_card_only(self):
        self._full_fixture()

        def explode(conn, *_args, **_kwargs):
            return conn.execute("SELECT * FROM table_the_panel_does_not_own").fetchone()

        with patch("common.ml_run_stats._decisions", explode):
            payload = self._read(period="24h")
        self.assertEqual([item.split(":", 1)[0] for item in payload["completeness"]["detail"]],
                         ["decisions"])
        self.assertFalse(payload["decisions"]["available"])
        self.assertTrue(payload["cast_writes"]["available"],
                        "the savepoint must leave the transaction usable")
        self.assertTrue(payload["transfer"]["available"])
        self.assertEqual(payload["films"]["analyzed"], 6)
        self.assertEqual(payload["forecast"]["state"], "estimated")

    def test_unavailable_queue_suppresses_the_forecast_instead_of_inventing_one(self):
        self._full_fixture()

        def explode(conn, *_args, **_kwargs):
            return conn.execute("SELECT * FROM table_the_panel_does_not_own").fetchone()

        with patch("common.ml_run_stats._queues", explode):
            payload = self._read(period="24h")
        self.assertFalse(payload["queue"]["available"])
        self.assertFalse(payload["forecast"]["available"])
        self.assertEqual(payload["forecast"]["reason"], "source_unavailable")
        self.assertFalse(payload["throughput"]["reliable"])

    def test_the_panel_only_reads(self):
        self._full_fixture()
        tables = ("video_face_analysis_jobs", "video_face_decisions", "face_cast_decisions_audit",
                  "video_cast_proposals", "video_phash_jobs", "video_duplicate_jobs")
        before = {table: self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in tables}
        statements: list[str] = []

        class ReadOnlyConnection:
            """Delegates every call but refuses anything that is not a read."""

            def __init__(self, inner):
                self._inner = inner

            @property
            def row_factory(self):
                return self._inner.row_factory

            @row_factory.setter
            def row_factory(self, value):
                self._inner.row_factory = value

            def execute(self, sql, params=None):
                head = sql.strip().split(None, 1)[0].upper()
                if head not in {"SELECT", "SHOW", "SET", "SAVEPOINT", "RELEASE", "ROLLBACK", "WITH"}:
                    raise AssertionError(f"the panel tried to run: {sql.strip()[:80]}")
                if head == "SET" and "read only" not in sql.lower() and "statement_timeout" not in sql:
                    raise AssertionError(f"unexpected SET: {sql.strip()[:80]}")
                statements.append(" ".join(sql.split())[:60])
                return self._inner.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        real_connect = db.connect
        with patch.object(db, "connect",
                          lambda *args, **kwargs: ReadOnlyConnection(real_connect(*args, **kwargs))):
            payload = self._read(period="7d")
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["completeness"]["read_only"])
        self.assertTrue(any("statement_timeout" in item for item in statements))
        after = {table: self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                 for table in tables}
        self.assertEqual(after, before)

    def test_no_media_identifier_leaves_the_aggregate(self):
        self._full_fixture()
        blob = repr(self._read(period="30d"))
        for token in ("v-1", "p-perf", "A Performer", "/tmp/frames/", "batch-1"):
            self.assertNotIn(token, blob, f"{token} is an identifier, not an aggregate")

    # ------------------------------------------------------------------ fixture

    def _full_fixture(self) -> None:
        for video_id in ("v-1", "v-2", "v-3", "v-4", "v-5", "v-6", "v-old"):
            self._video(video_id)

        # Fingerprint jobs are the only measured transfer source.
        self._phash("f-1", "v-1", created=_at(2), bytes_read=600 * MB)
        self._phash("f-2", "v-2", created=_at(3), bytes_read=None)
        self._phash("f-3", "v-3", created=_at(4), bytes_read=120 * MB, source_kind="queue")
        self._phash("f-4", "v-4", created=_at(5), bytes_read=80 * MB)
        self._phash("f-5", "v-5", created=_at(1), bytes_read=40 * MB, state="queued")
        self._phash("f-old", "v-old", created=_at(400), bytes_read=200 * MB, source_kind="queue")

        self._job("f-1", "v-1", created=_at(2), started=_at(2), finished=_at(2 - 1 / 120))
        self._job("f-2", "v-2", created=_at(3), started=_at(3), finished=_at(3 - 1 / 60))
        self._job("f-3", "v-3", created=_at(4), started=_at(4), finished=_at(4 - 2 / 90),
                  source_kind="queue")
        self._job("f-4", "v-4", created=_at(5), started=_at(5), finished=_at(5 - 1 / 60),
                  error="FaceDecoderError: truncated webp")
        self._job("f-5", "v-5", created=_at(1), state="queued")
        self._job("f-6", "v-6", created=_at(0.5), state="processing", started=_at(0.33),
                  source_kind="queue")
        self._job("f-7", "v-4", created=_at(0.8), state="failed", error="FaceDecoderError",
                  attempts=2, source_kind="queue")
        self._job("f-8", "v-6", created=_at(0.9), state="skipped", reason=None)
        self._job("f-9", "v-5", created=_at(0.7), state="skipped", reason="no_frames")
        # v-1 was also analysed long before the period, which makes it a repeat.
        self._job("f-rep", "v-1", created=_at(80))
        self._job("f-old", "v-old", created=_at(400))

        self._decision("f-1", "v-1", created=_at(2 - 1 / 120), level="auto", reason="identity",
                       score=0.91, auto_gate="would_apply", performer_id="p-perf",
                       frames_in=30, usable=10)
        self._decision("f-2", "v-2", created=_at(3 - 1 / 60), level="auto", reason="identity",
                       score=0.83, threshold=0.7, auto_gate="blocked", performer_id="p-perf",
                       frames_in=25, usable=6, small=19)
        self._decision("f-3", "v-3", created=_at(4 - 2 / 90), level="candidate",
                       reason="weak_margin", score=0.68, frames_in=30, usable=8)
        self._decision("f-4", "v-4", created=_at(5 - 1 / 60), level="no_result",
                       reason="no_face_in_frames", frames_in=20, without_face=20, usable=0)
        self._decision("f-old", "v-old", created=_at(400), level="auto", reason="identity",
                       score=0.95, frames_in=30, usable=12)

        self._audit("f-1", "v-1", created=_at(2 - 1 / 120), outcome="applied", mode="auto",
                    cast_action="cast_first")
        self._audit("f-2", "v-2", created=_at(3 - 1 / 60), outcome="shadow_would_apply", mode="shadow")
        self._audit("f-4", "v-4", created=_at(6), outcome="reverted", mode="auto",
                    cast_action="cast_widened", reverted=True)

        self._proposal("pr-1", "v-1", created=_at(2), status="approved",
                       decided=_at(1.9), applied=_at(1.8))
        self._proposal("pr-2", "v-2", created=_at(3), status="pending")
        self._proposal("pr-3", "v-3", created=_at(4), status="rejected", decided=_at(3.5))
        self._proposal("pr-old", "v-old", created=_at(400), status="pending")

        self._run("r-1", created=_at(2), result=(
            '{"videos_checked": 20, "phash_generated": 20, "face_analysis_queued": 20, '
            '"face_analysis_no_frames": 1, "face_analysis_skipped": 1, "face_analysis_errors": 0, '
            '"batch_limit": 20, "progress": {"stage": "face-analysis", "completed": 20, "total": 20}}'))
        self._run("r-2", created=_at(10), result=(
            '{"videos_checked": 4, "phash_generated": 4, "face_analysis_queued": 2, '
            '"face_analysis_no_frames": 0, "face_analysis_skipped": 1, "face_analysis_errors": 0, '
            '"batch_limit": 5}'))
        self._run("r-3", created=_at(0.2), state="queued", result=None)
        self._run("r-old", created=_at(400), result='{"videos_checked": 6}')
        self._schedule()
        self.conn.commit()
