#!/usr/bin/env python3
"""Offline triage of poster artwork for a future face-detection SHADOW pilot.

Usage:
    python3 tools/preview_artwork_face_quality.py \
        --manifest /tmp/pilot-manifest.jsonl --base-dir /media/adult
    python3 tools/preview_artwork_face_quality.py \
        --manifest /tmp/pilot-manifest.jsonl --base-dir /media/adult \
        --mode validate-only --max-detections 500

This is a standalone analysis tool: it is not wired into the sync service or
the resolver, reads no database, downloads nothing, and must never be pointed
at real catalog media. The caller exports a JSONL manifest of its own choosing.

Manifest contract - one JSON object per line::

    {
      "video_key": "<opaque film identifier>",
      "file_path": "relative/path.jpg",
      "artwork_source": "telegram_preview",
      "artwork_sha256": "<64 hex chars or null>",
      "artwork_width": 1280,
      "artwork_height": 720,
      "has_cast": false,
      "has_video_face_decision": false
    }

``artwork_source``/``artwork_sha256``/``artwork_width``/``artwork_height`` are
the 8A provenance columns of ``synced_files``. Only the exact label
``telegram_preview`` is a confirmed message preview; ``unknown``,
``generated_frame``, ``scene_poster`` and every other source are excluded even
when the provider is Telegram. The historical audit value ``telegram_proxy``
was inferred from URL shape and does not prove origin, so it is rejected in
its own counter. ``has_cast`` and ``has_video_face_decision`` are explicit
booleans: a missing flag or a non-boolean is NOT a confirmation of absence.

Selection: the provenance gate is evaluated before field-shape validation, so a
record whose origin is not a confirmed preview lands on its source rejection
regardless of how malformed its measurement fields are (historical unmeasured
rows are a provenance gap, not a manifest defect); ``invalid_record`` therefore
only ever means a malformed *candidate* (non-object row, or a confirmed preview
with unusable keys, path or declared measurements). Only confirmed
``telegram_preview`` records whose both flags are exactly ``false`` qualify.
Paths must stay inside ``--base-dir`` (no absolute
paths, no ``..``, no symlinks). Selection reads each qualifying record once to
check path safety, size and pixel limits, decodability, declared dimensions and
SHA-256, then releases the buffer immediately; no image bytes are retained
between stages or written to disk. In detection mode the selected images within
the cap are re-opened one at a time immediately before detection, with path
safety, the size limit and the SHA-256 checked again against the selection
digest; the detector therefore sees the same verified bytes. The cost is one
additional read of each analyzed image, which bounds image memory to a single
file at a time (metadata still grows with the manifest, and validate-only
performs no second read). A file replaced, removed, resized or corrupted
between selection and detection is reported as a detection error instead of
being analyzed. Resolution buckets use the longer side of the image: ``<480``,
``480-959`` and ``>=960`` px, matching the audit's own layers (for example
640x360 lies in 480-959 and 180x320 in <480, the layer the audit found largely
unusable); the longer side is therefore an explicit, audit-aligned choice.
Candidates are sorted ``>=960`` first, then ``480-959``, each group by
``(video_key, file_path)``, so the ``--max-detections`` cut is deterministic;
negative values are rejected and zero performs no detector calls. Verified
SHA-256 values are deduplicated: one detector call per distinct image; records,
films and images are counted separately, and a useful image that several films
share is reported as shared instead of credited to each film.

Face criteria replicate the audit, reusing the shipped helpers in
``common.video_face_observations``: a face side is the smaller detector-box
edge (``_box_side``), ``minimum_face_side`` is 64 px, and an image is ambiguous
when its second-largest face reaches ``0.9`` of the largest (``_ambiguous``).
Verified images whose bytes match the deterministic placeholder poster
(``common.artwork_placeholder.looks_like_placeholder``) are excluded as
``placeholder_image``: a placeholder carries no real artwork, and the label
alone (a pre-0054 or mislabeled row) is not trusted for that gate. Detection
uses the local YuNet adapter only (no SFace, no embeddings, no network, no
database, no cache, no galleries). ``--mode validate-only`` runs every rule
except the detector itself; detection mode fails with a clear error when
OpenCV or the pinned model is unavailable - a missing model never means zero
faces. Every run reports ``timing`` (milliseconds): wall and CPU cost of the
selection pass, per-detector-call totals with mean/p50/p95, and the whole-run
cost, mirroring the audit's cost columns so a pilot can be priced before it
runs. Timing is the only non-deterministic field of the report; all other
fields are stable across runs for identical inputs. The only output is an
aggregate JSON document on stdout: no identifiers, hashes, filenames, images
or personal data. ``rejection_diagnostics`` explains why records were dropped:
per-source-label counts (a closed set, so an unexpected value only ever appears
as ``other_label``), flag rejections of confirmed previews, malformed
candidates, the historical-proxy counter, and the verified previews held back
below the 480 px floor.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

CONFIRMED_PREVIEW_SOURCE = "telegram_preview"
HISTORICAL_PROXY_SOURCE = "telegram_proxy"
RESOLUTION_FLOOR_PX = 480
HIGH_RESOLUTION_PX = 960
MAX_FILE_BYTES_DEFAULT = 8 * 1024 * 1024
MAX_PIXELS_DEFAULT = 20_000_000
MAX_SIDE_DEFAULT = 8192
MAX_DETECTIONS_DEFAULT = 2000
MIN_FACE_SIDE_PX = 64
AMBIGUITY_RATIO = 0.9
YUNET_INPUT = (320, 320)
YUNET_SCORE_THRESHOLD = 0.8
YUNET_NMS_THRESHOLD = 0.3
YUNET_TOP_K = 5000
MAX_MODEL_BYTES = 64 * 1024 * 1024

# Every stage a record can be rejected at. Non-object rows fail as
# ``invalid_record`` before anything else; objects run the provenance gate
# first (source, then flags) and only then field-shape validation, so a record
# with unconfirmed origin is never misattributed to a manifest defect. The
# counters stay mutually exclusive: a record is counted once, at its first
# failure.
REJECTION_STAGES = (
    "invalid_record",
    "source_historical_proxy",
    "source_not_confirmed_preview",
    "cast_flag_unconfirmed",
    "video_decision_flag_unconfirmed",
    "unsafe_path",
    "file_missing",
    "file_too_large",
    "undecodable_image",
    "side_too_large",
    "pixel_limit_exceeded",
    "sha_not_declared",
    "sha_mismatch",
    "dimensions_mismatch",
    "placeholder_image",
)

# The known artwork_source values (sync.artwork_metadata) plus the historical
# audit label. Any other string is reported as ``other_label`` and a
# non-string as ``missing_or_invalid_label``, so a raw value never reaches the
# aggregate output.
KNOWN_SOURCE_LABELS = ("unknown", "generated_frame", "scene_poster")
SOURCE_DIAGNOSTIC_LABELS = KNOWN_SOURCE_LABELS + (
    "other_label", "missing_or_invalid_label")


@dataclass(frozen=True)
class Candidate:
    """One verified, qualifying poster image ready for (or held back from) analysis."""

    video_key: str
    file_path: str
    sha256: str
    width: int
    height: int
    long_side: int
    bucket: str

    @property
    def high_priority(self) -> bool:
        return self.bucket == "ge_960"


def _bucket_for(long_side: int) -> str:
    if long_side >= HIGH_RESOLUTION_PX:
        return "ge_960"
    if long_side >= RESOLUTION_FLOOR_PX:
        return "480_959"
    return "lt_480"


def _is_hex_sha(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(char in "0123456789abcdefABCDEF" for char in value))


def _positive_int(value) -> bool:
    return type(value) is int and value > 0


def safe_candidate_path(base_dir: Path, file_path: str) -> Path | None:
    """Resolve a manifest path inside the base directory without following links."""
    relative = Path(file_path)
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or "\x00" in file_path):
        return None
    cursor = base_dir
    for part in relative.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            return None
    try:
        resolved = cursor.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(base_dir):
        return None
    return cursor


def _valid_shape(record) -> bool:
    """True when the record carries well-typed keys, path and provenance fields."""
    if not isinstance(record, dict):
        return False
    video_key = record.get("video_key")
    file_path = record.get("file_path")
    declared_sha = record.get("artwork_sha256")
    return all((
        isinstance(video_key, str) and 0 < len(video_key) <= 512,
        isinstance(file_path, str) and 0 < len(file_path) <= 4096,
        declared_sha is None or _is_hex_sha(declared_sha),
        _positive_int(record.get("artwork_width")),
        _positive_int(record.get("artwork_height")),
    ))


def _source_class(record) -> str:
    """Diagnostic class of the declared source value; never echoes a raw value."""
    source = record.get("artwork_source")
    if source == CONFIRMED_PREVIEW_SOURCE:
        return CONFIRMED_PREVIEW_SOURCE
    if source == HISTORICAL_PROXY_SOURCE:
        return HISTORICAL_PROXY_SOURCE
    if isinstance(source, str):
        return source if source in KNOWN_SOURCE_LABELS else "other_label"
    return "missing_or_invalid_label"


def _provenance_gate(record):
    """Return the rejection stage for unconfirmed provenance, else None."""
    source = record.get("artwork_source")
    if source == HISTORICAL_PROXY_SOURCE:
        return "source_historical_proxy"
    if source != CONFIRMED_PREVIEW_SOURCE:
        return "source_not_confirmed_preview"
    if record.get("has_cast") is not False:
        return "cast_flag_unconfirmed"
    if record.get("has_video_face_decision") is not False:
        return "video_decision_flag_unconfirmed"
    return None


def _read_verified_bytes(base_dir: Path, file_path: str, max_file_bytes: int):
    """Return ``(stage, None)`` or ``(None, data)`` for one manifest path."""
    path = safe_candidate_path(base_dir, file_path)
    if path is None:
        return "unsafe_path", None
    if not path.is_file():
        return "file_missing", None
    try:
        if path.stat().st_size > max_file_bytes:
            return "file_too_large", None
        data = path.read_bytes()
    except OSError:
        return "file_missing", None
    if len(data) > max_file_bytes:
        return "file_too_large", None
    return None, data


def _decoded_size(data: bytes):
    """Return fully decodable ``(width, height)``, or None for corrupt images."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            image.load()
    except Exception:
        return None
    return (width, height) if width > 0 and height > 0 else None


