"""Regression tests for the read-only catalog coverage aggregate.

The figures this module publishes are the ones an operator plans a scan from, so the
tests pin the arithmetic rather than the SQL: a film counts once whatever its job and
decision rows say, only the identity authority's ``identical`` verdict removes a film
from the denominator, a completion that stored nothing is never called progress, and a
number that was never measured stays missing instead of becoming a zero.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from common import material_relation
from common import ml_catalog_coverage as coverage
from pg_helper import PgTestCase

GENERATOR = "synthetic-generator-v1"
DECODER = "resolver-ffmpeg-stash-v2"
# A pair five bits apart sits inside the near band (similar) but outside the identical
# band; the pool values are pairwise farther apart than the near band, so nothing a
# fixture happens to share can look like proof of identity.
NEAR_LEFT = "0000000000000000"
NEAR_RIGHT = "000000000000001f"
POOL = (NEAR_LEFT, "ffffffffffffffff", "0f0f0f0f0f0f0f0f", "f0f0f0f0f0f0f0f0")
IDS = ("pc:one", "pc:two", "pc:three")
# The ledger accepts a run token only in the shape the writer produces (migration 0060).
RUN_TOKEN = "0a1b2c3d4e5f60718090a0b0c0d0e0f0"
WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "CREATE", "ALTER", "DROP")
# Bookkeeping statements the read sends around its aggregates.
HOUSEKEEPING = ("SET ", "SHOW ", "SAVEPOINT", "RELEASE", "ROLLBACK", "SELECT set_config")


class Recorded:
    """Wraps the connection so every statement the module sends is counted."""

    def __init__(self, inner, sink):
        self._inner = inner
        self._sink = sink

    def __setattr__(self, name, value):
        if name in ("_inner", "_sink"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._inner, name, value)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def execute(self, sql, params=None):
        self._sink.append(" ".join(str(sql).split()))
        return self._inner.execute(sql, params)


def recorded_read(read):
    """Run one coverage read, returning (all statements, aggregate reads, response body)."""
    seen: list[str] = []
    real_connect = coverage.db.connect

    def connect(url):
        return Recorded(real_connect(url), seen)

    with patch.object(coverage.db, "connect", connect):
        body = read()
    reads = [sql for sql in seen if not sql.startswith(HOUSEKEEPING)]
    return seen, reads, body


class CoverageFixture(PgTestCase):
    """Six synthetic films: five fingerprinted, one hidden duplicate, one answered."""

    def setUp(self) -> None:
        super().setUp()
        self.next_id = 0
        self.fixture()

    # ------------------------------------------------------------------ seeding

    def film(self, *, phash, duration=600, scene=None, generator=GENERATOR, title="synthetic film"):
        self.next_id += 1
        video_id = f"synthetic:cov:{self.next_id}"
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable, file_size_bytes,"
                " scene_match_source, scene_match_external_id)"
                " VALUES (%s,'telegram',%s,%s,1,55000000,%s,%s)",
                (video_id, title, duration, 'tg' if scene else None,
                 f"scene-{scene}" if scene else None))
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                " VALUES (%s,'PHASH',%s) ON CONFLICT DO NOTHING", (video_id, phash))
            self.conn.execute(
                "INSERT INTO video_phash_provenance (video_id, fingerprint, generator_version,"
                " decoder_profile, submitted_by_user_id) VALUES (%s,%s,%s,%s,'synthetic')",
                (video_id, phash, generator, DECODER))
        return video_id

    def hide(self, loser, keeper, *, state="active"):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id,"
                " state, created_at, snapshot, evidence)"
                " VALUES (%s,%s,'synthetic-op',%s,CURRENT_TIMESTAMP,'{}','')",
                (loser, keeper, state))

    def job(self, job_id, video_id, *, state="done", source="phash-generation",
            started_hours=None, finished_hours=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
                " attempts, source_kind, started_at, finished_at)"
                " VALUES (%s,%s,%s,%s,1,%s,"
                " CASE WHEN %s::double precision IS NULL THEN NULL"
                "      ELSE CURRENT_TIMESTAMP - %s * interval '1 hour' END,"
                " CASE WHEN %s::double precision IS NULL THEN NULL"
                "      ELSE CURRENT_TIMESTAMP - %s * interval '1 hour' END)",
                (job_id, video_id, f"/tmp/frames/{job_id}", state, source,
                 started_hours, started_hours, finished_hours, finished_hours))
        return job_id

    def job_at(self, job_id, video_id, *, finished, started, state="done",
               source="phash-generation"):
        """A completion at an absolute moment, for pinning the window's own edges."""
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
                " attempts, source_kind, started_at, finished_at) VALUES (%s,%s,%s,%s,1,%s,%s,%s)",
                (job_id, video_id, f"/tmp/frames/{job_id}", state, source, started, finished))
        return job_id

    def decision(self, job_id, video_id, *, performer, level="candidate", frames_in=25,
                 faces_usable=3, without_face=0, run_token=RUN_TOKEN, phash_job_id=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_face_decisions (job_id, phash_job_id, analysis_job_id,"
                " video_id, model_version, level, reason, performer_id, score, score_margin,"
                " threshold, required_margin, support, frames_in, frames_without_face,"
                " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable, run_token)"
                " VALUES (%s,%s,%s,%s,'buffalo_l',%s,'unambiguous',%s,0.81,0.12,0.7,0.05,2,%s,%s,"
                " 0,0,0,%s,%s)",
                (job_id, phash_job_id, job_id, video_id, level, performer, frames_in, without_face,
                 faces_usable, run_token))

    def evidence(self, job_id, video_id, *, moments=2):
        for ordinal in range(1, moments + 1):
            with self.conn:
                self.conn.execute(
                    "INSERT INTO video_face_evidence (job_id, analysis_job_id, video_id,"
                    " timestamp_seconds, box_min_side, detector_score, image_bytes, image_sha256,"
                    " model_version, run_number, moment_ordinal)"
                    " VALUES (%s,%s,%s,%s,96,0.9,%s,NULL,'buffalo_l',1,%s)",
                    (job_id, job_id, video_id, float(ordinal) * 5, b"\x01", ordinal))

    def phash_job(self, job_id, video_id, *, bytes_read=1_048_576, finished_hours=2,
                  source="phash-generation", job_kind="phash", decoder=DECODER,
                  algorithm="phash-v1"):
        # The one row per (film, algorithm, decoder, kind) is what the queue's own unique
        # index allows, so a second attempt at the same film is spelled as another profile.
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
                " duration_us, submitted_by_user_id, state, job_kind, source_kind, bytes_read,"
                " finished_at) VALUES (%s,%s,%s,%s,600000000,'synthetic','done',%s,%s,"
                " %s::bigint, CURRENT_TIMESTAMP - %s * interval '1 hour')",
                (job_id, video_id, algorithm, decoder, job_kind, source, bytes_read,
                 finished_hours))

    def phash_job_at(self, job_id, video_id, *, bytes_read, finished, job_kind="phash",
                     decoder=DECODER, source="phash-generation"):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
                " duration_us, submitted_by_user_id, state, job_kind, source_kind, bytes_read,"
                " finished_at) VALUES (%s,%s,'phash-v1',%s,600000000,'synthetic','done',%s,%s,"
                " %s::bigint, %s)",
                (job_id, video_id, decoder, job_kind, source, bytes_read, finished))

    def audit(self, *, video_id, performer, mode, outcome, source="phash-generation",
              reverted=False, job_id="j-a1"):
        with self.conn:
            self.conn.execute(
                "INSERT INTO face_cast_decisions_audit (batch_id, job_id, video_id, performer_id,"
                " performer_name, source_kind, mode, outcome, reason, decided_by, reverted_at)"
                " VALUES ('b-1',%s,%s,%s,'Named Once',%s,%s,%s,'unambiguous','admin',"
                " CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END)",
                (job_id, video_id, performer, source, mode, outcome, reverted))

    def proposal(self, proposal_id, *, video_id, performer, source="phash", status,
                 applied=False):
        with self.conn:
            self.conn.execute(
                "INSERT INTO video_cast_proposals (proposal_id, video_id, performer_id,"
                " performer_name, source, status, decided_at, decided_by, applied_at)"
                " VALUES (%s,%s,%s,'Named Once',%s,%s,CURRENT_TIMESTAMP,'reviewer',"
                " CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END)",
                (proposal_id, video_id, performer, source, status, applied))

    def state(self, video_id, stage, *, outcome="done"):
        with self.conn:
            self.conn.execute(
                "INSERT INTO processing_state (video_id, stage, input_version,"
                " algorithm_version, outcome, reason, attempt_count, error_streak)"
                " VALUES (%s,%s,'iv-1','v1',%s,'synthetic',1,0)", (video_id, stage, outcome))

    def read(self, **kwargs):
        params = {"generator_version": GENERATOR, **kwargs}
        return coverage.ml_catalog_coverage(self.db_url, **params)

    # ------------------------------------------------------------- the fixture

    def fixture(self) -> None:
        self.a = self.film(phash=POOL[1], scene="shared")          # answered, twice queued
        self.b = self.film(phash=NEAR_LEFT)                        # completed, nothing stored
        self.c = self.film(phash=POOL[2], scene="shared")          # hidden duplicate of a
        self.d = self.film(phash=NEAR_RIGHT)                       # hidden as merely similar
        self.e = self.film(phash=POOL[3], generator="old-stamp")    # no current fingerprint
        self.f = self.film(phash="0000000000000100")               # in scope, untouched

        self.hide(self.c, self.a)
        self.hide(self.d, self.b)
        self.hide(self.f, self.b, state="undone")

        self.job("j-a1", self.a, finished_hours=2.9, started_hours=3.1)
        self.job("j-a2", self.a, finished_hours=600, started_hours=600.2, source="queue")
        self.job("j-a3", self.a, state="queued")
        self.job("j-b1", self.b, finished_hours=1.9, started_hours=2.0)
        self.job("j-e1", self.e, state="failed", finished_hours=5)

        self.phash_job("p-a1", self.a)
        self.phash_job("p-b1", self.b, bytes_read=None, finished_hours=3)

        self.job("j-a4", self.a, finished_hours=50, started_hours=50.2)
        self.decision("j-a1", self.a, performer=IDS[0], level="auto")
        self.decision("j-a4", self.a, performer=IDS[2])
        self.decision("j-a2", self.a, performer=IDS[1], frames_in=20, faces_usable=0,
                      without_face=20, run_token=None)
        self.evidence("j-a1", self.a)

        # One audit row per (job, performer, mode), so the reverted pair names a later run.
        for performer, mode, outcome, video, reverted, job in (
                (IDS[0], "auto", "applied", self.a, False, "j-a1"),
                (IDS[0], "auto", "reverted", self.a, True, "j-a4"),
                (IDS[1], "shadow", "shadow_would_apply", self.b, False, "j-b1"),
                (IDS[2], "shadow", "shadow_would_apply", self.d, False, "j-d1"),
                (IDS[1], "off", "blocked", self.f, False, "j-f1")):
            self.audit(video_id=video, performer=performer, mode=mode, outcome=outcome,
                       reverted=reverted, job_id=job)

        self.proposal("pp-1", video_id=self.a, performer=IDS[0], status="pending")
        self.proposal("pp-2", video_id=self.b, performer=IDS[1], status="pending")
        self.proposal("pp-3", video_id=self.a, performer=IDS[1], status="approved", applied=True)
        self.proposal("pp-4", video_id=self.d, performer=IDS[2], source="manual",
                      status="approved")
        self.proposal("pp-5", video_id=self.f, performer=IDS[0], status="rejected")
        self.conn.commit()


