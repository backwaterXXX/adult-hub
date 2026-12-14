"""Bounded, local throughput smoke benchmark for registered performer artwork.

This measures detection and embedding extraction only. It does not evaluate
scene-cast accuracy, print performer names, save embeddings, or write to a DB.
The supplied SQLite file is opened read-only and images are read only from the
registered local performer-artwork tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import resource
import sqlite3
import statistics
import time
from pathlib import Path

from resolver.biometric_faces import FaceExtractor


MAX_PROFILE_IMAGES = 2_000


def _slug(name: str) -> str:
    cleaned = []
    for character in str(name or "").strip().casefold():
        if character.isalnum():
            cleaned.append(character)
        elif character in " -_.":
            cleaned.append("-")
    base = "-".join(part for part in "".join(cleaned).split("-") if part)[:80] or "performer"
    digest = hashlib.sha256(str(name or "").strip().casefold().encode("utf-8")).hexdigest()[:10]
    return f"{base}-{digest}.jpg"


def _registered_images(database: Path, media_root: Path) -> list[Path]:
    database_uri = f"file:{database.resolve()}?mode=ro"
    with sqlite3.connect(database_uri, uri=True) as connection:
        rows = connection.execute(
            "SELECT DISTINCT name FROM performer_photos WHERE name IS NOT NULL AND trim(name) <> '' ORDER BY name"
        ).fetchall()

    root = media_root.resolve(strict=True)
    image_root = root / "performers"
    paths = []
    for (name,) in rows:
        candidate = image_root / _slug(str(name))
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved = candidate.resolve(strict=True)
            if resolved.is_relative_to(root):
                paths.append(resolved)
        except OSError:
            continue
    if len(paths) > MAX_PROFILE_IMAGES:
        raise ValueError(f"mapped profile set exceeds the {MAX_PROFILE_IMAGES} image limit")
    return paths


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    index = max(0, math.ceil(len(values) * percentile) - 1)
    return round(sorted(values)[index], 6)


def benchmark(database: Path, media_root: Path) -> dict:
    paths = _registered_images(database, media_root)
    try:
        os.nice(10)
    except OSError:
        pass

    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    image_seconds: list[float] = []
    detected_images = no_face_images = multi_face_images = embedding_count = bytes_read = 0
    embedding_dimensions: set[int] = set()
    failures: dict[str, int] = {}
    started_all = time.perf_counter()

    for path in paths:
        started = time.perf_counter()
        try:
            payload = path.read_bytes()
            bytes_read += len(payload)
            faces = extractor.extract(payload)
            del payload
            if faces:
                detected_images += 1
                multi_face_images += int(len(faces) > 1)
                embedding_count += len(faces)
                embedding_dimensions.update(len(face.embedding) for face in faces)
            else:
                no_face_images += 1
            del faces
        except Exception as exc:
            failures[type(exc).__name__] = failures.get(type(exc).__name__, 0) + 1
        image_seconds.append(time.perf_counter() - started)

    total_seconds = time.perf_counter() - started_all
    peak_rss_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    return {
        "mapped_profile_images": len(paths),
        "images_with_detected_faces": detected_images,
        "images_without_detected_faces": no_face_images,
        "images_with_multiple_faces": multi_face_images,
        "embeddings_extracted": embedding_count,
        "embedding_dimensions": sorted(embedding_dimensions),
        "failures_by_exception_type": failures,
        "input_bytes_read": bytes_read,
        "total_seconds": round(total_seconds, 3),
        "images_per_hour": round(len(paths) * 3600 / total_seconds, 1) if total_seconds else None,
        "embeddings_per_second": round(embedding_count / total_seconds, 2)
        if total_seconds
        else None,
        "mean_seconds_per_image": round(statistics.fmean(image_seconds), 6)
        if image_seconds
        else None,
        "p50_seconds_per_image": _percentile(image_seconds, 0.50),
        "p95_seconds_per_image": _percentile(image_seconds, 0.95),
        "peak_rss_mib": round(peak_rss_bytes / (1024 * 1024), 1),
        "model_sha256": {
            "detector": os.environ.get("FACE_DETECTOR_SHA256", ""),
            "recognizer": os.environ.get("FACE_RECOGNIZER_SHA256", ""),
        },
        "scope": "profile-image extraction throughput only; no scene-cast accuracy",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--media-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = benchmark(args.database, args.media_root)
    except Exception as exc:
        print(json.dumps({"ok": False, "error_type": type(exc).__name__}, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