def _verify_declared(record, digest: str, width: int, height: int):
    """Return a rejection stage when declared provenance disagrees with the bytes."""
    declared_sha = record["artwork_sha256"]
    if declared_sha is None:
        return "sha_not_declared"
    if digest != declared_sha.lower():
        return "sha_mismatch"
    if (int(record["artwork_width"]), int(record["artwork_height"])) != (width, height):
        return "dimensions_mismatch"
    return None


def _is_placeholder_bytes(data: bytes) -> bool:
    """Deterministic placeholder poster check (single canonical implementation)."""
    from common.artwork_placeholder import looks_like_placeholder

    return looks_like_placeholder(data)


def inspect_record(record, base_dir: Path, *, max_file_bytes: int, max_pixels: int,
                   max_side: int):
    """Return ``(rejection_stage, None)`` or ``(None, Candidate)`` for one record.

    Non-object rows fail immediately; objects run the provenance gate first so
    an unconfirmed origin is attributed to its source, and field-shape
    validation only decides whether a confirmed candidate is malformed.
    """
    if not isinstance(record, dict):
        return "invalid_record", None
    stage = _provenance_gate(record)
    if stage is None and not _valid_shape(record):
        stage = "invalid_record"
    if stage is not None:
        return stage, None
    stage, data = _read_verified_bytes(base_dir, record["file_path"], max_file_bytes)
    if stage is not None:
        return stage, None
    size = _decoded_size(data)
    if size is None:
        return "undecodable_image", None
    width, height = size
    digest = hashlib.sha256(data).hexdigest()
    stage = _verify_declared(record, digest, width, height)
    if stage is not None:
        return stage, None
    long_side = max(width, height)
    if long_side > max_side:
        return "side_too_large", None
    if width * height > max_pixels:
        return "pixel_limit_exceeded", None
    if _is_placeholder_bytes(data):
        return "placeholder_image", None
    return None, Candidate(video_key=record["video_key"], file_path=record["file_path"],
                           sha256=digest, width=int(width), height=int(height),
                           long_side=long_side, bucket=_bucket_for(long_side))