class CatalogCoverageTest(CoverageFixture):
    # ------------------------------------------------------------------ denominator

    def test_unique_films_are_counted_after_the_identity_verdict(self):
        catalog = self.read()["catalog"]
        self.assertEqual(catalog["films_total"], 6)
        self.assertEqual(catalog["fingerprint_complete"], 5)
        self.assertEqual(catalog["hidden_duplicate_films"], 1)
        self.assertEqual(catalog["hidden_duplicates_in_scope"], 1)
        self.assertEqual(catalog["unique_in_scope"], 4)
        self.assertEqual(catalog["answered_unique"], 1)
        self.assertEqual(catalog["remaining_unique"], 3)
        self.assertEqual(catalog["never_queued"], 2)

    def test_only_identical_material_leaves_the_denominator(self):
        found = self.read()["duplicate_relations"]
        self.assertTrue(found["available"])
        self.assertEqual(found["counts"].get(material_relation.IDENTICAL), 1)
        self.assertEqual(found["counts"].get(material_relation.SIMILAR), 1)
        self.assertEqual(found["identical_losers"], 1)
        # The similar loser and the retired decision both stay in scope.
        self.assertEqual(self.read()["catalog"]["unique_in_scope"], 4)

    def test_a_film_is_counted_once_whatever_its_rows_say(self):
        # Three job rows, three decision rows and two evidence moments name one film.
        before = self.read()
        self.job("j-a5", self.a, finished_hours=1.5, started_hours=1.6)
        self.decision("j-a5", self.a, performer=IDS[1])
        self.evidence("j-a5", self.a, moments=3)
        after = self.read()

        self.assertEqual(after["catalog"]["unique_in_scope"], before["catalog"]["unique_in_scope"])
        self.assertEqual(after["catalog"]["answered_unique"], before["catalog"]["answered_unique"])
        self.assertEqual(after["progress"]["completed"], before["progress"]["completed"])
        self.assertEqual(after["progress"]["completed_persisted"],
                         before["progress"]["completed_persisted"])
        self.assertEqual(after["persons"]["films_with_a_claim"],
                         before["persons"]["films_with_a_claim"])
        self.assertGreater(after["progress"]["job_rows"], before["progress"]["job_rows"])
        self.assertGreater(after["persons"]["decision_rows"], before["persons"]["decision_rows"])
        # The distinct counts stay exactly two films, not one per added row.
        self.assertEqual(after["progress"]["ever_queued"], 3)
        self.assertEqual(after["persons"]["films_with_usable_face"], 1)

    def test_progress_separates_a_run_from_a_stored_result(self):
        progress = self.read()["progress"]
        self.assertEqual(progress["ever_queued"], 3)
        self.assertEqual(progress["completed"], 2)
        self.assertEqual(progress["completed_persisted"], 1)
        self.assertEqual(progress["completed_without_record"], 1)
        self.assertEqual(progress["completed_with_moments"], 1)
        self.assertEqual(progress["queued_now"], 1)
        self.assertEqual(progress["job_rows"], 6)
        self.assertEqual(progress["done_rows"], 4)
        self.assertEqual(progress["done_rows_without_decision"], 1)
        self.assertIsNotNone(progress["persisted_share"])

    def test_channel_narrows_the_job_and_decision_counts(self):
        scheduled = self.read(channel="phash-generation")
        manual = self.read(channel="queue")
        self.assertEqual(scheduled["progress"]["ever_queued"], 3)
        self.assertEqual(manual["progress"]["ever_queued"], 1)
        self.assertEqual(manual["progress"]["completed"], 1)
        self.assertEqual(manual["persons"]["films_with_a_claim"], 1)
        self.assertEqual(scheduled["persons"]["identities_claimed"], 2)
        self.assertEqual(scheduled["persons"]["decision_rows"], 2)
        self.assertEqual(manual["persons"]["identities_claimed"], 1)

    def test_persons_count_detectability_and_never_call_it_accuracy(self):
        persons = self.read()["persons"]
        self.assertEqual(persons["identities_claimed"], 3)
        self.assertEqual(persons["identities_at_auto"], 1)
        self.assertEqual(persons["films_with_a_claim"], 1)
        self.assertEqual(persons["decision_rows"], 3)
        self.assertEqual(persons["decision_rows_without_run_token"], 1)
        self.assertEqual(persons["films_with_frames_read"], 1)
        self.assertEqual(persons["films_with_usable_face"], 1)
        self.assertEqual(persons["films_with_faceless_run"], 1)
        self.assertEqual(persons["face_found_share"], 1.0)
        self.assertNotIn("accuracy", json.dumps(persons))
        self.assertNotIn("precision", json.dumps(persons))

    # ------------------------------------------------------------------ cast truth

    def test_cast_writes_proposals_and_shadow_answers_stay_apart(self):
        body = self.read()
        writes, proposals = body["cast_outcomes"], body["proposals"]
        self.assertEqual(writes["applied_rows"], 1)
        self.assertEqual(writes["applied_films"], 1)
        self.assertEqual(writes["applied_persons"], 1)
        self.assertEqual(writes["shadow_rows"], 2)
        self.assertEqual(writes["shadow_films"], 2)
        self.assertEqual(writes["reverted_rows"], 1)
        self.assertEqual(writes["modes"]["auto"], {"rows": 2, "applied": 1, "shadow": 0,
                                                   "refused": 1})
        self.assertEqual(writes["modes"]["shadow"], {"rows": 2, "applied": 0, "shadow": 2,
                                                     "refused": 0})
        # A shadow answer is never added to a catalog write anywhere in the payload.
        self.assertNotIn("total_changes", json.dumps(body["cast_outcomes"]))
        self.assertEqual(proposals["total"], 5)
        self.assertEqual(proposals["pending"], 2)
        self.assertEqual(proposals["applied"], 1)
        self.assertEqual(proposals["approved_not_applied"], 1)
        self.assertEqual(proposals["from_face_pipeline"], 4)
        self.assertEqual(proposals["films"], 4)

    def test_relevance_is_refused_without_independent_labels(self):
        relevance = self.read()["relevance"]
        self.assertFalse(relevance["available"])
        self.assertFalse(relevance["reported"])
        self.assertEqual(relevance["reason"], "no_independent_labels")
        self.assertEqual(relevance["independent_label_rows"], 0)
        self.assertEqual(relevance["human_verdict_rows"], 3)  # two approvals and one rejection
        numbers = {key: value for key, value in relevance.items() if key != "meaning"}
        for key in ("precision", "recall", "accuracy", "false_match_rate"):
            self.assertNotIn(key, json.dumps(numbers))
        # The prose may name the metrics it refuses; the payload must never carry a value for one.
        self.assertIn("recall", relevance["meaning"])

    def test_the_ledger_reports_its_own_holes(self):
        ledger = self.read()["ledger"]
        self.assertTrue(ledger["available"])
        self.assertFalse(ledger["complete"])
        self.assertIn("no_face_stage_in_the_per_film_ledger", ledger["gaps"])
        self.assertIn("no_per_film_ledger_rows_for_pipeline_stages", ledger["gaps"])
        self.assertIn("1_completed_jobs_left_no_decision_row", ledger["gaps"])
        self.assertIn("1_decision_rows_name_no_run", ledger["gaps"])
        self.assertEqual(ledger["stages"], {})

        for stage in ("phash", "artwork"):
            self.state(self.a, stage)
        ledger = self.read()["ledger"]
        self.assertEqual(ledger["pipeline_stage_rows"], 2)
        self.assertNotIn("no_per_film_ledger_rows_for_pipeline_stages", ledger["gaps"])
        self.assertIn("no_face_stage_in_the_per_film_ledger", ledger["gaps"])

    # ------------------------------------------------------------------ measurement

    def test_rate_needs_the_sample_floor_and_says_which_basis_it_used(self):
        measurement = self.read()["rate"]
        self.assertEqual(measurement["completed_films_in_window"], 2)
        self.assertLess(measurement["completed_films_in_window"],
                        measurement["min_rate_samples"])
        self.assertFalse(measurement["measured"])
        self.assertIsNone(measurement["rate_per_hour"])
        self.assertIsNone(measurement["basis"])
        self.assertEqual(measurement["reason"], "too_few_completions")
        self.assertEqual(self.read()["eta"]["reason"], "too_few_completions")

        self.job("j-f1", self.f, finished_hours=1.0, started_hours=1.2)
        self.decision("j-f1", self.f, performer=IDS[2])
        measured = self.read()
        rate, eta = measured["rate"], measured["eta"]
        self.assertTrue(rate["measured"])
        self.assertEqual(rate["basis"], "measured_completion_interval")
        self.assertEqual(rate["unit"], "unique_films")
        self.assertGreater(rate["rate_per_hour"], 0)
        self.assertEqual(eta["state"], "estimated")
        self.assertEqual(eta["remaining_unique_films"], 2)
        self.assertEqual(eta["measurement"]["completions_used"], 3)
        self.assertEqual(eta["measurement"]["unit"], "unique_films")
        self.assertEqual(eta["measurement"]["period"], "24h")
        self.assertGreater(eta["hours_remaining"], 0)

    def test_no_completion_in_the_period_is_not_a_zero_tempo(self):
        for job_id in ("j-a1", "j-b1"):
            with self.conn:
                self.conn.execute(
                    "UPDATE video_face_analysis_jobs SET"
                    " started_at = started_at - interval '40 days',"
                    " finished_at = finished_at - interval '40 days' WHERE job_id = %s",
                    (job_id,))
        body = self.read(period="24h")
        self.assertEqual(body["rate"]["completed_films_in_window"], 0)
        self.assertEqual(body["rate"]["completion_rows_in_window"], 0)
        self.assertFalse(body["rate"]["measured"])
        self.assertEqual(body["rate"]["reason"], "no_completions_in_period")
        self.assertIsNone(body["rate"]["rate_per_hour"])
        self.assertEqual(body["eta"]["state"], "unavailable")
        self.assertEqual(body["eta"]["hours_remaining"], None)

    def test_transfer_counts_an_unmeasured_job_as_unmeasured_not_as_zero(self):
        transfer = self.read()["transfer"]
        self.assertEqual(transfer["measured_films"], 1)
        self.assertEqual(transfer["films_unmeasured"], 1)
        self.assertEqual(transfer["measured_jobs"], 1)
        self.assertEqual(transfer["unmeasured_jobs"], 1)
        self.assertEqual(transfer["unit"], "bytes_per_unique_film")
        self.assertEqual(transfer["bytes_mean"], 1_048_576)
        self.assertIsNotNone(transfer["bytes_median"])
        self.assertEqual(self.read()["eta"]["estimated_bytes_for_backlog"], 3 * 1_048_576)
        self.assertEqual(self.read()["eta"]["bytes_basis"], "per_unique_film")

    def test_an_answered_catalog_is_a_real_zero_and_not_a_missing_number(self):
        for video, job_id, performer in ((self.b, "j-b1", IDS[0]), (self.d, "j-d1", IDS[1]),
                                         (self.f, "j-f1", IDS[2])):
            if job_id != "j-b1":
                self.job(job_id, video, finished_hours=1.0, started_hours=1.1)
            self.decision(job_id, video, performer=performer)
        body = self.read()
        self.assertEqual(body["catalog"]["remaining_unique"], 0)
        self.assertEqual(body["eta"]["state"], "clear")
        self.assertEqual(body["eta"]["remaining_unique_films"], 0)
        self.assertIsNone(body["eta"]["hours_remaining"])
        self.assertIsNone(body["eta"]["estimated_bytes_for_backlog"])

    def test_measurement_period_travels_with_the_estimate(self):
        body = self.read(period="7d")
        self.assertEqual(body["window"]["period"], "7d")
        self.assertEqual(body["eta"]["measurement"]["period"], "7d")
        # j-a1 and j-a4 are two closed rows answering one film; the tempo sees one film.
        self.assertEqual(body["rate"]["completion_rows_in_window"], 3)
        self.assertEqual(body["rate"]["completed_films_in_window"], 2)
        self.assertEqual(body["rate"]["max_rows_per_film"], 2)
        self.assertGreater(body["window"]["hours"], 24)

    # ------------------------------------------------------------------ honesty

    def test_an_unreadable_verdict_is_never_reported_as_no_duplicates(self):
        def explode(*_args, **_kwargs):
            raise RuntimeError("duplicate decisions unreadable")

        with patch.object(material_relation, "active_duplicate_pairs", explode):
            body = self.read()
        self.assertIn("duplicates", json.dumps(body["completeness"]["unavailable"]))
        catalog = body["catalog"]
        self.assertIsNone(catalog["unique_in_scope"])
        self.assertIsNone(catalog["hidden_duplicate_films"])
        self.assertIsNone(catalog["remaining_unique"])
        self.assertIsNone(catalog["answered_unique"])
        self.assertIsNone(catalog["never_queued"])
        self.assertIsNone(body["progress"]["duplicates_excluded"])
        self.assertEqual(body["eta"]["state"], "unavailable")
        self.assertEqual(body["eta"]["reason"], "backlog_unknown")
        self.assertFalse(body["duplicate_relations"]["available"])

    def test_every_unreadable_section_is_announced_instead_of_invented(self):
        original = coverage.CATALOG_SQL
        coverage.CATALOG_SQL = "SELECT 1 FROM no_such_table_here"  # type: ignore[assignment]
        try:
            body = self.read()
        finally:
            coverage.CATALOG_SQL = original  # type: ignore[assignment]
        self.assertIn("catalog", json.dumps(body["completeness"]["unavailable"]))
        for key in ("films_total", "unique_in_scope", "answered_unique", "remaining_unique"):
            self.assertIsNone(body["catalog"][key])
        self.assertEqual(body["eta"]["state"], "unavailable")
        self.assertEqual(body["rate"]["available"], False)
        self.assertTrue(body["ok"], "one unreadable section must not fail the whole read")

    def test_no_identifier_image_or_personal_data_leaves_the_read(self):
        body = json.dumps(self.read())
        for token in (self.a, self.b, self.c, self.d, self.e, self.f, "j-a1", "p-a1",
                      "synthetic:cov", "/tmp/frames/", "token-1", IDS[0], IDS[1], IDS[2],
                      "Named Once", "scene-shared", "tg"):
            self.assertNotIn(str(token), body)

    def test_the_read_is_aggregate_only(self):
        _, reads, body = recorded_read(lambda: self.read())
        self.assertGreater(len(reads), 4, "the read must actually query")
        self.assertEqual(len(reads), 10, f"expected one read per section, saw {len(reads)}")
        for sql in reads:
            self.assertTrue(sql.startswith(("SELECT", "WITH")), sql)
            for verb in WRITE_VERBS:
                self.assertNotIn(verb, sql)
        self.assertTrue(body["completeness"]["read_only"])
        self.assertTrue(body["completeness"]["aggregate_only"])
        self.assertEqual(body["completeness"]["per_film_queries"], 0)

    def test_the_read_never_grows_with_the_catalog(self):
        before, _, first = recorded_read(lambda: self.read())
        self._grow_catalog(24)
        after, _, second = recorded_read(lambda: self.read())
        self.assertEqual(len(before), len(after), "statement count grew with the film count")
        # The extra films are in scope but unanswered, so only the numbers move.
        self.assertEqual(second["catalog"]["unique_in_scope"],
                         first["catalog"]["unique_in_scope"] + 24)

    def _grow_catalog(self, extra_films):
        for index in range(extra_films):
            film = self.film(phash=POOL[index % len(POOL)])
            self.job(f"j-x{index}", film, state="queued")
            self.decision(f"j-x{index}", film, performer=IDS[index % len(IDS)])
        self.conn.commit()

    def test_a_window_badly_asked_is_the_callers_fault(self):
        with self.assertRaises(ValueError):
            self.read(period="week")
        with self.assertRaises(ValueError):
            self.read(channel="telegram")
        reversed_range = (datetime.now(timezone.utc).isoformat(timespec="seconds"),)
        with self.assertRaises(ValueError):
            coverage.ml_catalog_coverage(self.db_url, period="custom",
                                         date_from=reversed_range[0],
                                         date_to="2020-01-01T00:00:00+00:00")


