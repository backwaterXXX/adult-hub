"""Turn the frames of one video into face observations for a match decision.

Stage 5 already extracts a handful of frames per video (see
``sync/video_fingerprints.py``) and ``common.performer_gallery_matching`` already
knows how to judge the resulting faces. This module is the seam between them: it
feeds frame bytes through a face detector, keeps one face per frame and reports
what it had to skip, so a decision can be explained afterwards.

A video frame usually contains several people, so the default policy keeps the
largest detected face: the performer is the person the frame is built around.
Frames without a usable face, with several equally large faces or with unreadable
bytes are counted rather than guessed at, and a detector error on one frame never
aborts the video.

The detector is duck-typed (``extract(image_bytes) -> iterable of faces``) so this
module needs neither OpenCV nor the pinned models; ``resolver.biometric_faces``
supplies the real implementation.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from typing import Iterable, Protocol

from common.performer_gallery_matching import FrameObservation, MatchSettings

MAXIMUM_FRAME_BYTES = 4 * 1024 * 1024


class FaceDetector(Protocol):
    """The part of ``resolver.biometric_faces.FaceExtractor`` used here."""

    def extract(self, image_bytes: bytes) -> Iterable[object]: ...


@dataclass(frozen=True)
class FrameInput:
    """One frame of the video, already extracted, with its position in seconds."""

    timestamp: float
    image_bytes: bytes


@dataclass(frozen=True)
class VideoFaceObservations:
    """Observations plus the counters needed to explain a weak decision."""

    observations: tuple[FrameObservation, ...]
    frames_in: int = 0
    frames_without_face: int = 0
    frames_multiple_faces: int = 0
    frames_small_face: int = 0
    frames_invalid: int = 0
    frames_skipped_deadline: int = 0

    def summary(self) -> dict:
        return {
            "frames_in": self.frames_in,
            "frames_without_face": self.frames_without_face,
            "frames_multiple_faces": self.frames_multiple_faces,
            "frames_small_face": self.frames_small_face,
            "frames_invalid": self.frames_invalid,
            "frames_skipped_deadline": self.frames_skipped_deadline,
            "faces_usable": len(self.observations),
        }


def read_frame(path: str | Path, *, maximum_bytes: int = MAXIMUM_FRAME_BYTES) -> bytes | None:
    """Read one extracted frame, or ``None`` when it is missing, empty or too big."""
    try:
        frame_path = Path(path)
        if not frame_path.is_file():
            return None
        if frame_path.stat().st_size > maximum_bytes:
            return None
        data = frame_path.read_bytes()
    except OSError:
        return None
    return data or None


def _box_side(box: tuple[int, int, int, int]) -> int:
    width, height = int(box[2]), int(box[3])
    return min(width, height) if width > 0 and height > 0 else 0


def _largest(faces: list[object]) -> object:
    return max(faces, key=lambda face: (_box_side(face.box_xywh), float(face.detector_score)))


def _ambiguous(faces: list[object], ratio: float = 0.9) -> bool:
    """True when the two largest faces are effectively the same size."""
    if len(faces) < 2:
        return False
    ordered = sorted((_box_side(face.box_xywh) for face in faces), reverse=True)
    return ordered[0] > 0 and ordered[1] >= ordered[0] * ratio


def observe_frames(frames: Iterable[FrameInput], detector: FaceDetector, *,
                   settings: MatchSettings | None = None,
                   deadline: float | None = None) -> VideoFaceObservations:
    """Keep the most prominent face of every frame that has a usable one.

    ``deadline`` is a ``time.monotonic()`` stamp: a slow detector must not eat the
    budget of the pHash it runs beside, so the remaining frames are dropped and
    counted instead of analysed.
    """
    settings = settings or MatchSettings()
    observations: list[FrameObservation] = []
    counters = {"frames_in": 0, "frames_without_face": 0, "frames_multiple_faces": 0,
                "frames_small_face": 0, "frames_invalid": 0, "frames_skipped_deadline": 0}

    for frame in frames:
        if deadline is not None and time.monotonic() >= deadline:
            counters["frames_skipped_deadline"] += 1
            continue
        counters["frames_in"] += 1
        try:
            faces = list(detector.extract(frame.image_bytes))
        except Exception:  # a bad frame must not lose the rest of the video
            counters["frames_invalid"] += 1
            continue
        if not faces:
            counters["frames_without_face"] += 1
            continue
        if _ambiguous(faces, settings.ambiguity_ratio):
            counters["frames_multiple_faces"] += 1
            continue
        face = _largest(faces)
        side = _box_side(face.box_xywh)
        if side < settings.minimum_face_side:
            counters["frames_small_face"] += 1
            continue
        box = tuple(int(value) for value in face.box_xywh)
        observations.append(FrameObservation(
            timestamp=float(frame.timestamp),
            embedding=tuple(float(value) for value in face.embedding),
            detector_score=float(face.detector_score),
            box_min_side=side,
            box_xywh=box if len(box) == 4 else None,
        ))

    return VideoFaceObservations(observations=tuple(observations), **counters)
