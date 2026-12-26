"""The face-only route: gates, idempotency, retries and the shape of its report.

Synthetic films only, a scripted connection only: nothing here opens a database, a
socket or a real frames tree beyond a temporary directory of its own.
"""

from __future__ import annotations

import inspect
import os
import tempfile
import unittest
from unittest.mock import patch

import common.face_only_analysis as face_only

COMPLETE_TELEGRAM = {
    "id": "synthetic:film:1", "provider": "telegram", "duration": 600,
    "file_size_bytes": 55_000_000, "playable_state": "yes", "availability": "available",
    "has_cast": False, "has_decision": False, "fingerprint_complete": True,
    "phash_job_active": False, "analysis_state": None, "face_only_state": None,
    "stored_moments": 0,
}

# Tables the fingerprint lives in: this route must never write to any of them.
PROTECTED_TABLES = ("video_fingerprints", "video_phash_provenance", "video_phash_jobs",
                    "video_performers", "video_face_decisions", "video_face_evidence")


class ScriptedRow(tuple):
    """A row readable by name and by position, the way ``common.db.Record`` is."""

    def __new__(cls, columns, values):
        row = super().__new__(cls, tuple(values))
        row._positions = {str(name): index for index, name in enumerate(columns)}
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return super().__getitem__(self._positions[key])
            except KeyError:
                raise KeyError(key) from None
        return super().__getitem__(key)

    def keys(self):
        return list(self._positions)


class ScriptedResult:
    def __init__(self, rows, columns=()):
        self._rows = list(rows)
        self.columns = list(columns)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


COHORT_COLUMNS = ("id", "provider", "duration", "file_size_bytes", "playable_state",
                 "availability", "has_cast", "has_decision", "fingerprint_complete",
                 "phash_job_active", "analysis_state", "face_only_state", "stored_moments")


class ScriptedConn:
    """Answers each statement from the first rule whose marker matches, and records it."""

    def __init__(self, rules=()):
        self.rules = list(rules)
        self.statements: list[tuple[str, tuple]] = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql, params=None):
        self.statements.append((" ".join(str(sql).split()), tuple(params or ())))
        for marker, columns, rows in self.rules:
            if marker in sql:
                return ScriptedResult([ScriptedRow(columns, row) for row in rows], columns)
        return ScriptedResult([])

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass

    def writes(self):
        return [sql for sql, _params in self.statements
                if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]

    def writes_to(self, table: str) -> list[str]:
        return [sql for sql in self.writes() if _is_write_for(sql, table)]

    def find(self, marker: str) -> tuple[str, tuple]:
        return next(item for item in self.statements if marker in item[0])


def _is_write_for(sql: str, table: str) -> bool:
    """An INSERT/UPDATE/DELETE whose target is this table (not a sub-link of it)."""
    head = sql.upper()
    for verb in ("INSERT INTO", "UPDATE", "DELETE FROM"):
        if verb in head and head.split(verb, 1)[1].strip().upper().startswith(table.upper()):
            return True
    return False