class EmptyCatalogCoverageTest(CoverageFixture):
    """No films, no jobs, no decisions: absent stays absent, and zero stays zero."""

    def fixture(self) -> None:
        self.a = self.b = self.c = self.d = self.e = self.f = "synthetic:none"

    def test_an_empty_catalog_reports_absence_rather_than_zeroes(self):
        body = self.read()
        catalog, progress = body["catalog"], body["progress"]
        self.assertEqual(catalog["films_total"], 0)
        self.assertEqual(catalog["unique_in_scope"], 0)
        self.assertEqual(catalog["remaining_unique"], 0)
        self.assertEqual(progress["ever_queued"], 0)
        self.assertIsNone(progress["persisted_share"], "a share of nothing is not zero")
        self.assertIsNone(body["persons"]["face_found_share"])
        self.assertEqual(body["persons"]["identities_claimed"], 0)
        self.assertEqual(body["duplicate_relations"]["counts"], {})
        self.assertEqual(body["cast_outcomes"]["applied_rows"], 0)
        self.assertEqual(body["proposals"]["total"], 0)
        self.assertIsNone(body["transfer"]["bytes_mean"])
        self.assertEqual(body["transfer"]["measured_jobs"], 0)
        self.assertFalse(body["rate"]["measured"])
        self.assertEqual(body["rate"]["reason"], "no_completions_in_period")
        self.assertIsNone(body["rate"]["mean_service_seconds"])
        self.assertEqual(body["eta"]["state"], "clear",
                         "an empty catalog genuinely has nothing pending")
        self.assertIsNone(body["eta"]["hours_remaining"], "but no hours were invented for it")
        self.assertEqual(body["completeness"]["unavailable"], [])
        self.assertEqual(body["window"]["period"], "24h")

    def test_a_single_completion_never_extrapolates_a_backlog(self):
        video = self.film(phash=POOL[0])
        self.job("j-only", video, finished_hours=2, started_hours=2.1)
        self.decision("j-only", video, performer=IDS[0])
        body = self.read()
        self.assertEqual(body["catalog"]["unique_in_scope"], 1)
        self.assertEqual(body["catalog"]["remaining_unique"], 0)
        self.assertEqual(body["rate"]["completed_films_in_window"], 1)
        self.assertFalse(body["rate"]["measured"])
        self.assertIsNone(body["rate"]["rate_per_hour"])
        self.assertEqual(body["eta"]["state"], "clear")
        self.assertIsNone(body["eta"]["hours_remaining"])
        self.assertEqual(body["eta"]["remaining_unique_films"], 0)


