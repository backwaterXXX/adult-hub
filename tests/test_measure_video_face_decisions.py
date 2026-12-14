"""Unit tests for the real-video decision measurement (fake database and detector)."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import dataclass

import numpy as np

from common.performer_gallery_matching import MatchSettings
from tools.measure_video_face_decisions import (
    collect_observations,
    measure,
    select_videos,
    video_durations,
)


def _blob(*values: float) -> bytes:
    return np.asarray(values, dtype="<f4").tobytes()


class FakeCursor:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows

    def __iter__(self):
        return iter(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    """Answers the three queries the tool makes, keyed by their target table."""

    def __init__(self, *, videos=(), galleries=(), photos=()) -> None:
        self.videos = list(videos)
        self.galleries = list(galleries)
        self.photos = list(photos)

    def execute(self, sql: str, params=None) -> FakeCursor:
        if "FROM videos" in sql:
            return FakeCursor(self.videos)
        if "performer_reference_galleries" in sql:
            return FakeCursor(self.galleries)
        if "performer_reference_embeddings" in sql:
            return FakeCursor(self.photos)
        return FakeCursor([])


class RecordingConn:
    """Captures the query parameters of the selection query."""

    def __init__(self) -> None:
        self.params = None

    def execute(self, sql: str, params=None) -> "FakeCursor":
        self.params = params
        return FakeCursor([])


@dataclass(frozen=True)
class FakeFace:
    box_xywh: tuple[int, int, int, int]
    detector_score: float
    embedding: tuple[float, ...]


class FakeDetector:
    def __init__(self, faces: dict[bytes, list[FakeFace]]) -> None:
        self.faces = faces

    def extract(self, image_bytes: bytes):
        return self.faces.get(image_bytes, [])


def _gallery_fixture() -> FakeConn:
    return FakeConn(
        videos=[("telegram:1:2:3", "telegram", 120.0), ("telegram:1:2:4", "telegram", 0.0)],
        galleries=[("alice", "Alice", _blob(1.0, 0.0), 2),
                   ("bob", "Bob", _blob(0.0, 1.0), 2)],
        photos=[("alice", _blob(1.0, 0.0), 2), ("alice", _blob(0.99, 0.01), 2),
                ("bob", _blob(0.0, 1.0), 2), ("bob", _blob(0.01, 0.99), 2)],
    )


class VideoDurationsTest(unittest.TestCase):
    def test_keeps_only_telegram_videos_with_duration(self) -> None:
        durations = video_durations(_gallery_fixture(), ["telegram:1:2:3", "telegram:1:2:4"])
        self.assertEqual(durations, {"telegram:1:2:3": 120.0})


class SelectVideosTest(unittest.TestCase):
    def test_returns_ids_in_query_order(self) -> None:
        conn = FakeConn(videos=[("telegram:1:2:3", 2), ("telegram:1:2:5", 1)])
        self.assertEqual(select_videos(conn, 5), ["telegram:1:2:3", "telegram:1:2:5"])

    def test_passes_minimum_and_limit(self) -> None:
        conn = RecordingConn()
        select_videos(conn, 7, minimum_matched=2)
        self.assertEqual(conn.params, (2, 7))

    def test_zero_minimum_is_clamped_to_one(self) -> None:
        conn = RecordingConn()
        select_videos(conn, 3, minimum_matched=0)
        self.assertEqual(conn.params[0], 1)

    def test_limit_zero_is_clamped_to_one(self) -> None:
        conn = RecordingConn()
        select_videos(conn, 0)
        self.assertEqual(conn.params[1], 1)


class CollectObservationsTest(unittest.TestCase):
    def test_reads_frames_from_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "frame_00.jpg")
            with open(path, "wb") as handle:
                handle.write(b"face")
            detector = FakeDetector({b"face": [FakeFace((0, 0, 200, 200), 0.9, (1.0, 0.0))]})
            observations = collect_observations([{"timestamp": 2.5, "path": path}], detector,
                                                MatchSettings())
        self.assertEqual(len(observations.observations), 1)
        self.assertEqual(observations.observations[0].timestamp, 2.5)

    def test_missing_files_are_counted_as_no_face(self) -> None:
        detector = FakeDetector({})
        observations = collect_observations([{"timestamp": 1.0, "path": "/nonexistent.jpg"}],
                                            detector, MatchSettings())
        self.assertEqual(observations.frames_in, 0)
        self.assertEqual(observations.observations, ())


class MeasureTest(unittest.TestCase):
    def _fake_fingerprint(self, frames_per_video: int, *, fail: bool = False):
        def fingerprint(video_id, duration, *, callback, frames_dir, width, max_bytes,
                        max_frames, **extra):
            if fail:
                raise RuntimeError("extraction failed")
            frames = []
            for index in range(frames_per_video):
                path = os.path.join(frames_dir, f"frame_{index:02d}.jpg")
                with open(path, "wb") as handle:
                    handle.write(b"face")
                frames.append({"index": index, "timestamp": float(index * 4),
                               "path": path, "size_bytes": 4})
            callback(frames)
            return None, 1024, b""

        return fingerprint

    def _detector(self) -> FakeDetector:
        return FakeDetector({b"face": [FakeFace((0, 0, 180, 180), 0.92, (1.0, 0.0))]})

    def test_reports_auto_decision_for_known_performer(self) -> None:
        reports = measure(_gallery_fixture(), ["telegram:1:2:3"],
                          fingerprint=self._fake_fingerprint(3), detector=self._detector(),
                          settings=MatchSettings(), width=960, max_bytes=1024,
                          max_frames=25)
        self.assertEqual(reports[0]["video_id"], "telegram:1:2:3")
        self.assertEqual(reports[0]["frames"]["faces_usable"], 3)
        self.assertEqual(reports[0]["decision"]["level"], "auto")
        self.assertEqual(reports[0]["decision"]["performer_id"], "alice")
        self.assertEqual(reports[0]["decision"]["performer_name"], "Alice")
        self.assertEqual(reports[0]["decision"]["support"], 3)

    def test_skips_videos_without_duration(self) -> None:
        reports = measure(_gallery_fixture(), ["telegram:1:2:4"],
                          fingerprint=self._fake_fingerprint(1), detector=self._detector(),
                          settings=MatchSettings(), width=960, max_bytes=1024, max_frames=25)
        self.assertEqual(reports[0]["skipped"], "no_usable_duration")

    def test_extraction_error_is_reported_per_video(self) -> None:
        reports = measure(_gallery_fixture(), ["telegram:1:2:3"],
                          fingerprint=self._fake_fingerprint(1, fail=True),
                          detector=self._detector(), settings=MatchSettings(), width=960,
                          max_bytes=1024, max_frames=25)
        self.assertEqual(reports[0]["error"], "RuntimeError")

    def test_frames_without_faces_give_no_result(self) -> None:
        reports = measure(_gallery_fixture(), ["telegram:1:2:3"],
                          fingerprint=self._fake_fingerprint(2), detector=FakeDetector({}),
                          settings=MatchSettings(), width=960, max_bytes=1024, max_frames=25)
        self.assertEqual(reports[0]["decision"]["reason"], "no_usable_face")


if __name__ == "__main__":
    unittest.main()