class IdentityTest(unittest.TestCase):
    def test_the_job_id_is_stable_per_film_and_version(self):
        first = face_only.face_only_job_id("synthetic:film:1")
        self.assertEqual(first, face_only.face_only_job_id("synthetic:film:1"))
        self.assertNotEqual(first, face_only.face_only_job_id("synthetic:film:2"))
        self.assertNotEqual(first, face_only.face_only_job_id("synthetic:film:1", "other:1"))
        self.assertTrue(first.startswith("fo-"))
        self.assertLessEqual(len(first), 40)

    def test_the_generator_version_matches_the_provenance_comparison(self):
        from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE
        from common import phash_jobs

        expected = f"{PHASH_ALGORITHM_VERSION}:{PHASH_DECODER_PROFILE}"
        self.assertEqual(face_only.generator_version(), expected)
        # ``phash_jobs`` decides "complete" by comparing provenance against the
        # current fingerprint, so its generator version is the one this route keys on.
        source = inspect.getsource(phash_jobs.enqueue)
        self.assertIn("fingerprint_ready", source)
        self.assertIn("p.generator_version=%s", " ".join(source.split()))
        self.assertIn("'complete'", source)

    def test_the_cache_identity_is_the_split_phash_one(self):
        """Warm blocks are only reused if the cache id is the job's own."""
        self.assertEqual(
            face_only.range_cache_id("synthetic:film:9"),
            "split:synthetic:film:9:"
            "stash-phash-689a6b400625d6da2afb58a7f908c88bcdb6f8ab-v2:resolver-ffmpeg-stash-v2")

    def test_the_frames_directory_uses_an_allowed_prefix(self):
        from common.phash_schedule_face import allowed_frames_path

        with tempfile.TemporaryDirectory() as root:
            path = face_only.new_frames_directory(root)
            self.assertIsNotNone(path)
            self.assertTrue(os.path.basename(path).startswith("ml-frames-"))
            self.assertIsNotNone(allowed_frames_path(path, root))
            self.assertNotIn("synthetic", str(path))  # no identifier in the name

    def test_a_frames_root_that_cannot_be_made_is_reported(self):
        # A plain file where the root should be fails the same way no matter who
        # runs the test, so this does not depend on file modes or on root.
        with tempfile.TemporaryDirectory() as missing:
            blocked = os.path.join(missing, "occupied")
            with open(blocked, "w", encoding="utf-8") as handle:
                handle.write("not a directory")
            self.assertIsNone(face_only.new_frames_directory(blocked))


class CohortQueryTest(unittest.TestCase):
    def test_sql_uses_positional_parameters_only(self):
        """``common.db`` coerces params with ``tuple(params)``: named ones cannot work."""
        self.assertNotIn("%(", face_only.COHORT_SQL)
        conn = ScriptedConn()
        conn.execute(face_only.COHORT_SQL.format(scope="TRUE"), ("v", ["phash"], ["queued"],
                                                                ["queued"], "face-only", 10))
        sql, params = conn.statements[0]
        self.assertEqual(len(params), sql.count("%s"))

    def test_the_cohort_scan_is_read_only_and_bounded(self):
        conn = ScriptedConn(rules=[("FROM videos", COHORT_COLUMNS, [("synthetic:film:1",)])])
        face_only.cohort(conn, limit=10_000)
        self.assertEqual(conn.writes(), [])
        _sql, params = conn.find("FROM videos v")
        self.assertEqual(params[-1], face_only.MAX_COHORT_SCAN)

    def test_the_complete_scope_and_the_id_filter_are_both_positional(self):
        conn = ScriptedConn()
        face_only.cohort(conn, video_ids=["synthetic:film:1"], limit=5)
        sql, params = conn.statements[0]
        self.assertIn("v.id = ANY(%s)", sql)
        self.assertIn("pr3.generator_version = %s", sql)
        self.assertIn(["synthetic:film:1"], params)  # the ids stay an array parameter

        conn = ScriptedConn()
        face_only.cohort(conn, complete_only=False)
        unscoped_sql, unscoped_params = conn.statements[0]
        self.assertNotIn("pr3.generator_version", unscoped_sql)
        self.assertEqual(len(unscoped_params), unscoped_sql.count("%s"))


