"""Unit tests for the video frame to face observation seam (no models, no database)."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from dataclasses import dataclass

from common.performer_gallery_matching import MatchSettings
from common.video_face_observations import (
    FrameInput,
    VideoFaceObservations,
    observe_frames,
    read_frame,
)


@dataclass(frozen=True)
class FakeFace:
    box_xywh: tuple[int, int, int, int]
    detector_score: float
    embedding: tuple[float, ...]


class FakeDetector:
    """Maps a frame byte marker to a fixed list of faces, or raises."""

    def __init__(self, faces: dict[bytes, list[FakeFace]] | None = None,
                 error: bytes | None = None) -> None:
        self.faces = faces or {}
        self.error = error

    def extract(self, image_bytes: bytes):
        if self.error is not None and image_bytes == self.error:
            raise ValueError("unsupported image")
        return self.faces.get(image_bytes, [])


def face(side: int, *, score: float = 0.9, embedding: tuple[float, ...] = (1.0, 0.0)) -> FakeFace:
    return FakeFace(box_xywh=(10, 10, side, side), detector_score=score, embedding=embedding)


class ObserveFramesTest(unittest.TestCase):
    def test_keeps_the_largest_face(self) -> None:
        detector = FakeDetector({b"frame": [face(40), face(120, embedding=(0.0, 1.0))]})
        result = observe_frames([FrameInput(timestamp=3.5, image_bytes=b"frame")], detector)
        self.assertEqual(result.frames_in, 1)
        self.assertEqual(len(result.observations), 1)
        observation = result.observations[0]
        self.assertEqual(observation.timestamp, 3.5)
        self.assertEqual(observation.box_min_side, 120)
        self.assertEqual(observation.embedding, (0.0, 1.0))

    def test_counts_frames_without_face(self) -> None:
        detector = FakeDetector({b"frame": []})
        result = observe_frames([FrameInput(timestamp=1.0, image_bytes=b"frame")], detector)
        self.assertEqual(result.frames_without_face, 1)
        self.assertEqual(result.observations, ())

    def test_counts_ambiguous_frames_instead_of_guessing(self) -> None:
        detector = FakeDetector({b"frame": [face(100), face(99)]})
        result = observe_frames([FrameInput(timestamp=1.0, image_bytes=b"frame")], detector)
        self.assertEqual(result.frames_multiple_faces, 1)
        self.assertEqual(result.observations, ())

    def test_clear_size_difference_is_not_ambiguous(self) -> None:
        detector = FakeDetector({b"frame": [face(100), face(60)]})
        result = observe_frames([FrameInput(timestamp=1.0, image_bytes=b"frame")], detector)
        self.assertEqual(result.frames_multiple_faces, 0)
        self.assertEqual(result.observations[0].box_min_side, 100)

    def test_custom_ambiguity_ratio_controls_two_face_rejection(self) -> None:
        detector = FakeDetector({b"frame": [face(100), face(80)]})
        default_res = observe_frames([FrameInput(timestamp=1.0, image_bytes=b"frame")], detector)
        self.assertEqual(default_res.frames_multiple_faces, 0)
        self.assertEqual(len(default_res.observations), 1)

        strict_res = observe_frames(
            [FrameInput(timestamp=1.0, image_bytes=b"frame")],
            detector,
            settings=MatchSettings(ambiguity_ratio=0.75),
        )
        self.assertEqual(strict_res.frames_multiple_faces, 1)
        self.assertEqual(strict_res.observations, ())

    def test_skips_faces_below_the_configured_side(self) -> None:
        detector = FakeDetector({b"frame": [face(30)]})
        result = observe_frames([FrameInput(timestamp=1.0, image_bytes=b"frame")], detector,
                                settings=MatchSettings(minimum_face_side=64))
        self.assertEqual(result.frames_small_face, 1)
        self.assertEqual(result.observations, ())

    def test_detector_error_does_not_abort_the_video(self) -> None:
        detector = FakeDetector({b"good": [face(120)]}, error=b"bad")
        frames = [FrameInput(timestamp=1.0, image_bytes=b"bad"),
                  FrameInput(timestamp=2.0, image_bytes=b"good")]
        result = observe_frames(frames, detector)
        self.assertEqual(result.frames_invalid, 1)
        self.assertEqual(len(result.observations), 1)
        self.assertEqual(result.observations[0].timestamp, 2.0)

    def test_deadline_drops_the_remaining_frames(self) -> None:
        detector = FakeDetector({b"frame": [face(120)]})
        frames = [FrameInput(timestamp=float(index), image_bytes=b"frame") for index in range(4)]

        result = observe_frames(frames, detector, deadline=time.monotonic() - 1)

        self.assertEqual(result.frames_in, 0)
        self.assertEqual(result.frames_skipped_deadline, 4)
        self.assertEqual(result.observations, ())
        self.assertEqual(result.summary()["frames_skipped_deadline"], 4)

    def test_deadline_in_the_future_keeps_every_frame(self) -> None:
        detector = FakeDetector({b"frame": [face(120)]})
        frames = [FrameInput(timestamp=float(index), image_bytes=b"frame") for index in range(3)]

        result = observe_frames(frames, detector, deadline=time.monotonic() + 60)

        self.assertEqual(result.frames_in, 3)
        self.assertEqual(result.frames_skipped_deadline, 0)

    def test_empty_input_yields_empty_counts(self) -> None:
        result = observe_frames([], FakeDetector())
        self.assertEqual(result.observations, ())
        self.assertEqual(result.summary()["frames_in"], 0)

    def test_summary_reports_usable_faces(self) -> None:
        detector = FakeDetector({b"frame": [face(120)]})
        summary = observe_frames([FrameInput(timestamp=0.0, image_bytes=b"frame")],
                                 detector).summary()
        self.assertEqual(summary["faces_usable"], 1)
        self.assertEqual(summary["frames_in"], 1)

    def test_observation_order_follows_input(self) -> None:
        detector = FakeDetector({b"a": [face(120)], b"b": [face(120)]})
        frames = [FrameInput(timestamp=5.0, image_bytes=b"a"),
                  FrameInput(timestamp=1.0, image_bytes=b"b")]
        result = observe_frames(frames, detector)
        self.assertEqual([item.timestamp for item in result.observations], [5.0, 1.0])

    def test_empty_result_is_constructible(self) -> None:
        self.assertEqual(VideoFaceObservations(observations=()).frames_in, 0)


class ReadFrameTest(unittest.TestCase):
    def test_reads_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "frame.jpg")
            with open(path, "wb") as handle:
                handle.write(b"jpeg")
            self.assertEqual(read_frame(path), b"jpeg")

    def test_missing_file_returns_none(self) -> None:
        self.assertIsNone(read_frame("/nonexistent/frame.jpg"))

    def test_empty_file_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "empty.jpg")
            with open(path, "wb"):
                pass
            self.assertIsNone(read_frame(path))

    def test_oversized_file_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "big.jpg")
            with open(path, "wb") as handle:
                handle.write(b"x" * 64)
            self.assertIsNone(read_frame(path, maximum_bytes=16))


if __name__ == "__main__":
    unittest.main()