def _record_diagnostics(diagnostics: dict, stage: str, record) -> None:
    """Attribute one rejection to its cause without echoing record values."""
    if stage == "source_not_confirmed_preview":
        diagnostics["unconfirmed_source_by_label"][_source_class(record)] += 1
    elif stage == "cast_flag_unconfirmed":
        diagnostics["flag_rejections_confirmed_preview"]["cast"] += 1
    elif stage == "video_decision_flag_unconfirmed":
        diagnostics["flag_rejections_confirmed_preview"]["video_face_decision"] += 1
    elif stage == "invalid_record":
        if isinstance(record, dict):
            diagnostics["confirmed_preview_invalid_shape"] += 1
        else:
            diagnostics["non_object_records"] += 1


def select_candidates(records, base_dir: Path, *, max_file_bytes: int,
                      max_pixels: int, max_side: int) -> dict:
    """Apply the mutually exclusive gates, bucket verified images, dedup by SHA-256."""
    exclusions = dict.fromkeys(REJECTION_STAGES, 0)
    diagnostics = {
        "unconfirmed_source_by_label": dict.fromkeys(SOURCE_DIAGNOSTIC_LABELS, 0),
        "flag_rejections_confirmed_preview": {"cast": 0, "video_face_decision": 0},
        "confirmed_preview_invalid_shape": 0,
        "non_object_records": 0,
    }
    buckets = {"lt_480": 0, "480_959": 0, "ge_960": 0}
    qualifying: list[Candidate] = []
    verified_films: set[str] = set()
    for record in records:
        stage, candidate = inspect_record(record, base_dir, max_file_bytes=max_file_bytes,
                                          max_pixels=max_pixels, max_side=max_side)
        if stage is not None:
            exclusions[stage] += 1
            _record_diagnostics(diagnostics, stage, record)
            continue
        verified_films.add(candidate.video_key)
        buckets[candidate.bucket] += 1
        if candidate.bucket == "lt_480":
            continue
        qualifying.append(candidate)

    group_sizes: dict[str, int] = {}
    for candidate in qualifying:
        group_sizes[candidate.sha256] = group_sizes.get(candidate.sha256, 0) + 1

    ordered = sorted(qualifying, key=lambda c: (not c.high_priority, c.video_key, c.file_path))
    seen: set[str] = set()
    unique: list[Candidate] = []
    duplicate_records = 0
    duplicate_films: set[str] = set()
    for candidate in ordered:
        if candidate.sha256 in seen:
            duplicate_records += 1
            duplicate_films.add(candidate.video_key)
            continue
        seen.add(candidate.sha256)
        unique.append(candidate)

    return {
        "exclusions": exclusions,
        "diagnostics": diagnostics,
        "buckets": buckets,
        "records_total": len(records),
        "films_verified": len(verified_films),
        "qualifying_records": len(qualifying),
        "unique": unique,
        "group_sizes": group_sizes,
        "duplicate_records": duplicate_records,
        "duplicate_films": len(duplicate_films),
        "shared_image_groups": sum(1 for size in group_sizes.values() if size > 1),
        "records_on_shared_images": sum(size for size in group_sizes.values() if size > 1),
    }