class TempoUnitTest(CoverageFixture):
    """B1: tempo, ETA and their sample floor are stated in unique films, not job rows."""

    def fixture(self) -> None:
        self.a = self.film(phash=POOL[1])
        self.b = self.film(phash=POOL[2])
        self.c = self.film(phash=POOL[3])
        self.d = self.film(phash=NEAR_RIGHT)
        self.e = self.film(phash="ffff00000000ffff")

        # Three films answered across a three hour span, one of them twice: four closed
        # rows, but only three films of progress and two gaps between them.
        self.job("j-a1", self.a, finished_hours=4.0, started_hours=4.2)
        self.job("j-a2", self.a, finished_hours=3.0, started_hours=3.2)
        self.job("j-b1", self.b, finished_hours=2.0, started_hours=2.2)
        self.job("j-c1", self.c, finished_hours=1.0, started_hours=1.2)
        for job_id, video, performer in (("j-a1", self.a, IDS[0]), ("j-b1", self.b, IDS[1]),
                                         ("j-c1", self.c, IDS[2])):
            self.decision(job_id, video, performer=performer)
        self.conn.commit()

    def test_tempo_divides_the_film_span_by_films(self):
        rate = self.read()["rate"]
        self.assertEqual(rate["unit"], "unique_films")
        self.assertEqual(rate["completion_rows_in_window"], 4)
        self.assertEqual(rate["completed_films_in_window"], 3)
        self.assertEqual(rate["max_rows_per_film"], 2)
        self.assertAlmostEqual(rate["active_span_seconds"], 3 * 3600, delta=5)
        self.assertAlmostEqual(rate["rate_per_hour"], 2 / 3, places=3)
        self.assertLess(rate["rate_per_hour"], 1.0,
                        "a row rate promises a third more films than the catalog can expect")
        self.assertAlmostEqual(rate["rate_per_hour_over_window"], 3 / 24, places=3)

    def test_service_time_is_the_cost_of_a_film_including_its_retries(self):
        rate = self.read()["rate"]
        # Film a ran twice at 0.2 h each, so it costs 1440 s; b and c ran once at 720 s.
        self.assertAlmostEqual(rate["mean_service_seconds"], 960.0, delta=2)
        self.assertAlmostEqual(rate["p95_service_seconds"], 1368.0, delta=3)
        self.assertEqual(rate["films_with_service"], 3)

    def test_eta_divides_unique_films_by_the_film_rate(self):
        body = self.read()
        eta, rate = body["eta"], body["rate"]
        self.assertEqual(body["catalog"]["remaining_unique"], 2)
        self.assertEqual(eta["state"], "estimated")
        self.assertEqual(eta["measurement"]["completions_used"], 3)
        self.assertEqual(eta["measurement"]["completion_rows_in_window"], 4)
        self.assertEqual(eta["measurement"]["unit"], "unique_films")
        self.assertAlmostEqual(eta["hours_remaining"], 2 / rate["rate_per_hour"], places=1)
        self.assertAlmostEqual(eta["hours_remaining"], 3.0, places=1)

    def test_repeat_rows_cannot_reach_the_sample_floor(self):
        for job_id in ("j-b1", "j-c1"):
            with self.conn:
                self.conn.execute(
                    "UPDATE video_face_analysis_jobs SET"
                    " finished_at = finished_at - interval '40 days',"
                    " started_at = started_at - interval '40 days' WHERE job_id = %s",
                    (job_id,))
        self.job("j-a3", self.a, finished_hours=1.0, started_hours=1.1)
        body = self.read()
        self.assertEqual(body["rate"]["completion_rows_in_window"], 3)
        self.assertEqual(body["rate"]["completed_films_in_window"], 1)
        self.assertFalse(body["rate"]["measured"], "three rows on one film are one sample")
        self.assertEqual(body["rate"]["reason"], "too_few_completions")
        self.assertEqual(body["eta"]["state"], "unavailable")
        self.assertIsNone(body["eta"]["hours_remaining"])


