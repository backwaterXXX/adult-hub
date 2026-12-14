"""Consensus-gallery tests for SFace reference vector construction."""

from __future__ import annotations

import hashlib
import math
import unittest

from resolver.biometric_faces import BiometricConfigurationError
from resolver.biometric_gallery import (
    MAX_REFERENCE_IMAGES,
    ReferenceImage,
    build_reference_gallery,
)


class FakeExtractor:
    """Offline stand-in for ``FaceExtractor`` keyed by payload text."""

    def __init__(self, faces=None, invalid=(), model_version: str = "test-model-v1"):
        self.model_version = model_version
        self._faces = faces or {}
        self._invalid = set(invalid)

    def extract(self, image_bytes: bytes):
        label = image_bytes.decode("ascii")
        if label in self._invalid:
            raise BiometricConfigurationError("Input is not a supported image")
        return self._faces.get(label, ())


def _unit(angle_degrees: float, dimensions: int = 4):
    radians = math.radians(angle_degrees)
    return tuple([math.cos(radians), math.sin(radians)] + [0.0] * (dimensions - 2))


class _Face:
    def __init__(self, embedding, detector_score: float = 0.9):
        self.embedding = embedding
        self.detector_score = detector_score


def _one_face(angle_degrees: float) -> tuple:
    return (_Face(_unit(angle_degrees)),)


def _images(labels_sources) -> list[ReferenceImage]:
    return [ReferenceImage(source=source, image_bytes=label.encode("ascii"))
            for label, source in labels_sources]


class ReferenceGalleryDeduplicationTests(unittest.TestCase):
    def test_identical_payloads_from_both_sources_stay_one_reference(self):
        extractor = FakeExtractor({"same-photo": _one_face(0.0)})
        result = build_reference_gallery(
            _images([("same-photo", "stashdb"), ("same-photo", "theporndb")]), extractor)

        self.assertEqual(result.input_images, 2)
        self.assertEqual(result.unique_images, 1)
        self.assertEqual(result.duplicate_images, 1)
        self.assertEqual(result.references[0].sources, ("stashdb", "theporndb"))
        self.assertEqual(len(result.image_observations), 1)

    def test_single_face_requirement_excludes_empty_and_crowded_photos(self):
        extractor = FakeExtractor(
            {
                "portrait": _one_face(0.0),
                "no-face": (),
                "crowd": (_Face(_unit(0.0)), _Face(_unit(10.0))),
            },
            invalid={"broken"},
        )
        result = build_reference_gallery(
            _images([
                ("portrait", "stashdb"),
                ("no-face", "stashdb"),
                ("crowd", "stashdb"),
                ("broken", "stashdb"),
            ]),
            extractor,
        )

        self.assertEqual(result.images_with_one_face, 1)
        self.assertEqual(result.images_without_face, 1)
        self.assertEqual(result.images_with_multiple_faces, 1)
        self.assertEqual(result.invalid_images, 1)
        self.assertEqual([item.face_count for item in result.image_observations],
                         [1, 0, 2, 0])

    def test_rejects_payloads_that_are_not_bytes(self):
        with self.assertRaises(ValueError):
            build_reference_gallery(
                [ReferenceImage(source="stashdb", image_bytes="not-bytes")], FakeExtractor())

    def test_rejects_sources_outside_the_approved_set(self):
        with self.assertRaises(ValueError):
            build_reference_gallery(
                [ReferenceImage(source="fansdb", image_bytes=b"x")], FakeExtractor())

    def test_bounds_the_reference_batch(self):
        oversized = [ReferenceImage(source="stashdb", image_bytes=f"img-{index}".encode("ascii"))
                     for index in range(MAX_REFERENCE_IMAGES + 1)]
        with self.assertRaises(ValueError):
            build_reference_gallery(oversized, FakeExtractor())

    def test_inconsistent_embedding_dimensions_are_rejected(self):
        extractor = FakeExtractor({
            "four": (_Face(_unit(0.0, 4)),),
            "eight": (_Face(_unit(0.0, 8)),),
        })
        with self.assertRaises(ValueError):
            build_reference_gallery(_images([("four", "stashdb"), ("eight", "stashdb")]), extractor)