def face_box_side(box) -> int:
    """Audit rule: a face counts by its smaller detector-box edge."""
    from common.video_face_observations import _box_side

    return _box_side(tuple(int(value) for value in box[:4]))


def faces_are_ambiguous(boxes, ratio: float = AMBIGUITY_RATIO) -> bool:
    """Audit rule: second-largest face >= ratio * largest face means ambiguity."""
    from common.video_face_observations import _ambiguous

    class _Face:
        __slots__ = ("box_xywh",)

        def __init__(self, box):
            self.box_xywh = tuple(int(value) for value in box[:4])

    return _ambiguous([_Face(box) for box in boxes], ratio)


def classify_faces(boxes, *, minimum_face_side: int = MIN_FACE_SIDE_PX,
                   ambiguity_ratio: float = AMBIGUITY_RATIO) -> str:
    """Return zero_faces | ambiguous | below_min_side | useful for one image."""
    if not boxes:
        return "zero_faces"
    if faces_are_ambiguous(boxes, ambiguity_ratio):
        return "ambiguous"
    if max(face_box_side(box) for box in boxes) < minimum_face_side:
        return "below_min_side"
    return "useful"


def _model_file_available(model_path: Path) -> bool:
    try:
        return model_path.is_file() and model_path.stat().st_size <= MAX_MODEL_BYTES
    except OSError:
        return False


