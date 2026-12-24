"""Multiface observation pass: every usable face, legacy result untouched.

Synthetic frames and a fake detector only: no models, no database, no media.
"""

from __future__ import annotations

import time
import unittest
from dataclasses import dataclass

from common.performer_gallery_matching import MatchSettings
from common.video_face_observations import (
    FrameInput,
    observe_frames,
    observe_frames_multiface,
)


@dataclass(frozen=True)
class FakeFace:
    box_xywh: tuple[int, int, int, int]
    detector_score: float
    embedding: tuple[float, ...]


class CountingDetector:
    """Returns a fixed face list per frame marker and counts extractions."""

    def __init__(self, faces: dict[bytes, list[FakeFace]]) -> None:
        self.faces = faces
        self.calls: list[bytes] = []

    def extract(self, image_bytes: bytes):
        self.calls.append(image_bytes)
        return list(self.faces.get(image_bytes, []))


def face(side: int, *, embedding=(1.0, 0.0), score: float = 0.9,
         x: int = 10, y: int = 10) -> FakeFace:
    return FakeFace(box_xywh=(x, y, side, side), detector_score=score, embedding=embedding)


def frames(*markers: bytes, step: float = 2.0) -> list[FrameInput]:
    return [FrameInput(timestamp=index * step, image_bytes=marker)
            for index, marker in enumerate(markers)]


BATTERY = {
    b"empty": [],
    b"single": [face(120)],
    b"dominant_plus_bg": [face(150, embedding=(1.0, 0.0)),
                          face(70, embedding=(0.0, 1.0))],
    b"twins": [face(100, embedding=(1.0, 0.0)), face(99, embedding=(0.0, 1.0))],
    b"tiny": [face(30)],
    b"crowd": [face(200, embedding=(1.0, 0.0)), face(120, embedding=(0.0, 1.0)),
               face(110, embedding=(0.707, 0.707)), face(70, embedding=(0.0, 0.0))],
}


class LegacyParityTest(unittest.TestCase):
    """The multiface pass must reproduce the legacy view of the same frames."""

    def _battery_frames(self) -> list[FrameInput]:
        return frames(*BATTERY, b"missing")

    def test_legacy_part_matches_observe_frames_exactly(self) -> None:
        inputs = self._battery_frames()
        expected = observe_frames(inputs, CountingDetector(dict(BATTERY)))
        scan = observe_frames_multiface(inputs, CountingDetector(dict(BATTERY)))
        self.assertEqual(scan.legacy.observations, expected.observations)
        self.assertEqual(scan.legacy.summary(), expected.summary())

    def test_legacy_part_matches_under_deadline_pressure(self) -> None:
        inputs = self._battery_frames()
        past = time.monotonic() - 1
        expected = observe_frames(inputs, CountingDetector(dict(BATTERY)), deadline=past)
        scan = observe_frames_multiface(inputs, CountingDetector(dict(BATTERY)), deadline=past)
        self.assertEqual(scan.legacy.observations, expected.observations)
        self.assertEqual(scan.legacy.frames_skipped_deadline, expected.frames_skipped_deadline)
        self.assertEqual(scan.frames_skipped_deadline, expected.frames_skipped_deadline)

    def test_no_second_detection_pass(self) -> None:
        inputs = self._battery_frames()
        detector = CountingDetector(dict(BATTERY))
        observe_frames_multiface(inputs, detector)
        self.assertEqual(len(detector.calls), len(inputs))


