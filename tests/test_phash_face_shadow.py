"""Unit tests for the pHash worker biometric shadow decision mode."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import logging
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from common.phash_schedule_face import UNKNOWN_MODE
import resolver.face_analysis_entry as face_analysis_entry
import resolver.face_shadow as face_shadow
import resolver.phash_subprocess_entry as phash_subprocess_entry
import resolver.phash_worker as phash_worker


class _FakeDetector:
    def __init__(self, embedding=(1.0, 0.0, 0.0, 0.0), score=0.95, box=(10, 10, 120, 120)):
        self.embedding = embedding
        self.score = score
        self.box = box

    def extract(self, _image_bytes: bytes):
        return [SimpleNamespace(
            box_xywh=self.box,
            detector_score=self.score,
            embedding=self.embedding,
        )]


class _FakeConn:
    """The reads the shadow path makes, answered from what a test chose to store.

    ``registry`` is which task table holds the job id (``common.face_job_identity`` asks
    before any ledger row is written), ``decision`` whether that job's decision row is in
    the database, and ``moments`` how many moments its evidence ledger keeps - never
    written (``None``), a certified zero (``0``), or N. A proposal is only offered over
    stored records, so a test that wants one has to say it stored them.

    ``run_token``/``video_id`` are the attribution those stored rows carry. A run judges
    itself by its own token and its decision row by its own film, so a test that wants the
    run to succeed has to give both to the rows; leaving ``run_token`` unset makes every
    stored row a stranger's.
    """

    def __init__(self, performer_name: str | None = None, *, registry: str | None = "phash",
                 decision: bool = False, moments: int | None = None,
                 run_token: str | None = None,
                 video_id: str = "telegram:-100:1:7",
                 evidence_video_id: str | None = None,
                 other_run_moments: int | None = None) -> None:
        self.rolled_back = False
        self.closed = False
        self.committed = False
        self.performer_name = performer_name
        self.registry = registry
        self.decision = decision
        self.moments = moments
        self.run_token = run_token
        self.video_id = video_id
        self.evidence_video_id = evidence_video_id or video_id
        self.other_run_moments = other_run_moments

    def _answer(self, sql: str, params=None):
        text = " ".join(str(sql).split())
        if "FROM (SELECT" in text:  # the membership probe of common.face_job_identity
            return {"phash": (True, False, None, None),
                    "analysis": (False, True, None, None),
                    None: (False, False, None, None)}[self.registry]
        if "FROM video_face_decisions WHERE job_id = %s" in text:
            if not self.decision:
                return None
            return ("candidate", self.video_id, self.run_token)
        if "coalesce(max(run_number), 0)" in text:  # the run the writer is about to file
            return (0,)
        if "max(run_number)" in text:
            return (1,) if self.moments is not None else None
        if "FROM video_face_evidence WHERE job_id = %s AND run_number" in text:
            return None
        name = self.performer_name
        return (name,) if name else None

    def _ledger_rows(self, ordinals, run_number: int, run_token: str | None, video_id: str):
        return [(run_number, ordinal, video_id, 12.5 + 20 * ordinal, 90, 0.75,
                 b"crop" if ordinal == 1 else None, None, "model-1", None, run_token)
                for ordinal in ordinals]

    def _rows(self, sql: str, params=None) -> list[tuple]:
        text = " ".join(str(sql).split())
        if "FROM video_face_evidence WHERE job_id" not in text:
            return []
        if "AND run_token = %s" in text:
            # The rows of one named run: only that run's token has them, and what another
            # attempt left behind stays another attempt's evidence.
            asked = str((params or (None, None))[1])
            if self.run_token is not None and asked == self.run_token:
                return self._ledger_rows(range(1, self.moments + 1) if self.moments else range(0, 1),
                                         1, self.run_token, self.evidence_video_id)
            if self.other_run_moments:
                return self._ledger_rows(range(1, self.other_run_moments + 1), 2,
                                         "ffffffff00000000", self.evidence_video_id)
            return []
        return self._ledger_rows(range(1, self.moments + 1) if self.moments else range(0, 1),
                                 1, self.run_token, self.evidence_video_id)

    def execute(self, _sql, _params=None):
        row, rows = self._answer(_sql, _params), self._rows(_sql, _params)
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows)

    # The evidence ledger is written inside one transaction, so a fake that cannot
    # be used as a context manager hides the write instead of recording it.
    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc, _tb):
        if exc_type is None:
            self.committed = True
        return False

    def rollback(self) -> None:
        self.rolled_back = True

    def commit(self) -> None:
        self.committed = True

    def close(self) -> None:
        self.closed = True


class TestFaceShadowDefaultsAndDegradation(unittest.TestCase):
    def test_disabled_by_default_preserves_existing_behavior(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PHASH_FACE_SHADOW_ENABLED", None)
            os.environ.pop("PHASH_ML_FRAMES_ENABLED", None)
            self.assertFalse(face_shadow.face_shadow_enabled())
            self.assertEqual(phash_worker._ml_frames_settings("combined"), ({}, None))

        payload = {
            "video_id": "telegram:-100:1:7",
            "duration_us": 120_000_000,
            "byte_budget": 50_000_000,
            "timeout_seconds": 30,
            "cache_dir": "/tmp/cache",
            "cache_id": "cache-123",
            "job_kind": "combined",
            "playback_bytes_per_second": 500_000,
            "idle_bytes_per_second": 2_000_000,
        }
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", new_callable=io.StringIO) as out, \
             patch("resolver.phash_subprocess_entry.telegram_phash", return_value=("fp", 100, b"jpg")) as mock_phash, \
             patch("resolver.phash_subprocess_entry.make_shadow_callback") as mock_cb, \
             patch("resolver.phash_subprocess_entry.signal.signal"):
            phash_subprocess_entry.main()

        mock_cb.assert_not_called()
        self.assertNotIn("ml_frame_callback", mock_phash.call_args[1])
        parsed = json.loads(out.getvalue())
        self.assertNotIn("face_shadow", parsed)

    def test_missing_biometric_opt_in_skips_shadow_without_failing_phash(self):
        with patch.dict(os.environ, {"ADULT_HUB_BIOMETRIC_ENABLED": "false"}):
            callback, state = face_shadow.make_shadow_callback()
        self.assertIsNone(callback)
        self.assertEqual(state, {"status": "skipped", "reason": "BiometricDisabled"})

        with tempfile.TemporaryDirectory() as ml_dir:
            payload = {
                "video_id": "telegram:-100:1:7",
                "duration_us": 120_000_000,
                "byte_budget": 50_000_000,
                "timeout_seconds": 30,
                "cache_dir": "/tmp/cache",
                "cache_id": "cache-123",
                "job_kind": "combined",
                "playback_bytes_per_second": 500_000,
                "idle_bytes_per_second": 2_000_000,
                "ml_frames_dir": ml_dir,
                "face_shadow": True,
            }
            with patch.dict(os.environ, {"ADULT_HUB_BIOMETRIC_ENABLED": "false"}), \
                 patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                 patch("sys.stdout", new_callable=io.StringIO) as out, \
                 patch("resolver.phash_subprocess_entry.telegram_phash", return_value=("fp", 100, b"jpg")), \
                 patch("resolver.phash_subprocess_entry.signal.signal"):
                phash_subprocess_entry.main()

        parsed = json.loads(out.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["fingerprint"], "fp")
        self.assertEqual(parsed["face_shadow"], {"status": "skipped", "reason": "BiometricDisabled"})


class TestFaceShadowEndToEnd(unittest.TestCase):
    def test_child_extracts_observations_and_parent_logs_sanitized_decision(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            frame_a = Path(tmp_dir) / "frame_00.jpg"
            frame_b = Path(tmp_dir) / "frame_01.jpg"
            frame_a.write_bytes(b"fake-jpeg-a")
            frame_b.write_bytes(b"fake-jpeg-b")
            secret_vec = (0.987654321, 0.123456789, 0.0, 0.0)

            callback, state = face_shadow.make_shadow_callback(
                detector_factory=lambda: _FakeDetector(embedding=secret_vec),
            )
            assert callback is not None
            callback([
                {"index": 0, "timestamp": 10.0, "path": str(frame_a)},
                {"index": 1, "timestamp": 20.0, "path": str(frame_b)},
            ])

        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["frames"]["faces_usable"], 2)

        fake_conn = _FakeConn()
        galleries = {
            "perf-1": (1.0, 0.0, 0.0, 0.0),
            "perf-2": (0.0, 1.0, 0.0, 0.0),
        }
        with patch("resolver.face_shadow.db.connect", return_value=fake_conn), \
             self.assertLogs("resolver.face_shadow", level=logging.INFO) as captured:
            decision = face_shadow.evaluate_face_shadow(
                "postgresql://unused",
                "job-42",
                state,
                gallery_loader=lambda _conn: (galleries, set()),
            )

        self.assertTrue(fake_conn.rolled_back)
        self.assertTrue(fake_conn.closed)
        self.assertEqual(decision["level"], "auto")
        self.assertEqual(decision["reason"], "unambiguous")
        self.assertEqual(decision["performer_id"], "perf-1")
        self.assertEqual(decision["support"], 2)
        self.assertGreater(decision["score"], 0.9)
        self.assertGreater(decision["margin"], 0.8)

        log_text = "\n".join(captured.output)
        self.assertIn("decision=auto", log_text)
        self.assertIn("reason=unambiguous", log_text)
        self.assertIn("support=2", log_text)
        self.assertNotIn("0.987654", log_text)
        self.assertNotIn("0.123456", log_text)
        self.assertNotIn("frame_00.jpg", log_text)
        self.assertNotIn("http://", log_text)

    def test_the_detection_budget_starts_when_the_frames_arrive(self):
        """A slow download must not spend the analysis budget before it starts.

        The callback is built before the frames are fetched, and a fingerprint of
        a long film reads for two minutes. Measuring the budget from construction
        silently analysed nothing on exactly those videos, and the decision looked
        like "no usable face" instead of "out of time".
        """
        clock = {"now": 0.0}
        with tempfile.TemporaryDirectory() as tmp_dir:
            frame = Path(tmp_dir) / "frame_00.jpg"
            frame.write_bytes(b"fake-jpeg")
            with patch.object(face_shadow.time, "monotonic", lambda: clock["now"]):
                callback, state = face_shadow.make_shadow_callback(
                    detector_factory=lambda: _FakeDetector(),
                    budget_seconds=60.0,
                )
                clock["now"] = 240.0  # the download took four budgets
                assert callback is not None
                callback([{"index": 0, "timestamp": 10.0, "path": str(frame)}])

        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["frames"]["frames_in"], 1)
        self.assertEqual(state["frames"]["faces_usable"], 1)
        self.assertEqual(state["frames"]["frames_skipped_deadline"], 0)

    def test_a_slow_detector_still_loses_the_remaining_frames(self):
        clock = {"now": 0.0}
        class _SlowDetector(_FakeDetector):
            def extract(self, image_bytes: bytes):
                clock["now"] += 40.0
                return super().extract(image_bytes)

        with tempfile.TemporaryDirectory() as tmp_dir:
            frames = []
            for index in range(3):
                path = Path(tmp_dir) / f"frame_{index:02d}.jpg"
                path.write_bytes(b"fake-jpeg")
                frames.append({"index": index, "timestamp": float(index), "path": str(path)})
            with patch.object(face_shadow.time, "monotonic", lambda: clock["now"]):
                callback, state = face_shadow.make_shadow_callback(
                    detector_factory=_SlowDetector, budget_seconds=60.0)
                assert callback is not None
                callback(frames)

        self.assertEqual(state["frames"]["frames_in"], 2)
        self.assertEqual(state["frames"]["frames_skipped_deadline"], 1)

    def test_skipped_attempt_is_recorded_so_the_denominator_exists(self):
        payload = {
            "status": "skipped", "reason": "BiometricDisabled",
            "video_id": "telegram:-1:2:9", "model_version": "model-a",
            "frames": {"frames_in": 0, "faces_usable": 0},
        }
        captured = {}
        # A known mode: the attempt is recorded so the table keeps its denominator.
        # With no trustworthy mode the run stops before any row exists (D61).
        with patch.object(face_shadow, "resolve_auto_mode", return_value="off"), \
             patch.object(face_shadow, "store_decision",
                          side_effect=lambda _db, _job, _payload, summary, **_kw:
                          captured.setdefault("summary", summary)):
            result = face_shadow.evaluate_face_shadow("postgresql://unused", "job-skip", payload)

        self.assertEqual(result["level"], "skipped")
        self.assertEqual(result["reason"], "BiometricDisabled")
        self.assertEqual(captured["summary"]["level"], "no_result")
        self.assertEqual(captured["summary"]["reason"], "skipped:BiometricDisabled")
        self.assertIsNone(captured["summary"]["performer_id"])

    def test_parent_shadow_error_never_fails_phash_job(self):
        job = {
            "id": "p-shadow-err",
            "video_id": "telegram:-100:1:7",
            "duration_us": 120_000_000,
            "algorithm_version": "v2",
            "decoder_profile": "prof",
            "job_kind": "combined",
            "lease_token": "tok",
            "submitted_by_user_id": "u1",
        }
        compute_result = {
            "ok": True,
            "fingerprint": "0123456789abcdef",
            "bytes_read": 1024,
            "thumbnail": b"thumb",
            "face_shadow": {"status": "ok", "frames": {"frames_in": 1, "faces_usable": 1}, "observations": []},
        }
        with patch.dict(os.environ, {"PHASH_FACE_SHADOW_ENABLED": "true"}), \
             patch("resolver.phash_worker._maintain_lease"), \
             patch("resolver.phash_worker._compute", return_value=compute_result), \
             patch("resolver.phash_worker._store_success", return_value=True) as mock_store, \
             patch("resolver.phash_worker._record_failed_result") as mock_fail, \
             patch("resolver.phash_worker.evaluate_face_shadow", side_effect=RuntimeError("db vanished")):
            phash_worker._process(job, leader=SimpleNamespace())

        mock_store.assert_called_once()
        mock_fail.assert_not_called()

    def test_flag_can_be_switched_off_without_a_restart(self):
        with tempfile.TemporaryDirectory() as ml_dir:
            with patch.dict(os.environ, {
                "PHASH_FACE_SHADOW_ENABLED": "true",
                "PHASH_ML_FRAMES_DIR": ml_dir,
            }):
                enabled, job_dir = phash_worker._ml_frames_settings("combined")
                self.assertTrue(enabled.get("face_shadow"))
                self.assertIsNotNone(job_dir)
            with patch.dict(os.environ, {"PHASH_FACE_SHADOW_ENABLED": "false"}):
                disabled, no_dir = phash_worker._ml_frames_settings("combined")
        self.assertEqual(disabled, {})
        self.assertIsNone(no_dir)

    def test_detection_budget_is_bounded_and_can_be_disabled(self):
        with patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "15"}):
            self.assertEqual(face_shadow.detection_budget_seconds(), 15.0)
        with patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "0"}):
            self.assertEqual(face_shadow.detection_budget_seconds(), 0.0)
        with patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "nonsense"}):
            self.assertEqual(face_shadow.detection_budget_seconds(),
                             face_shadow.DEFAULT_DETECTION_BUDGET_SECONDS)

    def test_an_attempt_without_material_keeps_the_reason_it_was_cut_short(self):
        from resolver.phash_subprocess_entry import _final_shadow_state

        final = _final_shadow_state({"status": "skipped", "reason": "no_frames_extracted",
                                     "_stats": {"frames": 0, "skipped": 0,
                                                "error": "MlTimeout"}})

        self.assertEqual(final["status"], "skipped")
        self.assertEqual(final["reason"], "MlTimeout")
        self.assertNotIn("_stats", final)

    def test_an_attempt_that_kept_frames_is_analysed_even_after_a_timeout(self):
        """Twenty-five frames are material: a callback timeout must not discard it.

        The frames are handed over before the stats are reported, so recording the
        whole attempt as skipped threw away observations that had already arrived.
        """
        from resolver.phash_subprocess_entry import _final_shadow_state

        folded = _final_shadow_state({"status": "ok", "reason": "", "frames": {"faces_usable": 3},
                                      "_stats": {"frames": 25, "error": "MlTimeout"}})

        self.assertEqual(folded["status"], "ok")
        self.assertEqual(folded["frames"]["faces_usable"], 3)
        self.assertNotIn("_stats", folded)

    def test_separate_analysis_keeps_frames_instead_of_detecting_in_the_child(self):
        with tempfile.TemporaryDirectory() as ml_dir, \
             patch.dict(os.environ, {
                 "PHASH_FACE_SHADOW_ENABLED": "true",
                 "PHASH_ML_FRAMES_ENABLED": "false",
                 "PHASH_ML_FRAMES_DIR": ml_dir,
                 "PHASH_FACE_ANALYSIS_SEPARATE": "true",
             }):
            settings, job_dir = phash_worker._ml_frames_settings("combined")
            try:
                self.assertTrue(settings["ml_keep_frames"])
                self.assertNotIn("face_shadow", settings,
                                 "the child no longer runs the detector")
            finally:
                if job_dir and Path(job_dir).exists():
                    Path(job_dir).rmdir()

    def test_a_hung_analysis_is_skipped_instead_of_failing_the_job(self):
        with patch.object(phash_worker.subprocess, "Popen") as popen, \
             patch.object(phash_worker.os, "killpg"):
            popen.return_value.communicate.side_effect = [
                subprocess.TimeoutExpired("analysis", 1), ("", ""),
            ]
            result = phash_worker._analyse_face_frames(
                {"id": "p-1", "video_id": "telegram:-1:2:3"}, "/tmp/frames")

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "AnalysisTimeout")
        self.assertEqual(result["video_id"], "telegram:-1:2:3")

    def test_analysis_of_kept_frames_returns_its_payload(self):
        payload = {"status": "ok", "frames": {"frames_in": 25}, "observations": []}
        with patch.object(phash_worker.subprocess, "Popen") as popen:
            popen.return_value.communicate.return_value = (json.dumps(payload), "")
            popen.return_value.returncode = 0
            result = phash_worker._analyse_face_frames(
                {"id": "p-2", "video_id": "telegram:-1:2:4"}, "/tmp/frames")

        self.assertEqual(result, payload)

    def test_the_separate_analysis_measures_its_budget_after_the_frames_load(self):
        """Reading 25 frames off a slow disk must not eat the detection budget.

        The entry process loads the manifest and the JPEGs first; a budget started
        before that would leave a fraction of a second for the detector itself,
        and on a slower disk the analysis would be skipped every single time.
        """
        clock = {"now": 100.0}
        seen: dict = {}

        def slow_load(_directory, _original=None):
            clock["now"] += 90.0          # one and a half budgets spent on reading
            return [{"path": __file__, "timestamp": 1.0}]

        def fake_collect(frames, detector, *, settings=None, deadline=None, cancel=None):
            seen["deadline"] = deadline
            seen["budget"] = None if deadline is None else deadline - clock["now"]
            return {"status": "ok", "frames": {"frames_in": len(frames)}, "observations": []}

        with patch.object(face_analysis_entry, "load_frames", slow_load), \
             patch.object(face_analysis_entry, "time",
                          SimpleNamespace(monotonic=lambda: clock["now"])), \
             patch.object(face_analysis_entry, "collect_shadow_observations", fake_collect), \
             patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "60"}):
            result = face_analysis_entry.analyse(
                {"video_id": "telegram:-1:2:5", "frames_dir": "/tmp/frames"},
                detector_factory=lambda: object())

        self.assertEqual(result["status"], "ok")
        self.assertAlmostEqual(seen["budget"], 60.0, places=3)

    def test_worker_enabled_enables_ml_frames_and_shadow_flag(self):
        with tempfile.TemporaryDirectory() as ml_dir, \
             patch.dict(os.environ, {
                 "PHASH_FACE_SHADOW_ENABLED": "true",
                 "PHASH_ML_FRAMES_ENABLED": "false",
                 "PHASH_ML_FRAMES_DIR": ml_dir,
             }):
            settings, job_dir = phash_worker._ml_frames_settings("combined")
            try:
                self.assertTrue(settings["face_shadow"])
                self.assertEqual(settings["ml_frames_dir"], job_dir)
                self.assertEqual(settings["ml_extra_samples"], 0,
                                 "one frame per position unless asked for more")
                self.assertTrue(Path(job_dir).is_dir())
            finally:
                if job_dir and Path(job_dir).exists():
                    Path(job_dir).rmdir()


if __name__ == "__main__":
    unittest.main()

class TestGalleryInputsCache(unittest.TestCase):
    def setUp(self) -> None:
        face_shadow._GALLERY_CACHE["inputs"] = None
        face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
        self.loads = 0

    def _loader(self, _conn):
        self.loads += 1
        return {"alice": (1.0, 0.0)}, set()

    def test_reuses_inputs_within_the_window(self):
        with patch.object(face_shadow.db, "connect", return_value=_FakeConn()):
            first = face_shadow.gallery_inputs_cached(None, gallery_loader=self._loader, now=100.0)
            second = face_shadow.gallery_inputs_cached(None, gallery_loader=self._loader, now=200.0)
        self.assertEqual(self.loads, 1)
        self.assertIs(first, second)

    def test_reloads_after_the_window(self):
        with patch.object(face_shadow.db, "connect", return_value=_FakeConn()):
            face_shadow.gallery_inputs_cached(None, gallery_loader=self._loader, now=100.0)
            face_shadow.gallery_inputs_cached(
                None, gallery_loader=self._loader, now=100.0 + face_shadow.GALLERY_CACHE_SECONDS)
        self.assertEqual(self.loads, 2)

    def test_closes_the_connection(self):
        conn = _FakeConn()
        with patch.object(face_shadow.db, "connect", return_value=conn):
            face_shadow.gallery_inputs_cached(None, gallery_loader=self._loader, now=1.0)
        self.assertTrue(conn.closed)
        self.assertTrue(conn.rolled_back)

    def test_reloads_when_the_model_version_changes(self):
        with patch.object(face_shadow.db, "connect", return_value=_FakeConn()):
            face_shadow.gallery_inputs_cached(
                None, gallery_loader=self._loader, model_version="model-a", now=100.0)
            face_shadow.gallery_inputs_cached(
                None, gallery_loader=self._loader, model_version="model-b", now=110.0)
        self.assertEqual(self.loads, 2)


class TestShadowIsolation(unittest.TestCase):
    """SHADOW measures; it leaves neither a face nor a name behind.

    The mode is what decides, not a switch: a pilot started from the panel writes
    the decision and the verdict, and nothing that could be read back as a cast.
    """

    PAYLOAD = {
        "status": "ok",
        "video_id": "telegram:-100:9:1",
        "model_version": "buffalo_l",
        "frames": {"frames_in": 25, "faces_usable": 2},
        "observations": [
            {"embedding": [1.0, 0.0, 0.0, 0.0], "box_min_side": 128, "timestamp": 5.0},
            {"embedding": [1.0, 0.0, 0.0, 0.0], "box_min_side": 128, "timestamp": 25.0},
        ],
    }
    GALLERIES = {"performer-1": (1.0, 0.0, 0.0, 0.0)}
    # A token this fake run mints and the fake ledger rows carry, so the read-back can
    # answer "did *this* run write" instead of "does the job hold something".
    RUN_TOKEN = "deadbeef" + "0123456789abcdef"

    def setUp(self) -> None:
        self._reset_gallery_cache()
        self.addCleanup(self._reset_gallery_cache)

    @staticmethod
    def _reset_gallery_cache() -> None:
        face_shadow._GALLERY_CACHE["inputs"] = None
        face_shadow._GALLERY_CACHE["loaded_at"] = 0.0
        face_shadow._GALLERY_CACHE["model_version"] = ""

    def _conn(self, *, stored: bool = True, **overrides) -> _FakeConn:
        knows = {"decision": True, "moments": 2, "run_token": self.RUN_TOKEN,
                 "video_id": self.PAYLOAD["video_id"]}
        if not stored:  # the night scan's shape: the writers answered, the rows did not arrive
            knows = {"decision": False, "moments": None, "run_token": None}
        knows.update(overrides)
        return _FakeConn(**knows)

    def _run(self, mode: str, env: dict[str, str] | None = None, *,
             stored: bool = True) -> tuple[list[str], dict]:
        calls: list[str] = []
        captured: dict = {}
        with patch.object(face_shadow, "resolve_auto_mode", return_value=mode), \
             patch.object(face_shadow, "new_run_token", return_value=self.RUN_TOKEN), \
             patch.object(face_shadow, "store_decision",
                          side_effect=lambda *a, **k: calls.append("decision")), \
             patch.object(face_shadow, "store_evidence",
                          side_effect=lambda *a, **k: calls.append("evidence")), \
             patch.object(face_shadow, "record_decision_proposal",
                          side_effect=lambda *a, **k: calls.append("proposal")), \
             patch.object(face_shadow, "apply_auto_cast_if_enabled",
                          side_effect=lambda *a, **k: captured.setdefault("auto", {"outcome": "shadow_would_apply"})), \
             patch("resolver.face_shadow.db.connect", return_value=self._conn(stored=stored)), \
             patch.dict(os.environ, env or {}, clear=False):
            face_shadow.evaluate_face_shadow(
                "postgresql://unused", "job-shadow", self.PAYLOAD,
                gallery_loader=lambda _conn: (self.GALLERIES, set()))
        return calls, captured

    def test_shadow_keeps_the_decision_and_stores_no_crop_or_proposal(self):
        """F15/D59: the decision row is the measurement; the artefacts are not."""
        calls, _ = self._run("shadow")
        self.assertEqual(calls, ["decision"])

    def test_no_switch_can_make_shadow_store_a_crop_or_a_proposal(self):
        """Extra settings must not lift the guarantee: there is nothing to opt in."""
        # Deliberately the flag names 0.8.2 removed: they must stay dead, so a
        # stale compose file or .env from the earlier pilot widens nothing.
        calls, _ = self._run("shadow", {
            "FACE_CAST_SHADOW_EVIDENCE_ENABLED": "true",
            "FACE_CAST_SHADOW_PROPOSALS_ENABLED": "true",
        })
        self.assertEqual(calls, ["decision"])

    def test_outside_shadow_the_manual_paths_keep_their_behaviour(self):
        """The 0.8.0 pHash review still stores what it always stored."""
        calls, _ = self._run("off")
        self.assertEqual(calls, ["decision", "evidence", "proposal"])

    def test_the_mode_comes_from_the_panel_row_not_only_the_environment(self):
        """A pilot started from the panel must behave like SHADOW."""
        with patch("common.phash_schedule_face.load_face_cast_settings",
                   return_value={"auto_mode": "shadow"}), \
             patch("resolver.face_shadow.db.connect", return_value=_FakeConn()):
            self.assertEqual(face_shadow.resolve_auto_mode("postgresql://unused"), "shadow")

    def test_an_unreadable_database_has_no_mode_and_writes_nothing(self):
        """D61: an unreadable row is not "off" - off keeps people on purpose."""
        with patch("resolver.face_shadow.db.connect", side_effect=RuntimeError("down")):
            self.assertEqual(face_shadow.resolve_auto_mode("postgresql://unused"),
                             UNKNOWN_MODE)
        # Nothing that names a person is allowed in the unknown state...
        self.assertFalse(face_shadow.shadow_artifacts_allowed("evidence", mode=UNKNOWN_MODE))
        self.assertFalse(face_shadow.shadow_artifacts_allowed("proposals", mode=UNKNOWN_MODE))
        # ...while an explicitly chosen OFF keeps its manual review.
        self.assertTrue(face_shadow.shadow_artifacts_allowed("evidence", mode="off"))
        self.assertTrue(face_shadow.shadow_artifacts_allowed("proposals", mode="off"))


class TestDecisionProposal(unittest.TestCase):
    """A decision that names somebody is offered to the review queue, never applied."""

    # A proposal is a claim about one run's rows on one film, so the tests name both.
    RUN_TOKEN = "aaaaaaaa" + "bbbbbbbbbbbbbbbb"
    OTHER_TOKEN = "cccccccc" + "dddddddddddddddd"
    FILM = "telegram:-1:2:3"

    def _summary(self, **overrides):
        summary = {"level": "auto", "reason": "unambiguous", "performer_id": "stashdb:a",
                   "score": 0.81, "margin": 0.29, "support": 2,
                   "frames": {"frames_in": 25, "faces_usable": 11}}
        summary.update(overrides)
        return summary

    def _stored(self, **knows):
        """A ledger that holds this run's rows on this film, unless a test says otherwise."""
        defaults = {"performer_name": "Adam Awbride", "decision": True, "moments": 2,
                    "run_token": self.RUN_TOKEN, "video_id": self.FILM}
        defaults.update(knows)
        return _FakeConn(**defaults)

    def test_named_decision_becomes_a_pending_phash_proposal(self):
        captured = {}
        conn = self._stored()

        def fake_upsert(_conn, **kwargs):
            captured.update(kwargs)
            return "prop-1"

        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "upsert_proposal", side_effect=fake_upsert):
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-1", {"video_id": self.FILM},
                self._summary(), run_token=self.RUN_TOKEN)

        self.assertTrue(stored)
        self.assertTrue(conn.committed)
        self.assertTrue(conn.closed)
        self.assertEqual(captured["source"], "phash")
        self.assertEqual(captured["performer_name"], "Adam Awbride")
        self.assertEqual(captured["performer_id"], "stashdb:a")
        self.assertEqual(captured["video_id"], self.FILM)
        self.assertEqual(captured["confidence"], 0.81)
        self.assertEqual(captured["evidence"]["support"], 2)
        # The evidence row says which run it came from, so a reviewer opening the film
        # can tell the proposal's own moments from whatever an earlier attempt left.
        self.assertEqual(captured["evidence"]["run_token"], self.RUN_TOKEN)
        self.assertEqual(captured["evidence"]["stored_moments"], 2)

    def test_a_proposal_refuses_a_decision_that_is_not_its_run(self):
        """B1: a row another attempt wrote cannot carry this run's claim."""
        for row_token, refused in ((self.OTHER_TOKEN, "another run's decision"),
                                   (None, "an unattributed decision")):
            with self.subTest(refused=refused):
                conn = self._stored(run_token=row_token)
                with patch.object(face_shadow.db, "connect", return_value=conn), \
                        patch.object(face_shadow, "upsert_proposal") as upsert:
                    stored = face_shadow.record_decision_proposal(
                        "postgresql://unused", "job-1b", {"video_id": self.FILM},
                        self._summary(), run_token=self.RUN_TOKEN)

                self.assertFalse(stored)
                upsert.assert_not_called()

    def test_a_proposal_is_about_the_film_the_decision_named(self):
        """B1: the payload is the detector's word; the decision row is the record."""
        other_film = "telegram:-1:2:999"
        conn = self._stored(video_id=other_film)
        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-1c", {"video_id": self.FILM},
                self._summary(), run_token=self.RUN_TOKEN)
        self.assertFalse(stored)
        upsert.assert_not_called()

        # The moments have to be the decided film's too: a ledger of another film is not
        # evidence for this one, however many rows it holds.
        conn = self._stored(video_id=other_film, evidence_video_id=self.FILM)
        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-1d", {"video_id": other_film},
                self._summary(), run_token=self.RUN_TOKEN)
        self.assertFalse(stored)
        upsert.assert_not_called()

    def test_a_proposal_carries_the_moments_of_its_own_run(self):
        """B1/B6: a re-run's ledger cannot stand in for the run that is proposing."""
        conn = self._stored(moments=0, run_token=self.RUN_TOKEN, other_run_moments=3)
        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-1e", {"video_id": self.FILM},
                self._summary(support=3), run_token=self.RUN_TOKEN)
        self.assertFalse(stored)
        upsert.assert_not_called()

    def test_decision_without_a_performer_proposes_nothing(self):
        with patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-2", {"video_id": "telegram:-1:2:4"},
                self._summary(level="no_result", performer_id=None, score=None, margin=None))

        self.assertFalse(stored)
        upsert.assert_not_called()

    def test_a_single_moment_of_support_is_not_offered_to_a_reviewer(self):
        # One frame is a hint, not a claim worth a reviewer's time: the decision is
        # still stored and counted, but no proposal is created.
        with patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-5", {"video_id": "telegram:-1:2:7"},
                self._summary(level="candidate", reason="single_moment_support",
                              support=1, score=0.62, margin=0.21))

        self.assertFalse(stored)
        upsert.assert_not_called()

    def test_a_claim_without_its_stored_records_is_not_offered(self):
        """The night scan's shape: the matcher said three moments, the ledger holds nothing."""
        for knows, refused in (({"decision": True, "moments": None}, "no moments stored"),
                               ({"decision": True, "moments": 0}, "a measured zero"),
                               ({"decision": False, "moments": 3}, "no decision row")):
            with self.subTest(refused=refused):
                conn = self._stored(**knows)
                with patch.object(face_shadow.db, "connect", return_value=conn), \
                        patch.object(face_shadow, "upsert_proposal") as upsert:
                    stored = face_shadow.record_decision_proposal(
                        "postgresql://unused", "job-6", {"video_id": self.FILM},
                        self._summary(level="candidate", support=3),
                        run_token=self.RUN_TOKEN)

                self.assertFalse(stored)
                upsert.assert_not_called()

    def test_a_thin_ledger_is_offered_with_the_count_the_reviewer_can_see(self):
        """One crop is still a crop: OFF-mode manual review must not be lost over it."""
        conn = self._stored(decision=True, moments=1)
        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-6b", {"video_id": self.FILM},
                self._summary(level="candidate", support=3), run_token=self.RUN_TOKEN)

        self.assertTrue(stored)
        evidence = upsert.call_args.kwargs["evidence"]
        self.assertEqual((evidence["support"], evidence["stored_moments"]), (3, 1))

    def test_the_job_asks_the_ledger_what_it_may_call_success(self):
        """The writers answer "did this statement write"; the ledger answers "is it there"."""
        summary = self._summary(level="candidate", support=3)
        complete = self._stored(moments=3, performer_name=None)
        with patch.object(face_shadow.db, "connect", return_value=complete):
            state = face_shadow.ledger_state("postgresql://unused", "job-7",
                                             run_token=self.RUN_TOKEN)
        self.assertEqual(face_shadow.unwritten_records(state, mode="off", summary=summary), [])
        self.assertEqual(state["stored_moments"], 3)
        self.assertEqual(state["decision_run_token"], self.RUN_TOKEN)
        self.assertEqual(state["evidence_run_token"], self.RUN_TOKEN)

        # A full-looking ledger of an *earlier* run does not make this run a success: the
        # night scan's done was exactly a run reading history it had not written.
        stranger = self._stored(moments=3, performer_name=None, run_token=self.OTHER_TOKEN)
        with patch.object(face_shadow.db, "connect", return_value=stranger):
            state = face_shadow.ledger_state("postgresql://unused", "job-7",
                                             run_token=self.RUN_TOKEN)
        self.assertFalse(state["decision"])
        self.assertEqual(state["evidence"], face_shadow.LEDGER_ABSENT)
        self.assertEqual(face_shadow.unwritten_records(state, mode="off", summary=summary),
                         ["decision", "evidence"])
        # Asked without a token, the same rows do answer the reviewer's question.
        with patch.object(face_shadow.db, "connect", return_value=stranger):
            state = face_shadow.ledger_state("postgresql://unused", "job-7")
        self.assertTrue(state["decision"])
        self.assertEqual(state["stored_moments"], 3)

        lost = self._stored(decision=False, moments=None)
        with patch.object(face_shadow.db, "connect", return_value=lost):
            state = face_shadow.ledger_state("postgresql://unused", "job-7")
        self.assertEqual(state["evidence"], face_shadow.LEDGER_ABSENT)
        self.assertEqual(face_shadow.unwritten_records(state, mode="off", summary=summary),
                         ["decision", "evidence"])
        # SHADOW promised to keep no moments, so its job owes only the decision row.
        self.assertEqual(face_shadow.unwritten_records(state, mode="shadow", summary=summary),
                         ["decision"])

        with patch.object(face_shadow.db, "connect", side_effect=RuntimeError("database down")):
            state = face_shadow.ledger_state("postgresql://unused", "job-7")
        self.assertTrue(state["unreadable"])
        # The unreadable answer names what this mode owed, not a fixed list: naming
        # evidence in SHADOW would send the worker retrying for a crop the mode forbids.
        self.assertEqual(face_shadow.unwritten_records(state, mode="off", summary=summary),
                         ["decision", "evidence"])
        self.assertEqual(face_shadow.unwritten_records(state, mode="shadow", summary=summary),
                         ["decision"])
        self.assertEqual(face_shadow.unwritten_records(
            state, mode="off", summary=self._summary(level="no_result", performer_id=None)),
            ["decision"])

    def test_unknown_performer_is_reported_not_written(self):
        # The moments are there, so this refusal is about the person, not the ledger.
        conn = self._stored(performer_name=None, decision=True, moments=2)
        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "upsert_proposal") as upsert:
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-3", {"video_id": self.FILM},
                self._summary(), run_token=self.RUN_TOKEN)

        self.assertFalse(stored)
        upsert.assert_not_called()

    def test_storage_failure_never_raises(self):
        with patch.object(face_shadow.db, "connect", side_effect=RuntimeError("database down")):
            stored = face_shadow.record_decision_proposal(
                "postgresql://unused", "job-4", {"video_id": "telegram:-1:2:6"},
                self._summary())

        self.assertFalse(stored)


