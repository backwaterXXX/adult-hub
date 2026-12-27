#!/usr/bin/env python3
"""Fixture tests for ``tools/verify_shadow_trial.py`` - no database, no pilot, no writes.

Three trials are replayed from the rows a run would have left behind, because the pilot
may not be started here: a wave that worked, a wave that was retried, and a wave whose
ledger writes were rejected. Each is read on the three axes the runbook uses - the
category split, the attribution of a row to its own run, and the stop list - and the
ledger counts always come from ``video_face_evidence.load_moment_ledger``, so a report can
never disagree with the gate the worker trusts.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import verify_shadow_trial as trial

NOW = datetime(2026, 12, 27, 6, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(hours=2)
TOKEN = "67a1f0d0" + "0" * 16
OTHER = "67a1f0e0" + "1" * 16
FILM = "telegram:-1001112223334:9001:7"

JOB_COLUMNS = ("job_id", "video_id", "state", "attempts", "level", "reason", "error",
               "trigger_mode", "source_kind", "run_id", "created_at", "started_at",
               "finished_at", "available_at")
DECISION_COLUMNS = ("job_id", "video_id", "level", "reason", "support", "model_version",
                    "auto_gate", "auto_gate_reason", "run_token", "is_named", "created_at")
LEDGER_COLUMNS = ("run_number", "moment_ordinal", "video_id", "timestamp_seconds",
                  "box_min_side", "detector_score", "image_bytes", "image_sha256",
                  "model_version", "created_at", "run_token")


class Result:
    def __init__(self, rows, columns):
        self._rows = [tuple(row) for row in rows]
        self.columns = list(columns)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class StubConn:
    """Answers each read from the rows of one trial, and records what was asked.

    Markers are phrases unique to a single statement of the report, so a queue scan can
    never be answered with a ledger read. The ledger read is answered the way Postgres
    would: only the rows of the asked job and of the asked run token come back.
    """

    def __init__(self, *, jobs=(), decisions=(), evidence=(), ownership=(), proposals=(),
                 events=(), automation=(0, 0, 0), migrations=(), columns=(), counters=(0, 0, 0),
                 setting_events=(), applied_audit=(0, 0)):
        self.rules = [
            ("FROM video_face_analysis_jobs", JOB_COLUMNS, list(jobs)),
            ("FROM video_face_decisions WHERE job_id", DECISION_COLUMNS, list(decisions)),
            ("FROM video_face_evidence e LEFT JOIN", ("job_id", "rows", "own"),
             list(ownership)),
            ("FROM video_cast_proposal_events", ("action", "to_status", "rows"), list(events)),
            ("FROM video_cast_proposals", ("status", "rows", "from_trial"), list(proposals)),
            ("FROM automation_decisions", ("rows", "changed", "cast"), [tuple(automation)]),
            ("FROM schema_migrations", ("version", "name"),
             [(version, f"m{version}") for version in migrations]),
            ("FROM information_schema.columns", ("column_name",),
             [(name,) for name in columns]),
            ("FROM video_performers", ("count",), [(counters[0],)]),
            ("FROM face_cast_eligible_performers", ("count",), [(counters[1],)]),
            # The window read has to be offered before the count read: both name the same
            # table, and the first marker that matches answers.
            ("FROM face_cast_setting_events WHERE", ("before_settings", "after_settings"),
             list(setting_events)),
            ("FROM face_cast_setting_events", ("count",), [(counters[2],)]),
            ("FROM face_cast_decisions_audit", ("applied", "reverted"), [tuple(applied_audit)]),
            ("FROM video_face_evidence WHERE job_id", LEDGER_COLUMNS, list(evidence)),
        ]
        self.statements: list[str] = []

    def execute(self, sql, params=None):
        text = " ".join(str(sql).split())
        self.statements.append(text[:60].lower())
        for marker, columns, rows in self.rules:
            if marker in text:
                if marker.startswith("FROM video_face_evidence WHERE") and params \
                        and len(params) >= 2 and isinstance(params[1], str):
                    run = str(params[0]).split("-", 1)[-1]
                    rows = [row for row in rows
                            if str(row[2]) == f"{FILM}.{run}" and str(row[10]) == params[1]]
                return Result(rows, columns)
        return Result([], ())

    def rollback(self):
        self.statements.append("rollback")

    def close(self):
        self.statements.append("close")


def job(run, *, state="done", attempts=1, level="candidate", reason="unambiguous", error=None,
        available_at=NOW):
    return (f"fo-{run}", f"{FILM}.{run}", state, attempts, level, reason, error,
            "face-only", "face-only", run, SINCE, SINCE, NOW, available_at)


def decision(run, *, token=TOKEN, level="candidate", reason="unambiguous", support=1,
             named=True, auto_gate="would_apply", created=SINCE):
    return (f"fo-{run}", f"{FILM}.{run}", level, reason, support, "sface-1", auto_gate, None,
            token, named, created)


def ledger(run, count, *, token=TOKEN, crop=False):
    """Certified moments of one run: ``count`` rows, or one ordinal-0 row when zero."""
    if count <= 0:
        return [(1, 0, f"{FILM}.{run}", None, 0, None, None, None, "sface-1", SINCE, token)]
    return [(1, ordinal, f"{FILM}.{run}", 10.0 * ordinal, 64, 0.9,
             b"crop" if crop else None, "a" * 64 if crop else None, "sface-1", SINCE, token)
            for ordinal in range(1, count + 1)]


def ownership_of(evidence, claims):
    """What the ownership read would answer: rows per job, and how many the run owns."""
    tally: dict[str, list[int]] = {}
    for row in evidence:
        job_id = f"fo-{str(row[2]).rsplit('.', 1)[-1]}"
        counts = tally.setdefault(job_id, [0, 0])
        counts[0] += 1
        token = (claims.get(job_id) or {}).get("run_token")
        counts[1] += 1 if token is not None and row[10] == token else 0
    return [(job_id, counts[0], counts[1]) for job_id, counts in sorted(tally.items())]


#: Sentinel for the fixtures: the runbook hands a post wave the pre capture it wrote (§2.1),
#: so that is the path a test describes unless it asks for a report without one.
_CAPTURED = object()


def replay(jobs=(), decisions=(), evidence=(), *, phase="post", proposals=(), events=(),
           automation=(0, 0, 0), counters=(0, 0, 0), expect_mode="off", migrations=(59, 60),
           columns=("analysis_job_id", "phash_job_id", "run_token"), logs=None,
           setting_events=(), applied_audit=(0, 0),
           baseline=_CAPTURED, gates=None):
    """Run the report's own reads and gates over one scripted trial.

    The stub is wrapped in the same ``ReadOnlyConn`` guard ``build`` puts on a live
    connection, so a write in the report raises here instead of reaching a database.
    """
    rows = [dict(zip(JOB_COLUMNS, row)) for row in jobs]
    claims = {str(row[0]): dict(zip(DECISION_COLUMNS, row)) for row in decisions}
    inner = StubConn(jobs=jobs, decisions=decisions, evidence=evidence,
                     ownership=ownership_of(evidence, claims), proposals=proposals,
                     events=events, automation=automation, migrations=migrations,
                     columns=columns, counters=counters, setting_events=setting_events,
                     applied_audit=applied_audit)
    conn = trial.ReadOnlyConn(inner)
    report = {
        "phase": phase,
        "gates": dict({"app_version": "0.8.21", "expect_version": "0.8.21",
                       "expect_schema": 60, "viewer": False, "viewer_proven": True,
                       "budget_available": True, "budget_remaining_gib": 271.0,
                       "budget_day": "2026-12-27", "log_captures": 1}, **(gates or {})),
        "schema": trial.read_schema(conn),
        "settings": {"readable": True, "auto_mode": expect_mode, "auto_apply_enabled": False,
                     "db_status": "ok", "face_shadow_enabled": True, "biometric_enabled": True},
        "logs": logs or {"readable": 1, "unreadable": 0, "log_fk_violations": 0,
                         "log_unstored_writes": 0, "log_extraction_failures": 0},
        "counters": trial.read_counters(conn),
        "writes": trial.read_writes(conn, [str(row[0]) for row in jobs], SINCE),
        "settings_events": trial.read_settings_events(conn, SINCE),
        "cast_audit": trial.read_cast_audit(conn, SINCE),
        "ledger_ownership": trial.read_ledger_ownership(conn, [str(row[0]) for row in jobs]),
        "scope": {"runs_named": 1, "runs_seen": len({row[9] for row in jobs}),
                  "rows_closed": len([row for row in jobs if row[2] in
                                      ("done", "failed", "skipped")])},
        "cohort": {"requested": 0, "with_trial_row": 0, "with_decision": 0, "uncovered": 0,
                   "unknown_ids": 0}}
    report.update(trial.classify(rows, claims, trial.read_ledgers(conn, claims),
                                 since=SINCE, now=NOW))
    stops, findings = trial.stops_for(phase=phase, report=report,
                                      baseline=report["counters"] if baseline is _CAPTURED else baseline,
                                      expect_mode=expect_mode, min_remaining_gib=25.0)
    report["stops"], report["findings"] = stops, findings
    report["verdict"] = "clean" if not stops else "stop"
    report["conn"] = inner
    return report


class SuccessTrialTest(unittest.TestCase):
    def test_categories_keep_completed_and_no_hits_apart(self):
        report = replay([job("w1a"), job("w1b", level="no_result", reason="below_threshold")],
                        [decision("w1a", support=2),
                         decision("w1b", level="no_result", reason="below_threshold", support=0,
                                  named=False, auto_gate=None)],
                        ledger("w1a", 2) + ledger("w1b", 0))
        self.assertEqual(report["categories"]["completed"], 2)
        self.assertEqual(report["categories"]["no_hits"], 1)
        self.assertEqual(report["categories"]["errors"], 0)
        self.assertEqual(report["films"]["certified_two_or_more"], 1)
        self.assertEqual(report["films"]["measured_zero"], 1)
        self.assertEqual(report["films"]["ledger_absent"], 0)
        self.assertEqual(report["attribution"]["tokens_missing"], 0)
        self.assertEqual(report["moments"]["crops_retained"], 0)

    def test_verdict_is_clean(self):
        report = replay([job("w1a")], [decision("w1a", support=2)], ledger("w1a", 2))
        self.assertEqual(report["stops"], [])
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["verdict"], "clean")

    def test_a_measured_zero_is_not_read_as_a_missing_ledger(self):
        report = replay([job("w1z", level="no_result", reason="below_threshold")],
                        [decision("w1z", level="no_result", reason="below_threshold", support=0,
                                  named=False, auto_gate=None)], ledger("w1z", 0))
        self.assertEqual(report["films"]["measured_zero"], 1)
        self.assertEqual(report["films"]["ledger_absent"], 0)
        self.assertEqual(report["stops"], [])

    def test_the_verifier_only_ever_asks_for_a_read(self):
        report = replay([job("w1a")], [decision("w1a", support=2)], ledger("w1a", 2))
        asked = report["conn"].statements
        self.assertTrue(asked)
        self.assertTrue(all(head.startswith(("select", "with ", "show", "set ", "begin"))
                            for head in asked), asked)
        self.assertTrue(any(head.startswith("select run_number, moment_ordinal, video_id")
                            for head in asked), asked)

    def test_payload_prints_counts_and_never_an_identifier(self):
        report = replay([job("w1a")], [decision("w1a")], ledger("w1a", 1, crop=True))
        printed = trial.printable(report)
        text = json.dumps(printed, sort_keys=True)
        self.assertEqual(printed["privacy_guard"], "clean")
        self.assertEqual(printed["ledger_ownership"], {"jobs_with_rows": 1, "rows": 1,
                                                       "rows_of_this_run": 1})
        for forbidden in (TOKEN, OTHER, FILM, "w1a", "fo-w1a"):
            self.assertNotIn(forbidden, text)


class RetryTrialTest(unittest.TestCase):
    def test_a_retry_is_open_and_waiting_but_not_failed(self):
        report = replay([job("w2a", state="queued", attempts=2, level=None, reason=None,
                             error="ledger_unwritten:evidence",
                             available_at=NOW + timedelta(seconds=30))])
        cats = report["categories"]
        self.assertEqual((cats["queued"], cats["retried"], cats["retry_waiting"],
                          cats["open"], cats["failed"]), (1, 1, 1, 1, 0))
        self.assertEqual(cats["ledger_unwritten"], 1)
        self.assertEqual(cats["closed_without_decision"], 0)

    def test_an_open_retry_stops_the_next_wave_without_calling_the_row_lost(self):
        report = replay([job("w2a", state="queued", attempts=1, level=None, reason=None,
                             error="ledger_unwritten:evidence",
                             available_at=NOW + timedelta(seconds=30))])
        self.assertIn("rows_open", report["stops"])
        self.assertIn("ledger_unwritten", report["stops"])
        self.assertNotIn("failed_rows", report["stops"])
        self.assertNotIn("attempts_exhausted", report["stops"])

    def test_a_pre_wave_gate_refuses_on_the_stored_write_error_in_the_log(self):
        logs = {"readable": 1, "unreadable": 0, "log_fk_violations": 0,
                "log_unstored_writes": 2, "log_extraction_failures": 0}
        report = replay([job("w2a", state="queued", attempts=1, level=None, reason=None,
                             error="ledger_unwritten:evidence",
                             available_at=NOW + timedelta(seconds=30))],
                        phase="pre", expect_mode="shadow", logs=logs)
        self.assertIn("rows_open", report["stops"])
        self.assertIn("log_unstored_writes", report["stops"])

    def test_a_row_that_yielded_to_a_viewer_is_its_own_category(self):
        report = replay([job("w2v", state="queued", attempts=1, level=None, reason=None,
                             error="playback_deferred")])
        self.assertEqual(report["categories"]["deferred_for_viewer"], 1)
        self.assertEqual(report["categories"]["retried"], 1)

    def test_exhausted_attempts_are_an_error_and_a_stop(self):
        report = replay([job("w2x", state="failed", attempts=3, level=None, reason=None,
                             error="attempts_exhausted")])
        self.assertEqual(report["categories"]["attempts_exhausted"], 1)
        self.assertEqual(report["categories"]["errors"], 1)
        self.assertIn("attempts_exhausted", report["stops"])


class WriteErrorTrialTest(unittest.TestCase):
    def test_a_closed_row_that_left_no_decision_is_unwritten(self):
        report = replay([job("w3a")])
        self.assertEqual(report["categories"]["closed_without_decision"], 1)
        self.assertIn("ledger_unwritten", report["stops"])

    def test_a_foreign_key_error_in_the_log_always_stops(self):
        logs = {"readable": 1, "unreadable": 0, "log_fk_violations": 8,
                "log_unstored_writes": 8, "log_extraction_failures": 19}
        report = replay([job("w3a")], [decision("w3a")], ledger("w3a", 0), logs=logs)
        self.assertIn("log_fk_violations", report["stops"])
        self.assertIn("log_unstored_writes", report["stops"])
        self.assertIn("log_extraction_failures", report["stops"])

    def test_a_decision_that_owes_a_ledger_and_has_none_is_missing_evidence(self):
        report = replay([job("w3a")], [decision("w3a", support=2)])
        self.assertEqual(report["films"]["ledger_absent"], 1)
        self.assertIn("evidence_missing", report["stops"])

    def test_a_ledger_left_by_another_run_does_not_answer_for_this_one(self):
        report = replay([job("w3a")], [decision("w3a", token=TOKEN)],
                        ledger("w3a", 2, token=OTHER))
        self.assertEqual(report["films"]["ledger_absent"], 1)
        self.assertEqual(report["ledger_ownership"]["rows"], 2)
        self.assertEqual(report["ledger_ownership"]["rows_of_this_run"], 0)
        self.assertIn("evidence_missing", report["stops"])

    def test_a_tokenless_decision_is_not_this_run_s_proof(self):
        report = replay([job("w3a")], [decision("w3a", token=None)])
        self.assertEqual(report["attribution"]["tokens_missing"], 1)
        self.assertEqual(report["attribution"]["ledgers_unreadable"], 1)
        self.assertIn("run_token_inconsistent", report["stops"])
        self.assertIn("evidence_missing", report["stops"])

    def test_a_malformed_token_is_rejected_as_not_a_token(self):
        report = replay([job("w3a")], [decision("w3a", token="deadbeef")], ledger("w3a", 1))
        self.assertEqual(report["attribution"]["tokens_malformed"], 1)
        self.assertEqual(report["moments"]["certified_rows"], 0)
        self.assertIn("run_token_inconsistent", report["stops"])

    def test_a_row_written_before_the_boundary_is_not_this_run_s_proof(self):
        report = replay([job("w3a")],
                        [decision("w3a", created=SINCE - timedelta(days=1))], ledger("w3a", 1))
        self.assertEqual(report["attribution"]["decisions_before_window"], 1)
        self.assertIn("run_token_inconsistent", report["stops"])


class ShadowModeTrialTest(unittest.TestCase):
    def test_an_artifact_written_in_shadow_is_a_breach(self):
        report = replay([job("s1")], [decision("s1", support=2)], ledger("s1", 2),
                        expect_mode="shadow")
        self.assertIn("artifact_written_in_shadow", report["stops"])
        self.assertIn("named_decision_in_shadow", report["stops"])

    def test_a_retained_crop_alone_is_enough_to_breach(self):
        report = replay([job("s1")], [decision("s1", support=1, named=False, auto_gate=None)],
                        ledger("s1", 1, crop=True), expect_mode="shadow")
        self.assertIn("artifact_written_in_shadow", report["stops"])

    def test_decision_only_shadow_is_clean_and_reports_a_claimed_yield(self):
        report = replay([job("s1")],
                        [decision("s1", support=2, named=False, auto_gate=None)], [],
                        expect_mode="shadow")
        self.assertEqual(report["stops"], [])
        self.assertEqual(report["films"]["claimed_two_or_more"], 1)
        self.assertEqual(report["films"]["certified_two_or_more"], 0)
        self.assertEqual(report["findings"], [])

    def test_a_zero_yield_is_a_finding_and_not_a_stop(self):
        report = replay([job("s1", level="no_result", reason="below_threshold")],
                        [decision("s1", level="no_result", reason="below_threshold", support=0,
                                  named=False, auto_gate=None)], [], expect_mode="shadow")
        self.assertEqual(report["stops"], [])
        self.assertEqual(report["findings"], ["moments_unproven"])
        self.assertEqual(report["verdict"], "clean")


class GateTest(unittest.TestCase):
    def test_wrong_release_and_wrong_schema_are_stops(self):
        report = replay([job("g1")], [decision("g1")], ledger("g1", 1))
        report["gates"]["app_version"] = "0.8.20"
        stops, _ = trial.stops_for(phase="post", report=report, baseline=None,
                                   expect_mode="off", min_remaining_gib=25.0)
        self.assertIn("version_mismatch", stops)
        self.assertNotIn("version_unproven", stops)

        report["gates"]["app_version"] = ""
        stops, _ = trial.stops_for(phase="post", report=report, baseline=None,
                                   expect_mode="off", min_remaining_gib=25.0)
        self.assertIn("version_unproven", stops)

        report["gates"]["app_version"] = "0.8.21"
        report["schema"] = {"head": 58, "rows": [57, 58], "columns": ["run_token"]}
        stops, _ = trial.stops_for(phase="post", report=report, baseline=None,
                                   expect_mode="off", min_remaining_gib=25.0)
        self.assertIn("schema_mismatch", stops)
        self.assertIn("schema_rows_missing", stops)
        self.assertIn("ledger_columns_missing", stops)

    def test_viewer_and_budget_refuse_the_pre_wave_gate(self):
        base = replay(phase="pre", expect_mode="shadow")
        base["gates"]["viewer"] = True
        stops, _ = trial.stops_for(phase="pre", report=base, baseline=None,
                                   expect_mode="shadow", min_remaining_gib=25.0)
        self.assertIn("viewer_active", stops)

        base["gates"]["viewer"] = False
        base["gates"]["viewer_proven"] = False
        stops, _ = trial.stops_for(phase="pre", report=base, baseline=None,
                                   expect_mode="shadow", min_remaining_gib=25.0)
        self.assertIn("viewer_unproven", stops)

        base["gates"]["viewer_proven"] = True
        base["gates"]["budget_available"] = False
        stops, _ = trial.stops_for(phase="pre", report=base, baseline=None,
                                   expect_mode="shadow", min_remaining_gib=25.0)
        self.assertIn("budget_unavailable", stops)

        base["gates"]["budget_available"] = True
        base["gates"]["budget_remaining_gib"] = 3.0
        stops, _ = trial.stops_for(phase="pre", report=base, baseline=None,
                                   expect_mode="shadow", min_remaining_gib=25.0)
        self.assertIn("budget_low", stops)
        self.assertNotIn("budget_low", trial.stops_for(
            phase="post", report=base, baseline=None, expect_mode="shadow",
            min_remaining_gib=25.0)[0])

    def test_a_proposal_or_a_cast_write_stops_the_trial(self):
        report = replay([job("g2")], [decision("g2")], ledger("g2", 1),
                        proposals=[("pending", 1, True)])
        self.assertIn("proposal_written", report["stops"])

        decided = replay([job("g3")], [decision("g3")], ledger("g3", 1),
                         proposals=[("approved", 1, True)],
                         events=[("created", "pending", 1), ("approved", "approved", 1)],
                         automation=(4, 2, 1), counters=(90, 0, 1),
                         baseline={"cast_rows": 87, "optin_performers": 0, "optin_events": 1})
        self.assertIn("proposal_written", decided["stops"])
        self.assertIn("proposal_decided", decided["stops"])
        self.assertIn("automation_rows_written", decided["stops"])
        self.assertIn("cast_rows_changed", decided["stops"])

    def test_a_pending_proposal_is_not_read_as_someone_acting_on_it(self):
        report = replay([job("g5")], [decision("g5")], ledger("g5", 1),
                        proposals=[("pending", 1, True)], events=[("created", "pending", 1)])
        self.assertNotIn("proposal_decided", report["stops"])

    def test_an_auto_apply_or_mode_drift_is_a_stop(self):
        report = replay([job("g4")], [decision("g4")], ledger("g4", 1))
        report["settings"]["auto_apply_enabled"] = True
        stops, _ = trial.stops_for(phase="post", report=report, baseline=None,
                                   expect_mode="off", min_remaining_gib=25.0)
        self.assertIn("auto_apply_enabled", stops)

        report["settings"]["auto_apply_enabled"] = False
        report["settings"]["auto_mode"] = "auto"
        stops, _ = trial.stops_for(phase="post", report=report, baseline=None,
                                   expect_mode="off", min_remaining_gib=25.0)
        self.assertIn("auto_mode_mismatch", stops)

    def test_unreadable_settings_or_logs_refuse_the_gate(self):
        report = replay(phase="pre", expect_mode="shadow")
        report["settings"] = {"readable": False}
        report["logs"] = {"readable": 0, "unreadable": 1, "log_fk_violations": 0,
                          "log_unstored_writes": 0, "log_extraction_failures": 0}
        stops, _ = trial.stops_for(phase="pre", report=report, baseline=None,
                                   expect_mode="shadow", min_remaining_gib=25.0)
        self.assertIn("auto_settings_unreadable", stops)
        self.assertIn("logs_unreadable", stops)


class BuildTest(unittest.TestCase):
    class _Args:
        def __init__(self, **overrides):
            self.phase = "post"
            self.run_id: list[str] = []
            self.since = SINCE
            self.ids_file = None
            self.logs: list[str] = []
            self.counters_before = None
            self.expect_version = "0.8.21"
            self.expect_schema = 60
            self.expect_mode = "shadow"
            self.min_remaining_gib = 25.0
            self.db_url = "postgresql://stub/stub"
            self.__dict__.update(overrides)

    def test_post_phase_without_run_ids_is_refused_before_any_read(self):
        result = trial.build(self._Args(phase="post", run_id=[]))
        self.assertEqual(result["mode"], "refused")
        self.assertEqual(result["reason"], "no_run_id")

    def test_an_unreadable_before_capture_is_refused_not_guessed(self):
        missing = tempfile.mkdtemp() + "/absent.json"
        result = trial.build(self._Args(phase="post", run_id=["p1"], counters_before=missing))
        self.assertEqual(result["mode"], "refused")
        self.assertEqual(result["reason"], "counters_before_unreadable")

    def test_the_exit_code_carries_the_verdict(self):
        original = trial.build
        trials = {"clean": {"ok": True, "verdict": "clean", "stops": [], "findings": []},
                  "stop": {"ok": True, "verdict": "stop", "stops": ["rows_open"], "findings": []}}
        try:
            for name, payload in trials.items():
                trial.build = lambda args, payload=payload: payload
                with redirect_stdout(io.StringIO()):
                    code = trial.main(["--since", "2026-12-27T04:20", "--run-id", "p1"])
                self.assertEqual(code, 0 if name == "clean" else 1, name)
            trial.build = lambda args: {"ok": False, "mode": "refused", "reason": "no_run_id"}
            with redirect_stdout(io.StringIO()):
                self.assertEqual(trial.main(["--phase", "post", "--since", "2026-12-27T04:20"]), 2)
        finally:
            trial.build = original

    def test_a_database_that_cannot_be_reached_reports_an_error_not_a_clean_wave(self):
        def refuse(*_args, **_kwargs):
            raise OSError("no database here")

        original = trial.gain.read_only_session
        trial.gain.read_only_session = refuse
        try:
            result = trial.build(self._Args(phase="pre", run_id=["p1"]))
        finally:
            trial.gain.read_only_session = original
        self.assertEqual(result["mode"], "error")
        self.assertEqual(result["error"], "OSError")
        self.assertEqual(result["gates"]["expect_version"], "0.8.21")


class VocabularyTest(unittest.TestCase):
    def test_every_reported_stop_code_is_documented(self):
        report = replay([job("v1", state="failed", attempts=3, level=None, reason=None,
                             error="attempts_exhausted"), job("v2")],
                        [decision("v2")], ledger("v2", 1), proposals=[("pending", 2, True)],
                        counters=(90, 3, 4), baseline={"cast_rows": 87, "optin_performers": 0,
                                                       "optin_events": 1})
        self.assertTrue(report["stops"])
        for code in report["stops"]:
            self.assertIn(code, trial.STOP_CODES, code)

    def test_a_report_without_a_before_capture_says_it_measured_nothing(self):
        # No baseline is not a clean diff: the cast tables were never compared, and the
        # report has to admit that instead of staying silent about it.
        report = replay([job("s1", level="no_result", reason="below_threshold")],
                        [decision("s1", level="no_result", reason="below_threshold", support=0,
                                  named=False, auto_gate=None)], [], expect_mode="shadow",
                        counters=(87, 0, 1), baseline=None)
        self.assertIn("drift_unchecked", report["findings"])
        self.assertNotIn("cast_rows_changed", report["stops"])
        self.assertNotIn("optin_rows_changed", report["stops"])

    def test_findings_are_never_stop_codes(self):
        report = replay([job("v3", level="no_result", reason="below_threshold")],
                        [decision("v3", level="no_result", reason="below_threshold", support=0,
                                  named=False, auto_gate=None)], [], expect_mode="shadow")
        self.assertEqual(report["findings"], ["moments_unproven"])
        for code in report["findings"]:
            self.assertNotIn(code, report["stops"])
            self.assertIn(code, trial.FINDING_CODES)

    def test_cohort_coverage_counts_films_not_identifiers(self):
        cohort = [f"{FILM}.a", f"{FILM}.b", ""]
        coverage = trial.cohort_coverage(cohort,
                                         [dict(zip(JOB_COLUMNS, job("a")))],
                                         {"fo-a": dict(zip(DECISION_COLUMNS, decision("a")))})
        self.assertEqual(coverage["requested"], 3)
        self.assertEqual(coverage["unknown_ids"], 1)
        self.assertEqual(coverage["with_trial_row"], 1)
        self.assertEqual(coverage["uncovered"], 1)


if __name__ == "__main__":
    unittest.main()
