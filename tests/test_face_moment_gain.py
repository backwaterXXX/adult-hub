"""The post-0058 gain report, on synthetic rows and a scripted connection.

Nothing here reads ``.env``, touches a real frames tree or sends a byte anywhere: the
films are made-up identifiers, and the only filesystem work happens inside a private
temporary directory the test creates and removes. The point of the suite is that three
states which look alike are not interchangeable - no ledger, a ledger from before the
start time, and a run that measured zero - because a report that conflates them
overstates the gain. ``LedgerReadOnRealSchemaTest`` is the one class that wants a
database: it skips when no ``TEST_DATABASE_URL`` is configured, and otherwise writes
evidence through the production writers to prove the ledger read is valid SQL against
the migrated 0058 shape.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch
import io
import contextlib
import tempfile
import unittest

import common.face_moment_gain as gain
from common import face_only_analysis as face_only
from common.performer_gallery_matching import MatchSettings
from common.video_face_evidence import (
    certify_moments, film_ledgers, store_evidence, store_moments)

# Only the real-schema class wants a database, and ``pg_helper`` reads ``.env`` when it
# has no URL to work from, so the import is taken solely when one is configured.
try:
    if not os.getenv("TEST_DATABASE_URL"):
        raise ImportError("TEST_DATABASE_URL is not configured")
    from pg_helper import PgTestCase
except ImportError:
    PgTestCase = None

NOW = datetime(2026, 12, 25, 20, 0, tzinfo=timezone.utc)
START = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)
GAP = MatchSettings().minimum_frame_gap_seconds

COHORT_COLUMNS = ("id", "provider", "duration", "file_size_bytes", "playable_state",
                  "availability", "has_cast", "has_decision", "fingerprint_complete",
                  "phash_job_active", "analysis_state", "face_only_state", "stored_moments")
LEDGER_COLUMNS = ("video_id", "job_id", "run_number", "moments", "ledger_rows",
                  "oldest_at", "newest_at", "crop_bytes")
DECISION_COLUMNS = ("video_id", "job_id", "support", "level", "created_at")
HISTORY_COLUMNS = ("jobs", "avg_bytes", "avg_ms")


class Result:
    def __init__(self, rows, columns):
        self._rows = list(rows)
        self.columns = list(columns)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class ScriptedConn:
    """Answers each read from the first matching marker, and records what was asked.

    Markers are phrases that appear in exactly one of the statements the report sends:
    ``COHORT_SQL`` contains the evidence, decisions and phash-job tables as per-film
    sub-links, so a table name alone would answer a cohort scan with a ledger read.
    """

    def __init__(self, *, cohort=(), ledgers=(), decisions=(), history=(0, 0.0, 0.0)):
        rows = [_row(item, LEDGER_COLUMNS) for item in ledgers]
        claims = [_row(item, DECISION_COLUMNS) for item in decisions]
        self.rules = [
            ("avg_bytes", HISTORY_COLUMNS, [history]),
            ("moment_ordinal", LEDGER_COLUMNS, rows),
            ("support, level, created_at", DECISION_COLUMNS, claims),
            ("FROM videos v", COHORT_COLUMNS, list(cohort)),
        ]
        self.statements: list[str] = []
        self.read_only = "on"

    def execute(self, sql, params=None):
        head = " ".join(str(sql).split())[:40]
        self.statements.append(head.lower())
        for marker, columns, rows in self.rules:
            if marker in sql:
                return Result(rows, columns)
        if "SHOW transaction_read_only" in sql:
            return Result([(self.read_only,)], ("transaction_read_only",))
        return Result([], ())

    def rollback(self):
        self.statements.append("rollback")

    def close(self):
        self.statements.append("close")


class _FakeDb:
    """Stands in for ``common.db`` so no socket is ever opened."""

    def __init__(self, conn):
        self.conn = conn
        self.connects = 0

    def connect(self, url=None, **_kwargs):
        self.connects += 1
        self.conn.autocommit = True
        return self.conn


def film(video_id: str, **overrides) -> tuple:
    facts = {"id": video_id, "provider": "telegram", "duration": 900,
             "file_size_bytes": 80_000_000, "playable_state": "yes",
             "availability": "available", "has_cast": False, "has_decision": False,
             "fingerprint_complete": True, "phash_job_active": False,
             "analysis_state": None, "face_only_state": None, "stored_moments": 0}
    facts.update(overrides)
    return tuple(facts[key] for key in COHORT_COLUMNS)


def ledger(video_id: str, job_id: str, *, moments: int, at: datetime, run: int = 1,
           ledger_rows: int = 0, crop_bytes: int = 40_000) -> dict:
    return {"video_id": video_id, "job_id": job_id, "run_number": run, "moments": moments,
            "ledger_rows": ledger_rows, "oldest_at": at, "newest_at": at,
            "crop_bytes": crop_bytes}


def decision(video_id: str, job_id: str, support: int, at: datetime = NOW) -> dict:
    return {"video_id": video_id, "job_id": job_id, "support": support,
            "level": "candidate", "created_at": at}


def _row(item, columns):
    # A mapping for the code under test, a tuple for what a read would hand back.
    return tuple(item[key] for key in columns) if isinstance(item, dict) else item


class LedgerReadTest(unittest.TestCase):
    def test_the_read_asks_for_the_named_films_only_and_carries_no_write(self):
        conn = ScriptedConn(ledgers=[ledger("synthetic:film:a", "job-a", moments=2,
                                           at=START + timedelta(hours=1))])

        rows = film_ledgers(conn, video_ids=["synthetic:film:a", " "])

        self.assertEqual(rows[0]["video_id"], "synthetic:film:a")
        self.assertEqual(rows[0]["moments"], 2)
        self.assertEqual(rows[0]["newest_at"], START + timedelta(hours=1))
        self.assertEqual(len(conn.statements), 1)
        self.assertTrue(conn.statements[0].startswith("with newest as"))

    def test_a_cohort_without_ids_asks_the_database_nothing(self):
        conn = ScriptedConn()

        self.assertEqual(film_ledgers(conn, video_ids=["", None]), [])
        self.assertEqual(conn.statements, [])


class BucketTest(unittest.TestCase):
    def test_no_ledger_is_absent_and_not_a_zero(self):
        buckets = gain._film_buckets(gain.film_answers([], since=START),
                                    ["synthetic:film:a"])

        self.assertEqual(buckets[gain.ABSENT], 1)
        self.assertEqual(buckets[gain.ZERO], 0)

    def test_a_recorded_zero_is_a_measurement_and_not_a_blind_spot(self):
        entries = [ledger("synthetic:film:a", "fo-a", moments=0, ledger_rows=1,
                          at=START + timedelta(hours=1))]

        answers = gain.film_answers(entries, since=START)

        self.assertEqual(answers["synthetic:film:a"]["bucket"], gain.ZERO)

    def test_one_and_several_certified_moments_are_counted_apart(self):
        entries = [ledger("synthetic:film:one", "j1", moments=1, at=START + timedelta(hours=1)),
                   ledger("synthetic:film:two", "j2", moments=2, at=START + timedelta(hours=1)),
                   ledger("synthetic:film:many", "j3", moments=19,
                          at=START + timedelta(hours=1))]

        buckets = gain._film_buckets(gain.film_answers(entries, since=START),
                                     ["synthetic:film:one", "synthetic:film:two",
                                      "synthetic:film:many"])

        self.assertEqual(buckets[gain.ONE], 1)
        self.assertEqual(buckets[gain.TWO_OR_MORE], 2)
        self.assertEqual(buckets[gain.ZERO] + buckets[gain.ABSENT], 0)

    def test_the_two_moment_floor_is_the_gate_constant_not_a_new_number(self):
        self.assertEqual(gain.MIN_SUPPORT_FRAMES, 2)
        self.assertEqual(gain.NEEDS_A_LOOK, (gain.ABSENT, gain.LEGACY))

    def test_evidence_written_before_the_start_time_is_legacy_not_a_count(self):
        entries = [ledger("synthetic:film:old", "j1", moments=1, at=START - timedelta(days=3))]

        answers = gain.film_answers(entries, since=START)

        self.assertEqual(answers["synthetic:film:old"]["bucket"], gain.LEGACY)

    def test_a_legacy_row_never_becomes_a_measured_zero_even_with_no_moment(self):
        entries = [ledger("synthetic:film:old", "j1", moments=0, ledger_rows=1,
                          at=START - timedelta(seconds=1))]

        answers = gain.film_answers(entries, since=START)

        self.assertEqual(answers["synthetic:film:old"]["bucket"], gain.LEGACY)

    def test_a_row_of_unreadable_age_cannot_be_claimed_as_gain(self):
        entries = [ledger("synthetic:film:x", "j1", moments=5, at=START).copy()
                   | {"oldest_at": None, "newest_at": None}]

        answers = gain.film_answers(entries, since=START)

        self.assertEqual(answers["synthetic:film:x"]["bucket"], gain.LEGACY)

    def test_a_film_answers_once_however_many_jobs_wrote_it(self):
        entries = [ledger("synthetic:film:a", "job-old", moments=1,
                          at=START - timedelta(days=2), run=1),
                   ledger("synthetic:film:a", "job-new", moments=3,
                          at=START + timedelta(minutes=5), run=2)]

        answers = gain.film_answers(entries, since=START)
        buckets = gain._film_buckets(answers, ["synthetic:film:a"])

        self.assertEqual(answers["synthetic:film:a"]["bucket"], gain.TWO_OR_MORE)
        self.assertEqual(answers["synthetic:film:a"]["jobs"], 2)
        self.assertEqual(sum(buckets.values()), 1)

    def test_an_older_ledger_does_not_overwrite_a_newer_one(self):
        entries = [ledger("synthetic:film:a", "job-new", moments=4,
                          at=START + timedelta(hours=2)),
                   ledger("synthetic:film:a", "job-old", moments=1,
                          at=START - timedelta(hours=2))]

        answers = gain.film_answers(entries, since=START)

        self.assertEqual(answers["synthetic:film:a"]["bucket"], gain.TWO_OR_MORE)

    def test_two_ledgers_written_in_the_same_instant_pick_the_higher_run(self):
        entries = [ledger("synthetic:film:a", "job-b", moments=1, at=START, run=1),
                   ledger("synthetic:film:a", "job-a", moments=6, at=START, run=4)]

        answers = gain.film_answers(entries, since=START)

        self.assertEqual(answers["synthetic:film:a"]["moments"], 6)

    def test_an_undated_ledger_does_not_bury_a_dated_measurement(self):
        # A higher run is a weaker claim than a readable date: the row that cannot be
        # placed must lose the tie, or a measured gain disappears without being refused.
        dated = ledger("synthetic:film:a", "job-new", moments=3,
                       at=START + timedelta(hours=1), run=1)
        undated = ledger("synthetic:film:a", "job-old", moments=0, at=None, run=9)

        for entries in ([dated, undated], [undated, dated]):
            answers = gain.film_answers(entries, since=START)

            self.assertEqual(answers["synthetic:film:a"]["bucket"], gain.TWO_OR_MORE)
            self.assertEqual(answers["synthetic:film:a"]["jobs"], 2)

    def test_an_age_read_as_epoch_seconds_is_still_a_date(self):
        # ``common/db.py`` returns every timestamp as epoch seconds, so this - not a
        # datetime - is the shape the ledger read really hands over. Reading it as
        # unreadable would put every measured film into ``legacy_evidence``.
        epoch = int((START + timedelta(hours=1)).timestamp())

        for stamp in (epoch, float(epoch)):
            answers = gain.film_answers(
                [ledger("synthetic:film:a", "job-epoch", moments=2, at=stamp)], since=START)

            self.assertEqual(answers["synthetic:film:a"]["bucket"], gain.TWO_OR_MORE, stamp)
        old = int((START - timedelta(days=5)).timestamp())
        aged = gain.film_answers(
            [ledger("synthetic:film:b", "job-aged", moments=4, at=old)], since=START)

        self.assertEqual(aged["synthetic:film:b"]["bucket"], gain.LEGACY)

    def test_a_number_that_cannot_be_a_date_is_not_a_measurement(self):
        for stamp in (0, -62135596800, 2 ** 62):
            answers = gain.film_answers(
                [ledger("synthetic:film:x", "job-x", moments=3, at=stamp)], since=START)

            self.assertEqual(answers["synthetic:film:x"]["bucket"], gain.LEGACY, stamp)


class ProductionRuleTest(unittest.TestCase):
    """The report counts what the certifier left, so it cannot invent a moment."""

    def _entries(self, observations, video_id="synthetic:film:rule"):
        rows = certify_moments(observations, gap=GAP)["moments"]
        return [ledger(video_id, "job-1", moments=len(rows),
                       at=START + timedelta(hours=1))], rows

    def test_two_frames_inside_the_gap_are_one_moment_not_two(self):
        entries, rows = self._entries([
            {"timestamp": 10.0, "image_bytes": b"frame-a"},
            {"timestamp": 10.0 + (GAP / 2.0), "image_bytes": b"frame-b"},
        ])

        self.assertEqual(len(rows), 1)
        self.assertEqual(gain.film_answers(entries, since=START)[
            "synthetic:film:rule"]["bucket"], gain.ONE)

    def test_the_cover_and_a_repeated_frame_do_not_reach_the_report(self):
        entries, rows = self._entries([
            {"timestamp": 0.0, "image_bytes": b"cover"},
            {"timestamp": 120.0, "image_bytes": b"frame-a"},
            {"timestamp": 120.0, "image_bytes": b"frame-a"},
            {"timestamp": 600.0, "image_bytes": b"frame-b"},
        ])

        self.assertEqual(len(rows), 2)
        self.assertEqual(gain.film_answers(entries, since=START)[
            "synthetic:film:rule"]["bucket"], gain.TWO_OR_MORE)

    def test_a_run_that_certified_nothing_off_the_cover_stays_a_measured_zero(self):
        entries, rows = self._entries([
            {"timestamp": 0.0, "image_bytes": b"cover"},
            {"timestamp": 40.0, "image_bytes": b"near"},
            {"timestamp": 40.4, "image_bytes": b"nearer"},
        ])

        self.assertEqual(len(rows), 1)
        self.assertEqual(gain.film_answers(entries, since=START)[
            "synthetic:film:rule"]["bucket"], gain.ONE)


_Base = PgTestCase if PgTestCase is not None else unittest.TestCase


@unittest.skipIf(PgTestCase is None, "TEST_DATABASE_URL is not configured")
class LedgerReadOnRealSchemaTest(_Base):
    """The ledger read is SQL, so it has to meet a migrated PostgreSQL at least once.

    Everything above answers from a scripted connection, which proves the rules but
    cannot prove the statement parses against the 0058 shape. The rows here go in
    through the production writers, so the read is checked against what is actually
    stored, and the date split is checked against real ``created_at`` values.
    """

    FILMS = ("telegram:-100:7:701", "telegram:-100:7:702", "telegram:-100:7:703",
             "telegram:-100:7:704", "telegram:-100:7:999")
    JOBS = {"job-two": 0, "job-zero": 1, "job-old": 2, "job-keep": 3, "job-thin": 3}

    def _seed(self) -> None:
        """A ledger row hangs from a job and a job from a film, so both have to be there.

        The writers deliberately do not create the job they record for - in production
        the job already exists - so a test that invents a job id has to invent its parent
        too, otherwise the very first thing the read is checked against is a rejection.
        """
        with self.conn:
            for film in self.FILMS[:4]:
                self.conn.execute(
                    "INSERT INTO videos (id, provider, title) VALUES (%s, 'telegram', %s)"
                    " ON CONFLICT (id) DO NOTHING", (film, film))
            for job, index in self.JOBS.items():
                # One phash job per film and algorithm version, so the film with two
                # ledgers gets its second one under the version a re-run would use.
                version = "v2" if job == "job-thin" else "v1"
                self.conn.execute(
                    "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                    " decoder_profile, duration_us, submitted_by_user_id, state, job_kind)"
                    " VALUES (%s, %s, %s, 'resolver-ffmpeg-stash-v2', 3600000000, 'test',"
                    "         'done', 'phash') ON CONFLICT (id) DO NOTHING",
                    (job, self.FILMS[index], version))

    def _age(self, job_id: str, *, before: datetime) -> None:
        """Date the ledger one day ahead of the reporting cut-off, so it stays legacy when run.

        ``created_at`` is the write instant, so an age in days expired this fixture by itself: five
        days past the date this file was written, the "old" row stopped being older than ``since`` and
        was filed as a fresh measurement.  Anchoring it to the cut-off keeps the claim testable.
        """
        with self.conn:
            # ``common.db`` rewrites ``created_at = %s`` to ``to_timestamp(%s)``, which is the
            # connection's epoch-seconds convention, so the bound is an epoch and not a datetime.
            self.conn.execute(
                "UPDATE video_face_evidence SET created_at = %s - interval '1 day'"
                " WHERE job_id = %s", (before.timestamp(), job_id))

    def _written(self) -> list[dict]:
        self._seed()
        with self.conn:
            store_moments(self.conn, job_id="job-two", video_id=self.FILMS[0], run_number=3,
                          moments=[{"moment_ordinal": 1, "timestamp_seconds": 5.0,
                                    "image_bytes": b"AAAA"},
                                   {"moment_ordinal": 2, "timestamp_seconds": 40.0,
                                    "image_bytes": b"BBBB"}])
            store_moments(self.conn, job_id="job-zero", video_id=self.FILMS[1],
                          run_number=1, moments=[])
            store_evidence(self.conn, job_id="job-old", video_id=self.FILMS[2],
                           timestamp_seconds=12.0, box_min_side=200, image_bytes=b"CCCC")
            store_evidence(self.conn, job_id="job-keep", video_id=self.FILMS[3],
                           timestamp_seconds=9.0, box_min_side=200, image_bytes=b"DDDD")
            store_moments(self.conn, job_id="job-thin", video_id=self.FILMS[3], run_number=2,
                          moments=[{"moment_ordinal": 1, "timestamp_seconds": 60.0,
                                    "image_bytes": b"EEEE"}])
        self._age("job-old", before=START)
        self._age("job-keep", before=START)
        return film_ledgers(self.conn, video_ids=list(self.FILMS), limit=50)

    def test_the_statement_reads_what_the_production_writer_left_behind(self):
        entries = {row["video_id"]: row for row in self._written()}

        self.assertEqual(entries[self.FILMS[0]]["moments"], 2)
        self.assertEqual(entries[self.FILMS[0]]["run_number"], 3)
        self.assertEqual(entries[self.FILMS[1]]["moments"], 0)
        self.assertEqual(entries[self.FILMS[1]]["ledger_rows"], 1)
        self.assertNotIn(self.FILMS[4], entries, "a film with no ledger must stay missing")
        answers = gain.film_answers(list(entries.values()), since=START)
        self.assertEqual(answers[self.FILMS[0]]["bucket"], gain.TWO_OR_MORE)
        self.assertEqual(answers[self.FILMS[1]]["bucket"], gain.ZERO)
        self.assertEqual(answers[self.FILMS[2]]["bucket"], gain.LEGACY)

    def test_a_newer_job_answers_for_a_film_even_when_an_older_one_measured_more(self):
        entries = [row for row in self._written() if row["video_id"] == self.FILMS[3]]

        self.assertEqual(len(entries), 2, "one film, two jobs: both must come back")
        answer = gain.film_answers(entries, since=START)[self.FILMS[3]]
        self.assertEqual(answer["bucket"], gain.ONE)
        self.assertEqual(answer["jobs"], 2)

    def test_the_read_is_a_single_statement_and_carries_no_write(self):
        statements = []
        probe = self.conn

        class _Spy:
            def execute(self, sql, params=None):
                statements.append(" ".join(str(sql).split())[:40].lower())
                return probe.execute(sql, params)

        written = self._written()
        rows = film_ledgers(_Spy(), video_ids=[self.FILMS[0]], limit=10)

        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith("with newest as"), statements[0])
        self.assertEqual([row["moments"] for row in rows], [2], written)


class SupportSplitTest(unittest.TestCase):
    def test_a_claim_of_several_moments_backed_by_the_ledger_is_the_gain(self):
        answers = gain.film_answers(
            [ledger("synthetic:film:a", "job-1", moments=5, at=START + timedelta(hours=1))],
            since=START)

        split = gain.support_split(answers, [decision("synthetic:film:a", "job-1", 5)])

        self.assertEqual(split["backed_by_ledger"], 1)
        self.assertEqual(split["ledger_thin"], 0)
        self.assertEqual(split["legacy_claimed_multi"], 0)

    def test_a_thin_new_ledger_is_reported_rather_than_rounded_up(self):
        answers = gain.film_answers(
            [ledger("synthetic:film:a", "job-1", moments=1, at=START + timedelta(hours=1))],
            since=START)

        split = gain.support_split(answers, [decision("synthetic:film:a", "job-1", 9)])

        self.assertEqual(split["ledger_thin"], 1)
        self.assertEqual(split["backed_by_ledger"], 0)

    def test_old_evidence_that_claimed_several_moments_is_not_counted_as_a_loss(self):
        answers = gain.film_answers(
            [ledger("synthetic:film:a", "job-1", moments=1, at=START - timedelta(days=5))],
            since=START)

        split = gain.support_split(answers, [decision("synthetic:film:a", "job-1", 21)])

        self.assertEqual(split["legacy_claimed_multi"], 1)
        self.assertEqual(split["ledger_thin"], 0)

    def test_a_claim_without_any_durable_record_is_counted_once_per_decision(self):
        split = gain.support_split({}, [decision("synthetic:film:a", "job-1", 3),
                                        decision("synthetic:film:a", "job-2", 4)])

        self.assertEqual(split["claimed_without_ledger"], 1)  # one film, one answer
        self.assertEqual(split["claimed_two_or_more"], 1)
        self.assertEqual(split["decisions"], 2)
        self.assertEqual(split["films_with_decisions"], 1)

    def test_a_single_moment_claim_says_nothing_about_the_two_moment_gate(self):
        split = gain.support_split({}, [decision("synthetic:film:a", "job-1", 1)])

        self.assertEqual(split["decisions"], 1)
        self.assertEqual(split["claimed_two_or_more"], 0)


class MeasureTest(unittest.TestCase):
    def test_the_report_is_unique_films_and_keeps_unknown_out_of_zero(self):
        cohort = [film("synthetic:film:a"), film("synthetic:film:b"),
                  film("synthetic:film:c"), film("synthetic:film:d"),
                  film("synthetic:film:e", has_decision=True)]
        ledgers = [ledger("synthetic:film:a", "job-a", moments=3, at=START + timedelta(hours=1)),
                   ledger("synthetic:film:b", "job-b", moments=0, ledger_rows=1,
                          at=START + timedelta(hours=1)),
                   ledger("synthetic:film:c", "job-c", moments=1, at=START - timedelta(hours=1)),
                   ledger("synthetic:film:f", "job-f", moments=9, at=START + timedelta(hours=1))]
        conn = ScriptedConn(cohort=cohort, ledgers=ledgers,
                            decisions=[decision("synthetic:film:a", "job-a", 3)],
                            history=(941, 71_300_000.0, 171_200.0))

        payload = gain.measure(conn, video_ids=["synthetic:film:a", "synthetic:film:b",
                                                "synthetic:film:c", "synthetic:film:d",
                                                "synthetic:film:e", "synthetic:film:f",
                                                "synthetic:film:f"], since=START)

        buckets = payload["buckets"]
        self.assertEqual(payload["films_requested"], 6)  # a repeated id is one film
        self.assertEqual(buckets[gain.TWO_OR_MORE], 2)   # a and f, once each
        self.assertEqual(buckets[gain.ZERO], 1)          # b wrote a measured zero
        self.assertEqual(buckets[gain.LEGACY], 1)        # c has pre-start evidence
        self.assertEqual(buckets[gain.ABSENT], 2)        # d and e have no ledger
        self.assertEqual(buckets[gain.ONE], 0)
        self.assertEqual(sum(buckets.values()), 6)
        self.assertEqual(payload["unique_films_with_two_or_more"], 2)
        self.assertEqual(payload["max_moments_for_one_film"], 9)
        self.assertEqual(payload["support"]["backed_by_ledger"], 1)
        self.assertEqual(payload["films_needing_a_look"], 3)  # absent + legacy

    def test_a_film_not_in_the_catalog_is_reported_as_unknown_not_as_zero(self):
        conn = ScriptedConn(cohort=[film("synthetic:film:a")], ledgers=[],
                            history=(941, 71_300_000.0, 171_200.0))

        payload = gain.measure(conn, video_ids=["synthetic:film:a", "synthetic:film:ghost"],
                               since="2026-12-25T15:00:00+00:00")

        self.assertEqual(payload["films_known"], 1)
        self.assertEqual(payload["films_unknown_id"], 1)
        self.assertEqual(payload["buckets"][gain.ABSENT], 2)

    def test_the_eligibility_uses_the_production_gates(self):
        conn = ScriptedConn(
            cohort=[film("synthetic:film:a"), film("synthetic:film:b", has_decision=True),
                    film("synthetic:film:c", fingerprint_complete=False)],
            ledgers=[], history=(941, 71_300_000.0, 171_200.0))

        payload = gain.measure(conn, video_ids=["synthetic:film:a", "synthetic:film:b",
                                                "synthetic:film:c"], since=START)

        self.assertEqual(payload["eligible_now"], 1)
        self.assertEqual(payload["skipped"].get("decision_present"), 1)
        self.assertEqual(payload["skipped"].get("fingerprint_incomplete"), 1)

    def test_transfer_cost_is_measured_from_finished_jobs_when_there_are_any(self):
        conn = ScriptedConn(cohort=[film("synthetic:film:a")], ledgers=[],
                            history=(941, 71_300_000.0, 171_200.0))

        transfer = gain.measure(conn, video_ids=["synthetic:film:a"],
                                since=START)["transfer"]

        self.assertTrue(transfer["measurable"])
        self.assertEqual(transfer["films_to_look_at"], 1)
        self.assertGreater(transfer["bytes"], 0)
        self.assertIn("finished jobs", transfer["basis"])

    def test_an_empty_history_is_declared_unmeasurable_rather_than_free(self):
        conn = ScriptedConn(cohort=[film("synthetic:film:a")], ledgers=[], history=(0, 0, 0))

        payload = gain.measure(conn, video_ids=["synthetic:film:a"], since=START)

        self.assertFalse(payload["transfer"]["measurable"])
        self.assertIsNone(payload["transfer"]["bytes"])
        self.assertIn("no finished phash job", payload["transfer"]["basis"])

    def test_an_empty_cohort_is_refused_instead_of_reporting_zero_gain(self):
        with self.assertRaises(ValueError):
            gain.measure(ScriptedConn(), video_ids=[], since=START)

    def test_a_missing_or_unparseable_start_time_is_refused(self):
        for value in ("", "not-a-date", None):
            with self.assertRaises(ValueError):
                gain.measure(ScriptedConn(), video_ids=["synthetic:film:a"], since=value)

    def test_a_naive_start_time_is_read_in_the_machine_zone(self):
        moment = gain.normalise_since("2026-12-25 15:00")

        self.assertIsNotNone(moment.tzinfo)
        self.assertEqual(moment.hour, 15)


class PrivacyTest(unittest.TestCase):
    def test_the_payload_holds_counts_and_survives_the_printed_allowlist(self):
        conn = ScriptedConn(
            cohort=[film("telegram:-100:9:9001")],
            ledgers=[ledger("telegram:-100:9:9001", "fo-a", moments=4,
                            at=START + timedelta(hours=1))],
            decisions=[decision("telegram:-100:9:9001", "fo-a", 4)],
            history=(941, 71_300_000.0, 171_200.0))

        printed = face_only.aggregates_only(
            gain.measure(conn, video_ids=["telegram:-100:9:9001"], since=START))

        text = json.dumps(printed, sort_keys=True)
        self.assertEqual(printed["privacy_guard"], "clean")
        self.assertNotIn("telegram:-100", text)
        self.assertNotIn("fo-a", text)
        self.assertNotIn("video_id", text)
        self.assertEqual(printed["buckets"][gain.TWO_OR_MORE], 1)
        self.assertEqual(printed["support"]["backed_by_ledger"], 1)
        self.assertTrue(printed["transfer"]["measurable"])

    def test_no_statement_of_this_report_is_a_write(self):
        conn = ScriptedConn(cohort=[film("synthetic:film:a")],
                            ledgers=[ledger("synthetic:film:a", "job-a", moments=2,
                                            at=START + timedelta(hours=1))])

        gain.measure(conn, video_ids=["synthetic:film:a"], since=START)

        self.assertEqual(conn.statements, [head for head in conn.statements
                                           if head.startswith(("select", "with"))])


class ReadOnlySessionTest(unittest.TestCase):
    def test_the_session_is_opened_read_only_and_ended_with_a_rollback(self):
        conn = ScriptedConn()

        session = gain.read_only_session(_FakeDb(conn), "dbname=synthetic")
        gain.close_session(session)

        heads = [head.lower() for head in conn.statements]
        self.assertTrue(heads[0].startswith("begin read only"))
        self.assertIn("show transaction_read_only", heads)
        self.assertIn("rollback", heads)
        self.assertNotIn("commit", heads)

    def test_a_session_the_server_does_not_declare_read_only_is_closed_and_refused(self):
        conn = ScriptedConn()
        conn.read_only = "off"

        with self.assertRaises(RuntimeError):
            gain.read_only_session(_FakeDb(conn), "dbname=synthetic")

        self.assertIn("close", conn.statements)


class GuardTest(unittest.TestCase):
    def setUp(self):
        from tools import report_face_moment_gain as tool
        self.tool = tool

    def test_the_guard_refuses_a_write_before_it_reaches_any_connection(self):
        inner = ScriptedConn()
        guarded = self.tool.ReadOnlyConn(inner)

        for statement in ("INSERT INTO video_face_evidence VALUES (1)",
                          "DELETE FROM video_face_evidence WHERE job_id = %s",
                          "UPDATE videos SET playable = 0",
                          "CREATE INDEX loud ON videos (id)",
                          "CALL something()"):
            with self.assertRaises(RuntimeError):
                guarded.execute(statement)

        self.assertEqual(inner.statements, [])

    def test_the_guard_still_carries_reads(self):
        inner = ScriptedConn(cohort=[film("synthetic:film:a")])
        guarded = self.tool.ReadOnlyConn(inner)

        guarded.execute("SELECT v.id FROM videos v WHERE v.id = ANY(%s)", (["x"],))

        self.assertEqual(len(inner.statements), 1)


class ToolTest(unittest.TestCase):
    def setUp(self):
        from tools import report_face_moment_gain as tool
        self.tool = tool
        self.tmp = tempfile.mkdtemp(prefix="moments-gain-")
        os.chmod(self.tmp, 0o700)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _ids_file(self, lines):
        path = Path(self.tmp) / "cohort.ids"
        path.write_text("\n".join(lines) + "\n")
        path.chmod(0o600)
        return path

    def test_ids_are_read_from_a_file_deduplicated_and_capped(self):
        path = self._ids_file(["synthetic:film:a", "# a comment", "synthetic:film:b,",
                               "synthetic:film:a", "", "synthetic:film:c"])

        self.assertEqual(self.tool.read_ids(path),
                         ["synthetic:film:a", "synthetic:film:b", "synthetic:film:c"])
        self.assertEqual(self.tool.read_ids(path, limit=2),
                         ["synthetic:film:a", "synthetic:film:b"])

    def test_the_written_report_is_readable_by_its_owner_only_and_leaves_no_temp(self):
        destination = self.tool.write_report({"ok": True, "buckets": {gain.ZERO: 1}},
                                             Path(self.tmp) / "out" / "gain.json")

        self.assertTrue(destination.exists())
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list((Path(self.tmp) / "out").glob(".gain-*")), [])

    def test_a_cohort_without_ids_is_refused_before_any_connection(self):
        with patch.object(self.tool, "db") as fake_db:
            result = self.tool.build(_args(video_ids=[], since=START.isoformat()))

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "no_ids")
        fake_db.connect.assert_not_called()

    def test_a_missing_start_time_is_refused_before_any_connection(self):
        with patch.object(self.tool, "db") as fake_db:
            result = self.tool.build(_args(video_ids=["synthetic:film:a"], since=""))

        self.assertEqual(result["reason"], "no_start_time")
        fake_db.connect.assert_not_called()

    def test_the_command_line_emits_aggregates_and_reads_only(self):
        conn = ScriptedConn(
            cohort=[film("telegram:-100:9:9001"), film("telegram:-100:9:9002")],
            ledgers=[ledger("telegram:-100:9:9001", "fo-a", moments=2,
                            at=START + timedelta(hours=1)),
                     ledger("telegram:-100:9:9002", "fo-b", moments=0, ledger_rows=1,
                            at=START + timedelta(hours=1))],
            decisions=[decision("telegram:-100:9:9001", "fo-a", 2)],
            history=(941, 71_300_000.0, 171_200.0))
        destination = Path(self.tmp) / "gain.json"

        with patch.object(self.tool, "db", _FakeDb(conn)), contextlib.redirect_stdout(io.StringIO()):
            code = self.tool.main(["--video-id", "telegram:-100:9:9001",
                                   "--video-id", "telegram:-100:9:9002",
                                   "--since", START.isoformat(),
                                   "--db-url", "dbname=synthetic", "--out", str(destination)])

        self.assertEqual(code, 0)
        printed = json.loads(destination.read_text())
        self.assertEqual(printed["privacy_guard"], "clean")
        self.assertEqual(printed["buckets"][gain.TWO_OR_MORE], 1)
        self.assertEqual(printed["buckets"][gain.ZERO], 1)
        self.assertNotIn("9001", json.dumps(printed, default=str))
        self.assertTrue(all(head.startswith(("begin", "select", "show", "set", "with",
                                             "rollback", "close"))
                            for head in conn.statements))

    def test_the_command_line_can_take_the_cohort_from_a_file(self):
        conn = ScriptedConn(cohort=[film("synthetic:film:a")], ledgers=[],
                            history=(941, 71_300_000.0, 171_200.0))
        path = self._ids_file(["synthetic:film:a"])

        with patch.object(self.tool, "db", _FakeDb(conn)), contextlib.redirect_stdout(io.StringIO()):
            code = self.tool.main(["--ids-file", str(path), "--since", "2026-12-25T15:00",
                                   "--db-url", "dbname=synthetic"])

        self.assertEqual(code, 0)
        self.assertTrue(any("FROM videos v" in head or head.startswith("select v.id")
                            for head in conn.statements))


class _Args:
    """What argparse would hand ``build`` for a given invocation."""

    def __init__(self, **kwargs):
        self.video_id = kwargs.pop("video_ids", [])
        self.ids_file = kwargs.pop("ids_file", None)
        self.since = kwargs.pop("since")
        self.include_cast = False
        self.retry_terminal = False
        self.limit = 5000
        self.history_days = 30
        self.db_url = "dbname=synthetic"
        for key, value in kwargs.items():
            setattr(self, key, value)


def _args(**kwargs):
    return _Args(**kwargs)


if __name__ == "__main__":
    unittest.main()
