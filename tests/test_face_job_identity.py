"""Regression: every face ledger row names the task that actually measured it.

The night scan of 25.12 (raport-night-release-0820) lost eight face-only analyses to one
foreign key: ``video_face_decisions`` and ``video_face_evidence`` hung their ``job_id`` off
``video_phash_jobs``, while a face-only run - a look at a film whose fingerprint was already
current - has no phash job and never mints one. Every write was refused with
``ForeignKeyViolation``, and the queue row still closed as ``done``, so eight films reported a
decision nobody could review and one ``fo-`` proposal reached the panel with no evidence row
behind it.

These tests run against a real PostgreSQL with the real keys of migration 0059, because the
bug was a key. They cover the four promises the fix has to keep: a face-only ledger is
writable and belongs to its queue row, a pHash ledger keeps the retention it always had, a
proposal needs moments that are actually stored, and a job that could not write its records is
retried instead of succeeding. Synthetic rows only.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import psycopg

from common.face_run_attribution import new_run_token
from common.face_job_identity import (
    ANALYSIS_REGISTRY,
    PHASH_REGISTRY,
    UnknownFaceJob,
    parent_pair,
    require_registry,
    resolve,
)
from common.video_face_decisions import (
    FaceDecisionRecord,
    record_auto_gate,
    record_decision,
)
from common.video_face_evidence import EvidenceError, load_moment_ledger, store_moments

try:
    from tests.pg_helper import PgTestCase
except ImportError:  # the suite also runs with tests/ on sys.path
    from pg_helper import PgTestCase

from resolver import face_shadow

MODEL = "buffalo_l"
PERFORMER = "stashdb:alice-2612"
FINGERPRINT = "0123456789abcdef"
GENERATOR = "stash-v2:ffmpeg-v2"


def _crop(marker: int) -> bytes:
    """Distinct bytes per moment: repeated frames are not a second statement."""
    return b"\xff\xd8" + f"synthetic-face-{marker}".encode() * 4 + b"\xff\xd9"


def _reset_gallery_cache() -> None:
    """Drop the process-wide gallery cache, so a verdict here is this fixture's verdict.

    ``face_shadow`` holds gallery inputs for ``GALLERY_CACHE_SECONDS`` per process, which
    is a correct choice for a daemon and a wrong one for a suite: run after
    ``tests.test_face_cast_auto`` in one interpreter, this module would score the earlier
    fixture's performers and call the same film ``auto`` instead of ``candidate``.
    """
    face_shadow._GALLERY_CACHE["inputs"] = None
    face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
    face_shadow._GALLERY_CACHE["model_version"] = ""


class LedgerReader(PgTestCase):
    """The two ledger tables, read the way a reviewer would."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(_reset_gallery_cache)
        _reset_gallery_cache()

    def _parents(self, table, job_id, run_number=None):
        where = "job_id = %s" if run_number is None else "job_id = %s AND run_number = %s"
        args = (job_id,) if run_number is None else (job_id, run_number)
        return self.conn.execute(
            f"SELECT phash_job_id, analysis_job_id FROM {table} WHERE {where}", args).fetchall()

    def _count(self, table, **filters):
        where = " AND ".join(f"{key} = %s" for key in filters) or "TRUE"
        return int(self.conn.execute(
            f"SELECT count(*) FROM {table} WHERE {where}", tuple(filters.values())).fetchone()[0])