class TestShadowDecisionStorage(unittest.TestCase):
    """The decision is stored once per job, and storage never fails the job."""

    summary = {
        "level": "auto", "reason": "unambiguous", "score": 0.81, "margin": 0.29, "support": 2,
        "frames": {"frames_in": 25, "frames_without_face": 9, "frames_multiple_faces": 1,
                   "frames_small_face": 2, "frames_invalid": 0, "faces_usable": 13},
    }

    def test_stores_the_decision_with_the_settings_used(self):
        captured = {}

        class CommittingConn(_FakeConn):
            def commit(self):
                captured["committed"] = True

        def fake_record(_conn, record):
            captured["record"] = record
            return True

        with patch.object(face_shadow.db, "connect", return_value=CommittingConn()), \
                patch.object(face_shadow, "record_decision", side_effect=fake_record):
            stored = face_shadow.store_decision(
                None, "p-store-1",
                {"video_id": "telegram:-1:2:3", "model_version": "yunet:v1"},
                self.summary,
                settings=face_shadow.MatchSettings(threshold=0.62, margin=0.12))

        self.assertTrue(stored)
        self.assertTrue(captured["committed"])
        record = captured["record"]
        self.assertEqual(record.video_id, "telegram:-1:2:3")
        self.assertEqual(record.model_version, "yunet:v1")
        self.assertEqual(record.threshold, 0.62)
        self.assertEqual(record.required_margin, 0.12)
        self.assertEqual(record.faces_usable, 13)

    def test_stored_row_names_the_performer_the_decision_was_about(self):
        captured = {}

        with patch.object(face_shadow.db, "connect", return_value=_FakeConn()), \
                patch.object(face_shadow, "record_decision",
                             side_effect=lambda _conn, record: captured.setdefault("record", record)):
            face_shadow.store_decision(
                None, "p-store-performer",
                {"video_id": "telegram:-1:2:5", "model_version": "yunet:v1"},
                {**self.summary, "performer_id": "stashdb:abc"})

        self.assertEqual(captured["record"].performer_id, "stashdb:abc")

    def test_stored_row_leaves_the_performer_empty_when_there_is_none(self):
        captured = {}

        with patch.object(face_shadow.db, "connect", return_value=_FakeConn()), \
                patch.object(face_shadow, "record_decision",
                             side_effect=lambda _conn, record: captured.setdefault("record", record)):
            face_shadow.store_decision(
                None, "p-store-no-performer",
                {"video_id": "telegram:-1:2:6", "model_version": "yunet:v1"},
                {**self.summary, "performer_id": None})

        self.assertIsNone(captured["record"].performer_id)

    def test_storage_failure_is_reported_not_raised(self):
        with patch.object(face_shadow.db, "connect", side_effect=RuntimeError("database down")):
            stored = face_shadow.store_decision(
                None, "p-store-2", {"video_id": "telegram:-1:2:4", "model_version": "yunet:v1"},
                self.summary)
        self.assertFalse(stored)

    def test_no_row_without_a_video_id(self):
        with patch.object(face_shadow.db, "connect") as connect:
            stored = face_shadow.store_decision(None, "p-store-3", {}, self.summary)
        self.assertFalse(stored)
        connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class _RecordingConn(_FakeConn):
    """A connection that remembers what was written to it."""

    def __init__(self, performer_name: str | None = None, **knows) -> None:
        super().__init__(performer_name, **knows)
        self.calls: list[tuple[str, tuple | None]] = []

    def execute(self, sql, params=None):
        self.calls.append((" ".join(str(sql).split()), params))
        return super().execute(sql, params)


