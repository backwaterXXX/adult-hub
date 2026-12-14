"""Unit tests for the frame preview helpers (no database, no models)."""

from __future__ import annotations

import os
import tempfile
import unittest

from tools.preview_video_face_matches import frames_from_directory, frames_from_manifest


def _write(directory: str, name: str, payload: bytes = b"jpeg") -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as handle:
        handle.write(payload)
    return path


class FramesFromDirectoryTest(unittest.TestCase):
    def test_reads_jpegs_in_name_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _write(directory, "frame_01.jpg", b"one")
            _write(directory, "frame_00.jpg", b"zero")
            frames = frames_from_directory(directory, step=0.5)
        self.assertEqual([frame.image_bytes for frame in frames], [b"zero", b"one"])
        self.assertEqual([frame.timestamp for frame in frames], [0.0, 0.5])

    def test_ignores_other_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _write(directory, "frame_00.jpg")
            _write(directory, "manifest.json", b"{}")
            frames = frames_from_directory(directory)
        self.assertEqual(len(frames), 1)

    def test_skips_empty_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _write(directory, "frame_00.jpg", b"")
            _write(directory, "frame_01.jpg", b"jpeg")
            frames = frames_from_directory(directory)
        self.assertEqual(len(frames), 1)
        # The timestamp keeps the frame's position in the sequence, so a corrupt
        # frame does not silently shift its neighbours.
        self.assertEqual(frames[0].timestamp, 1.0)

    def test_missing_directory_yields_no_frames(self) -> None:
        self.assertEqual(frames_from_directory("/nonexistent/frames"), [])


class FramesFromManifestTest(unittest.TestCase):
    def test_uses_manifest_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = _write(directory, "frame_00.jpg", b"zero")
            second = _write(directory, "frame_01.jpg", b"one")
            entries = [{"index": 0, "timestamp": 3.5, "path": first},
                       {"index": 1, "timestamp": 6.25, "path": second}]
            frames = frames_from_manifest(entries)
        self.assertEqual([frame.timestamp for frame in frames], [3.5, 6.25])
        self.assertEqual([frame.image_bytes for frame in frames], [b"zero", b"one"])

    def test_skips_missing_paths_and_defaults_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            present = _write(directory, "frame_00.jpg", b"jpeg")
            entries = [{"path": os.path.join(directory, "gone.jpg"), "timestamp": 1.0},
                       {"path": present}]
            frames = frames_from_manifest(entries)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].timestamp, 0.0)


if __name__ == "__main__":
    unittest.main()