class FaceLedgerIdentityTest(LedgerReader):
    """The two registries, the two ledgers, and the keys between them."""

    def _video(self, video_id, *, fingerprint=FINGERPRINT):
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, file_size_bytes, playable)"
            " VALUES (%s, 'telegram', 'Synthetic film', 900, 55000000, 1)", (video_id,))
        if fingerprint:
            self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                              " VALUES (%s, 'PHASH', %s)", (video_id, fingerprint))

    def _phash_job(self, job_id, video_id, *, state="done", job_kind="phash",
                   fingerprint=FINGERPRINT):
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, job_kind, state, fingerprint, finished_at)"
            " VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'synthetic', %s, %s, %s,"
            " clock_timestamp())",
            (job_id, video_id, job_kind, state, fingerprint))

    def _analysis_row(self, job_id, video_id, *, source_kind="face-only", state="queued",
                      frames_dir="/data/ml-frames-2612"):
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
            " source_kind, trigger_mode) VALUES (%s, %s, %s, %s, %s, 'queue')",
            (job_id, video_id, frames_dir, state, source_kind))

    def _decision(self, job_id, video_id, **overrides):
        values = {
            "job_id": job_id, "video_id": video_id, "model_version": MODEL,
            "threshold": 0.6, "required_margin": 0.2, "level": "candidate",
            "reason": "margin_too_small", "performer_id": PERFORMER, "score": 0.62,
            "score_margin": 0.05, "support": 3, "frames_in": 25, "frames_without_face": 4,
            "frames_multiple_faces": 0, "frames_small_face": 2, "frames_invalid": 0,
            "faces_usable": 19,
        }
        values.update(overrides)
        return record_decision(self.conn, FaceDecisionRecord(**values))

    def _moments(self, job_id, video_id, count=3, **kwargs):
        return store_moments(self.conn, job_id=job_id, video_id=video_id,
                            moments=[{"moment_ordinal": index,
                                      "timestamp_seconds": 5.0 + 20.0 * (index - 1),
                                      "box_min_side": 96, "detector_score": 0.91,
                                      "image_bytes": _crop(index), "crop_available": True}
                                     for index in range(1, count + 1)],
                            model_version=MODEL, **kwargs)

    def test_a_fingerprint_job_is_answered_by_the_phash_registry(self):
        self._video("telegram:-100:2612:1")
        self._phash_job("p-2612-1", "telegram:-100:2612:1")
        with self.conn:
            parents = resolve(self.conn, "p-2612-1")
        self.assertEqual(parents["registry"], PHASH_REGISTRY)
        self.assertEqual(parents["parent_column"], "phash_job_id")
        self.assertEqual(parent_pair(self.conn, "p-2612-1"), ("p-2612-1", None))

    def test_a_face_only_row_is_answered_by_the_analysis_queue(self):
        self._video("telegram:-100:2612:2")
        self._analysis_row("fo-2612-2", "telegram:-100:2612:2")
        parents = resolve(self.conn, "fo-2612-2")
        self.assertEqual((parents["registry"], parents["parent_column"]),
                         (ANALYSIS_REGISTRY, "analysis_job_id"))
        self.assertEqual(parent_pair(self.conn, "fo-2612-2"), (None, "fo-2612-2"))
        self.assertEqual(parents["video_id"], "telegram:-100:2612:2")

    def test_a_job_id_no_registry_holds_has_no_parent_to_write_under(self):
        self._video("telegram:-100:2612:3")
        for job_id in ("fo-2612-nope", "", "   "):
            with self.assertRaises(UnknownFaceJob):
                resolve(self.conn, job_id)
            with self.assertRaises(UnknownFaceJob):
                require_registry(self.conn, job_id)

    def test_an_id_held_by_both_registries_still_belongs_to_the_fingerprint_task(self):
        """Retention first: the scheduled analysis is filed under its own phash row."""
        self._video("telegram:-100:2612:4")
        self._phash_job("p-2612-4", "telegram:-100:2612:4")
        self._analysis_row("p-2612-4", "telegram:-100:2612:4", source_kind="phash-generation")
        self.assertEqual(require_registry(self.conn, "p-2612-4"), PHASH_REGISTRY)

    # ------------------------------------------------------------------ writers

    def test_a_face_only_ledger_is_written_under_the_queue_row(self):
        self._video("telegram:-100:2612:5")
        self._analysis_row("fo-2612-5", "telegram:-100:2612:5")
        with self.conn:
            self.assertTrue(self._decision("fo-2612-5", "telegram:-100:2612:5"))
            written = self._moments("fo-2612-5", "telegram:-100:2612:5")
        self.assertEqual(written["registry"], ANALYSIS_REGISTRY)
        self.assertEqual(written["independent_moment_count"], 3)
        self.assertEqual(self._parents("video_face_decisions", "fo-2612-5"),
                         [(None, "fo-2612-5")])
        self.assertEqual(self._parents("video_face_evidence", "fo-2612-5"),
                         [(None, "fo-2612-5")] * 3,
                         "every moment hangs off the analysis queue row, not off a job")

    def test_a_phash_ledger_is_written_under_the_fingerprint_job(self):
        self._video("telegram:-100:2612:6")
        self._phash_job("p-2612-6", "telegram:-100:2612:6")
        with self.conn:
            self._decision("p-2612-6", "telegram:-100:2612:6")
            self._moments("p-2612-6", "telegram:-100:2612:6")
        self.assertEqual(self._parents("video_face_decisions", "p-2612-6"), [("p-2612-6", None)])
        self.assertEqual(self._parents("video_face_evidence", "p-2612-6"), [("p-2612-6", None)] * 3)

    def test_a_ledger_cannot_claim_a_film_its_task_never_saw(self):
        self._video("telegram:-100:2612:7")
        self._video("telegram:-100:2612:8")
        self._analysis_row("fo-2612-7", "telegram:-100:2612:7")
        self.conn.commit()
        with self.assertRaises(ValueError):
            with self.conn:
                self._decision("fo-2612-7", "telegram:-100:2612:8")
        self.assertEqual(self._count("video_face_decisions", job_id="fo-2612-7"), 0)
        with self.assertRaises(EvidenceError):
            with self.conn:
                self._moments("fo-2612-7", "telegram:-100:2612:8")
        self.assertEqual(self._count("video_face_evidence", job_id="fo-2612-7"), 0)

    def test_a_refused_ledger_leaves_the_moments_that_were_already_stored(self):
        """The identity is asked before anything is deleted, so a bad run loses nothing."""
        self._video("telegram:-100:2612:9")
        self._analysis_row("fo-2612-9", "telegram:-100:2612:9")
        with self.conn:
            self._moments("fo-2612-9", "telegram:-100:2612:9", count=2)
        with self.assertRaises(EvidenceError):
            with self.conn:
                self._moments("fo-2612-9", "telegram:-100:2612:other")
        ledger = load_moment_ledger(self.conn, "fo-2612-9")
        self.assertEqual(ledger["independent_moment_count"], 2)
        self.assertEqual(ledger["run_number"], 1)

    def test_a_rerun_of_the_same_job_writes_the_next_run_and_keeps_one_decision(self):
        """One decision per task, but the run that owns it moves to the attempt that wrote it.

        raport-review59-2612 B1: the night's ``done`` rows were readable because a rerun
        found the *previous* attempt's records and called them its own. The decision stays
        unique per job (a reviewer must not see two answers for one task) while the
        ``run_token`` on it says which attempt that answer is, and the moment ledger keeps
        both runs.
        """
        self._video("telegram:-100:2612:10")
        self._analysis_row("fo-2612-10", "telegram:-100:2612:10")
        first, second = new_run_token(), new_run_token()
        with self.conn:
            self._decision("fo-2612-10", "telegram:-100:2612:10", run_token=first)
            self._moments("fo-2612-10", "telegram:-100:2612:10", count=3, run_token=first)
        with self.conn:  # the second attempt of the same film, same queue row
            rewritten = self._decision("fo-2612-10", "telegram:-100:2612:10", score=0.99,
                                       run_token=second)
            next_run = self._moments("fo-2612-10", "telegram:-100:2612:10", count=2,
                                     run_token=second)
        self.assertTrue(rewritten, "a rerun is the current answer for its task")
        self.assertEqual(next_run["run_number"], 2)
        self.assertEqual(self._count("video_face_decisions", job_id="fo-2612-10"), 1)
        self.assertEqual(self._count("video_face_evidence", job_id="fo-2612-10", run_number=2), 2)
        self.assertEqual(self._parents("video_face_evidence", "fo-2612-10", 2),
                         [(None, "fo-2612-10"), (None, "fo-2612-10")])
        self.assertEqual(
            self.conn.execute("SELECT score, run_token FROM video_face_decisions"
                              " WHERE job_id = 'fo-2612-10'").fetchone(),
            (0.99, second), "the row now belongs to the attempt that overwrote it")
        self.assertEqual(
            self.conn.execute("SELECT run_token FROM video_face_evidence WHERE job_id = %s"
                              " AND run_number = 2", ("fo-2612-10",)).fetchall(),
            [(second,)] * 2,
            "the moments that survive are the attempt that wrote them, named as its own")

    # ---------------------------------------------------------------- retention

    def test_a_padded_job_id_is_filed_under_the_task_it_was_resolved_from(self):
        """raport-review59-2612: a caller's spacing is not part of the key.

        ``face_job_identity.resolve`` strips the id it looks up, while the parent check
        compares that id with the row's own key. A writer that passed ``" fo-2612-26 "``
        resolved a real task and was then free to file a row no reader ever asks for - the
        film looks undecided forever, with a decision row sitting in the table.
        """
        self._video("telegram:-100:2612:26")
        self._analysis_row("fo-2612-26", "telegram:-100:2612:26")
        token = new_run_token()
        with self.conn:
            written = self._decision(" fo-2612-26 ", "telegram:-100:2612:26", run_token=token)
            ledger = self._moments(" fo-2612-26 ", "telegram:-100:2612:26", run_token=token)
        self.conn.commit()

        self.assertTrue(written, "the decision landed on the task that was resolved")
        self.assertEqual(ledger["run_number"], 1)
        self.assertEqual(self._count("video_face_decisions", job_id="fo-2612-26"), 1)
        self.assertEqual(self._parents("video_face_decisions", "fo-2612-26"),
                         [(None, "fo-2612-26")])
        self.assertEqual(self._count("video_face_evidence", job_id=" fo-2612-26 "), 0,
                         "no row was kept under the padded spelling either")
        self.assertEqual(self.conn.execute(
            "SELECT run_token FROM video_face_decisions WHERE job_id = %s",
            ("fo-2612-26",)).fetchone()[0], token)
        with self.conn:
            gate = record_auto_gate(self.conn, " fo-2612-26 ", "would_apply",
                                    "unambiguous", run_token=token)
        self.conn.commit()
        self.assertTrue(gate, "and the verdict of that run finds the row it wrote")

    def test_a_mode_change_leaves_the_previous_run_s_rows_but_lends_none_of_them(self):
        """raport-review59-2612: SHADOW after an AUTO run deletes nothing, inherits nothing.

        A run that is not allowed to keep a crop has no authority over the moments an
        earlier mode of the same task stored, so they survive it. Its own read-back has to
        come back empty anyway, or the mode switch would certify a cast on frames this run
        never measured.
        """
        self._video("telegram:-100:2612:27")
        self._analysis_row("fo-2612-27", "telegram:-100:2612:27")
        earlier, later = new_run_token(), new_run_token()
        with self.conn:
            self._decision("fo-2612-27", "telegram:-100:2612:27", run_token=earlier)
            self._moments("fo-2612-27", "telegram:-100:2612:27", run_token=earlier)
        self.conn.commit()

        state = face_shadow.ledger_state(self.db_url, "fo-2612-27", run_token=later)

        self.assertEqual(self._count("video_face_evidence", job_id="fo-2612-27"), 3,
                         "the moments an earlier mode stored are still there")
        self.assertFalse(state["decision"], "and none of them belongs to this run")
        self.assertEqual(state["evidence"], face_shadow.LEDGER_ABSENT)
        self.assertIsNone(state["stored_moments"])
        self.assertEqual(
            face_shadow.unwritten_records(state, mode="shadow",
                                          summary={"level": "auto", "performer_id": PERFORMER}),
            ["decision"],
            "SHADOW is not told to go and write the evidence it is forbidden to keep")
        watched = face_shadow.ledger_state(self.db_url, "fo-2612-27")
        self.assertTrue(watched["decision"], "a reviewer still reads the stored run")
        self.assertEqual(watched["stored_moments"], 3)

    def test_the_phash_ledger_still_dies_with_its_fingerprint_job(self):
        """No pHash regression: 0052's retention is the phash parent's cascade."""
        self._video("telegram:-100:2612:11")
        self._phash_job("p-2612-11", "telegram:-100:2612:11")
        with self.conn:
            self._decision("p-2612-11", "telegram:-100:2612:11")
            self._moments("p-2612-11", "telegram:-100:2612:11")
        self.conn.commit()
        with self.conn:
            self.conn.execute("DELETE FROM video_phash_jobs WHERE id = 'p-2612-11'")
        self.assertEqual(self._count("video_face_decisions"), 0)
        self.assertEqual(self._count("video_face_evidence"), 0)

    def test_the_face_only_ledger_dies_with_its_queue_row(self):
        self._video("telegram:-100:2612:12")
        self._analysis_row("fo-2612-12", "telegram:-100:2612:12")
        with self.conn:
            self._decision("fo-2612-12", "telegram:-100:2612:12")
            self._moments("fo-2612-12", "telegram:-100:2612:12")
        self.conn.commit()
        with self.conn:
            self.conn.execute("DELETE FROM video_face_analysis_jobs WHERE job_id = 'fo-2612-12'")
        self.assertEqual(self._count("video_face_decisions"), 0)
        self.assertEqual(self._count("video_face_evidence"), 0)

    # ------------------------------------------------------------- the schema itself

    def test_the_database_refuses_a_row_without_exactly_one_real_parent(self):
        self._video("telegram:-100:2612:13")
        self._phash_job("p-2612-13", "telegram:-100:2612:13")
        self._analysis_row("fo-2612-13", "telegram:-100:2612:13")
        self._analysis_row("fo-2612-13b", "telegram:-100:2612:13")
        self.conn.commit()
        # A check violation is what the row's own id is judged against, and a key
        # violation what the registries are judged against: both have to bite.
        cases = (
            ("p-2612-elsewhere", "'p-2612-elsewhere', NULL",
             psycopg.errors.ForeignKeyViolation, "a fingerprint task nobody holds"),
            ("fo-2612-elsewhere", "NULL, 'fo-2612-elsewhere'",
             psycopg.errors.ForeignKeyViolation, "an analysis row nobody holds"),
            ("x-2612-13", "'p-2612-13', 'fo-2612-13'",
             psycopg.errors.CheckViolation, "two parents for one row"),
            ("x-2612-13", "NULL, NULL",
             psycopg.errors.CheckViolation, "a row with no parent at all"),
            ("x-2612-13", "NULL, 'fo-2612-13b'",
             psycopg.errors.CheckViolation, "a parent that is not the row's own job id"),
        )
        written = ("p-2612-elsewhere", "fo-2612-elsewhere", "x-2612-13")
        for job_id, parents, error, label in cases:
            for table, columns, tail in (
                ("video_face_decisions",
                 "job_id, phash_job_id, analysis_job_id, video_id, model_version, threshold,"
                 " required_margin, level, reason, support, frames_in, frames_without_face,"
                 " frames_multiple_faces, frames_small_face, frames_invalid, faces_usable",
                 "'telegram:-100:2612:13', 'buffalo_l', 0.6, 0.2, 'candidate',"
                 " 'margin_too_small', 3, 25, 4, 0, 2, 0, 19"),
                ("video_face_evidence",
                 "job_id, phash_job_id, analysis_job_id, run_number, moment_ordinal,"
                 " video_id, timestamp_seconds, box_min_side",
                 "1, 1, 'telegram:-100:2612:13', 7.5, 90"),
            ):
                with self.assertRaises(error, msg=f"{table} accepted {label}"):
                    with self.conn:
                        self.conn.execute(
                            f"INSERT INTO {table} ({columns}) VALUES ('{job_id}', {parents},"
                            f" {tail})")
                self.conn.rollback()
        for job_id in written:
            self.assertEqual(self._count("video_face_decisions", job_id=job_id), 0)
            self.assertEqual(self._count("video_face_evidence", job_id=job_id), 0)


