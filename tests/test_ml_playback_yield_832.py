"""Regression: a face analysis that meets a viewer stops, and asks for its turn back.

Reproduces the ship832 finding (playback before ML): the transfer side already yields
to a lease, but the detection pass ran to its last frame once it had started, so a film
being scored during a session kept the CPU, and the frames it never looked at were
reported as a video without faces.

These tests drive the real code against the real shared lease ledger: no database, no
network, no models, no sleeps. The viewer appears on a frame boundary, so every count is
fixed by the stub detector rather than by wall-clock luck.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import common.telegram_playback_activity as activity
import resolver.face_analysis_entry as face_analysis_entry
import resolver.face_analysis_worker as face_analysis_worker
import resolver.face_shadow as face_shadow
from common.video_face_observations import FrameInput, observe_frames
from sync.video_fingerprints import ml_frame_manifest_path

FRAME_STAMPS = [float(index) * 12.0 for index in range(12)]
VIEWER_AFTER_FRAMES = 3


class FakeFace:
    def __init__(self, box_xywh, detector_score, embedding):
        self.box_xywh = box_xywh
        self.detector_score = detector_score
        self.embedding = embedding


def stub_detector(open_viewer=None, *, at_frame: int = VIEWER_AFTER_FRAMES) -> tuple[object, dict]:
    """A detector with one usable face per frame and a fixed number of calls.

    ``open_viewer`` runs once, right after the frame numbered ``at_frame``, which is how a
    viewer shows up exactly between two frames instead of somewhere inside a sleep.
    """
    state = {"calls": 0, "handle": None}

    def extract(_data):
        state["calls"] += 1
        if open_viewer is not None and state["calls"] == at_frame and state["handle"] is None:
            state["handle"] = open_viewer()
        return [FakeFace((0, 0, 200, 200), 0.9, (1.0, 0.0))]

    return type("Stub", (), {"extract": staticmethod(extract), "model_version": "stub"})(), state


class LedgerCase(unittest.TestCase):
    """Each case gets its own ledger file, so no test inherits another viewer."""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        ledger = Path(self._directory.name) / "playbacks.json"
        self._environment = patch.dict(os.environ, {
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(ledger),
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "90",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
        })
        self._environment.start()
        self.addCleanup(self._environment.stop)

    def open_viewer(self):
        return activity.begin_playback


class ObserverStopTest(unittest.TestCase):
    """``observe_frames`` had no way to stop; the all-faces pass already did."""

    def frames(self, count: int) -> list[FrameInput]:
        return [FrameInput(timestamp=float(index), image_bytes=b"jpeg") for index in range(count)]

    def test_cancel_stops_the_pass_at_the_next_frame(self) -> None:
        detector, state = stub_detector()

        def cancel() -> bool:
            return state["calls"] >= 4

        result = observe_frames(self.frames(12), detector, cancel=cancel)
        # What the gate cut short is counted, not dropped: 12 frames came in, 4 were
        # looked at, 8 were left for the next quiet window, none were decoded.
        self.assertEqual(result.frames_in, 4)
        self.assertEqual(result.frames_skipped_cancelled, 8)
        self.assertEqual(result.frames_without_face, 0)
        self.assertEqual(state["calls"], 4)
        self.assertEqual(result.summary()["frames_skipped_cancelled"], 8)

    def test_without_a_gate_every_frame_is_still_examined(self) -> None:
        detector, state = stub_detector()
        result = observe_frames(self.frames(12), detector)
        self.assertEqual(state["calls"], 12)
        self.assertEqual(result.frames_in, 12)
        self.assertEqual(result.frames_skipped_cancelled, 0)


class ChildEntryTest(LedgerCase):
    """The queue path scores the frames in its own process, so it has to notice too."""

    def write_manifest(self, frames_dir: str) -> None:
        frames = []
        for index, stamp in enumerate(FRAME_STAMPS):
            path = Path(frames_dir) / f"frame_{index:02d}.jpg"
            path.write_bytes(b"jpeg")
            frames.append({"path": str(path), "timestamp": stamp})
        Path(ml_frame_manifest_path(frames_dir)).write_text(
            json.dumps({"frames": frames}), encoding="utf-8")

    def analyse(self, open_viewer=None) -> tuple[dict, dict]:
        detector, state = stub_detector(open_viewer)
        with tempfile.TemporaryDirectory() as frames_dir:
            self.write_manifest(frames_dir)
            result = face_analysis_entry.analyse(
                {"video_id": "telegram:-1:2:3", "frames_dir": frames_dir},
                detector_factory=lambda: detector)
        return result, state

    def test_a_quiet_machine_still_gets_a_decision(self) -> None:
        result, state = self.analyse()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(state["calls"], len(FRAME_STAMPS))
        self.assertEqual(result["frames"]["frames_skipped_cancelled"], 0)
        self.assertEqual(result["frames"]["faces_usable"], len(FRAME_STAMPS))

    def test_a_viewer_appearing_mid_film_defers_the_analysis(self) -> None:
        result, state = self.analyse(self.open_viewer())
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(result["reason"], "playback_deferred")
        # Yielding costs the detector at most the frame already in flight, and the
        # deferral is recorded instead of a decision built on a quarter of the film.
        self.assertEqual(state["calls"], VIEWER_AFTER_FRAMES)
        self.assertEqual(result["frames"]["frames_in"], VIEWER_AFTER_FRAMES)
        self.assertEqual(result["frames"]["frames_skipped_cancelled"],
                         len(FRAME_STAMPS) - VIEWER_AFTER_FRAMES)
        self.assertTrue(face_shadow.playback_cut_short(result))

    def test_the_grace_period_after_a_session_still_defers(self) -> None:
        result, state = self.analyse(self.open_viewer())
        self.assertEqual(result["status"], "deferred")
        activity.end_playback(state["handle"])
        # The grace window belongs to the player: a film that has not started yet is
        # not scored in it either, so the whole pass is given back untouched.
        again, second = self.analyse()
        self.assertEqual(again["status"], "deferred")
        self.assertEqual(second["calls"], 0)
        self.assertEqual(again["frames"]["frames_in"], 0)
        self.assertEqual(again["frames"]["frames_skipped_cancelled"], len(FRAME_STAMPS))

    def test_the_analysis_resumes_once_the_session_is_over(self) -> None:
        _, state = self.analyse(self.open_viewer())
        with patch.dict(os.environ, {"TELEGRAM_PLAYBACK_GRACE_SECONDS": "0"}):
            # The grace period is written when the session ends, so it has to be
            # retired under the closed player before the queue may run again.
            activity.end_playback(state["handle"])
            self.assertFalse(face_analysis_entry.transfer_priority.playback_active())
            result, second = self.analyse()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(second["calls"], len(FRAME_STAMPS))
        self.assertEqual(result["frames"]["frames_skipped_cancelled"], 0)


class InlineShadowCallbackTest(LedgerCase):
    """The inline pHash path shares the gate and reports a skip, not a decision."""

    def frames(self) -> list[dict]:
        return [{"path": __file__, "timestamp": float(index)} for index in range(6)]

    def run_callback(self, frames: list[dict]) -> dict:
        callback, state = face_shadow.make_shadow_callback(
            detector_factory=lambda: stub_detector()[0], video_id="v")
        self.assertIsNotNone(callback)
        callback(frames)
        return state

    def test_an_active_lease_stops_the_inline_pass(self) -> None:
        self.open_viewer()()
        state = self.run_callback(self.frames())
        self.assertEqual(state["status"], "skipped")
        self.assertEqual(state["reason"], "playback_deferred")
        self.assertEqual(state["frames"]["frames_skipped_cancelled"], 6)
        self.assertEqual(state["frames"]["faces_usable"], 0)

    def test_a_quiet_machine_still_produces_observations(self) -> None:
        state = self.run_callback(self.frames())
        self.assertEqual(state["status"], "ok")
        self.assertEqual(state["frames"]["frames_skipped_cancelled"], 0)
        self.assertEqual(len(state["observations"]), 6)

    def test_the_all_faces_view_carries_the_deferral_too(self) -> None:
        self.open_viewer()()
        with patch.dict(os.environ, {"FACE_MULTIFACE_SHADOW_ENABLED": "true"}):
            state = self.run_callback(self.frames())
        self.assertEqual(state["status"], "skipped")
        self.assertEqual(state["reason"], "playback_deferred")
        self.assertEqual(state["frames"]["frames_skipped_cancelled"], 6)
        self.assertEqual(state["multiface"]["counters"]["frames_skipped_cancelled"], 6)


class QueueRowTest(unittest.TestCase):
    """The deferred child hands its row back: attempt, frames and queue state intact."""

    class Result:
        def __init__(self, row):
            self._row = row

        def fetchone(self):
            return self._row

    class Conn:
        def __init__(self):
            self.statements: list[str] = []

        def execute(self, sql, params=None):
            normalized = " ".join(sql.split())
            self.statements.append(normalized)
            requeue = normalized.startswith("UPDATE video_face_analysis_jobs SET state = 'queued'")
            return QueueRowTest.Result(("job-1",) if requeue else None)

    def test_process_one_returns_the_row_to_the_queue(self) -> None:
        payload = {"status": "deferred", "reason": "playback_deferred",
                   "frames": {"frames_in": 3, "frames_skipped_cancelled": 9}}
        conn = self.Conn()
        with tempfile.TemporaryDirectory() as frames_dir, \
             patch.object(face_analysis_worker, "analyse_frames", return_value=payload), \
             patch.object(face_analysis_worker, "_drop_frames") as drop:
            outcome = face_analysis_worker.process_one(
                conn, {"job_id": "job-1", "video_id": "telegram:-1:2:3",
                       "frames_dir": frames_dir, "source_kind": "manual"})

        self.assertEqual({"job_id": "job-1", "state": "queued", "reason": "playback_deferred"},
                         outcome)
        requeues = [sql for sql in conn.statements if "SET state = 'queued'" in sql]
        self.assertEqual(len(requeues), 1)
        self.assertIn("attempts = GREATEST(attempts - 1, 0)", requeues[0])
        self.assertIn("state = 'processing'", requeues[0])
        # A row that only waited keeps the frames it was retried for.
        drop.assert_not_called()

    def test_a_closed_row_still_loses_its_frames(self) -> None:
        conn = self.Conn()
        with tempfile.TemporaryDirectory() as frames_dir, \
             patch.object(face_analysis_worker, "analyse_frames",
                          return_value={"status": "skipped", "reason": "no_frames_extracted"}), \
             patch.object(face_analysis_worker, "_drop_frames") as drop:
            outcome = face_analysis_worker.process_one(
                conn, {"job_id": "job-2", "video_id": "telegram:-1:2:4",
                       "frames_dir": frames_dir, "source_kind": "manual"})

        self.assertEqual("skipped", outcome["state"])
        drop.assert_called_once_with(frames_dir)


if __name__ == "__main__":
    unittest.main()
