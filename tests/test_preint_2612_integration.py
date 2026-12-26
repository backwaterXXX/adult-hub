"""Integration pre-release check for v0.8.21: one chain across the three change sets.

``backend-preint-2612`` merges three snapshots that were each proven on their own branch:

* ``backend-queue-2612`` (O1) - a film an active decision hides under identical material
  never reaches the face-analysis queue;
* ``backend-extrfix-2612`` (B1-B6) - a failed extraction is refused with a token from the
  closed cause vocabulary, and an unusable resolver address is a configuration answer;
* ``backend-fix59-review-2612`` (B1-B8) - the durable face-only ledger belongs to the run
  that wrote it, and a run that could not write is retried with its frames.

Separately they are covered by ``test_duplicate_loser_queue_skip``,
``test_extraction_causes``/``test_phash_endpoint`` and ``test_face_job_identity``. What no
branch could show on its own is the handover between them, so this module walks one film
through queue -> extraction -> durable save and asserts the promises still hold where the
three change sets meet. The refusal paths matter just as much: an extraction that failed
and a ledger write that was refused must both stop the run short of a cast proposal, which
is the contract ``AGENT.md`` gives this route (cast and name claims are human-only).

Synthetic rows only, a media stub for every byte of "video", and the real schema: the
database class needs ``TEST_DATABASE_URL`` pointing at a disposable PostgreSQL (it skips
otherwise) and exercises the real foreign keys of migrations 0059 and 0060.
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

import common.face_only_analysis as face_only
import common.phash_backfill as phash_backfill
from common.face_job_identity import ANALYSIS_REGISTRY, resolve
from common.face_run_attribution import new_run_token
from common.video_face_evidence import LEDGER_ABSENT
from resolver import face_shadow

try:
    from tests.pg_helper import PgTestCase
except ImportError:  # the suite also runs with tests/ on sys.path
    from pg_helper import PgTestCase

GENERATOR = f"{phash_backfill.PHASH_ALGORITHM_VERSION}:{phash_backfill.PHASH_DECODER_PROFILE}"
DECODER_PROFILE = "resolver-ffmpeg-stash-v2"
MODEL = "buffalo_l"
PERFORMER = "stashdb:preint-2612"
FINGERPRINT = "0123456789abcdef"

KEEPER = "synthetic:preint:keeper"
LOSER = "synthetic:preint:loser"
SCENE = ("tg", "preint-2612-scene")


def _crop(marker: int) -> bytes:
    """Distinct bytes per moment: the same picture twice is one statement, not two."""
    return b"\xff\xd8" + f"synthetic-face-{marker}".encode() * 4 + b"\xff\xd9"


def _reset_gallery_cache() -> None:
    """``face_shadow`` caches gallery inputs per process; a verdict here is this fixture's."""
    from resolver import face_shadow

    face_shadow._GALLERY_CACHE["inputs"] = None
    face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
    face_shadow._GALLERY_CACHE["model_version"] = ""


class StubExtraction:
    """The stand-in for the resolver: it writes frames and reports what it would cost."""

    def __init__(self, *, charges=73_400_256, outcome=None):
        self.charges = int(charges)
        self.outcome = outcome
        self.calls: list[dict] = []

    def __call__(self, *, video_id, duration, frames_dir, cache_id):
        self.calls.append({"video_id": video_id, "duration": duration,
                           "frames_dir": frames_dir, "cache_id": cache_id})
        if self.outcome is not None:
            return dict(self.outcome)
        os.makedirs(frames_dir, exist_ok=True)
        stamps = (5.0, 25.0, 45.0)
        for index, stamp in enumerate(stamps, start=1):
            Path(frames_dir, f"frame_{index}.jpg").write_bytes(_crop(index))
        Path(frames_dir, "manifest.json").write_text(
            json.dumps({"frames": [
                {"path": str(Path(frames_dir, f"frame_{index}.jpg")), "timestamp": stamp}
                for index, stamp in enumerate(stamps, start=1)]}), encoding="utf-8")
        return {"ok": True, "bytes_read": self.charges, "frames_written": len(stamps)}