class FaceOnlyWorkerLedgerTest(LedgerReader):
    """The route end to end: queue, worker, real shadow, real keys."""

    VIDEO = "telegram:-100:2612:900"

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix="face-identity-2612-"))
        self.addCleanup(self._remove, self.root)
        self.frames_dir = self.root / "ml-frames-synthetic"
        self.frames_dir.mkdir()
        (self.frames_dir / "frame.jpg").write_bytes(_crop(1))
        env = patch.dict(os.environ, {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "off",
            "FACE_CAST_AUTO_APPLY_ENABLED": "false",
            "PHASH_ML_FRAMES_DIR": str(self.root),
        })
        env.start()
        self.addCleanup(env.stop)
        self._seed()
        self.conn.commit()

    @staticmethod
    def _remove(path: Path) -> None:
        import shutil

        shutil.rmtree(path, ignore_errors=True)

    def _seed(self) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, file_size_bytes, playable)"
            " VALUES (%s, 'telegram', 'Synthetic night film', 900, 55000000, 1)", (self.VIDEO,))
        self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                          " VALUES (%s, 'PHASH', %s)", (self.VIDEO, FINGERPRINT))
        self.conn.execute(
            "INSERT INTO video_phash_provenance (video_id, fingerprint, generator_version,"
            " decoder_profile, submitted_by_user_id) VALUES (%s, %s, %s, 'ffmpeg-v2',"
            " 'synthetic')", (self.VIDEO, FINGERPRINT, GENERATOR))
        self._phash_job()
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s, 'stashdb', 'alice-2612', 'Alice Able', true)"
            " ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name", (PERFORMER,))
        self.conn.execute(
            "INSERT INTO performer_reference_galleries (performer_id, model_version, status,"
            " centroid, embedding_dimensions, reference_image_count, unique_image_count,"
            " single_face_count, accepted_reference_count, excluded_reference_count,"
            " consensus_threshold, minimum_support, minimum_coverage,"
            " reference_set_updated_at, built_at)"
            " VALUES (%s, %s, 'ready', %s, 4, 5, 5, 5, 4, 1, 0.6, 2, 0.8, now(), now())"
            " ON CONFLICT (performer_id) DO UPDATE SET centroid = EXCLUDED.centroid,"
            " model_version = EXCLUDED.model_version, status = 'ready'",
            (PERFORMER, MODEL, struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)))
        self.conn.execute(
            "INSERT INTO performer_lookalike_audits (audit_key, computed_at, gallery_count,"
            " group_count, member_count, centroid_threshold, individual_threshold)"
            " VALUES ('latest', now() - interval '1 hour', 1, 0, 0, 0.6, 0.45)"
            " ON CONFLICT (audit_key) DO UPDATE SET computed_at = EXCLUDED.computed_at")
        self.conn.execute(
            "INSERT INTO face_cast_settings (id, schedule_analysis_enabled,"
            " auto_apply_enabled, auto_mode, updated_by) VALUES (1, true, false, 'off',"
            " 'operator') ON CONFLICT (id) DO UPDATE SET auto_mode = EXCLUDED.auto_mode,"
            " auto_apply_enabled = EXCLUDED.auto_apply_enabled, updated_by = 'operator'")
        self.conn.execute("DELETE FROM face_cast_eligible_performers")
        self.conn.execute("DELETE FROM face_cast_eligible_sources")

    def _phash_job(self, job_id="p-2612-900"):
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, job_kind, state, fingerprint, finished_at)"
            " VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'synthetic', 'phash', 'done',"
            " %s, clock_timestamp() - interval '1 hour')", (job_id, self.VIDEO, FINGERPRINT))

    def _payload(self, *, repeated_bytes=False):
        return {
            "status": "ok", "video_id": self.VIDEO, "model_version": MODEL,
            "frames": {"frames_in": 25, "faces_usable": 3, "frames_without_face": 0,
                       "frames_multiple_faces": 0, "frames_small_face": 0,
                       "frames_invalid": 0},
            "observations": [
                {"timestamp": stamp, "embedding": [1.0, 0.0, 0.0, 0.0],
                 "detector_score": 0.91, "box_min_side": 96,
                 "crop_base64": base64.b64encode(
                     _crop(1) if repeated_bytes else _crop(index)).decode()}
                for index, stamp in enumerate((5.0, 25.0, 45.0), start=1)],
        }

    def _file(self, run_id="identity-2612"):
        import common.face_only_analysis as face_only

        filed = face_only.enqueue(self.conn, video_id=self.VIDEO,
                                 frames_dir=str(self.frames_dir), run_id=run_id)
        self.conn.commit()
        self.assertTrue(filed["queued"], "the face-only route refused a qualifying film")
        return filed["job_id"]

    def _work(self, worker, job, *, payload=None, **patches):
        """One worker pass, with the queue's backoff waited out instantly."""
        stop = SimpleNamespace(wait=lambda _seconds: None, is_set=lambda: False)
        holders = [patch.object(worker, "_stop", stop),
                   patch.object(worker, "DB_URL", self.db_url),
                   patch.object(worker, "analyse_frames",
                                return_value=payload or self._payload())]
        holders += [patch(target, **kwargs) for target, kwargs in patches.items()]
        with contextlib.ExitStack() as stack:
            for holder in holders:
                stack.enter_context(holder)
            return worker.process_one(self.conn, job)

    def _row(self, job_id):
        return self.conn.execute(
            "SELECT state, level, reason, error, attempts FROM video_face_analysis_jobs"
            " WHERE job_id = %s", (job_id,)).fetchone()

    def _proposals(self):
        return (self._count("video_cast_proposals"), self._count("video_proposals"))

    def test_a_face_only_pass_records_its_ledger_under_its_own_row(self):
        """The night scan's job: decision, three moments, one reviewable proposal."""
        import resolver.face_analysis_worker as worker

        job_id = self._file()
        job = worker.claim_next(self.conn)
        self.conn.commit()
        self.assertEqual(job["job_id"], job_id)
        outcome = self._work(worker, job)
        self.conn.commit()

        self.assertEqual((outcome["state"], outcome["level"]), ("done", "candidate"))
        self.assertEqual(outcome["ledger"]["unwritten"], [])
        self.assertEqual(outcome["ledger"]["stored_moments"], 3)
        self.assertEqual(self._parents("video_face_decisions", job_id), [(None, job_id)])
        self.assertEqual(self._parents("video_face_evidence", job_id), [(None, job_id)] * 3)
        self.assertEqual(self._row(job_id)[:3], ("done", "candidate", "margin_too_small"))
        # A reviewer is shown moments that exist, and the claim names the face-only task.
        self.assertEqual(self._proposals(), (1, 1))
        self.assertEqual(self.conn.execute(
            "SELECT video_id, decision_job_id FROM video_cast_proposals").fetchone(),
            (self.VIDEO, job_id))
        self.assertFalse(self.frames_dir.exists(), "the frames outlived their row")

    def test_a_run_that_could_not_write_its_ledger_is_not_allowed_to_succeed(self):
        """A refused write is a retry with its frames, not a ``done`` row with nothing."""
        import resolver.face_analysis_worker as worker

        job_id = self._file()
        job = worker.claim_next(self.conn)
        self.conn.commit()
        with patch("resolver.face_shadow.record_decision",
                   side_effect=psycopg.errors.ForeignKeyViolation("job_id is not in any task")):
            outcome = self._work(worker, job)
        self.conn.commit()

        self.assertEqual((outcome["state"], outcome["reason"]), ("queued", "ledger_unwritten"))
        self.assertIn("decision", outcome["unwritten"])
        state = self._row(job_id)
        self.assertEqual(state[0], "queued", "a job that stored nothing closed as finished")
        self.assertIn("ledger_unwritten:decision", str(state[3]))
        self.assertEqual(self._count("video_face_decisions", job_id=job_id), 0)
        self.assertEqual(self._proposals(), (0, 0))
        self.assertTrue(self.frames_dir.exists(),
                        "deleting the frames made the night's eight failures unrecoverable")

        # The retry runs the same row and finishes it: nothing about the film is invented.
        # raport-review59-2612 B5: until its backoff passes, the row is queued and nobody
        # holds it, so the first claim finds nothing and the aged one finds the job.
        self.conn.commit()
        self.assertIsNone(worker.claim_next(self.conn),
                          "a deferred retry was claimable before its backoff")
        self.conn.execute("UPDATE video_face_analysis_jobs SET available_at = available_at"
                          " - INTERVAL '40 seconds' WHERE job_id = %s", (job_id,))
        self.conn.commit()
        again = worker.claim_next(self.conn)
        self.conn.commit()
        self.assertEqual(again["job_id"], job_id)
        second = self._work(worker, again)
        self.conn.commit()
        self.assertEqual((second["state"], second["level"]), ("done", "candidate"))
        self.assertEqual(self._parents("video_face_decisions", job_id), [(None, job_id)])
        self.assertEqual(self._count("video_face_evidence", job_id=job_id), 3)
        self.assertEqual(self._proposals(), (1, 1))
        self.assertFalse(self.frames_dir.exists())

    def test_no_proposal_reaches_the_reviewer_without_its_evidence(self):
        """The pending production claim's shape: support claimed, moments lost."""
        import resolver.face_analysis_worker as worker

        job_id = self._file()
        job = worker.claim_next(self.conn)
        self.conn.commit()
        with patch("resolver.face_shadow.store_evidence", return_value=False):
            outcome = self._work(worker, job)
        self.conn.commit()

        self.assertEqual(outcome["state"], "queued")
        self.assertEqual(outcome["unwritten"], ["evidence"])
        self.assertEqual(self._count("video_face_decisions", job_id=job_id), 1,
                         "the decision was written, so the job keeps it")
        self.assertEqual(self._count("video_face_evidence", job_id=job_id), 0)
        self.assertEqual(self._proposals(), (0, 0),
                         "a claim with no stored moments was offered to a reviewer anyway")

    def test_a_ledger_built_from_repeated_frames_says_how_much_it_holds(self):
        """One picture three times is one moment, and the reviewer is told so."""
        import resolver.face_analysis_worker as worker

        job_id = self._file()
        job = worker.claim_next(self.conn)
        self.conn.commit()
        outcome = self._work(worker, job, payload=self._payload(repeated_bytes=True))
        self.conn.commit()

        self.assertEqual(outcome["state"], "done")  # the ledger it owed is written
        self.assertEqual(outcome["ledger"]["stored_moments"], 1)
        self.assertEqual(self._count("video_face_evidence", job_id=job_id), 1)
        # The claim survives - a crop the reviewer can open is stored - but it carries
        # the count the ledger can show rather than only the number the matcher said.
        self.assertEqual(self._proposals(), (1, 1))
        self.assertEqual(self.conn.execute(
            "SELECT evidence ->> 'stored_moments', evidence ->> 'support'"
            " FROM video_cast_proposals LIMIT 1").fetchone(), ("1", "3"))

    def test_the_shadow_mode_still_writes_no_evidence_and_no_proposal(self):
        """The identity fix widens SHADOW by nothing: the pilot's promise holds."""
        import resolver.face_analysis_worker as worker

        with self.conn:
            self.conn.execute("UPDATE face_cast_settings SET auto_mode = 'shadow' WHERE id = 1")
        job_id = self._file()
        job = worker.claim_next(self.conn)
        self.conn.commit()
        outcome = self._work(worker, job)
        self.conn.commit()

        self.assertEqual(outcome["state"], "done")
        self.assertEqual(self._count("video_face_decisions", job_id=job_id), 1)
        self.assertEqual(self._parents("video_face_decisions", job_id), [(None, job_id)])
        self.assertEqual(self._count("video_face_evidence", job_id=job_id), 0)
        self.assertEqual(self._proposals(), (0, 0))


