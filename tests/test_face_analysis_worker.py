"""The analysis worker: claim, score, close - and never keep the frames."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import resolver.face_analysis_worker as worker


class WorkerFlagTest(unittest.TestCase):
    def test_the_queue_is_off_until_it_is_asked_for(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PHASH_FACE_ANALYSIS_QUEUE", None)
            self.assertFalse(worker.queue_enabled())
        with patch.dict(os.environ, {"PHASH_FACE_ANALYSIS_QUEUE": "true"}):
            self.assertTrue(worker.queue_enabled())
        with patch.dict(os.environ, {"PHASH_FACE_ANALYSIS_QUEUE": "yes please"}):
            self.assertFalse(worker.queue_enabled())

    def test_the_timeout_is_bounded(self):
        with patch.dict(os.environ, {"PHASH_FACE_ANALYSIS_TIMEOUT_SECONDS": "1"}):
            self.assertEqual(worker.analysis_timeout_seconds(), 5.0)
        with patch.dict(os.environ, {"PHASH_FACE_ANALYSIS_TIMEOUT_SECONDS": "5000"}):
            self.assertEqual(worker.analysis_timeout_seconds(), 900.0)
        with patch.dict(os.environ, {"PHASH_FACE_ANALYSIS_TIMEOUT_SECONDS": "banana"}):
            self.assertEqual(worker.analysis_timeout_seconds(), 120.0)


class ProcessOneTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = unittest.mock.Mock()
        self.job = {"job_id": "p-1", "video_id": "telegram:-1:2:3", "frames_dir": "/tmp/frames"}

    def test_a_skipped_analysis_is_closed_with_its_reason(self):
        with patch.object(worker, "analyse_frames",
                          return_value={"status": "skipped", "reason": "no_frames_extracted"}), \
             patch.object(worker, "finish") as finish, \
             patch.object(worker, "_drop_frames") as drop:
            outcome = worker.process_one(self.conn, self.job)

        self.assertEqual(outcome["state"], "skipped")
        finish.assert_called_once_with(self.conn, "p-1", state="skipped",
                                       reason="no_frames_extracted", error=None)
        drop.assert_called_once_with("/tmp/frames")

    def test_a_decision_is_written_by_the_same_code_as_the_inline_path(self):
        payload = {"status": "ok", "frames": {"frames_in": 25}, "observations": []}
        with patch.object(worker, "analyse_frames", return_value=payload), \
             patch.object(worker, "evaluate_face_shadow",
                          return_value={"level": "auto", "reason": "unambiguous"}) as evaluate, \
             patch.object(worker, "finish") as finish, \
             patch.object(worker, "_drop_frames") as drop:
            outcome = worker.process_one(self.conn, self.job)

        self.assertEqual((outcome["state"], outcome["level"]), ("done", "auto"))
        evaluate.assert_called_once()
        finish.assert_called_once_with(self.conn, "p-1", state="done", level="auto",
                                       reason="unambiguous")
        drop.assert_called_once_with("/tmp/frames")

    def test_an_unreadable_mode_closes_the_row_as_skipped_not_as_a_decision(self):
        """D61: the run kept nothing, so the row must not claim a decision."""
        payload = {"status": "ok", "frames": {"frames_in": 25}, "observations": []}
        with patch.object(worker, "analyse_frames", return_value=payload), \
             patch.object(worker, "evaluate_face_shadow",
                          return_value={"level": "skipped",
                                        "reason": "settings_unavailable"}), \
             patch.object(worker, "finish") as finish, \
             patch.object(worker, "_drop_frames") as drop:
            outcome = worker.process_one(self.conn, self.job)

        self.assertEqual(outcome,
                         {"job_id": "p-1", "state": "skipped",
                          "reason": "settings_unavailable"})
        finish.assert_called_once_with(self.conn, "p-1", state="skipped",
                                       reason="settings_unavailable")
        drop.assert_called_once_with("/tmp/frames")

    def test_a_broken_decision_marks_the_row_failed_and_still_drops_the_frames(self):
        payload = {"status": "ok", "frames": {}, "observations": []}
        with patch.object(worker, "analyse_frames", return_value=payload), \
             patch.object(worker, "evaluate_face_shadow", side_effect=RuntimeError("boom")), \
             patch.object(worker, "finish") as finish, \
             patch.object(worker, "_drop_frames") as drop:
            outcome = worker.process_one(self.conn, self.job)

        self.assertEqual(outcome["state"], "failed")
        finish.assert_called_once_with(self.conn, "p-1", state="failed",
                                       error="decision failed: RuntimeError")
        drop.assert_called_once_with("/tmp/frames")


class AnalyseFramesTest(unittest.TestCase):
    def test_a_timeout_is_a_skip_not_a_crash(self):
        with patch.object(worker.subprocess, "Popen") as popen, \
             patch.object(worker.os, "killpg"):
            popen.return_value.communicate.side_effect = [
                worker.subprocess.TimeoutExpired("entry", 1), ("", ""),
            ]
            result = worker.analyse_frames("/tmp/frames", "telegram:-1:2:3")

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "AnalysisTimeout")

    def test_the_entry_point_payload_is_passed_through(self):
        payload = {"status": "ok", "frames": {"frames_in": 25}, "observations": []}
        with patch.object(worker.subprocess, "Popen") as popen:
            popen.return_value.communicate.return_value = (json.dumps(payload), "")
            popen.return_value.returncode = 0
            result = worker.analyse_frames("/tmp/frames", "telegram:-1:2:3")

        self.assertEqual(result, payload)
        sent = popen.return_value.communicate.call_args[0][0]
        self.assertIn("/tmp/frames", sent)

    def test_an_unreadable_answer_is_a_skip(self):
        with patch.object(worker.subprocess, "Popen") as popen:
            popen.return_value.communicate.return_value = ("not json", "")
            popen.return_value.returncode = 0
            result = worker.analyse_frames("/tmp/frames", "telegram:-1:2:3")

        self.assertEqual(result["reason"], "AnalysisUnreadable")


class RunCycleTest(unittest.TestCase):
    def test_an_empty_queue_does_nothing(self):
        conn = unittest.mock.Mock()
        with patch.object(worker, "claim_next", return_value=None):
            self.assertIsNone(worker.run_cycle(conn))

    def test_a_worker_side_failure_returns_the_row_to_the_queue(self):
        conn = unittest.mock.Mock()
        job = {"job_id": "p-9", "video_id": "v", "frames_dir": "/tmp/frames"}
        with patch.object(worker, "claim_next", return_value=job), \
             patch.object(worker, "process_one", side_effect=OSError("disk gone")), \
             patch.object(worker, "abandon") as abandon:
            outcome = worker.run_cycle(conn)

        self.assertEqual(outcome["state"], "queued")
        abandon.assert_called_once_with(conn, "p-9", error="OSError")


if __name__ == "__main__":
    unittest.main()