class PreintChainTest(PgTestCase):
    """Queue, extraction and the durable ledger, on one real PostgreSQL with real keys."""

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix="preint2612-"))
        self.addCleanup(self._remove, self.root)
        _reset_gallery_cache()
        self.addCleanup(_reset_gallery_cache)
        env = patch.dict(os.environ, {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "off",
            "FACE_CAST_AUTO_APPLY_ENABLED": "false",
            "PHASH_ML_FRAMES_DIR": str(self.root),
        })
        env.start()
        self.addCleanup(env.stop)
        self._catalog()
        self._gallery()
        self.conn.commit()

    @staticmethod
    def _remove(path: Path) -> None:
        import shutil

        shutil.rmtree(path, ignore_errors=True)

    # ---------------------------------------------------------------- fixtures

    def _film(self, video_id: str, *, scene: tuple[str, str] | None = None) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, duration, file_size_bytes, playable,"
            " scene_match_source, scene_match_external_id) VALUES (%s, 'telegram', %s, 600,"
            " 55000000, 1, %s, %s)",
            (video_id, video_id, *(scene or (None, None))))
        self.conn.execute("INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                          " VALUES (%s, 'PHASH', %s)", (video_id, FINGERPRINT))
        self.conn.execute(
            "INSERT INTO video_phash_provenance (video_id, fingerprint, generator_version,"
            " decoder_profile, submitted_by_user_id) VALUES (%s, %s, %s, %s, 'synthetic')",
            (video_id, FINGERPRINT, GENERATOR, DECODER_PROFILE))

    def _catalog(self) -> None:
        """A film, and its confirmed twin hidden under it by an active decision."""
        self._film(KEEPER, scene=SCENE)
        self._film(LOSER, scene=SCENE)
        self.conn.execute(
            "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id,"
            " state, created_at, snapshot, evidence) VALUES (%s, %s, 'synthetic-op', 'active',"
            " CURRENT_TIMESTAMP, '{}', '')", (LOSER, KEEPER))

    def _gallery(self) -> None:
        self.conn.execute(
            "INSERT INTO performer_catalog (id, source, source_id, name, active)"
            " VALUES (%s, 'stashdb', 'preint-2612', 'Alice Able', true)"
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

    def _mode(self, mode: str) -> None:
        self.conn.execute(
            "INSERT INTO face_cast_settings (id, schedule_analysis_enabled,"
            " auto_apply_enabled, auto_mode, updated_by) VALUES (1, false, false, %s,"
            " 'operator') ON CONFLICT (id) DO UPDATE SET auto_mode = EXCLUDED.auto_mode,"
            " auto_apply_enabled = EXCLUDED.auto_apply_enabled, updated_by = 'operator'",
            (mode,))
        self.conn.commit()

    def _payload(self, video_id: str) -> dict:
        return {
            "status": "ok", "video_id": video_id, "model_version": MODEL,
            "frames": {"frames_in": 3, "faces_usable": 3, "frames_without_face": 0,
                       "frames_multiple_faces": 0, "frames_small_face": 0,
                       "frames_invalid": 0},
            "observations": [
                {"timestamp": stamp, "embedding": [1.0, 0.0, 0.0, 0.0],
                 "detector_score": 0.91, "box_min_side": 96,
                 "crop_base64": base64.b64encode(_crop(index)).decode()}
                for index, stamp in enumerate((5.0, 25.0, 45.0), start=1)],
        }

    # ------------------------------------------------------------------ helpers

    def _hidden(self) -> set[str]:
        return face_only.confirmed_duplicate_losers(self.conn)

    def _scan(self, **kwargs) -> list[dict]:
        """The queue's answer: one read of the verdict, then the films it may speak for."""
        return face_only.cohort(self.conn, limit=2,
                                confirmed_duplicates=sorted(self._hidden()), **kwargs)

    def _run(self, extractor: StubExtraction) -> dict:
        return face_only.run(self.conn, facts=self._scan(), extractor=extractor,
                             execute=True, run_id="preint2612", frames_root=str(self.root))

    def _row(self, job_id: str) -> tuple:
        return self.conn.execute(
            "SELECT state, level, reason, error, attempts, available_at, run_id"
            " FROM video_face_analysis_jobs WHERE job_id = %s", (job_id,)).fetchone()

    def _count(self, table: str, *, video_id: str | None = None) -> int:
        where, args = "", ()
        if video_id is not None:
            where, args = " WHERE video_id = %s", (video_id,)
        return int(self.conn.execute(
            f"SELECT count(*) FROM {table}{where}", args).fetchone()[0])

    def _proposals(self) -> tuple[int, int]:
        return (self._count("video_cast_proposals"), self._count("video_proposals"))

    def _work(self, worker, job: dict, *, patches: dict | None = None):
        """One worker pass: its own backoff never sleeps, and the analysis is the stub."""
        stop = SimpleNamespace(wait=lambda _seconds: None, is_set=lambda: False)
        holders = [patch.object(worker, "_stop", stop),
                   patch.object(worker, "DB_URL", self.db_url),
                   patch.object(worker, "analyse_frames",
                                return_value=self._payload(job["video_id"]))]
        holders += [patch(target, **kwargs) for target, kwargs in (patches or {}).items()]
        with contextlib.ExitStack() as stack:
            for holder in holders:
                stack.enter_context(holder)
            return worker.process_one(self.conn, job)

    # ------------------------------------------------- queue -> extraction -> save

    def test_the_confirmed_twin_never_waits_in_line_for_a_face_only_look(self):
        """O1 lands before LIMIT: the batch is reachable films, not half-empty."""
        from common import material_relation

        self.assertEqual(self._hidden(), {LOSER},
                         "an active decision over identical material did not hide its loser")
        self.assertEqual([pair["relation"] for pair in
                          material_relation.active_duplicate_pairs(self.conn)
                          if pair["loser_id"] == LOSER], ["identical"])
        scanned = [str(row["id"]) for row in self._scan()]
        self.assertEqual(scanned, [KEEPER], "the hidden twin took a slot in the batch")
        self.assertEqual(face_only.confirmed_duplicate_films_in_scope(
            self.conn, confirmed_duplicates=sorted(self._hidden())), 1)
        # A named film is an operator's question, not a verdict about the material.
        self.assertEqual([str(row["id"]) for row in
                          face_only.cohort(self.conn, video_ids=[LOSER], limit=2)], [LOSER])
        self.conn.rollback()

    def test_one_chain_files_a_row_and_the_pilot_stores_an_attributed_decision(self):
        """Queue -> extraction -> durable face-only save, with no cast and no proposal."""
        import resolver.face_analysis_worker as worker

        self._mode("shadow")
        extractor = StubExtraction()
        tally = self._run(extractor)
        self.conn.commit()

        self.assertEqual((tally["eligible"], tally["queued"], tally["frames_kept"]), (1, 1, 3))
        self.assertEqual([call["video_id"] for call in extractor.calls], [KEEPER])
        # The extraction was asked with the split pHash job's own cache identity.
        self.assertEqual(extractor.calls[0]["cache_id"], face_only.range_cache_id(KEEPER))
        job_id = face_only.face_only_job_id(KEEPER)
        self.assertEqual(self._row(job_id)[0], "queued")
        frames_dir = Path(self._run_frames_dir(job_id))
        self.assertTrue((frames_dir / "manifest.json").is_file(),
                        "the stub media never reached the row's directory")

        job = worker.claim_next(self.conn)
        self.conn.commit()
        self.assertEqual(job["job_id"], job_id)
        outcome = self._work(worker, job)
        self.conn.commit()

        self.assertEqual(outcome["state"], "done")
        ledger = outcome["ledger"]
        self.assertEqual(ledger["unwritten"], [])
        self.assertTrue(ledger["run_token"], "a run closed without naming itself")
        self.assertEqual(ledger["decision_run_token"], ledger["run_token"])
        # The durable rows hang off the face-only task, under the real 0059/0060 keys.
        owner = resolve(self.conn, job_id)
        self.assertEqual((owner["registry"], owner["video_id"]), (ANALYSIS_REGISTRY, KEEPER))
        decision = self.conn.execute(
            "SELECT level, run_token, analysis_job_id, phash_job_id, video_id"
            " FROM video_face_decisions WHERE job_id = %s", (job_id,)).fetchone()
        self.assertEqual((decision[1], decision[2], decision[3], decision[4]),
                         (ledger["run_token"], job_id, None, KEEPER))
        # SHADOW measures and never keeps a face: no crop, no proposal, no cast.
        self.assertEqual(self._count("video_face_evidence", video_id=KEEPER), 0)
        self.assertEqual(ledger["evidence"], LEDGER_ABSENT)
        self.assertEqual(self._proposals(), (0, 0))
        self.assertEqual(self._count("video_performers", video_id=KEEPER), 0)
        # The ledger answers this run only: a foreign token is not this run's history.
        self.assertTrue(face_shadow.ledger_state(self.db_url, job_id,
                                                 run_token=ledger["run_token"])["decision"])
        self.assertFalse(face_shadow.ledger_state(self.db_url, job_id,
                                                  run_token=new_run_token())["decision"])
        self.assertFalse(frames_dir.exists(), "the frames outlived the row that held them")

    def _run_frames_dir(self, job_id: str) -> str:
        return str(self.conn.execute("SELECT frames_dir FROM video_face_analysis_jobs"
                                     " WHERE job_id = %s", (job_id,)).fetchone()[0])

    # ------------------------------------------------------- refusal after a fault

    def test_a_refused_extraction_is_a_documented_cause_and_files_nothing(self):
        """The extrfix vocabulary survives the merge: a token, a count, and no row."""
        from common import extraction_causes as causes

        reason = causes.reason_for("generation_failed", "resolver_unreachable")
        self.assertIn(reason, face_only.REASONS)
        extractor = StubExtraction(outcome={"ok": False, "reason": reason, "bytes_read": 2048})
        tally = self._run(extractor)
        self.conn.commit()

        self.assertEqual(tally["by_reason"].get(reason), 1)
        self.assertEqual(tally["queued"], 0)
        self.assertEqual(self._count("video_face_analysis_jobs"), 0,
                         "a film that was never read holds a queue row")
        self.assertEqual(self._count("video_face_decisions"), 0)
        self.assertEqual(list(self.root.iterdir()), [],
                         "the failed extraction left its directory behind")

    def test_an_unusable_resolver_address_is_refused_before_the_first_byte(self):
        """B1/B6 on the real CLI process: a JSON refusal, no traceback, no address."""
        import subprocess
        import sys

        proc = subprocess.run(
            [sys.executable, "tools/face_only_analysis.py", "--limit", "1",
             "--db-url", self.db_url],
            cwd=str(Path(__file__).resolve().parents[1]),
            env={**os.environ, "PHASH_RESOLVER_URL": "http://[::1/admin"},
            capture_output=True, text=True, timeout=120)
        printed = proc.stdout + proc.stderr
        report = json.loads(proc.stdout)

        self.assertEqual((report["ok"], report["mode"]), (False, "refused"))
        self.assertEqual(list(report["by_reason"]), ["resolver_url_invalid"])
        for reason in report["by_reason"]:
            self.assertIn(reason, face_only.REASONS)
        self.assertEqual(report["privacy_guard"], "clean")
        self.assertNotIn("Traceback", printed, "the CLI crashed on a bad address")
        self.assertNotIn("[::1", printed, "the refusal printed the configured address")
        self.assertEqual(self._count("video_face_analysis_jobs"), 0,
                         "a refused run still filed work")

    def test_a_refused_ledger_write_requeues_the_run_and_never_asks_a_reviewer(self):
        """The night scan's failure mode: refused write, no done, no proposal, frames kept."""
        import resolver.face_analysis_worker as worker

        self._mode("off")  # the storing mode: here a proposal would normally be offered
        tally = self._run(StubExtraction())
        self.conn.commit()
        self.assertEqual(tally["queued"], 1)
        job_id = face_only.face_only_job_id(KEEPER)

        job = worker.claim_next(self.conn)
        self.conn.commit()
        with patch("resolver.face_shadow.store_moments",
                   side_effect=psycopg.errors.ForeignKeyViolation(
                       "job_id is not in either task registry")):
            outcome = self._work(worker, job)
        self.conn.commit()

        self.assertEqual((outcome["state"], outcome["reason"]), ("queued", "ledger_unwritten"))
        self.assertEqual(outcome["unwritten"], ["evidence"])
        state = self._row(job_id)
        self.assertEqual(state[0], "queued", "a job that stored no moments closed as finished")
        self.assertIn("ledger_unwritten:evidence", str(state[3]))
        self.assertEqual(state[4], 1, "the refused attempt was not counted")
        # Nothing reached a reviewer: the run stopped short of the proposal and the cast.
        self.assertEqual(self._proposals(), (0, 0))
        self.assertEqual(self._count("video_face_evidence", video_id=KEEPER), 0)
        self.assertEqual(self._count("video_performers", video_id=KEEPER), 0)
        # The frames survive the refusal, and the retry waits out its backoff.
        self.assertTrue(Path(self._run_frames_dir(job_id)).is_dir(),
                        "deleting the frames made the failure unrecoverable")
        self.assertIsNone(worker.claim_next(self.conn),
                          "a deferred retry was claimable before its backoff")


if __name__ == "__main__":
    unittest.main()