def _verify_model_pin(model_path: Path) -> None:
    expected = os.getenv("FACE_DETECTOR_SHA256", "").strip().lower()
    if not expected:
        return
    if not _is_hex_sha(expected):
        raise RuntimeError("FACE_DETECTOR_SHA256 is not a 64-char hex digest")
    digest = hashlib.sha256()
    try:
        with model_path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError:
        raise RuntimeError("the pinned YuNet model file is unavailable") from None
    if digest.hexdigest() != expected:
        raise RuntimeError("the YuNet model SHA-256 does not match the pin")


class YunetDetector:
    """Local YuNet adapter: detection boxes only, no SFace, no downloads."""

    def __init__(self, model_path: Path) -> None:
        if not _model_file_available(model_path):
            raise RuntimeError("the pinned YuNet model file is unavailable")
        _verify_model_pin(model_path)
        try:
            import cv2
        except ImportError:
            raise RuntimeError("OpenCV is not installed in this environment") from None
        except Exception:
            raise RuntimeError("OpenCV could not be imported") from None
        try:
            self._detector = cv2.FaceDetectorYN.create(
                str(model_path), "", YUNET_INPUT,
                YUNET_SCORE_THRESHOLD, YUNET_NMS_THRESHOLD, YUNET_TOP_K,
            )
        except Exception:
            raise RuntimeError("the YuNet model could not be loaded") from None

    def detect(self, image_bytes: bytes) -> list[tuple[int, int, int, int, float]]:
        import numpy as np
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(image_bytes)) as source:
            frame = np.asarray(ImageOps.exif_transpose(source).convert("RGB"), dtype=np.uint8)
        bgr = np.ascontiguousarray(frame[:, :, ::-1])
        self._detector.setInputSize((bgr.shape[1], bgr.shape[0]))
        _status, detections = self._detector.detect(bgr)
        if detections is None:
            return []
        return [(int(round(float(row[0]))), int(round(float(row[1]))),
                 int(round(float(row[2]))), int(round(float(row[3]))),
                 float(row[14])) for row in detections]


def _reload_verified_bytes(candidate: Candidate, base_dir: Path, max_file_bytes: int):
    """Re-read one selected image and require the same verified bytes."""
    stage, data = _read_verified_bytes(base_dir, candidate.file_path, max_file_bytes)
    if stage is not None:
        return None
    if hashlib.sha256(data).hexdigest() != candidate.sha256:
        return None
    return data


def _timing_stats(samples: list) -> dict:
    """Aggregate one run's per-call second samples into millisecond counters."""
    calls = len(samples)
    if not calls:
        return {"calls": 0, "total_ms": None, "mean_ms": None,
                "p50_ms": None, "p95_ms": None}
    ordered = sorted(samples)
    total_ms = sum(ordered) * 1000
    return {"calls": calls, "total_ms": round(total_ms, 3),
            "mean_ms": round(total_ms / calls, 3),
            "p50_ms": round(ordered[max(0, math.ceil(0.50 * calls) - 1)] * 1000, 3),
            "p95_ms": round(ordered[max(0, math.ceil(0.95 * calls) - 1)] * 1000, 3)}