class MultiFaceSelectionTest(unittest.TestCase):
    def test_zero_faces(self) -> None:
        scan = observe_frames_multiface(frames(b"empty"), CountingDetector(dict(BATTERY)))
        self.assertEqual(scan.faces, ())
        self.assertEqual(scan.frames_without_face, 1)
        self.assertEqual(scan.frames_multi_face, 0)
        self.assertEqual(scan.faces_detected, 0)

    def test_one_face_matches_legacy(self) -> None:
        scan = observe_frames_multiface(frames(b"single"), CountingDetector(dict(BATTERY)))
        self.assertEqual(len(scan.faces), 1)
        self.assertEqual(scan.faces[0].embedding, (1.0, 0.0))
        self.assertEqual(scan.faces[0].frame_index, 0)
        self.assertEqual(scan.faces[0].face_index, 0)
        self.assertEqual(scan.frames_multi_face, 0)

    def test_dominant_plus_background_keeps_both(self) -> None:
        """The legacy case where the smaller person was silently discarded."""
        scan = observe_frames_multiface(frames(b"dominant_plus_bg"),
                                        CountingDetector(dict(BATTERY)))
        self.assertEqual(len(scan.faces), 2)
        self.assertEqual(scan.frames_multi_face, 1)
        self.assertEqual([item.box_min_side for item in scan.faces], [150, 70])
        # Legacy keeps exactly one and does not flag the frame as multi.
        self.assertEqual(len(scan.legacy.observations), 1)
        self.assertEqual(scan.legacy.frames_multiple_faces, 0)

    def test_ambiguous_sizes_are_kept_by_multiface_but_skipped_by_legacy(self) -> None:
        """The counter rename the Etap-5 report asked for: skipped != multi-face."""
        scan = observe_frames_multiface(frames(b"twins"), CountingDetector(dict(BATTERY)))
        self.assertEqual(scan.legacy.frames_multiple_faces, 1)
        self.assertEqual(scan.legacy.observations, ())
        self.assertEqual(len(scan.faces), 2)
        self.assertEqual(scan.frames_multi_face, 1)

    def test_faces_below_the_size_floor_are_counted(self) -> None:
        scan = observe_frames_multiface(frames(b"tiny"), CountingDetector(dict(BATTERY)))
        self.assertEqual(scan.faces, ())
        self.assertEqual(scan.faces_below_size, 1)

    def test_size_swap_over_time_keeps_tracks_separate(self) -> None:
        """A then B as the largest face: each face stays its own observation."""
        detector = CountingDetector({
            b"a": [face(200, embedding=(1.0, 0.0)), face(120, embedding=(0.0, 1.0))],
            b"b": [face(120, embedding=(1.0, 0.0)), face(200, embedding=(0.0, 1.0))],
        })
        scan = observe_frames_multiface(frames(b"a", b"b"), detector)
        self.assertEqual(len(scan.faces), 4)
        first_face = [item for item in scan.faces if item.embedding == (1.0, 0.0)]
        self.assertEqual([item.frame_index for item in first_face], [0, 1])
        # Legacy saw two different "largest" faces - the tracks it would merge.
        legacy_embeddings = [item.embedding for item in scan.legacy.observations]
        self.assertEqual(legacy_embeddings, [(1.0, 0.0), (0.0, 1.0)])

    def test_frame_order_and_indexes(self) -> None:
        scan = observe_frames_multiface(frames(b"crowd"), CountingDetector(dict(BATTERY)),
                                       settings=MatchSettings(minimum_face_side=64))
        self.assertEqual([item.face_index for item in scan.faces], [0, 1, 2, 3])
        self.assertEqual([item.box_min_side for item in scan.faces], [200, 120, 110, 70])
        # The 70px face passes the default floor; override it:
        strict = observe_frames_multiface(
            frames(b"crowd"), CountingDetector(dict(BATTERY)),
            settings=MatchSettings(minimum_face_side=115))
        self.assertEqual([item.box_min_side for item in strict.faces], [200, 120])
        self.assertEqual(strict.faces_below_size, 2)


class MultiFaceLimitsTest(unittest.TestCase):
    def test_max_faces_per_frame(self) -> None:
        scan = observe_frames_multiface(frames(b"crowd"), CountingDetector(dict(BATTERY)),
                                       max_faces_per_frame=2)
        self.assertEqual([item.box_min_side for item in scan.faces], [200, 120])
        self.assertEqual(scan.faces_over_frame_limit, 2)
        self.assertEqual(scan.faces_kept, 2)

    def test_max_faces_total(self) -> None:
        scan = observe_frames_multiface(frames(b"crowd", b"crowd"),
                                        CountingDetector(dict(BATTERY)),
                                        max_faces_total=5)
        self.assertEqual(len(scan.faces), 5)
        self.assertEqual(scan.faces_over_total_limit, 3)

    def test_cancel_stops_before_the_next_frame(self) -> None:
        detector = CountingDetector(dict(BATTERY))

        # Cancel after the second extraction.
        class CancelAfter:
            def __init__(self, limit: int) -> None:
                self.remaining = limit

            def __call__(self) -> bool:
                self.remaining -= 1
                return self.remaining < 0

        scan = observe_frames_multiface(frames(b"single", b"single", b"single", b"single"),
                                        detector, cancel=CancelAfter(2))
        self.assertEqual(len(detector.calls), 2)
        self.assertEqual(scan.frames_in, 2)
        self.assertEqual(scan.frames_skipped_cancelled, 2)
        self.assertEqual(len(scan.faces), 2)

    def test_cancel_none_processes_everything(self) -> None:
        scan = observe_frames_multiface(frames(*BATTERY), CountingDetector(dict(BATTERY)),
                                        cancel=None)
        self.assertEqual(scan.frames_skipped_cancelled, 0)
        self.assertEqual(scan.frames_in, len(BATTERY))

    def test_summary_counters_are_flat_dicts(self) -> None:
        scan = observe_frames_multiface(frames(b"crowd"), CountingDetector(dict(BATTERY)))
        counters = scan.frame_counters()
        self.assertEqual(counters["frames_multi_face"], 1)
        self.assertEqual(counters["faces_detected"], 4)
        self.assertTrue(all(isinstance(value, int) for value in counters.values()))


if __name__ == "__main__":
    unittest.main()
