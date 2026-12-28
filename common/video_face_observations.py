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
from typing import Callable, Iterable, Protocol

from common.performer_gallery_matching import FrameObservation, MatchSettings

MAXIMUM_FRAME_BYTES = 4 * 1024 * 1024

# Multiface SHADOW bounds: the detector already returns every face it finds in a
# frame (up to its own cap), so the cost these limits control is payload size and
# gallery scoring, not detection itself.
MULTIFACE_DEFAULT_MAX_FACES_PER_FRAME = 8
MULTIFACE_DEFAULT_MAX_FACES_PER_VIDEO = 120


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
    frames_skipped_cancelled: int = 0

    def summary(self) -> dict:
        return {
            "frames_in": self.frames_in,
            "frames_without_face": self.frames_without_face,
            "frames_multiple_faces": self.frames_multiple_faces,
            "frames_small_face": self.frames_small_face,
            "frames_invalid": self.frames_invalid,
            "frames_skipped_deadline": self.frames_skipped_deadline,
            "frames_skipped_cancelled": self.frames_skipped_cancelled,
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
                   deadline: float | None = None,
                   cancel: Callable[[], bool] | None = None) -> VideoFaceObservations:
    """Keep the most prominent face of every frame that has a usable one.

    ``deadline`` is a ``time.monotonic()`` stamp: a slow detector must not eat the
    budget of the pHash it runs beside, so the remaining frames are dropped and
    counted instead of analysed.
    ``cancel`` (when given) stops the pass before the next frame, the same way the
    all-faces pass does: a viewer owns the machine, and the frames it cut short are
    counted, never silently reported as a video without faces.
    """
    settings = settings or MatchSettings()
    observations: list[FrameObservation] = []
    counters = {"frames_in": 0, "frames_without_face": 0, "frames_multiple_faces": 0,
                "frames_small_face": 0, "frames_invalid": 0, "frames_skipped_deadline": 0,
                "frames_skipped_cancelled": 0}

    for frame in frames:
        if cancel is not None and cancel():
            counters["frames_skipped_cancelled"] += 1
            continue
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


@dataclass(frozen=True)
class MultiFaceObservation:
    """One usable face of one frame, identified by frame position.

    ``frame_index`` keeps faces that share a timestamp apart: two people in the
    same moment are two observations, never one person seen twice.
    """

    timestamp: float
    frame_index: int
    face_index: int
    embedding: tuple[float, ...]
    detector_score: float
    box_min_side: int
    box_xywh: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class MultiFaceScanResult:
    """Legacy single-largest result plus the all-faces view of the same pass.

    ``legacy`` is exactly what ``observe_frames`` would return for the same
    frames and deadline (with no cancellation), so a SHADOW run can keep both
    views without re-decoding anything. The multiface counters describe the
    all-faces policy; frames dropped by cancellation count only there.
    """

    legacy: VideoFaceObservations
    faces: tuple[MultiFaceObservation, ...]
    frames_in: int = 0
    frames_without_face: int = 0
    frames_multi_face: int = 0
    frames_invalid: int = 0
    frames_skipped_deadline: int = 0
    frames_skipped_cancelled: int = 0
    faces_detected: int = 0
    faces_kept: int = 0
    faces_below_size: int = 0
    faces_over_frame_limit: int = 0
    faces_over_total_limit: int = 0

    def frame_counters(self) -> dict:
        return {
            "frames_in": self.frames_in,
            "frames_without_face": self.frames_without_face,
            "frames_multi_face": self.frames_multi_face,
            "frames_invalid": self.frames_invalid,
            "frames_skipped_deadline": self.frames_skipped_deadline,
            "frames_skipped_cancelled": self.frames_skipped_cancelled,
            "faces_detected": self.faces_detected,
            "faces_kept": self.faces_kept,
            "faces_below_size": self.faces_below_size,
            "faces_over_frame_limit": self.faces_over_frame_limit,
            "faces_over_total_limit": self.faces_over_total_limit,
        }


def _legacy_frame_face(frame: FrameInput, detected: list, settings: MatchSettings,
                       legacy_counters: dict) -> None:
    """Apply ``observe_frames``' single-frame rules verbatim to one detected set."""
    if _ambiguous(detected, settings.ambiguity_ratio):
        legacy_counters["frames_multiple_faces"] += 1
        return
    face = _largest(detected)
    side = _box_side(face.box_xywh)
    if side < settings.minimum_face_side:
        legacy_counters["frames_small_face"] += 1
        return
    box = tuple(int(value) for value in face.box_xywh)
    legacy_counters.setdefault("_observations", []).append(FrameObservation(
        timestamp=float(frame.timestamp),
        embedding=tuple(float(value) for value in face.embedding),
        detector_score=float(face.detector_score),
        box_min_side=side,
        box_xywh=box if len(box) == 4 else None,
    ))