def _sample_jpeg(size=(320, 240)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, (90, 120, 160)).save(out, format="JPEG")
    return out.getvalue()


class TestFaceMatchEvidence(unittest.TestCase):
    """The reviewer must see the face a decision compared, not only its cosine."""

    def test_observations_ship_the_face_they_compared(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            frame = Path(tmp_dir) / "frame_00.jpg"
            frame.write_bytes(_sample_jpeg())
            payload = face_shadow.collect_shadow_observations(
                [{"index": 0, "timestamp": 12.5, "path": str(frame)}],
                _FakeDetector(box=(40, 30, 90, 90)),
            )

        observation = payload["observations"][0]
        self.assertIn("crop_base64", observation)
        crop = base64.b64decode(observation["crop_base64"])
        self.assertTrue(crop.startswith(b"\xff\xd8"))

    _EVIDENCE_COLUMNS = ("job_id", "phash_job_id", "analysis_job_id", "run_number",
                         "moment_ordinal", "video_id", "timestamp_seconds", "box_min_side",
                         "detector_score", "image_bytes", "image_sha256", "model_version")

    def _ledger(self, conn):
        """Every inserted moment as a mapping, in the order the writer used."""
        return [dict(zip(self._EVIDENCE_COLUMNS, call[1]))
                for call in conn.calls if "INSERT INTO video_face_evidence" in call[0]]

    def test_the_decision_moment_picks_the_picture_not_the_largest_face(self):
        conn = _RecordingConn()
        payload = {"video_id": "telegram:1", "model_version": "m1", "status": "ok",
                   "frames": {"frames_in": 2},
                   "observations": [
                       {"timestamp": 5.0, "box_min_side": 200,
                        "crop_base64": base64.b64encode(b"larger").decode()},
                       {"timestamp": 9.0, "box_min_side": 120, "detector_score": 0.9,
                        "crop_base64": base64.b64encode(b"scored").decode()},
                   ]}
        summary = {"level": "auto", "reason": "unambiguous", "performer_id": "stashdb:x",
                   "score": 0.9, "margin": 0.4, "support": 2, "timestamp": 9.0,
                   "frames": {"frames_in": 2}}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            stored = face_shadow.store_evidence("unused", "p-job", payload, summary)

        self.assertTrue(stored)
        self.assertTrue(conn.committed)
        rows = self._ledger(conn)
        # Both moments survive, so the film no longer looks like a one-moment case.
        self.assertEqual([row["timestamp_seconds"] for row in rows], [5.0, 9.0])
        self.assertEqual([row["moment_ordinal"] for row in rows], [1, 2])
        self.assertEqual({row["run_number"] for row in rows}, {1})
        self.assertEqual({row["job_id"] for row in rows}, {"p-job"})
        self.assertEqual({row["video_id"] for row in rows}, {"telegram:1"})
        self.assertEqual({row["model_version"] for row in rows}, {"m1"})
        # Exactly one picture: the frame the score came from, not the bigger face.
        with_bytes = [row for row in rows if row["image_bytes"] is not None]
        self.assertEqual([row["timestamp_seconds"] for row in with_bytes], [9.0])
        self.assertEqual(with_bytes[0]["image_bytes"], b"scored")
        self.assertEqual(with_bytes[0]["box_min_side"], 120)
        self.assertEqual(with_bytes[0]["detector_score"], 0.9)
        self.assertEqual([row["box_min_side"] for row in rows], [200, 120])
        # The moment without a picture is still identifiable: the digest of the
        # bytes that were in hand survives, the bytes themselves do not.
        self.assertEqual([row["image_sha256"] for row in rows],
                         [hashlib.sha256(b"larger").hexdigest(),
                          hashlib.sha256(b"scored").hexdigest()])

    def test_a_bigger_face_does_not_win_over_the_moment_the_score_came_from(self):
        """A scene holds several people; only one of them produced the number."""
        conn = _RecordingConn()
        payload = {"video_id": "telegram:1", "observations": [
            {"timestamp": 5.0, "box_min_side": 400,
             "crop_base64": base64.b64encode(b"bystander").decode()},
            {"timestamp": 9.0, "box_min_side": 90,
             "crop_base64": base64.b64encode(b"matched").decode()},
        ]}
        summary = {"level": "auto", "performer_id": "stashdb:x", "timestamp": 9.0}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            face_shadow.store_evidence("unused", "p-job", payload, summary)

        rows = self._ledger(conn)
        shown = [row for row in rows if row["image_bytes"] is not None]
        self.assertEqual([row["image_bytes"] for row in shown], [b"matched"])
        self.assertEqual([row["timestamp_seconds"] for row in shown], [9.0])
        # The bystander's frame was a moment the run saw, so it is recorded - but
        # without a second picture of a person nobody claimed on.
        self.assertEqual([row["timestamp_seconds"] for row in rows if not row["image_bytes"]],
                         [5.0])

    def test_without_a_moment_the_closest_gallery_match_is_shown(self):
        conn = _RecordingConn()
        payload = {"video_id": "telegram:1", "observations": [
            {"timestamp": 5.0, "box_min_side": 400, "embedding": [0.0, 1.0],
             "crop_base64": base64.b64encode(b"bystander").decode()},
            {"timestamp": 9.0, "box_min_side": 90, "embedding": [1.0, 0.0],
             "crop_base64": base64.b64encode(b"matched").decode()},
        ]}
        summary = {"level": "candidate", "performer_id": "stashdb:x"}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            face_shadow.store_evidence("unused", "p-job", payload, summary,
                                       galleries={"stashdb:x": (1.0, 0.0)})

        rows = self._ledger(conn)
        # Only the frame that actually reaches the claimed performer is a moment
        # for this claim; the bystander at 5.0 scores 0.0 against the gallery.
        self.assertEqual([row["timestamp_seconds"] for row in rows], [9.0])
        self.assertEqual([row["image_bytes"] for row in rows], [b"matched"])

    def test_a_decision_that_names_nobody_keeps_no_face(self):
        conn = _RecordingConn()
        summary = {"level": "no_result", "reason": "no_usable_face", "performer_id": None}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            stored = face_shadow.store_evidence("unused", "p-job", {"observations": []}, summary)

        self.assertFalse(stored)
        self.assertEqual(conn.calls, [])

    def test_a_face_too_small_to_count_records_a_measured_zero(self):
        """No usable frame is a measurement, not a missing record.

        The old table could only hold a crop, so a run without one wrote nothing
        and later read back as "never recorded". The ledger writes its zero row
        instead, which is what keeps absent and zero apart.
        """
        conn = _RecordingConn()
        payload = {"video_id": "telegram:1", "observations": [{"timestamp": 1.0, "box_min_side": 10}]}
        summary = {"level": "candidate", "performer_id": "stashdb:x"}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            self.assertTrue(face_shadow.store_evidence("unused", "p-job", payload, summary))

        rows = self._ledger(conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["moment_ordinal"], 0)
        self.assertIsNone(rows[0]["timestamp_seconds"])
        self.assertIsNone(rows[0]["image_bytes"])

    def test_a_moment_without_a_picture_is_still_a_moment(self):
        """Availability is recorded per moment; a missing crop is not a missing moment."""
        conn = _RecordingConn()
        payload = {"video_id": "telegram:1", "observations": [
            {"timestamp": 4.0, "box_min_side": 96},
            {"timestamp": 31.0, "box_min_side": 88,
             "crop_base64": base64.b64encode(b"scored").decode()},
        ]}
        summary = {"level": "auto", "performer_id": "stashdb:x", "support": 2, "timestamp": 31.0}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            self.assertTrue(face_shadow.store_evidence("unused", "p-job", payload, summary))

        rows = self._ledger(conn)
        self.assertEqual([row["timestamp_seconds"] for row in rows], [4.0, 31.0])
        self.assertEqual([row["image_bytes"] for row in rows], [None, b"scored"])
        self.assertIsNone(rows[0]["image_sha256"])
        self.assertEqual(rows[1]["image_sha256"], hashlib.sha256(b"scored").hexdigest())

    def test_a_storage_failure_is_reported_not_raised(self):
        class _Broken(_RecordingConn):
            def execute(self, sql, params=None):
                raise RuntimeError("boom")

        payload = {"video_id": "telegram:1", "observations": [
            {"timestamp": 1.0, "box_min_side": 10,
             "crop_base64": base64.b64encode(b"x").decode()}]}

        with patch.object(face_shadow.db, "connect", return_value=_Broken()):
            self.assertFalse(face_shadow.store_evidence(
                "unused", "p-job", payload, {"level": "auto", "performer_id": "p"}))

    def test_a_ledger_that_cannot_be_built_costs_the_evidence_not_the_job(self):
        """Building the moments reads detector output, so it can fail too.

        The promise of ``store_evidence`` is that a failure never fails the pHash
        job, and the moment walk is the part that touches unvalidated payload
        material - so it is guarded the same way the write is.
        """
        conn = _RecordingConn()
        payload = {"video_id": "telegram:1", "observations": [
            {"timestamp": 1.0, "box_min_side": 96}]}

        def explode(*_args, **_kwargs):
            raise RuntimeError("bad observation")

        with patch.object(face_shadow.db, "connect", return_value=conn), \
                patch.object(face_shadow, "certify_moments", explode):
            self.assertFalse(face_shadow.store_evidence(
                "unused", "p-job", payload, {"level": "auto", "performer_id": "p", "support": 2}))

        self.assertEqual(conn.calls, [])

    def test_the_proposal_remembers_the_job_behind_it(self):
        token = "beefcafe0123456789ab"
        conn = _RecordingConn(performer_name="Dante Colle", decision=True, moments=2,
                              run_token=token, video_id="telegram:1")
        payload = {"video_id": "telegram:1", "model_version": "m1", "observations": []}
        summary = {"level": "auto", "reason": "unambiguous", "performer_id": "stashdb:x",
                   "score": 0.84, "margin": 0.4, "support": 3, "frames": {}}

        with patch.object(face_shadow.db, "connect", return_value=conn):
            self.assertTrue(face_shadow.record_decision_proposal(
                "unused", "p-job", payload, summary, run_token=token))

        insert = [call for call in conn.calls if "INSERT INTO video_cast_proposals" in call[0]]
        self.assertEqual(len(insert), 1)
        self.assertEqual(insert[0][1][-1], "p-job")
        # The film the reviewer is offered belongs to the decision row, and the run that
        # wrote it travels with the proposal.
        evidence = [call for call in conn.calls if "INSERT INTO video_cast_proposals" in call[0]][0]
        self.assertIn("telegram:1", json.dumps(evidence[1], default=str))
        self.assertIn(token, json.dumps(evidence[1], default=str))


class _ClaimRecorder:
    """Every way a dedup claim can be closed, recorded instead of sent to the database."""

    def __init__(self) -> None:
        self.completed: list[dict] = []
        self.released: list[tuple[str, str]] = []

    def complete(self, payload: dict) -> None:
        self.completed.append(payload)

    def release_failed(self, reason: str) -> None:
        self.released.append(("failed", reason))

    def release_deferred(self, reason: str) -> None:
        self.released.append(("deferred", reason))

    def release_cancelled(self, reason: str) -> None:
        self.released.append(("cancelled", reason))


class TestInlineLedgerHandoff(unittest.TestCase):
    """raport-review59-2612 B4: an inline pHash run reports what it actually left behind.

    The repro filed the claim as an answer (``claim_completed=1``) while its own ledger said
    ``unwritten=['evidence']``, and the frames that were the only remaining source of those
    rows were deleted in the same call (``frames_dir_exists=False``) - the retry it never
    queued had nothing to re-score either. Three seams are pinned here: the verdict a run
    draws from its ledger, the payload the lease is closed with, and who owns the frame
    directory once a queue row names it.
    """

    JOB = {"id": "p-4", "video_id": "telegram:-100:4:1", "job_kind": "phash",
           "duration_us": 900_000_000}
    SHADOW = {"PHASH_FACE_SHADOW_ENABLED": "true"}
    LEDGER_OK = {"decision": True, "evidence": "recorded", "unwritten": []}

    def _result(self, ledger: dict) -> dict:
        return {"ok": True, "fingerprint": "ab" * 32, "bytes_read": 4096,
                "face_shadow": {"status": "ok", "observations": []},
                "face_shadow_decision": {"level": "candidate", "ledger": ledger}}

    def test_a_run_that_owes_records_is_not_offered_as_an_answer(self):
        """``inline.dedup_owner``: a stored fingerprint and an incomplete face run differ."""
        claim = _ClaimRecorder()
        result = self._result({"decision": True, "evidence": "absent", "unwritten": ["evidence"]})
        paid: list[tuple] = []

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_compute", return_value=result), \
             patch.object(phash_worker, "_store_success", return_value=True), \
             patch.object(phash_worker, "apply_face_shadow_consequences",
                          side_effect=lambda *_a, **_k: paid.append(_a[1:3])):
            phash_worker._dedup_owner(dict(self.JOB), claim, threading.Event(), "auto")

        self.assertEqual(claim.released, [])
        self.assertEqual(len(claim.completed), 1, "the fingerprint was stored, so the job is filed")
        self.assertEqual(paid, [("p-4", result["face_shadow"])],
                         "the proposal and the cast are paid once the fingerprint is filed")
        self.assertEqual(claim.completed[0]["face_shadow_unwritten"], ["evidence"],
                         "the claim names the record this run could not write")
        self.assertFalse(claim.completed[0]["face_analysis_handled"],
                         "an incomplete run is not an answer another job may reuse")

    def test_a_run_that_wrote_its_records_is_an_answer(self):
        claim = _ClaimRecorder()
        result = self._result(dict(self.LEDGER_OK))

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_compute", return_value=result), \
             patch.object(phash_worker, "_store_success", return_value=True), \
             patch.object(phash_worker, "apply_face_shadow_consequences"):
            phash_worker._dedup_owner(dict(self.JOB), claim, threading.Event(), "auto")

        self.assertEqual(claim.completed[0]["face_shadow_unwritten"], [])
        self.assertTrue(claim.completed[0]["face_analysis_handled"],
                        "only a run that can show both rows closes the work for its film")

    def test_the_plain_worker_path_says_the_face_run_came_up_short(self):
        """The same verdict without a dedup lease: ``_process`` does not log a completion."""
        result = self._result({"decision": True, "evidence": "absent", "unwritten": ["evidence"]})

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_dedup_applicable", return_value=False), \
             patch.object(phash_worker, "_maintain_lease"), \
             patch.object(phash_worker, "_compute", return_value=result), \
             patch.object(phash_worker, "_store_success", return_value=True), \
             patch.object(phash_worker, "apply_face_shadow_consequences"), \
             self.assertLogs("resolver.phash_worker", level="INFO") as logs:
            phash_worker._process(dict(self.JOB), leader=None)

        output = "\n".join(logs.output)
        self.assertIn("left no evidence", output)
        self.assertNotIn("completed", output,
                         "a job whose face run wrote nothing is not logged as finished")

    def test_the_frames_of_a_row_that_owns_a_retry_stay_on_disk(self):
        """``inline.frames_cleanup``: the queue can only re-score frames it still finds."""
        frames_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, frames_dir, ignore_errors=True)
        enqueued: list[dict] = []

        def _short_attempt(_job, run_result):
            run_result["face_shadow_decision"] = {
                "ledger": {"decision": True, "evidence": "absent", "unwritten": ["evidence"]}}

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_analyse_face_frames",
                          return_value={"status": "ok", "observations": []}), \
             patch.object(phash_worker, "_record_inline_face_shadow", _short_attempt), \
             patch.object(phash_worker.db, "connect", return_value=_FakeConn()), \
             patch("resolver.face_analysis_worker.queue_enabled", return_value=True), \
             patch("common.face_analysis_jobs.enqueue",
                   side_effect=lambda _conn, **kwargs: enqueued.append(kwargs)):
            result = phash_worker._compute_face_frames(
                dict(self.JOB), frames_dir, {"ok": True}, keep_frames=True)

        self.assertEqual(result["face_shadow_unwritten"], ["evidence"])
        self.assertTrue(result["face_analysis_queued"])
        self.assertEqual(len(enqueued), 1)
        self.assertEqual(
            (enqueued[0]["job_id"], enqueued[0]["video_id"], enqueued[0]["frames_dir"]),
            ("p-4", "telegram:-100:4:1", frames_dir))
        self.assertEqual(enqueued[0]["trigger_mode"], "ledger-retry",
                         "the row says why it exists, so a reader can tell a retry from a scan")
        self.assertEqual(enqueued[0]["error"], "ledger_unwritten:evidence")
        self.assertTrue(Path(frames_dir).is_dir(),
                        "the attempt that handed the frames to a row did not delete them")

    def test_the_frames_of_a_retry_nobody_can_take_are_deleted_with_the_run(self):
        """A disabled queue must not strand a directory on the disk until the stale purge."""
        frames_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, frames_dir, ignore_errors=True)
        enqueued: list[dict] = []

        def _short_attempt(_job, run_result):
            run_result["face_shadow_decision"] = {"ledger": {"unwritten": ["decision"]}}

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_analyse_face_frames",
                          return_value={"status": "ok", "observations": []}), \
             patch.object(phash_worker, "_record_inline_face_shadow", _short_attempt), \
             patch.object(phash_worker.db, "connect", return_value=_FakeConn()), \
             patch("resolver.face_analysis_worker.queue_enabled", return_value=False), \
             patch("common.face_analysis_jobs.enqueue",
                   side_effect=lambda _conn, **kwargs: enqueued.append(kwargs)), \
             self.assertLogs("resolver.phash_worker", level="WARNING") as logs:
            result = phash_worker._compute_face_frames(
                dict(self.JOB), frames_dir, {"ok": True}, keep_frames=True)

        self.assertEqual(result["face_shadow_unwritten"], ["decision"])
        self.assertEqual(enqueued, [], "no row was filed for a worker that will not run")
        self.assertNotIn("face_analysis_queued", result)
        self.assertFalse(Path(frames_dir).exists(),
                         "no row names these frames, so keeping them would be a leak")
        self.assertIn("cannot be retried", "\n".join(logs.output),
                      "the log says the records were lost, not that they were fixed")

    def test_a_queue_that_cannot_be_reached_costs_the_frames_not_the_fingerprint(self):
        frames_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, frames_dir, ignore_errors=True)

        def _short_attempt(_job, run_result):
            run_result["face_shadow_decision"] = {"ledger": {"unwritten": ["evidence"]}}

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_analyse_face_frames",
                          return_value={"status": "ok", "observations": []}), \
             patch.object(phash_worker, "_record_inline_face_shadow", _short_attempt), \
             patch.object(phash_worker.db, "connect", side_effect=RuntimeError("database down")):
            result = phash_worker._compute_face_frames(
                dict(self.JOB), frames_dir, {"ok": True}, keep_frames=True)

        self.assertTrue(result["ok"], "a dead queue never fails the pHash job")
        self.assertFalse(Path(frames_dir).exists())
        self.assertEqual(result["face_shadow_unwritten"], ["evidence"],
                         "and the job still says it owes the row")

    def test_a_run_that_wrote_everything_consumes_the_frames_and_owes_nothing(self):
        frames_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, frames_dir, ignore_errors=True)

        def _honest_run(_job, run_result):
            run_result["face_shadow_decision"] = {"ledger": dict(self.LEDGER_OK)}

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "_analyse_face_frames",
                          return_value={"status": "ok", "observations": []}), \
             patch.object(phash_worker, "_record_inline_face_shadow", _honest_run), \
             patch.object(phash_worker.db, "connect") as connect:
            result = phash_worker._compute_face_frames(
                dict(self.JOB), frames_dir, {"ok": True}, keep_frames=True)
            self.assertFalse(connect.called, "a complete run files no retry row")
            self.assertEqual(phash_worker._face_shadow_unwritten(result), [])

        self.assertNotIn("face_shadow_unwritten", result,
                         "a run that wrote both rows advertises no shortfall")
        self.assertNotIn("face_analysis_queued", result)
        self.assertFalse(Path(frames_dir).exists(),
                         "the frames were scored and filed, so nothing of them is kept")

    def test_the_inline_run_is_scored_without_its_consequences(self):
        seen: dict = {}

        def _evaluate(_url, job_id, payload, **kwargs):
            seen.update(job_id=job_id, payload=payload, **kwargs)
            return {"level": "candidate", "ledger": dict(self.LEDGER_OK)}

        result = {"face_shadow": {"status": "ok", "observations": []}}
        with patch.object(phash_worker, "evaluate_face_shadow", _evaluate), \
             patch.object(phash_worker, "apply_face_shadow_consequences",
                          side_effect=AssertionError("the inline run proposes nothing")):
            phash_worker._record_inline_face_shadow(dict(self.JOB), result)

        self.assertTrue(seen["defer_consequences"],
                        "the proposal and the cast wait for the fingerprint row")
        self.assertEqual(seen["job_id"], "p-4")
        self.assertEqual(result["face_shadow_decision"]["ledger"]["unwritten"], [])

    def test_an_inline_run_that_crashed_owes_its_decision(self):
        """Nothing can be claimed about a run that ended in an exception - not even a row."""
        result = {"face_shadow": {"status": "ok", "observations": []}}

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "evaluate_face_shadow",
                          side_effect=RuntimeError("detector died")), \
             self.assertLogs("resolver.phash_worker", level="WARNING") as logs:
            phash_worker._record_inline_face_shadow(dict(self.JOB), result)
            self.assertEqual(phash_worker._face_shadow_unwritten(result), ["decision"])

        self.assertIn("failed inline", "\n".join(logs.output))
        self.assertIsNone(result["face_shadow_decision"])

    def test_the_verdict_distinguishes_a_lost_row_from_a_run_that_wrote_nothing(self):
        """An unwritable mode refused before the rows; it owes nothing and proved nothing."""
        with patch.dict(os.environ, self.SHADOW):
            self.assertEqual(phash_worker._face_shadow_unwritten({}), ["decision"])
            self.assertEqual(
                phash_worker._face_shadow_unwritten({"face_shadow_decision": {"ledger": None}}),
                [])
            self.assertEqual(
                phash_worker._face_shadow_unwritten({"face_shadow_decision":
                                                     {"ledger": {"unwritten":
                                                                  ["decision", "evidence"]}}}),
                ["decision", "evidence"])
        with patch.dict(os.environ, {"PHASH_FACE_SHADOW_ENABLED": "false"}):
            self.assertEqual(phash_worker._face_shadow_unwritten({}), [],
                             "a run that was never asked to write owes no row")

    def test_the_consequences_are_paid_once_and_only_after_the_fingerprint(self):
        seen: dict = {}
        paid: list[tuple] = []

        def _evaluate(_url, job_id, payload, **kwargs):
            seen["kwargs"] = kwargs
            return {"level": "auto", "ledger": dict(self.LEDGER_OK)}

        result = {"face_shadow": {"status": "ok", "observations": []}}
        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "evaluate_face_shadow", _evaluate), \
             patch.object(phash_worker, "apply_face_shadow_consequences",
                          side_effect=lambda *_a, **_k: paid.append(_a[1])):
            phash_worker._log_face_shadow(dict(self.JOB), result)

        self.assertNotIn("defer_consequences", seen["kwargs"],
                         "the legacy in-process path runs the whole evaluation")
        self.assertEqual(paid, ["p-4"])
        self.assertEqual(result["face_shadow_unwritten"], [])

    def test_a_consequence_that_throws_costs_the_cast_not_the_fingerprint(self):
        result = {"face_shadow": {"status": "ok", "observations": []},
                  "face_shadow_decision": {"level": "auto", "ledger": dict(self.LEDGER_OK)}}

        with patch.dict(os.environ, self.SHADOW), \
             patch.object(phash_worker, "apply_face_shadow_consequences",
                          side_effect=RuntimeError("database down")), \
             self.assertLogs("resolver.phash_worker", level="WARNING") as logs:
            phash_worker._log_face_shadow(dict(self.JOB), result)

        self.assertIn("consequences skipped", "\n".join(logs.output))
        self.assertEqual(result["face_shadow_unwritten"], [],
                         "a refused consequence is not an unwritten record")
