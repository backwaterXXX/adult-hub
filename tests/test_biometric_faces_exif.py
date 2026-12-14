"""Input-size handling in ``FaceExtractor.extract``; no models and no network."""

from __future__ import annotations

from io import BytesIO
import os
import unittest
from unittest import mock

from PIL import Image

from resolver.biometric_faces import (
    BiometricConfigurationError,
    FaceExtractor,
)


class _FakeCv2Error(Exception):
    """Stand-in for ``cv2.error``, which the fake runtime exposes as ``.error``."""


class _FakeCv2Module:
    error = _FakeCv2Error


class _RecordingDetector:
    """Capture the size handed to YuNet and the frame it would receive."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.sizes: list[tuple[int, int]] = []
        self.frames: list[tuple[int, ...]] = []

    def setInputSize(self, size):
        self.sizes.append((int(size[0]), int(size[1])))

    def detect(self, frame):
        self.frames.append(tuple(frame.shape))
        if self.fail:
            raise _FakeCv2Error(
                "Size does not match. Call setInputSize(size) if input size does not match "
                "the preset size"
            )
        return 1, None


class _UnusedRecognizer:
    def alignCrop(self, frame, detection):
        raise AssertionError("no detection should be embedded in these tests")


def _extractor(detector) -> FaceExtractor:
    """Build an extractor around fakes; the real models are never loaded."""
    extractor = object.__new__(FaceExtractor)
    extractor._cv2 = _FakeCv2Module
    extractor._detector = detector
    extractor._recognizer = _UnusedRecognizer()
    extractor.model_version = "test-model-v1"
    return extractor


def _jpeg(width: int, height: int, orientation: int | None = None) -> bytes:
    image = Image.new("RGB", (width, height), (120, 90, 60))
    payload = BytesIO()
    if orientation is None:
        image.save(payload, format="JPEG", quality=90)
    else:
        exif = Image.Exif()
        exif[274] = orientation
        image.save(payload, format="JPEG", quality=90, exif=exif.tobytes())
    return payload.getvalue()


class ExtractInputSizeTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ADULT_HUB_BIOMETRIC_ENABLED": "true"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_detector_receives_the_upright_image_size(self):
        detector = _RecordingDetector()
        extractor = _extractor(detector)

        self.assertEqual(extractor.extract(_jpeg(120, 80, orientation=6)), ())

        # Orientation 6 rotates by 90 degrees, so a 120x80 sensor frame is an
        # 80x120 upright picture and the detector must be told the upright size.
        self.assertEqual(detector.sizes, [(80, 120)])
        self.assertEqual(detector.frames[0][:2], (120, 80))

    def test_unrotated_image_keeps_the_source_size(self):
        detector = _RecordingDetector()
        extractor = _extractor(detector)

        extractor.extract(_jpeg(120, 80))

        self.assertEqual(detector.sizes, [(120, 80)])

    def test_detector_rejection_becomes_an_invalid_image(self):
        extractor = _extractor(_RecordingDetector(fail=True))

        with self.assertRaises(BiometricConfigurationError):
            extractor.extract(_jpeg(120, 80))

    def test_rejected_frame_is_reported_without_image_details(self):
        extractor = _extractor(_RecordingDetector(fail=True))

        with self.assertRaises(BiometricConfigurationError) as caught:
            extractor.extract(_jpeg(64, 64))

        self.assertNotIn("64", str(caught.exception))


class FramesReachTheDetectorTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"ADULT_HUB_BIOMETRIC_ENABLED": "true"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_frame_is_bgr_and_contiguous(self):
        detector = _RecordingDetector()
        extractor = _extractor(detector)

        extractor.extract(_jpeg(32, 24))

        self.assertEqual(detector.frames, [(24, 32, 3)])


if __name__ == "__main__":
    unittest.main()