class TransferUnitsTest(CoverageFixture):
    """B2: “transfer per film” is the film's own bytes, over fingerprint rows only."""

    def fixture(self) -> None:
        self.a = self.film(phash=POOL[1])
        self.b = self.film(phash=POOL[2])
        self.c = self.film(phash=POOL[3])
        self.d = self.film(phash=NEAR_RIGHT)

        self.phash_job("p-a1", self.a, bytes_read=100 * 1024 * 1024, finished_hours=1)
        self.phash_job("p-b1", self.b, bytes_read=0, finished_hours=2)
        self.phash_job("p-b2", self.b, bytes_read=0, finished_hours=2.5,
                       decoder="resolver-ffmpeg-stash-v9")
        self.phash_job("p-c1", self.c, bytes_read=None, finished_hours=3)

        self.job("j-a1", self.a, finished_hours=1.0, started_hours=1.2)
        self.job("j-b1", self.b, finished_hours=2.0, started_hours=2.2)
        self.job("j-c1", self.c, finished_hours=3.0, started_hours=3.2)
        self.decision("j-a1", self.a, performer=IDS[0])
        self.conn.commit()

    def test_transfer_averages_over_films_not_over_job_rows(self):
        transfer = self.read()["transfer"]
        self.assertEqual(transfer["unit"], "bytes_per_unique_film")
        self.assertEqual(transfer["measured_jobs"], 3)
        self.assertEqual(transfer["measured_films"], 2)
        self.assertEqual(transfer["max_jobs_per_film"], 2)
        self.assertEqual(transfer["jobs_per_measured_film"], 1.5)
        self.assertEqual(transfer["unmeasured_jobs"], 1)
        self.assertEqual(transfer["films_unmeasured"], 1)
        # A film's two attempts are one film's cost: 50 MB, never the row-weighted 33 1/3 MB.
        self.assertEqual(transfer["bytes_mean"], 50 * 1024 * 1024)
        self.assertEqual(transfer["bytes_median"], 50 * 1024 * 1024)
        self.assertEqual(transfer["bytes_total"], 100 * 1024 * 1024)
        self.assertEqual(transfer["bytes_max"], 100 * 1024 * 1024)

    def test_the_backlog_is_priced_per_film(self):
        eta = self.read()["eta"]
        self.assertEqual(eta["remaining_unique_films"], 3)
        self.assertEqual(eta["estimated_bytes_for_backlog"], 3 * 50 * 1024 * 1024)
        self.assertEqual(eta["bytes_basis"], "per_unique_film")

    def test_a_thumbnail_row_is_not_a_fingerprint_transfer(self):
        self.phash_job("p-t1", self.c, bytes_read=900 * 1024 * 1024, job_kind="thumbnail",
                       finished_hours=1)
        self.conn.commit()
        transfer = self.read()["transfer"]
        self.assertEqual(transfer["excluded_rows"], 1)
        self.assertEqual(transfer["films_in_window"], 3)
        self.assertEqual(transfer["measured_films"], 2)
        self.assertEqual(transfer["bytes_mean"], 50 * 1024 * 1024)
        self.assertEqual(self.read()["eta"]["estimated_bytes_for_backlog"], 150 * 1024 * 1024)


