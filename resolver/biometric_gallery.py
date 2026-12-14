"""Build a local reference vector from licensed performer profile images.

This module accepts image bytes supplied by a caller after it has verified an
exact performer identity against an approved source record. It does not fetch
images, access PostgreSQL, write files, assign a performer to a video, or log
image data and embeddings.
"""

from __future__ import annotations

import hashlib
import math
import statistics
from dataclasses import dataclass
from typing import Iterable

import numpy as np

from resolver.biometric_faces import (
    BiometricConfigurationError,
    FaceExtractor,
)


ALLOWED_REFERENCE_SOURCES = frozenset({"stashdb", "theporndb"})
MAX_REFERENCE_IMAGES = 256
DEFAULT_SIMILARITY_THRESHOLD = 0.50
DEFAULT_SUPPORT_FRACTION = 0.60
DEFAULT_MINIMUM_COVERAGE = 0.80
MINIMUM_CONSENSUS_REFERENCES = 3


@dataclass(frozen=True)
class ReferenceImage:
    """One provider image and its already-validated source label."""

    source: str
    image_bytes: bytes


@dataclass(frozen=True)
class GalleryReference:
    """An anonymous face embedding derived from one unique source image."""

    image_sha256: str
    sources: tuple[str, ...]
    detector_score: float
    embedding: tuple[float, ...]
    supporting_references: int
    accepted: bool


@dataclass(frozen=True)
class GalleryImageObservation:
    """Processing metadata for one unique image, including images without embeddings."""

    image_sha256: str
    sources: tuple[str, ...]
    face_count: int
    detector_score: float | None
    embedding: tuple[float, ...] | None
    supporting_references: int
    accepted: bool


@dataclass(frozen=True)
class GalleryBuildResult:
    """A per-performer centroid plus per-image evidence and bounded metrics."""

    centroid: tuple[float, ...] | None
    embedding_dimensions: int | None
    references: tuple[GalleryReference, ...]
    image_observations: tuple[GalleryImageObservation, ...]
    model_version: str
    input_images: int
    unique_images: int
    duplicate_images: int
    images_with_one_face: int
    images_without_face: int
    images_with_multiple_faces: int
    invalid_images: int
    accepted_references: int
    excluded_references: int
    consensus_threshold: float
    minimum_support: int
    minimum_coverage: float
    accepted_pair_cosine_median: float | None
    accepted_pair_cosine_minimum: float | None


def _connected_components(indices: list[int], similarities: np.ndarray,
                          threshold: float) -> list[list[int]]:
    """Return similarity components over the supplied reference indexes."""
    remaining = set(indices)
    components: list[list[int]] = []
    while remaining:
        start = remaining.pop()
        stack = [start]
        component = [start]
        while stack:
            current = stack.pop()
            neighbors = [index for index in remaining
                         if similarities[current, index] >= threshold]
            for index in neighbors:
                remaining.remove(index)
                stack.append(index)
                component.append(index)
        components.append(component)
    return components