def _multiface_frame_faces(frame: FrameInput, frame_index: int, detected: list,
                           settings: MatchSettings, faces: list, counters: dict,
                           max_faces_per_frame: int, max_faces_total: int) -> None:
    """Keep every face above the size floor, bounded per frame and per video."""
    usable = sorted(
        (face for face in detected if _box_side(face.box_xywh) >= settings.minimum_face_side),
        key=lambda face: _box_side(face.box_xywh), reverse=True)
    counters["faces_below_size"] += len(detected) - len(usable)
    if len(usable) > max_faces_per_frame:
        counters["faces_over_frame_limit"] += len(usable) - max_faces_per_frame
        usable = usable[:max_faces_per_frame]
    room = max_faces_total - len(faces)
    if len(usable) > room:
        counters["faces_over_total_limit"] += len(usable) - max(room, 0)
        usable = usable[:max(room, 0)]
    for face_index, face in enumerate(usable):
        box = tuple(int(value) for value in face.box_xywh)
        faces.append(MultiFaceObservation(
            timestamp=float(frame.timestamp),
            frame_index=frame_index,
            face_index=face_index,
            embedding=tuple(float(value) for value in face.embedding),
            detector_score=float(face.detector_score),
            box_min_side=_box_side(face.box_xywh),
            box_xywh=box if len(box) == 4 else None,
        ))
    counters["faces_kept"] += len(usable)


def observe_frames_multiface(
    frames: Iterable[FrameInput], detector: FaceDetector, *,
    settings: MatchSettings | None = None,
    deadline: float | None = None,
    cancel: Callable[[], bool] | None = None,
    max_faces_per_frame: int = MULTIFACE_DEFAULT_MAX_FACES_PER_FRAME,
    max_faces_total: int = MULTIFACE_DEFAULT_MAX_FACES_PER_VIDEO,
) -> MultiFaceScanResult:
    """Keep every usable face of every frame, beside the legacy largest-face view.

    One detector pass feeds both policies, so switching to the all-faces view
    neither re-decodes the video nor doubles detection work. The legacy part
    applies ``observe_frames``' rules verbatim (skip ambiguous frames, keep the
    largest), while the multiface part keeps each frame's faces that pass the
    size floor, bounded by ``max_faces_per_frame`` and ``max_faces_total``.
    ``cancel`` (when given) stops the pass before the next frame; frames it
    dropped are counted separately and are not fed to either policy.
    """
    settings = settings or MatchSettings()
    max_faces_per_frame = max(1, int(max_faces_per_frame))
    max_faces_total = max(1, int(max_faces_total))

    legacy_counters: dict = {"frames_in": 0, "frames_without_face": 0,
                             "frames_multiple_faces": 0, "frames_small_face": 0,
                             "frames_invalid": 0, "frames_skipped_deadline": 0,
                             "_observations": []}
    faces: list[MultiFaceObservation] = []
    counters = {"frames_in": 0, "frames_without_face": 0, "frames_multi_face": 0,
                "frames_invalid": 0, "frames_skipped_deadline": 0, "frames_skipped_cancelled": 0,
                "faces_detected": 0, "faces_kept": 0, "faces_below_size": 0,
                "faces_over_frame_limit": 0, "faces_over_total_limit": 0}

    for frame_index, frame in enumerate(frames):
        if cancel is not None and cancel():
            counters["frames_skipped_cancelled"] += 1
            continue
        if deadline is not None and time.monotonic() >= deadline:
            legacy_counters["frames_skipped_deadline"] += 1
            counters["frames_skipped_deadline"] += 1
            continue
        legacy_counters["frames_in"] += 1
        counters["frames_in"] += 1
        try:
            detected = list(detector.extract(frame.image_bytes))
        except Exception:  # a bad frame must not lose the rest of the video
            legacy_counters["frames_invalid"] += 1
            counters["frames_invalid"] += 1
            continue
        counters["faces_detected"] += len(detected)
        if len(detected) >= 2:
            counters["frames_multi_face"] += 1
        if not detected:
            legacy_counters["frames_without_face"] += 1
            counters["frames_without_face"] += 1
            continue
        _legacy_frame_face(frame, detected, settings, legacy_counters)
        _multiface_frame_faces(frame, frame_index, detected, settings, faces, counters,
                               max_faces_per_frame, max_faces_total)

    legacy = VideoFaceObservations(
        observations=tuple(legacy_counters.pop("_observations")), **legacy_counters)
    return MultiFaceScanResult(
        legacy=legacy,
        faces=tuple(faces),
        **counters,
    )
