"""The face analysis runs on kept frames, in its own process."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import resolver.face_analysis_entry as face_analysis_entry


def _manifest(root: str, stamps: list[float]) -> None:
    frames = []
    for index, stamp in enumerate(stamps):
        path = Path(root) / f"frame_{index:02d}.jpg"
        path.write_bytes(b"jpeg")
        frames.append({"path": str(path), "timestamp": stamp})
    (Path(root) / "manifest.json").write_text(json.dumps({"frames": frames}), encoding="utf-8")


class AnalyseTest(unittest.TestCase):
    def test_reads_the_kept_frames_and_reports_them(self):
        with tempfile.TemporaryDirectory() as root:
            _manifest(root, [4.0, 2.0])
            captured = {}

            def fake_collect(frames, detector, *, settings=None, deadline=None, cancel=None):
                captured["frames"] = frames
                captured["deadline"] = deadline
                return {"status": "ok", "frames": {"frames_in": len(frames)}, "observations": []}

            with patch.object(face_analysis_entry, "collect_shadow_observations",
                              side_effect=fake_collect):
                result = face_analysis_entry.analyse(
                    {"video_id": "telegram:-1:2:3", "frames_dir": root},
                    detector_factory=lambda: types.SimpleNamespace(model_version="model-x"))

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["video_id"], "telegram:-1:2:3")
        self.assertEqual(result["model_version"], "model-x")
        self.assertEqual([frame["timestamp"] for frame in captured["frames"]], [2.0, 4.0])

    def test_a_missing_or_empty_manifest_is_a_skip(self):
        with tempfile.TemporaryDirectory() as root:
            result = face_analysis_entry.analyse({"video_id": "v", "frames_dir": root},
                                                 detector_factory=lambda: object())

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "no_frames_extracted")

    def test_a_detector_that_cannot_load_is_a_skip_not_a_failure(self):
        with tempfile.TemporaryDirectory() as root:
            _manifest(root, [1.0])

            def broken():
                raise RuntimeError("models are missing")

            result = face_analysis_entry.analyse({"video_id": "v", "frames_dir": root},
                                                 detector_factory=broken)

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "RuntimeError")

    def test_a_detection_error_is_a_skip_and_keeps_the_video_id(self):
        with tempfile.TemporaryDirectory() as root:
            _manifest(root, [1.0])

            with patch.object(face_analysis_entry, "collect_shadow_observations",
                              side_effect=MemoryError("out of memory")):
                result = face_analysis_entry.analyse(
                    {"video_id": "telegram:-1:2:9", "frames_dir": root},
                    detector_factory=lambda: object())

        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "MemoryError")
        self.assertEqual(result["video_id"], "telegram:-1:2:9")


if __name__ == "__main__":
    unittest.main()