def run_detection(unique, group_sizes, detector, *, base_dir: Path,
                  max_file_bytes: int) -> tuple[dict, int, dict, dict]:
    """Classify every selected image once; errors are counted apart from negatives.

    Each detector call is timed on both the wall clock and process CPU so the
    report prices a future pilot run the way the audit priced its sample. A
    failing call still consumed detector time and is sampled too.
    """
    outcome = {"zero_faces": 0, "ambiguous": 0, "below_min_side": 0, "useful_images": 0,
               "detector_errors": 0, "face_count_distribution": {"0": 0, "1": 0, "2_plus": 0},
               "useful_by_bucket": {"480_959": 0, "ge_960": 0}, "useful_on_shared_images": 0}
    detector_calls = 0
    buckets_sent = {"480_959": 0, "ge_960": 0}
    wall_samples: list = []
    cpu_samples: list = []
    for candidate in unique:
        data = _reload_verified_bytes(candidate, base_dir, max_file_bytes)
        if data is None:
            outcome["detector_errors"] += 1
            continue
        detector_calls += 1
        buckets_sent[candidate.bucket] += 1
        call_wall_start = time.perf_counter()
        call_cpu_start = time.process_time()
        try:
            boxes = detector.detect(data)
        except Exception:
            outcome["detector_errors"] += 1
            continue
        finally:
            wall_samples.append(time.perf_counter() - call_wall_start)
            cpu_samples.append(time.process_time() - call_cpu_start)
            data = None
        count = len(boxes)
        key = "2_plus" if count >= 2 else str(count)
        outcome["face_count_distribution"][key] += 1
        verdict = classify_faces(boxes)
        if verdict == "useful":
            outcome["useful_images"] += 1
            outcome["useful_by_bucket"][candidate.bucket] += 1
            if group_sizes.get(candidate.sha256, 1) > 1:
                outcome["useful_on_shared_images"] += 1
        else:
            outcome[verdict] += 1
    timing = {"wall": _timing_stats(wall_samples), "cpu": _timing_stats(cpu_samples)}
    return outcome, detector_calls, buckets_sent, timing


def build_report(selection, analyzed, deferred, detection, mode: str, limits: dict, *,
                 detector_calls: int | None = None,
                 buckets_sent_to_detector: dict | None = None,
                 timing: dict | None = None) -> dict:
    exclusions = selection["exclusions"]
    buckets = selection["buckets"]
    excluded_total = sum(exclusions.values())
    verified_total = sum(buckets.values())
    qualifying = selection["qualifying_records"]
    unique_count = len(selection["unique"])
    totals_consistent = (
        excluded_total + verified_total == selection["records_total"]
        and qualifying == unique_count + selection["duplicate_records"]
        and len(analyzed) + deferred == unique_count
    )
    if detector_calls is None:
        detector_calls = len(analyzed)
    if buckets_sent_to_detector is None:
        buckets_sent_to_detector = {
            "480_959": sum(1 for c in analyzed if c.bucket == "480_959"),
            "ge_960": sum(1 for c in analyzed if c.bucket == "ge_960"),
        }
    return {
        "mode": mode,
        "criteria": {
            "eligible_source": CONFIRMED_PREVIEW_SOURCE,
            "historical_proxy_rejected": HISTORICAL_PROXY_SOURCE,
            "required_flags_false": ["has_cast", "has_video_face_decision"],
            "resolution_bucket_side": ("longer image side (audit-aligned: "
                                       "180x320 -> <480, 640x360 -> 480_959)"),
            "resolution_buckets_px": {"skip_below": RESOLUTION_FLOOR_PX, "high_at": HIGH_RESOLUTION_PX},
            "content_exclusions": ["placeholder_image: deterministic gradient poster"
                                   " (common.artwork_placeholder.looks_like_placeholder)"],
            "face_side_definition": "smaller detector-box edge (audit _box_side)",
            "minimum_face_side_px": MIN_FACE_SIDE_PX,
            "ambiguity_ratio": AMBIGUITY_RATIO,
            "detector": ("local YuNet via cv2.FaceDetectorYN, score_threshold 0.8"
                         if mode == "detection" else "validate-only, no detector calls"),
        },
        "limits": limits,
        "manifest": {
            "records_total": selection["records_total"],
            "records_excluded": excluded_total,
            "records_verified": verified_total,
            "films_verified": selection["films_verified"],
        },
        "exclusions": exclusions,
        "rejection_diagnostics": {
            "unconfirmed_source_by_label": selection["diagnostics"]
                ["unconfirmed_source_by_label"],
            "flag_rejections_confirmed_preview": selection["diagnostics"]
                ["flag_rejections_confirmed_preview"],
            "confirmed_preview_invalid_shape": selection["diagnostics"]
                ["confirmed_preview_invalid_shape"],
            "non_object_records": selection["diagnostics"]["non_object_records"],
            "historical_proxy_label": exclusions["source_historical_proxy"],
            "verified_preview_below_resolution_floor": buckets["lt_480"],
        },
        "verified_buckets": buckets,
        "dedup": {
            "unique_images": unique_count,
            "duplicate_records": selection["duplicate_records"],
            "duplicate_films": selection["duplicate_films"],
            "shared_image_groups": selection["shared_image_groups"],
            "records_on_shared_images": selection["records_on_shared_images"],
        },
        "analysis": {
            "detector_calls": detector_calls,
            "skipped_by_cap": deferred,
            "buckets_sent_to_detector": buckets_sent_to_detector,
        },
        "detection": detection,
        "timing": timing if timing is not None else {
            "unit": "milliseconds",
            "selection": {"wall_ms": None, "cpu_ms": None},
            "detector": {"wall": _timing_stats([]), "cpu": _timing_stats([])},
            "run": {"wall_ms": None, "cpu_ms": None},
        },
        "totals_consistent": bool(totals_consistent),
    }