class NoTransferMeasurementTest(CoverageFixture):
    """Tempo without recorded sizes: the byte estimate is refused, not zeroed."""

    def fixture(self) -> None:
        self.a = self.film(phash=POOL[1])
        self.b = self.film(phash=POOL[2])
        self.c = self.film(phash=POOL[3])
        self.d = self.film(phash=NEAR_RIGHT)
        self.job("j-a1", self.a, finished_hours=1.0, started_hours=1.2)
        self.job("j-b1", self.b, finished_hours=2.0, started_hours=2.2)
        self.job("j-c1", self.c, finished_hours=3.0, started_hours=3.2)
        self.decision("j-a1", self.a, performer=IDS[0])
        self.phash_job("p-d1", self.d, bytes_read=None, finished_hours=1)
        self.conn.commit()

    def test_an_unmeasured_transfer_refuses_the_byte_estimate(self):
        body = self.read()
        transfer, eta = body["transfer"], body["eta"]
        self.assertTrue(body["rate"]["measured"], "the tempo is measured; only the cost is not")
        self.assertEqual(transfer["measured_films"], 0)
        self.assertEqual(transfer["measured_jobs"], 0)
        self.assertEqual(transfer["unmeasured_jobs"], 1)
        self.assertEqual(transfer["films_in_window"], 1)
        self.assertEqual(transfer["films_unmeasured"], 1)
        self.assertEqual(transfer["excluded_rows"], 0)
        for key in ("bytes_mean", "bytes_median", "bytes_total", "bytes_max",
                    "jobs_per_measured_film"):
            self.assertIsNone(transfer[key], f"{key} would be an invented figure")
        self.assertEqual(eta["state"], "estimated")
        self.assertIsNotNone(eta["hours_remaining"])
        self.assertIsNone(eta["estimated_bytes_for_backlog"], "an unmeasured cost is not a free film")
        self.assertIsNone(eta["bytes_basis"])