def build_reference_gallery(  # noqa: C901 - one linear dedupe/consensus pipeline
    images: Iterable[ReferenceImage],
    extractor: FaceExtractor,
    *,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    support_fraction: float = DEFAULT_SUPPORT_FRACTION,
    minimum_coverage: float = DEFAULT_MINIMUM_COVERAGE,
) -> GalleryBuildResult:
    """Return a consensus vector from unique, single-face profile images.

    Images are deduplicated by their SHA-256 digest. Photos without a face or
    with more than one detected face are excluded. Remaining embeddings need
    agreement from a majority of the candidate gallery before they can enter
    the centroid. If a single consensus cluster does not cover the configured
    minimum share, ``centroid`` is ``None`` and no identity vector is emitted.
    """
    if not 0.0 <= similarity_threshold <= 1.0:
        raise ValueError("similarity_threshold must be between 0 and 1")
    if not 0.0 < support_fraction <= 1.0:
        raise ValueError("support_fraction must be above 0 and at most 1")
    if not 0.0 < minimum_coverage <= 1.0:
        raise ValueError("minimum_coverage must be above 0 and at most 1")

    unique: dict[str, dict] = {}
    input_images = duplicate_images = 0
    images_without_face = images_with_multiple_faces = invalid_images = 0

    for image in images:
        input_images += 1
        if input_images > MAX_REFERENCE_IMAGES:
            raise ValueError("reference image batch exceeds the configured limit")
        source = str(image.source or "").strip().casefold()
        if source not in ALLOWED_REFERENCE_SOURCES:
            raise ValueError("reference image source is not allowed")
        if not isinstance(image.image_bytes, bytes):
            raise ValueError("reference image payload must be bytes")

        digest = hashlib.sha256(image.image_bytes).hexdigest()
        existing = unique.get(digest)
        if existing is not None:
            duplicate_images += 1
            existing["sources"].add(source)
            continue

        entry = {"sources": {source}, "embedding": None, "score": None, "face_count": 0}
        unique[digest] = entry
        try:
            faces = extractor.extract(image.image_bytes)
        except BiometricConfigurationError:
            invalid_images += 1
            continue
        if not faces:
            images_without_face += 1
            continue
        entry["face_count"] = len(faces)
        if len(faces) != 1:
            images_with_multiple_faces += 1
            continue

        face = faces[0]
        vector = np.asarray(face.embedding, dtype=np.float32).reshape(-1)
        if (vector.size == 0 or not np.isfinite(vector).all()
                or not math.isfinite(float(np.linalg.norm(vector)))
                or float(np.linalg.norm(vector)) <= 0):
            invalid_images += 1
            continue
        normalized = vector / np.linalg.norm(vector)
        entry["embedding"] = tuple(float(value) for value in normalized)
        entry["score"] = float(face.detector_score)

    extracted = [(digest, entry) for digest, entry in unique.items()
                 if entry["embedding"] is not None]
    dimensions = {len(entry["embedding"]) for _, entry in extracted}
    if len(dimensions) > 1:
        raise ValueError("face model returned inconsistent embedding dimensions")

    consensus_indexes: set[int] = set()
    support_counts: list[int] = []
    accepted_pair_values: list[float] = []
    centroid: tuple[float, ...] | None = None
    minimum_support = 0
    if extracted:
        matrix = np.asarray([entry["embedding"] for _, entry in extracted], dtype=np.float32)
        similarities = matrix @ matrix.T
        count = len(extracted)
        minimum_support = max(2, math.ceil(support_fraction * max(0, count - 1)))
        support_counts = [max(0, int(np.count_nonzero(similarities[index] >= similarity_threshold) - 1))
                          for index in range(count)]
        supported = [index for index, support in enumerate(support_counts)
                     if support >= minimum_support]

        # A dense but separate cluster is still an identity conflict. Keep only
        # one dominant component, and abstain unless it covers most inputs.
        components = _connected_components(supported, similarities, similarity_threshold)
        components.sort(key=len, reverse=True)
        if components:
            dominant = components[0]
            coverage = len(dominant) / max(1, count)
            has_unique_dominant = len(components) == 1 or len(dominant) > len(components[1])
            if (len(dominant) >= MINIMUM_CONSENSUS_REFERENCES
                    and coverage >= minimum_coverage and has_unique_dominant):
                consensus_indexes = set(dominant)
                core = matrix[dominant]
                center = core.mean(axis=0)
                norm = float(np.linalg.norm(center))
                if math.isfinite(norm) and norm > 0:
                    centroid = tuple(float(value) for value in center / norm)
                else:
                    consensus_indexes.clear()
                if centroid is not None:
                    accepted_pair_values = [float(similarities[left, right])
                                            for position, left in enumerate(dominant)
                                            for right in dominant[position + 1:]]

    references = []
    image_observations = []
    extracted_positions = {digest: index for index, (digest, _entry) in enumerate(extracted)}
    for index, (digest, entry) in enumerate(extracted):
        references.append(GalleryReference(
            image_sha256=digest,
            sources=tuple(sorted(entry["sources"])),
            detector_score=entry["score"],
            embedding=entry["embedding"],
            supporting_references=support_counts[index] if support_counts else 0,
            accepted=index in consensus_indexes,
        ))
    for digest, entry in unique.items():
        index = extracted_positions.get(digest)
        image_observations.append(GalleryImageObservation(
            image_sha256=digest,
            sources=tuple(sorted(entry["sources"])),
            face_count=int(entry["face_count"]),
            detector_score=entry["score"],
            embedding=entry["embedding"],
            supporting_references=(support_counts[index] if index is not None and support_counts else 0),
            accepted=index in consensus_indexes if index is not None else False,
        ))

    accepted_count = len(consensus_indexes)
    return GalleryBuildResult(
        centroid=centroid,
        embedding_dimensions=next(iter(dimensions)) if dimensions else None,
        references=tuple(references),
        image_observations=tuple(image_observations),
        model_version=str(getattr(extractor, "model_version", "")),
        input_images=input_images,
        unique_images=len(unique),
        duplicate_images=duplicate_images,
        images_with_one_face=sum(1 for entry in unique.values() if entry["face_count"] == 1),
        images_without_face=images_without_face,
        images_with_multiple_faces=images_with_multiple_faces,
        invalid_images=invalid_images,
        accepted_references=accepted_count,
        excluded_references=len(extracted) - accepted_count,
        consensus_threshold=similarity_threshold,
        minimum_support=minimum_support,
        minimum_coverage=minimum_coverage,
        accepted_pair_cosine_median=(statistics.median(accepted_pair_values)
                                     if accepted_pair_values else None),
        accepted_pair_cosine_minimum=(min(accepted_pair_values)
                                     if accepted_pair_values else None),
    )