class FaceOnlyGateIdentityTest(LedgerReader):
    """The auto-cast gate reads a face-only decision through its film's fingerprint job."""

    VIDEO = "telegram:-100:2612:800"

    def test_a_face_only_decision_finds_the_jobs_the_gate_needs(self):
        import common.face_cast_auto as face_cast_auto

        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, file_size_bytes, playable)"
            " VALUES (%s, 'telegram', 'Gate film', 900, 55000000, 1)", (self.VIDEO,))
        self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                          " VALUES (%s, 'PHASH', %s)", (self.VIDEO, FINGERPRINT))
        self._phash_job("p-2612-800")
        self._phash_job("p-2612-801", job_kind="thumbnail")  # not a live fingerprint task
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
            " source_kind, trigger_mode) VALUES ('fo-2612-800', %s, '/data/ml-frames-gate',"
            " 'done', 'face-only', 'queue')", (self.VIDEO,))
        with self.conn:
            record_decision(self.conn, FaceDecisionRecord(
                job_id="fo-2612-800", video_id=self.VIDEO, model_version=MODEL,
                threshold=0.6, required_margin=0.2, level="auto", reason="unambiguous",
                performer_id=PERFORMER, score=0.83, score_margin=0.31, support=4,
                frames_in=25, frames_without_face=4, frames_multiple_faces=0,
                frames_small_face=2, frames_invalid=0, faces_usable=19))
            store_moments(self.conn, job_id="fo-2612-800", video_id=self.VIDEO,
                          moments=[{"moment_ordinal": 1, "timestamp_seconds": 5.0,
                                    "box_min_side": 96, "image_bytes": _crop(1)},
                                   {"moment_ordinal": 2, "timestamp_seconds": 30.0,
                                    "box_min_side": 96, "image_bytes": _crop(2)}],
                          model_version=MODEL)
        self.conn.commit()

        resolved = face_cast_auto._phash_job_for_decision(self.conn, "fo-2612-800", self.VIDEO)
        self.assertIsNotNone(resolved, "the gate lost the film's own fingerprint task")
        self.assertEqual(str(resolved[0]), self.VIDEO)
        self.assertEqual(str(resolved[1]), "done")
        phash, source_kind, _run_id, problem = face_cast_auto._check_job_and_phash(
            self.conn, "fo-2612-800", self.VIDEO)
        self.assertIsNone(problem, f"the gate refused a qualified face-only decision: {problem}")
        self.assertEqual(phash, FINGERPRINT)
        self.assertEqual(source_kind, "queue")

        unknown = face_cast_auto._check_job_and_phash(self.conn, "fo-2612-nobody", self.VIDEO)
        self.assertEqual(unknown, (None, "queue", None, "phash_job_not_done"),
                         "an unknown job cannot pass the gate")

    def test_the_panel_and_the_gate_name_the_same_fingerprint_job_when_the_film_has_two(self):
        """raport-review59-2612: ``PHASH_JOB_OF_DECISION`` needs the newest job, not any job.

        A film gets re-fingerprinted, and the row the panel files a decision under comes from
        whichever ``done`` job the join settles on. ``finished_at DESC NULLS LAST`` alone ties
        the moment two rows never finished, or finished in the same instant; without the
        ``created_at`` tie-breaker Postgres answers arbitrarily and the same decision moved
        between the ``phash`` and ``phash-generation`` counters from one query to the next -
        while the gate, which does order by ``created_at``, kept answering the same way.
        """
        import common.face_cast_auto as face_cast_auto
        import common.face_only_analysis as face_only

        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, file_size_bytes, playable)"
            " VALUES (%s, 'telegram', 'Re-fingerprinted film', 900, 55000000, 1)", (self.VIDEO,))
        self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                          " VALUES (%s, 'PHASH', %s)", (self.VIDEO, FINGERPRINT))
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state,"
            " source_kind, trigger_mode) VALUES ('fo-2612-810', %s, '/data/ml-frames-tie',"
            " 'done', 'face-only', 'queue')", (self.VIDEO,))
        with self.conn:
            record_decision(self.conn, FaceDecisionRecord(
                job_id="fo-2612-810", video_id=self.VIDEO, model_version=MODEL,
                threshold=0.6, required_margin=0.2, level="candidate",
                reason="margin_too_small", performer_id=PERFORMER, score=0.62,
                score_margin=0.05, support=3, frames_in=25, frames_without_face=4,
                frames_multiple_faces=0, frames_small_face=2, frames_invalid=0,
                faces_usable=19))

        def _unfinished(job_id, source_kind, age_hours, algorithm_version):
            self.conn.execute(
                "INSERT INTO video_phash_jobs (id, video_id, algorithm_version,"
                " decoder_profile, duration_us, submitted_by_user_id, job_kind, state,"
                " fingerprint, finished_at, source_kind, created_at)"
                " VALUES (%s, %s, %s, 'ffmpeg-v2', 900000000, 'synthetic', 'phash',"
                " 'done', %s, NULL, %s, clock_timestamp() - make_interval(hours => %s))",
                (job_id, self.VIDEO, algorithm_version, FINGERPRINT, source_kind, age_hours))

        # One row per algorithm generation, which is what a re-fingerprint run files under.
        _unfinished("p-2612-810", "phash", 3, "stash-v2")
        _unfinished("p-2612-811", "phash-generation", 1, "stash-v3")  # the re-run
        self.conn.commit()

        def _panel_source() -> str:
            row = self.conn.execute(
                "SELECT j.source_kind FROM video_face_decisions d "
                + face_cast_auto.PHASH_JOB_OF_DECISION + " WHERE d.job_id = %s",
                (face_only.FACE_ONLY_SOURCE, list(face_only.LIVE_PHASH_KINDS), "fo-2612-810"),
            ).fetchone()
            return str(row[0])

        self.assertEqual(_panel_source(), "phash-generation",
                         "the newest finished look at the film is the one the panel files under")
        gate = face_cast_auto._phash_job_for_decision(self.conn, "fo-2612-810", self.VIDEO)
        self.assertEqual(str(gate[3]), _panel_source(),
                         "the gate and the panel settled on the same row")

        # Age the re-run behind the first: the tie-breaker has to follow, not the insert order.
        self.conn.execute(
            "UPDATE video_phash_jobs SET created_at = clock_timestamp() - interval '9 hours'"
            " WHERE id = 'p-2612-811'")
        self.conn.commit()
        self.assertEqual(_panel_source(), "phash")
        gate = face_cast_auto._phash_job_for_decision(self.conn, "fo-2612-810", self.VIDEO)
        self.assertEqual(str(gate[3]), "phash")

    def _phash_job(self, job_id, *, job_kind="phash"):
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, job_kind, state, fingerprint, finished_at)"
            " VALUES (%s, %s, 'stash-v2', 'ffmpeg-v2', 900000000, 'synthetic', %s, 'done', %s,"
            " clock_timestamp() - interval '2 hours')",
            (job_id, self.VIDEO, job_kind, FINGERPRINT))


class FaceOnlyToolReportTest(unittest.TestCase):
    """The operator's report says the ledger was lost, and prints no identifiers."""

    def test_a_cycle_that_lost_its_ledger_is_counted_and_stays_countable(self):
        from common.face_only_analysis import aggregates_only
        from tools.face_only_analysis import _run_worker

        outcomes = [{"state": "queued", "reason": "ledger_unwritten",
                     "unwritten": ["decision", "evidence"], "job_id": "fo-2612aa"},
                    {"state": "done", "level": "candidate", "job_id": "fo-2612bb"}]
        with patch("resolver.face_analysis_worker.queue_enabled", return_value=True), \
                patch("resolver.face_analysis_worker.run_cycle", side_effect=outcomes):
            worker = _run_worker(object(), 2)

        self.assertEqual((worker["processed"], worker["ledger_unwritten"]), (2, 1))
        self.assertEqual(worker["states"], {"queued": 1, "done": 1})
        report = aggregates_only({"queued": 1, "worker": worker})
        self.assertEqual(report["worker"]["ledger_unwritten"], 1)
        self.assertEqual(report["privacy_guard"], "clean")
        self.assertNotIn("job_id", json.dumps(report, default=str))


if __name__ == "__main__":
    unittest.main()