class WindowEdgeTest(CoverageFixture):
    """The window is half-open at both ends, for job rows and for the films they collapse to."""

    START = datetime(2026, 12, 20, tzinfo=timezone.utc)
    END = datetime(2026, 12, 21, tzinfo=timezone.utc)

    def fixture(self) -> None:
        self.a = self.film(phash=POOL[1])
        self.b = self.film(phash=POOL[2])
        self.c = self.film(phash=POOL[3])
        self.d = self.film(phash=NEAR_RIGHT)

        opening, late = self.START, self.START + timedelta(hours=12)
        closing, after = self.END, self.END + timedelta(hours=2)
        for video, job_id, moment in ((self.a, "j-open", opening), (self.b, "j-inside", late),
                                      (self.c, "j-close", closing), (self.d, "j-after", after)):
            self.job_at(job_id, video, finished=moment, started=moment - timedelta(minutes=30))
        # A second run of film a inside the window: two rows, still one film event.
        self.job_at("j-open-2", self.a, finished=opening + timedelta(hours=1), started=opening)
        for video, job_id, moment, size in (
                (self.a, "p-open", opening, 10 * 1024 * 1024),
                (self.b, "p-mid", self.START + timedelta(hours=6), 20 * 1024 * 1024),
                (self.b, "p-late", late, 30 * 1024 * 1024),
                (self.c, "p-close", closing, 999 * 1024 * 1024)):
            self.phash_job_at(job_id, video, bytes_read=size, finished=moment,
                              decoder=f"profile-{job_id}")
        self.conn.commit()

    def window(self):
        return self.read(period="custom", date_from=self.START.isoformat(timespec="seconds"),
                         date_to=self.END.isoformat(timespec="seconds"))

    def test_only_completions_inside_the_window_are_films(self):
        rate = self.window()["rate"]
        self.assertEqual(rate["completion_rows_in_window"], 3)
        self.assertEqual(rate["completed_films_in_window"], 2)
        self.assertAlmostEqual(rate["active_span_seconds"], 12 * 3600, delta=5)
        self.assertAlmostEqual(rate["rate_per_hour_observed"], 1 / 12, places=3)
        self.assertFalse(rate["measured"], "two films is below the sample floor")
        self.assertEqual(rate["reason"], "too_few_completions")

    def test_only_transfer_rows_inside_the_window_are_films(self):
        transfer = self.window()["transfer"]
        self.assertEqual(transfer["measured_jobs"], 3)
        self.assertEqual(transfer["measured_films"], 2)
        self.assertEqual(transfer["films_in_window"], 2)
        self.assertEqual(transfer["excluded_rows"], 0)
        # Film a cost 10 MB, film b cost 20 MB + 30 MB in one film: a per-film mean of 30 MB.
        self.assertEqual(transfer["bytes_mean"], 30 * 1024 * 1024)