class QualifyTest(unittest.TestCase):
    def test_a_complete_film_without_moments_is_eligible(self):
        self.assertEqual(face_only.qualify(COMPLETE_TELEGRAM), (True, "eligible"))

    def test_every_blocked_shape_reports_exactly_one_reason(self):
        cases = {
            "not_telegram": {"provider": "http"},
            "duration_unknown": {"duration": 0},
            "marked_unavailable": {"playable_state": "no"},
            "source_unavailable": {"availability": "unavailable"},
            "fingerprint_incomplete": {"fingerprint_complete": False},
            "phash_job_active": {"phash_job_active": True},
            "cast_present": {"has_cast": True},
            "analysis_active": {"analysis_state": "queued"},
            "analysis_done": {"face_only_state": "done"},
            "decision_present": {"analysis_state": "done"},
            "attempts_exhausted": {"face_only_state": "failed"},
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                facts = {**COMPLETE_TELEGRAM, **change}
                self.assertEqual(face_only.qualify(facts), (False, reason))
                self.assertIn(reason, face_only.REASONS)

    def test_psycopg_boolean_strings_are_understood(self):
        truthy = {**COMPLETE_TELEGRAM, "fingerprint_complete": "t", "has_cast": "f"}
        self.assertEqual(face_only.qualify(truthy), (True, "eligible"))
        falsy = {**COMPLETE_TELEGRAM, "fingerprint_complete": "f"}
        self.assertEqual(face_only.qualify(falsy), (False, "fingerprint_incomplete"))

    def test_an_active_row_holds_the_slot_even_when_this_route_is_new(self):
        facts = {**COMPLETE_TELEGRAM, "face_only_state": None, "analysis_state": "processing"}
        self.assertEqual(face_only.qualify(facts), (False, "analysis_active"))

    def test_cast_and_terminal_rows_need_an_explicit_opt_in(self):
        with_cast = {**COMPLETE_TELEGRAM, "has_cast": True}
        self.assertEqual(face_only.qualify(with_cast, include_cast=True), (True, "eligible"))
        exhausted = {**COMPLETE_TELEGRAM, "face_only_state": "failed"}
        self.assertEqual(face_only.qualify(exhausted, retry_terminal=True), (True, "eligible"))
        done = {**COMPLETE_TELEGRAM, "face_only_state": "done"}
        self.assertEqual(face_only.qualify(done, retry_terminal=True), (True, "eligible"))


class PlanTest(unittest.TestCase):
    def test_the_plan_counts_and_never_lists(self):
        rows = [COMPLETE_TELEGRAM,
                {**COMPLETE_TELEGRAM, "id": "synthetic:film:2", "has_cast": True},
                {**COMPLETE_TELEGRAM, "id": "synthetic:film:3",
                 "fingerprint_complete": False}]
        conn = ScriptedConn(rules=[
            ("FROM videos", COHORT_COLUMNS,
             [tuple(row[key] for key in COHORT_COLUMNS) for row in rows])])
        plan = face_only.plan(conn, estimate=lambda count: {"films": count, "bytes": count * 55})
        self.assertEqual((plan["films_scanned"], plan["eligible"], plan["skipped_total"]),
                         (3, 1, 2))
        self.assertEqual(plan["skipped"], {"cast_present": 1, "fingerprint_incomplete": 1})
        self.assertEqual(plan["source_bytes_upper_bound"], 55_000_000)
        self.assertEqual(plan["cost"], {"films": 1, "bytes": 55})
        self.assertEqual(conn.writes(), [])
        # The cohort scan plus one verdict read for the whole duplicate table: bounded by
        # the number of passes, never by the number of films.
        self.assertEqual(len(conn.statements), 2)
        self.assertEqual(len(conn.find("FROM video_duplicate_decisions")[1]), 2)

    def test_a_failed_database_row_is_not_read_as_a_decision(self):
        facts = {**COMPLETE_TELEGRAM, "face_only_state": "skipped", "has_decision": False}
        self.assertEqual(face_only.qualify(facts), (False, "decision_present"))


PROBE = "WHERE job_id = %s AND state = ANY(%s)"
EXISTING = "FROM video_face_analysis_jobs WHERE job_id = %s"
INSERT = "INSERT INTO video_face_analysis_jobs"
FINISH = "AND state = 'processing'"
CLOSED_QUEUED = "AND state = ANY(%s)"


class EnqueueTest(unittest.TestCase):
    def test_an_active_row_is_reported_and_left_alone(self):
        conn = ScriptedConn(rules=[
            ("pg_advisory_xact_lock", [], []),
            (PROBE, [], [("queued", "ml-frames-x")]),
        ])
        result = face_only.enqueue(conn, video_id="synthetic:film:1", frames_dir="/tmp/a")
        self.assertEqual((result["queued"], result["outcome"]), (False, "duplicate"))
        self.assertEqual(conn.writes_to("video_face_analysis_jobs"), [])
        self.assertIn("pg_advisory_xact_lock", " ".join(sql for sql, _p in conn.statements))

    def test_a_finished_row_is_not_renewed_without_opt_in(self):
        conn = ScriptedConn(rules=[
            (PROBE, [], []),
            (EXISTING, [], [("done", "ml-frames-old")]),
            (INSERT, [], []),
        ])
        result = face_only.enqueue(conn, video_id="synthetic:film:1", frames_dir="/tmp/new")
        self.assertFalse(result["queued"])
        self.assertEqual(result["outcome"], "terminal_done")
        self.assertEqual(result["stale_frames_dir"], "ml-frames-old")

    def test_renewal_reports_the_frames_the_previous_attempt_left(self):
        conn = ScriptedConn(rules=[
            (PROBE, [], []),
            (EXISTING, [], [("failed", "ml-frames-old")]),
            (INSERT, [], [("queued",)]),
        ])
        result = face_only.enqueue(conn, video_id="synthetic:film:1", frames_dir="/tmp/new",
                                  reuse_terminal=True)
        self.assertTrue(result["queued"])
        self.assertEqual(result["stale_frames_dir"], "ml-frames-old")
        _sql, params = conn.find(INSERT)
        self.assertIn("done", params[-1])  # the renewal list, not the default one

    def test_the_filed_row_carries_the_face_only_source(self):
        conn = ScriptedConn(rules=[(INSERT, [], [("queued",)])])
        result = face_only.enqueue(conn, video_id="synthetic:film:1", frames_dir="/tmp/new",
                                  run_id="fo-run")
        sql, params = conn.find(INSERT)
        self.assertIn("video_face_analysis_jobs", sql)
        self.assertEqual(params[1], "synthetic:film:1")
        self.assertEqual(params[3], face_only.FACE_ONLY_SOURCE)
        self.assertEqual(params[4], "fo-run")
        self.assertTrue(result["queued"])

    def test_no_statement_of_this_route_touches_a_fingerprint(self):
        conn = ScriptedConn(rules=[("ON CONFLICT (job_id) DO UPDATE", [], [("queued",)])])
        face_only.enqueue(conn, video_id="synthetic:film:1", frames_dir="/tmp/new")
        for sql, _params in conn.statements:
            for table in PROTECTED_TABLES:
                self.assertFalse(_is_write_for(sql, table), f"{table} written by {sql[:60]}")


class LifecycleTest(unittest.TestCase):
    def test_playback_yield_keeps_the_attempt(self):
        conn = ScriptedConn(rules=[("GREATEST(attempts - 1, 0)", [], [("fo-1",)])])
        self.assertTrue(face_only.defer_for_playback(conn, "fo-1"))
        sql, _params = conn.statements[0]
        self.assertIn("state = 'queued'", sql)
        self.assertIn("GREATEST(attempts - 1, 0)", sql)

    def test_the_retry_ladder_waits_like_the_phash_route(self):
        """The delay is written into the row, never slept through.

        raport-review59-2612 B5: this ladder used to call ``sleep`` while the caller still
        held the claimed row, so the retry cost a row lock for two minutes and a crash
        during the sleep rolled the re-queue back and left the row ``processing``. The
        assertions are on the statement now: the row is queued again, and ``available_at``
        says when it may be taken.
        """
        from common.phash_jobs import MAX_ATTEMPTS

        for attempts, expected in ((1, 30.0), (2, 120.0), (MAX_ATTEMPTS - 1, 120.0)):
            conn = ScriptedConn()
            result = face_only.retry_or_exhaust(conn, {"job_id": "fo-1", "attempts": attempts},
                                                error="timeout")
            self.assertEqual((result["state"], result["delay_seconds"]),
                             ("queued", expected))
            sql, params = conn.find("available_at")
            self.assertIn("state = 'queued'", sql)
            self.assertEqual(params, ("timeout", expected, "fo-1"))
            self.assertEqual(conn.commits, 1,
                             "the retry is a committed fact before the caller can die")

        conn = ScriptedConn(rules=[("state = 'processing'", [], [("fo-1",)])])
        result = face_only.retry_or_exhaust(conn, {"job_id": "fo-1", "attempts": MAX_ATTEMPTS},
                                            error="timeout")
        self.assertEqual((result["state"], result["reason"]),
                         ("failed", "attempts_exhausted"))
        _sql, params = conn.statements[0]
        self.assertEqual(params[0], "failed")  # the ceiling closes the row for good
        self.assertEqual(conn.commits, 1, "and the closure is not left to the caller either")
        self.assertEqual(params[2], "attempts_exhausted")

    def test_cancellation_reports_the_spend_and_refunds_nothing(self):
        conn = ScriptedConn(rules=[("state = 'processing'", [], [])])
        result = face_only.cancel(conn, "fo-1", reason="operator", bytes_charged=7_000_000,
                                 attempts=1)
        self.assertEqual(result["refunded_bytes"], 0)
        self.assertEqual(result["bytes_charged"], 7_000_000)
        self.assertEqual(result["reason"], "cancelled:operator")

    def test_a_row_nobody_holds_is_still_closed(self):
        # ``finish`` only closes a held row, so the queued fallback has to answer.
        conn = ScriptedConn(rules=[(FINISH, [], []), (CLOSED_QUEUED, [], [("fo-1",)])])
        result = face_only.cancel(conn, "fo-1", reason="sigterm")
        self.assertTrue(result["closed"])
        self.assertTrue(any("state = 'skipped'" in sql for sql, _p in conn.statements))
        self.assertIn("WHERE job_id = %s AND state = ANY(%s)", conn.statements[-1][0])

    def test_the_ledger_is_never_told_to_give_bytes_back(self):
        import inspect

        from common import telegram_transfer_budget

        source = inspect.getsource(face_only)
        self.assertNotIn("refund_telegram_fingerprint_bytes", source)
        self.assertTrue(hasattr(telegram_transfer_budget,
                                "refund_telegram_fingerprint_bytes"))


class RunTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="face-only-frames-")
        self.created: list[str] = []
        self.dropped: list[str] = []

    def tearDown(self):
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)

    def _extractor(self, outcomes):
        def extract(*, video_id, duration, frames_dir, cache_id):
            self.created.append(frames_dir)
            os.makedirs(frames_dir, exist_ok=True)
            return outcomes.pop(0)
        return extract

    def _drop(self, path):
        self.dropped.append(path)
        import shutil

        shutil.rmtree(path, ignore_errors=True)
        return True

    def _run(self, facts, outcomes, **kwargs):
        conn = kwargs.pop("conn", ScriptedConn())
        filed = []
        with patch.object(face_only, "enqueue",
                          side_effect=lambda *_a, **kw: (filed.append(kw),
                                                          {"queued": True,
                                                           "outcome": "queued",
                                                           "job_id": "fo-1",
                                                           "stale_frames_dir": None})[1]):
            tally = face_only.run(conn, facts=facts, extractor=self._extractor(outcomes),
                                  frames_root=self.root, drop=self._drop, **kwargs)
        return tally, filed

    def test_a_dry_run_looks_but_never_creates_or_writes(self):
        tally, filed = self._run([COMPLETE_TELEGRAM], [], execute=False)
        self.assertEqual((tally["dry_run"], tally["eligible"], tally["queued"]),
                         (True, 1, 0))
        self.assertEqual(self.created, [])
        self.assertEqual(filed, [])
        self.assertEqual(os.listdir(self.root), [])

    def test_non_qualifying_films_are_skipped_with_their_reason(self):
        facts = [{**COMPLETE_TELEGRAM, "id": "synthetic:film:2", "has_cast": True},
                 {**COMPLETE_TELEGRAM, "id": "synthetic:film:3",
                  "fingerprint_complete": False}]
        tally, _filed = self._run(facts, [], execute=True)
        self.assertEqual(tally["eligible"], 0)
        self.assertEqual(tally["by_reason"],
                         {"cast_present": 1, "fingerprint_incomplete": 1})
        self.assertEqual(self.created, [])

    def test_many_moments_are_handed_to_the_row_that_needs_them(self):
        outcomes = [{"ok": True, "bytes_read": 0, "frames_written": 25}]
        tally, filed = self._run([COMPLETE_TELEGRAM], outcomes, execute=True)
        self.assertEqual((tally["queued"], tally["frames_kept"]), (1, 25))
        self.assertEqual(filed[0]["video_id"], "synthetic:film:1")
        self.assertEqual(filed[0]["frames_dir"], self.created[-1])
        # The row owns the frames now: this route must not delete what it filed.
        self.assertEqual(len(os.listdir(self.root)), 1)

    def test_a_failure_leaves_no_directory_and_charges_what_was_read(self):
        outcomes = [{"ok": False, "bytes_read": 123_456, "reason": "timeout"},
                    {"ok": False, "bytes_read": 0, "reason": "playback_deferred"}]
        tally, _filed = self._run([COMPLETE_TELEGRAM,
                                  {**COMPLETE_TELEGRAM, "id": "synthetic:film:2"}],
                                 outcomes, execute=True)
        self.assertEqual(tally["by_reason"]["timeout"], 1)
        self.assertEqual(tally["by_reason"]["playback_deferred"], 1)
        self.assertNotIn("queued", tally["by_reason"])
        self.assertEqual(tally["bytes_charged"], 123_456)
        self.assertEqual(tally["deferred"], 1)
        self.assertEqual(tally["queued"], 0)
        self.assertEqual(len(self.created), len(self.dropped))
        self.assertEqual(os.listdir(self.root), [])

    def test_frames_that_never_arrived_are_not_filed(self):
        outcomes = [{"ok": True, "bytes_read": 4_000_000, "frames_written": 0}]
        tally, filed = self._run([COMPLETE_TELEGRAM], outcomes, execute=True)
        self.assertEqual(tally["by_reason"]["no_frames_extracted"], 1)
        self.assertEqual(filed, [])
        self.assertEqual(len(self.dropped), 1)

    def test_the_shared_daily_allowance_stops_the_batch_and_says_what_is_left(self):
        facts = [{**COMPLETE_TELEGRAM, "id": f"synthetic:film:{index}"} for index in range(5)]
        outcomes = [{"ok": False, "bytes_read": 0, "reason": "daily_transfer_budget_exhausted"}]
        tally, _filed = self._run(facts, outcomes, execute=True)
        self.assertEqual(tally["stopped_reason"], "daily_transfer_budget_exhausted")
        self.assertEqual(tally["films_seen"], 1)
        self.assertEqual(tally["not_reached"], 4)

    def test_a_throwing_film_costs_the_run_nothing_but_its_directory(self):
        def extract(**kwargs):
            self.created.append(kwargs["frames_dir"])
            os.makedirs(kwargs["frames_dir"], exist_ok=True)
            raise OSError("source_unavailable")

        conn = ScriptedConn()
        tally = face_only.run(conn, facts=[COMPLETE_TELEGRAM], extractor=extract,
                              execute=True, frames_root=self.root, drop=self._drop)
        self.assertEqual(tally["by_reason"]["OSError"], 1)
        self.assertEqual(tally["queued"], 0)
        self.assertEqual(len(self.dropped), 1)
        self.assertEqual(conn.writes(), [])

    def test_a_cancelled_run_reports_the_films_it_never_reached(self):
        calls = iter([False, True])
        tally, _filed = self._run([COMPLETE_TELEGRAM,
                                  {**COMPLETE_TELEGRAM, "id": "synthetic:film:2"}],
                                  [{"ok": True, "bytes_read": 1, "frames_written": 3}],
                                  execute=True, cancel_requested=lambda: next(calls))
        self.assertTrue(tally["cancelled"])
        self.assertEqual((tally["films_seen"], tally["not_reached"]), (1, 1))

    def test_the_batch_cap_stops_at_the_films_this_run_filed(self):
        facts = [{**COMPLETE_TELEGRAM, "id": f"synthetic:film:{index}"} for index in range(4)]
        outcomes = [{"ok": True, "bytes_read": 1, "frames_written": 2} for _ in facts]
        tally, _filed = self._run(facts, outcomes, execute=True, max_films=2)
        self.assertEqual((tally["queued"], tally["films_seen"]), (2, 2))
        self.assertEqual(tally["stopped_reason"], "max_films")

    def test_the_extractor_is_asked_for_the_warm_cache_identity(self):
        asked: list[str] = []

        def extract(**kwargs):
            asked.append(kwargs["cache_id"])
            return {"ok": True, "bytes_read": 0, "frames_written": 1}

        with patch.object(face_only, "enqueue",
                          return_value={"queued": True, "outcome": "queued",
                                         "stale_frames_dir": None}):
            face_only.run(ScriptedConn(), facts=[COMPLETE_TELEGRAM], extractor=extract,
                         execute=True, frames_root=self.root, drop=self._drop)
        self.assertEqual(asked, [face_only.range_cache_id("synthetic:film:1")])