class ReferenceGalleryConsensusTests(unittest.TestCase):
    def _consistent_profile(self, angles):
        labels = [f"photo-{index}" for index in range(len(angles))]
        extractor = FakeExtractor({label: _one_face(angle)
                                   for label, angle in zip(labels, angles)})
        return build_reference_gallery(
            _images([(label, "stashdb") for label in labels]), extractor)

    def test_agrees_on_a_centroid_and_drops_the_outlier(self):
        result = self._consistent_profile([0.0, 5.0, 10.0, 15.0, 90.0])

        self.assertIsNotNone(result.centroid)
        self.assertEqual(result.accepted_references, 4)
        self.assertEqual(result.excluded_references, 1)
        self.assertEqual(result.embedding_dimensions, 4)
        self.assertEqual(result.model_version, "test-model-v1")
        self.assertEqual(len(result.centroid), 4)
        self.assertAlmostEqual(math.hypot(result.centroid[0], result.centroid[1]), 1.0)
        self.assertGreater(result.accepted_pair_cosine_median, 0.95)
        self.assertFalse(result.references[-1].accepted)
        self.assertTrue(all(reference.accepted for reference in result.references[:4]))

    def test_abstains_when_the_agreement_covers_too_little_of_the_gallery(self):
        extractor = FakeExtractor({
            "photo-0": _one_face(0.0),
            "photo-1": _one_face(4.0),
            "photo-2": _one_face(8.0),
            "photo-3": _one_face(12.0),
            "photo-4": _one_face(90.0),
        })
        result = build_reference_gallery(
            _images([(f"photo-{index}", "stashdb") for index in range(5)]),
            extractor,
            minimum_coverage=0.95,
        )

        self.assertIsNone(result.centroid)
        self.assertEqual(result.accepted_references, 0)
        self.assertEqual(result.excluded_references, 5)
        self.assertIsNone(result.accepted_pair_cosine_median)

    def test_small_gallery_cannot_muster_enough_support(self):
        result = self._consistent_profile([0.0, 3.0, 90.0])

        self.assertIsNone(result.centroid)
        self.assertEqual(result.accepted_references, 0)
        self.assertEqual(result.minimum_support, 2)

    def test_two_equally_large_identities_abstain(self):
        labels = [f"a-{index}" for index in range(4)] + [f"b-{index}" for index in range(4)]
        angles = [0.0, 2.0, 4.0, 6.0, 90.0, 92.0, 94.0, 96.0]
        extractor = FakeExtractor({label: _one_face(angle)
                                   for label, angle in zip(labels, angles)})
        result = build_reference_gallery(
            _images([(label, "stashdb") for label in labels]),
            extractor,
            support_fraction=0.1,
            minimum_coverage=0.4,
        )

        self.assertIsNone(result.centroid)
        self.assertEqual(result.accepted_references, 0)

    def test_conflicting_clusters_are_never_merged_into_one_vector(self):
        labels = [f"a-{index}" for index in range(4)] + [f"b-{index}" for index in range(4)]
        angles = [0.0, 2.0, 4.0, 6.0, 90.0, 92.0, 94.0, 96.0]
        extractor = FakeExtractor({label: _one_face(angle)
                                   for label, angle in zip(labels, angles)})
        result = build_reference_gallery(
            _images([(label, "stashdb") for label in labels]), extractor)

        self.assertIsNone(result.centroid)
        self.assertEqual(len(result.image_observations), 8)

    def test_centroid_is_a_normalized_mean_of_the_accepted_references(self):
        result = self._consistent_profile([0.0, 6.0, 12.0, 18.0])

        self.assertIsNotNone(result.centroid)
        self.assertEqual(result.accepted_references, 4)
        expected_angle = math.radians((0.0 + 6.0 + 12.0 + 18.0) / 4)
        self.assertAlmostEqual(result.centroid[0], math.cos(expected_angle), places=5)
        self.assertAlmostEqual(result.centroid[1], math.sin(expected_angle), places=5)

    def test_reference_digests_identify_the_accepted_images(self):
        result = self._consistent_profile([0.0, 6.0, 12.0, 18.0])

        digests = {reference.image_sha256 for reference in result.references}
        self.assertEqual(digests, {
            hashlib.sha256(f"photo-{index}".encode("ascii")).hexdigest() for index in range(4)
        })

    def test_gallery_parameters_are_validated(self):
        extractor = FakeExtractor()
        with self.assertRaises(ValueError):
            build_reference_gallery([], extractor, similarity_threshold=1.5)
        with self.assertRaises(ValueError):
            build_reference_gallery([], extractor, support_fraction=0.0)
        with self.assertRaises(ValueError):
            build_reference_gallery([], extractor, minimum_coverage=0.0)

    def test_empty_batch_returns_no_vector(self):
        result = build_reference_gallery([], FakeExtractor())

        self.assertIsNone(result.centroid)
        self.assertIsNone(result.embedding_dimensions)
        self.assertEqual(result.unique_images, 0)
        self.assertEqual(result.accepted_references, 0)