def analyze(records, base_dir: Path, *, detector=None, mode: str = "detection",
            max_file_bytes: int = MAX_FILE_BYTES_DEFAULT, max_pixels: int = MAX_PIXELS_DEFAULT,
            max_side: int = MAX_SIDE_DEFAULT, max_detections: int = MAX_DETECTIONS_DEFAULT) -> dict:
    """Run every gate (and the detector in detection mode) and aggregate the counts."""
    if mode not in ("detection", "validate-only"):
        raise ValueError("mode must be 'detection' or 'validate-only'")
    if max_detections < 0:
        raise ValueError("max_detections must be zero or greater")
    if mode == "detection" and detector is None:
        raise ValueError("detection mode requires a detector")
    run_wall_start = time.perf_counter()
    run_cpu_start = time.process_time()
    selection_wall_start = time.perf_counter()
    selection_cpu_start = time.process_time()
    selection = select_candidates(records, base_dir, max_file_bytes=max_file_bytes,
                                  max_pixels=max_pixels, max_side=max_side)
    selection_wall_ms = round((time.perf_counter() - selection_wall_start) * 1000, 3)
    selection_cpu_ms = round((time.process_time() - selection_cpu_start) * 1000, 3)
    if mode == "detection":
        analyzed = selection["unique"][:max_detections]
        deferred = len(selection["unique"]) - len(analyzed)
        detection, detector_calls, buckets_sent, detector_timing = run_detection(
            analyzed, selection["group_sizes"], detector,
            base_dir=base_dir, max_file_bytes=max_file_bytes)
    else:
        analyzed = []
        deferred = len(selection["unique"])
        detection = None
        detector_calls = 0
        buckets_sent = {"480_959": 0, "ge_960": 0}
        detector_timing = {"wall": _timing_stats([]), "cpu": _timing_stats([])}
    limits = {"max_file_bytes": max_file_bytes, "max_pixels": max_pixels,
              "max_side": max_side, "max_detections": max_detections}
    report = build_report(
        selection, analyzed, deferred, detection, mode, limits,
        detector_calls=detector_calls, buckets_sent_to_detector=buckets_sent,
        timing={"unit": "milliseconds",
                "selection": {"wall_ms": selection_wall_ms, "cpu_ms": selection_cpu_ms},
                "detector": detector_timing, "run": None})
    report["timing"]["run"] = {
        "wall_ms": round((time.perf_counter() - run_wall_start) * 1000, 3),
        "cpu_ms": round((time.process_time() - run_cpu_start) * 1000, 3)}
    return report