class ReportTest(unittest.TestCase):
    def test_identifiers_never_leave_the_report(self):
        payload = {
            "mode": "execute", "queued": 3, "bytes_charged": 123,
            "candidates": [{"video_id": "telegram:-100:200:300", "title": "someone"}],
            "rows": [{"frames_dir": "/data/cache/phash-ml-frames/ml-frames-deadbeef"}],
            "by_reason": {"eligible": 3, "cast_present": 1},
        }
        report = face_only.aggregates_only(payload)
        self.assertEqual(report["privacy_guard"], "clean")
        self.assertEqual(report["queued"], 3)
        self.assertNotIn("candidates", report)
        self.assertNotIn("rows", report)
        text = str(report)
        for forbidden in ("telegram:-100", "/data/", "deadbeef", "someone"):
            self.assertNotIn(forbidden, text)

    def test_a_sequence_leaves_as_a_count(self):
        report = face_only.aggregates_only(
            {"queued": 2, "skipped": {"fingerprint_incomplete": 2}})
        self.assertEqual(report["skipped"], {"fingerprint_incomplete": 2})

    def test_a_planted_identifier_is_rejected_loudly(self):
        report = face_only.aggregates_only({"run_id": "telegram:-100:200"})
        self.assertEqual(report["privacy_guard"], "rejected")
        report = face_only.aggregates_only({"hint": "/data/cache/phash-ranges"})
        self.assertEqual(report["privacy_guard"], "rejected")

    def test_every_reason_the_route_can_report_is_explained(self):
        produced = set(face_only.REASONS)
        for value in produced:
            self.assertTrue(face_only.REASONS[value].strip(), f"{value} has no description")
        # The strings the gates and the loop can actually emit, plus the phash error
        # codes the subprocess reports, all have to be in that vocabulary.
        emitted = {"eligible"}
        for facts in ({}, {"provider": "telegram", "duration": 1, "fingerprint_complete": True}):
            emitted.add(face_only.qualify(facts)[1])
        emitted |= {"queued", "duplicate", "terminal_done", "terminal_failed",
                    "terminal_skipped", "terminal_unknown", "extraction_failed",
                    "no_frames_extracted", "playback_deferred", "timeout",
                    "daily_transfer_budget_exhausted", "byte_budget_exhausted",
                    "source_unavailable", "invalid_video", "generation_failed",
                    "transfer_budget_unavailable", "frames_root_unavailable"}
        self.assertEqual(emitted - produced, set(), f"unexplained: {emitted - produced}")


if __name__ == "__main__":
    unittest.main()
