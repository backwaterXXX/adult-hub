"""Opt-in local face detection and embedding extraction for the Stage 2 pilot.

This module deliberately does not identify people, write to PostgreSQL, fetch
media, or log image/embedding data. It is not started by the resolver
supervisor. The caller must explicitly enable it and provide locally pinned
YuNet/SFace model files with their expected SHA-256 digests.
"""

from __future__ import annotations

import hashlib
from io import BytesIO
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps


MAX_IMAGE_BYTES = 16 * 1024 * 1024
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 20_000_000
MAX_FACES_PER_IMAGE = 16
MAX_MODEL_BYTES = 64 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class BiometricError(RuntimeError):
    """Base error with no image, path, or embedding details."""


class BiometricDisabled(BiometricError):
    pass


class BiometricConfigurationError(BiometricError):
    pass


class BiometricRuntimeUnavailable(BiometricError):
    pass


@dataclass(frozen=True)
class FaceEmbedding:
    """An anonymous face observation; it has no performer identity attached."""

    box_xywh: tuple[int, int, int, int]
    detector_score: float
    embedding: tuple[float, ...]


def _enabled() -> bool:
    return os.getenv("ADULT_HUB_BIOMETRIC_ENABLED", "false").strip().lower() == "true"


def _model_file(path_name: str, digest_name: str) -> Path:
    raw_path = os.getenv(path_name, "").strip()
    expected_digest = os.getenv(digest_name, "").strip().lower()
    if not raw_path or not _SHA256_RE.fullmatch(expected_digest):
        raise BiometricConfigurationError("Pinned local model path and SHA-256 are required")

    path = Path(raw_path)
    try:
        if not path.is_file() or path.stat().st_size > MAX_MODEL_BYTES:
            raise BiometricConfigurationError("Pinned local model file is unavailable")
        digest = hashlib.sha256()
        with path.open("rb") as model_file:
            for block in iter(lambda: model_file.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise BiometricConfigurationError("Pinned local model file is unavailable") from exc
    if digest.hexdigest() != expected_digest:
        raise BiometricConfigurationError("Local model SHA-256 does not match the configured pin")
    return path


class FaceExtractor:
    """Detect faces and return normalized SFace embeddings from image bytes.

    Construction and every extraction call require the explicit opt-in flag.
    OpenCV is imported lazily so the resolver can import this module without
    the optional CV runtime installed.
    """

    def __init__(self) -> None:
        if not _enabled():
            raise BiometricDisabled("Biometric processing is disabled")

        detector_path = _model_file("FACE_DETECTOR_MODEL", "FACE_DETECTOR_SHA256")
        recognizer_path = _model_file("FACE_RECOGNIZER_MODEL", "FACE_RECOGNIZER_SHA256")
        try:
            import cv2
        except ImportError as exc:
            raise BiometricRuntimeUnavailable("Optional OpenCV runtime is not installed") from exc

        try:
            self._cv2 = cv2
            detector_sha = os.getenv("FACE_DETECTOR_SHA256", "").strip().lower()
            recognizer_sha = os.getenv("FACE_RECOGNIZER_SHA256", "").strip().lower()
            self.model_version = (
                f"yunet-sha256:{detector_sha};sface-sha256:{recognizer_sha};"
                f"opencv:{cv2.__version__};pipeline:v1"
            )
            self._detector = cv2.FaceDetectorYN.create(
                str(detector_path), "", (320, 320), 0.8, 0.3, 5000,
            )
            self._recognizer = cv2.FaceRecognizerSF.create(str(recognizer_path), "")
        except Exception as exc:
            raise BiometricRuntimeUnavailable("Pinned face models could not be loaded") from exc

    def extract(self, image_bytes: bytes) -> tuple[FaceEmbedding, ...]:
        """Return at most 16 anonymous embeddings; never persist or log them."""
        if not _enabled():
            raise BiometricDisabled("Biometric processing is disabled")
        if not isinstance(image_bytes, bytes) or not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            raise BiometricConfigurationError("Image bytes are empty or exceed the configured limit")

        try:
            with Image.open(BytesIO(image_bytes)) as source:
                # The detector must be told the size of the pixels it will see, so
                # measure the image after the EXIF rotation: a portrait photo with
                # a landscape sensor orientation swaps width and height here, and a
                # stale input size makes YuNet reject the frame.
                upright = ImageOps.exif_transpose(source)
                width, height = upright.size
                if (width < 1 or height < 1 or max(width, height) > MAX_IMAGE_SIDE
                        or width * height > MAX_IMAGE_PIXELS):
                    raise BiometricConfigurationError("Image dimensions exceed the configured limit")
                rgb = np.asarray(upright.convert("RGB"), dtype=np.uint8)
        except BiometricConfigurationError:
            raise
        except (Image.DecompressionBombError, OSError, ValueError) as exc:
            raise BiometricConfigurationError("Input is not a supported image") from exc
        frame = np.ascontiguousarray(rgb[:, :, ::-1])

        try:
            self._detector.setInputSize((frame.shape[1], frame.shape[0]))
            _status, detections = self._detector.detect(frame)
        except self._cv2.error as exc:
            raise BiometricConfigurationError("Input is not a supported image") from exc
        if detections is None or len(detections) == 0:
            return ()

        # Rank by detector score before embedding to bound CPU spent per image.
        candidates = sorted(detections, key=lambda row: float(row[14]), reverse=True)
        observations: list[FaceEmbedding] = []
        for detection in candidates[:MAX_FACES_PER_IMAGE]:
            aligned = self._recognizer.alignCrop(frame, detection)
            raw_embedding: Any = self._recognizer.feature(aligned)
            vector = np.asarray(raw_embedding, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vector))
            if vector.size == 0 or not np.isfinite(vector).all() or not math.isfinite(norm) or norm <= 0:
                continue

            x, y, box_width, box_height = (int(round(float(value))) for value in detection[:4])
            observations.append(FaceEmbedding(
                box_xywh=(x, y, box_width, box_height),
                detector_score=float(detection[14]),
                embedding=tuple(float(value) for value in vector / norm),
            ))
        return tuple(observations)