def load_manifest_lines(path: Path) -> tuple[list, int]:
    """Parse JSONL, counting unparsable lines as invalid records upstream."""
    records = []
    malformed = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                malformed += 1
    return records, malformed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="preview_artwork_face_quality.py",
        description="Offline aggregate triage of confirmed telegram_preview posters for a "
                    "future SHADOW face-detection pilot (no identities, no writes).",
        epilog=("Reads only a JSONL manifest and files under --base-dir; never a database or "
                "the network. Output is one aggregate JSON object on stdout with no identifiers, "
                "hashes, filenames, images or personal data. Use --mode validate-only when "
                "OpenCV or the YuNet model is absent; detection mode then fails with an error "
                "instead of silently returning zero faces. See the module docstring for the "
                "manifest contract."),
    )
    parser.add_argument("--manifest", required=True, type=Path, help="JSONL manifest file.")
    parser.add_argument("--base-dir", required=True, type=Path,
                        help="Explicit media root that file_path values are relative to.")
    parser.add_argument("--mode", choices=("detection", "validate-only"), default="detection",
                        help="validate-only runs every gate without loading any model.")
    parser.add_argument("--model", type=Path, default=None,
                        help="Local YuNet .onnx path; defaults to $FACE_DETECTOR_MODEL.")
    parser.add_argument("--max-file-bytes", type=int, default=MAX_FILE_BYTES_DEFAULT)
    parser.add_argument("--max-pixels", type=int, default=MAX_PIXELS_DEFAULT)
    parser.add_argument("--max-side", type=int, default=MAX_SIDE_DEFAULT)
    parser.add_argument("--max-detections", type=int, default=MAX_DETECTIONS_DEFAULT,
                        help="Hard bound on detector calls (non-negative; 0 skips all); "
                             "the cut is deterministic.")
    return parser


def _load_detector(args):
    if args.mode != "detection":
        return None, None
    model_value = os.getenv("FACE_DETECTOR_MODEL", "").strip()
    if not args.model and not model_value:
        return None, ("detection mode needs --model or FACE_DETECTOR_MODEL; "
                      "no faces are assumed - rerun with --mode validate-only")
    model = args.model or Path(model_value)
    try:
        return YunetDetector(model), None
    except RuntimeError as exc:
        return None, f"detection unavailable: {exc}; use --mode validate-only"
    except Exception:
        return None, ("detection unavailable: the YuNet detector could not be "
                      "initialized; use --mode validate-only")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_detections < 0:
        print(json.dumps({"error": "--max-detections must be zero or greater"}),
              file=sys.stderr)
        return 2
    base_dir = args.base_dir.resolve()
    if not base_dir.is_dir():
        print(json.dumps({"error": "base directory is unavailable"}), file=sys.stderr)
        return 2
    if not args.manifest.is_file():
        print(json.dumps({"error": "manifest file is unavailable"}), file=sys.stderr)
        return 2
    try:
        records, malformed = load_manifest_lines(args.manifest)
    except UnicodeDecodeError:
        print(json.dumps({"error": "manifest is not valid UTF-8"}), file=sys.stderr)
        return 2
    except OSError:
        print(json.dumps({"error": "manifest could not be read"}), file=sys.stderr)
        return 2
    detector, detector_error = _load_detector(args)
    if detector_error is not None:
        print(json.dumps({"error": detector_error}), file=sys.stderr)
        return 2

    report = analyze(records, base_dir, detector=detector, mode=args.mode,
                     max_file_bytes=args.max_file_bytes, max_pixels=args.max_pixels,
                     max_side=args.max_side, max_detections=args.max_detections)
    if malformed:
        report["manifest"]["records_total"] += malformed
        report["manifest"]["records_excluded"] += malformed
        report["exclusions"]["invalid_record"] += malformed
        report["totals_consistent"] = (
            report["manifest"]["records_excluded"] + report["manifest"]["records_verified"]
            == report["manifest"]["records_total"])
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
