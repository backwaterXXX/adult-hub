#!/usr/bin/env python3
"""Build a publishable cover-analysis snapshot from private local summaries.

Input is read-only and private: the SHADOW scan artifacts under
``~/.local/state/adult-hub/`` (READY marker, summary.json, the per-film rows,
and the YuNet ranking metadata). Output is one aggregate JSON file: the Admin v2
cover panel reads it, and nothing else ever does.

Three rules decide whether a snapshot is written at all:

* the READY marker must say ``verified`` for this scan before any row is read;
* every emitted value must come from the allowlist below - free text, file
  paths, per-film rows, image digests and person or performer identifiers are
  dropped by construction and rejected again by the output guard;
* the numbers must close. If a sum of parts disagrees with the whole, the
  snapshot is refused, not rounded.

A missing value stays missing: it is written as ``null`` and the panel prints an
em dash, because an unmeasured count is not a zero. The output path must live
outside the repository, so a snapshot can never be committed or deployed by
accident.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import statistics
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

STATE_ROOT = Path.home() / ".local" / "state" / "adult-hub"
COVERS_DIR = STATE_ROOT / "sface-covers-2512"
RANKING_META = STATE_ROOT / "artwork-shadow-2512" / "ranking.meta.json"
DEFAULT_OUT = STATE_ROOT / "cover-ml-panel-2512" / "snapshot.json"

SCHEMA_ID = "adult-hub.cover-ml-snapshot/1"
EXPECTED_SCAN = "sface-covers-2512"

# Keys that must never appear anywhere in the snapshot, whatever the source says.
FORBIDDEN_KEYS = frozenset({
    "path", "file_path", "filepath", "name", "title", "url", "uri", "embedding",
    "vector", "image_bytes", "crop", "video_id", "image_ref", "performer_id",
    "runner_up_performer_id", "centroid", "fingerprint", "sha256", "sha",
})
# Substrings that would mean per-film or per-image data leaked into an aggregate.
FORBIDDEN_TEXT = (
    "telegram:", "/media/", "/app/", "/home/", "/tmp/", "..", ".jpg", ".jpeg",
    ".webp", ".png", ".mp4", "://", "stashdb:", "theporndb:", "fansdb:", "local:",
)
FULL_HEX_RE = re.compile(r"\b[0-9a-f]{40,}\b", re.IGNORECASE)
PIN_RE = re.compile(r"^[0-9a-f]{12}$")
MODEL_VERSION_RE = re.compile(r"yunet-sha256:([0-9a-f]{64});sface-sha256:([0-9a-f]{64})"
                              r";opencv:([0-9.]+);pipeline:(v[0-9]+)")
BANDS = ("480_959", "ge_960")
# How far under the similarity threshold still counts as "almost cleared it".
NEAR_FLOOR_MARGIN = 0.05
SOURCES = ("unknown", "scene_poster", "generated_frame", "telegram_preview")
REASON_KEYS = (
    "candidate/single_moment_support", "candidate/margin_too_small",
    "no_result/below_threshold", "no_result/lookalike_group",
)
# Fixed, honest labels for what each count means. Written by this tool, copied
# from no source file, so a crafted artifact cannot inject prose into the panel.
MEANINGS = {
    "candidates": "Covers whose face matched a reference gallery above the "
                  "production similarity threshold. A candidate is not a proven "
                  "identity, not a cast decision, and not an accuracy rate.",
    "candidate_rate": "Candidates divided by films in the cohort. This is a share "
                      "of matches that cleared a threshold, never a correctness rate: "
                      "nothing in this scan was checked against a human decision.",
    "coverage": "Films in the cover cohort divided by films the detector scan covered.",
    "confirmations": "Cover candidates backed by two or more independent moments from "
                     "the film itself. One cover is one frame, so this cannot be raised "
                     "by looking at the same image again.",
    "writes": "Reported live from the catalog when the panel reads it. This snapshot "
              "records no writes of its own: the scan wrote nothing by design.",
}


class SnapshotError(RuntimeError):
    """Raised when a snapshot must not be produced."""


# --------------------------------------------------------------------- helpers


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _file_mtime_iso(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
            timespec="seconds")
    except OSError:
        return None


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise SnapshotError(f"{label} is missing")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SnapshotError(f"{label} could not be read") from exc
    if not isinstance(value, dict):
        raise SnapshotError(f"{label} is not an object")
    return value


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _float(value: Any, digits: int = 4) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return round(number, digits)


def _ratio(numerator: Any, denominator: Any, digits: int = 4) -> float | None:
    top, bottom = _int(numerator), _int(denominator)
    if top is None or not bottom:
        return None
    return round(top / bottom, digits)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 4) if values else None


def _iter_rows(path: Path, label: str) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        raise SnapshotError(f"{label} is missing")
    with path.open(encoding="utf-8") as handle:
        for position, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise SnapshotError(f"{label} line {position} is not JSON") from exc
            if not isinstance(row, dict):
                raise SnapshotError(f"{label} line {position} is not an object")
            yield row


# ----------------------------------------------------------------- source gate


def require_ready(covers_dir: Path) -> dict[str, Any]:
    """Refuse to read anything until the scan itself says it finished and passed."""
    ready_path = covers_dir / "READY"
    if not ready_path.is_file():
        raise SnapshotError("READY marker is missing; the scan did not finish")
    ready = _read_json(ready_path, label="READY")
    if str(ready.get("status", "")).strip().lower() != "verified":
        raise SnapshotError(f"READY status is {ready.get('status') or 'absent'}, not verified")
    if ready.get("scan") != EXPECTED_SCAN:
        raise SnapshotError("READY describes a different scan")
    if str(ready.get("schema", "")).strip() != "SCHEMA.md":
        raise SnapshotError("READY does not point at SCHEMA.md")
    if not covers_dir.joinpath("SCHEMA.md").is_file():
        raise SnapshotError("SCHEMA.md is missing next to READY")
    return ready


# ------------------------------------------------------------- row aggregates


SAFE_KEY_RE = re.compile(r"^[a-z0-9_]{1,64}$")

# The twenty technical keys SCHEMA.md documents for candidates.jsonl. A row with a
# key outside this list means the artifact grew a field nobody reviewed, so the
# whole snapshot is refused rather than guessed at.
KNOWN_ROW_KEYS = frozenset({
    "video_id", "image_ref", "source", "band", "level", "reason", "score", "margin",
    "support", "performer_id", "runner_up_performer_id", "faces_usable",
    "largest_face_side_px", "detector_score", "films_sharing_image",
    "independent_evidence", "is_evidence_owner", "in_lookalike_group",
    "gallery_size", "lookalike_exclusions",
})


def _safe_keys(mapping: Any) -> dict[str, Any]:
    """Keep only the labels the schema allows, so source data cannot name a field."""
    if not isinstance(mapping, dict):
        return {}
    return {str(key): value for key, value in mapping.items()
            if SAFE_KEY_RE.match(str(key)) and str(key) not in FORBIDDEN_KEYS}


def tally_or_null(counts: dict[str, int], allowed: tuple[str, ...]) -> dict[str, int | None]:
    """Fixed labels, and null where a label never occurred, so 0 and absent differ."""
    return {key: counts.get(key) for key in allowed}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _row_facts(row: dict[str, Any]) -> dict[str, Any]:
    """Clean the fields the counts need; the identifiers stay behind in the row."""
    detector = row.get("detector_score")
    return {
        # The image key groups rows that share cover bytes. It is a fold key only: it
        # never reaches the snapshot, which carries counts and nothing else.
        "image": str(row.get("image_ref", ""))[:12],
        "level": str(row.get("level", "")),
        "reason": str(row.get("reason", "")),
        "band": str(row.get("band", "")),
        "source": str(row.get("source", "")),
        "score": _float(row.get("score"), 4),
        "support": _int(row.get("support")) or 0,
        "faces": _int(row.get("faces_usable")) or 0,
        "detector": _float(detector, 4) if _is_number(detector) else None,
        "sharing": _int(row.get("films_sharing_image")) or 1,
        "owner": bool(row.get("is_evidence_owner")),
    }


def _bump(counts: dict[str, int], allowed: tuple[str, ...], key: str) -> None:
    """Count a label the schema lists; an unlisted label is neither published nor guessed."""
    if key in allowed:
        counts[key] = counts.get(key, 0) + 1


def _new_image(band: str, source: str) -> dict[str, Any]:
    return {
        "candidate": False, "no_result": False, "abstained": False,
        "below_threshold": False, "single_moment": False, "owner": False,
        "usable": False, "score": None, "detector": None, "band": band, "source": source,
    }


def _mark_image(entry: dict[str, Any], facts: dict[str, Any]) -> None:
    """Fold one row's claim about its cover into that cover's record."""
    for field in ("score", "detector"):
        best = facts[field]
        if best is not None and (entry[field] is None or best > entry[field]):
            entry[field] = best
    if facts["faces"] >= 1:
        entry["usable"] = True
    level, reason = facts["level"], facts["reason"]
    if level == "candidate":
        entry["candidate"] = True
        if facts["owner"]:
            entry["owner"] = True
        if reason == "single_moment_support":
            entry["single_moment"] = True
    elif level == "no_result":
        entry["no_result"] = True
        if reason == "lookalike_group":
            entry["abstained"] = True
        elif reason == "below_threshold":
            entry["below_threshold"] = True


def _fold_rows(covers_dir: Path) -> dict[str, Any]:
    """One pass over the rows, tallied per film and folded per cover."""
    per_image: dict[str, dict[str, Any]] = {}
    films = 0
    levels: dict[str, int] = {}
    reasons: dict[str, int] = {}
    bands: dict[str, int] = {}
    sources: dict[str, int] = {}
    detector_scores: list[float] = []
    faces_usable_max = 0
    shared_cover_max = 0
    confirmed_by_video = 0
    films_with_usable_face = 0
    unexpected_keys: set[str] = set()

    for row in _iter_rows(covers_dir / "candidates.jsonl", "candidates.jsonl"):
        films += 1
        unexpected_keys.update(set(row) - KNOWN_ROW_KEYS)
        facts = _row_facts(row)
        levels[facts["level"]] = levels.get(facts["level"], 0) + 1
        reason_key = f"{facts['level']}/{facts['reason']}"
        reasons[reason_key] = reasons.get(reason_key, 0) + 1
        _bump(bands, BANDS, facts["band"])
        _bump(sources, SOURCES, facts["source"])
        faces_usable_max = max(faces_usable_max, facts["faces"])
        shared_cover_max = max(shared_cover_max, facts["sharing"])
        confirmed_by_video += 1 if facts["support"] >= 2 else 0
        films_with_usable_face += 1 if facts["faces"] >= 1 else 0
        if facts["detector"] is not None:
            detector_scores.append(facts["detector"])
        entry = per_image.setdefault(facts["image"], _new_image(facts["band"], facts["source"]))
        _mark_image(entry, facts)

    if unexpected_keys:
        raise SnapshotError("rows carry keys SCHEMA.md does not document: "
                            + ", ".join(sorted(unexpected_keys)))
    return {
        "films": films, "levels": levels, "reasons": reasons, "bands": bands,
        "sources": sources, "images": per_image,
        "faces_usable_max": faces_usable_max,
        "detector_score_min": min(detector_scores, default=None),
        "detector_score_median": _median(detector_scores),
        "shared_cover_max": shared_cover_max,
        "confirmed_by_video": confirmed_by_video,
        "films_with_usable_face": films_with_usable_face,
    }


def _scores(images: list[dict[str, Any]]) -> list[float]:
    return [item["score"] for item in images if item["score"] is not None]


def _detectors(images: list[dict[str, Any]]) -> list[float]:
    return [item["detector"] for item in images if item["detector"] is not None]


def _histogram(values: list[float]) -> dict[str, int]:
    return {
        "ge_085": sum(1 for value in values if value >= 0.85),
        "080_085": sum(1 for value in values if 0.80 <= value < 0.85),
        "075_080": sum(1 for value in values if 0.75 <= value < 0.80),
        "070_075": sum(1 for value in values if 0.70 <= value < 0.75),
        "060_070": sum(1 for value in values if 0.60 <= value < 0.70),
    }


def _tally(images: list[dict[str, Any]], field: str, allowed: tuple[str, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in images:
        _bump(counts, allowed, str(item.get(field)))
    return {key: counts.get(key, 0) for key in allowed}


def _partition(images: list[dict[str, Any]]) -> dict[str, int]:
    """How the covers split, once per cover rather than once per film."""
    return {
        "images_with_candidate": sum(1 for item in images if item["owner"]),
        "images_candidate": sum(1 for item in images if item["candidate"]),
        "images_no_result": sum(1 for item in images if item["no_result"]),
        "images_abstained": sum(1 for item in images if item["abstained"]),
        "images_with_usable_face": sum(1 for item in images if item["usable"]),
    }


def _image_figures(images: list[dict[str, Any]], *, near_floor: float | None) -> dict[str, Any]:
    """Everything the rows say about covers rather than about films."""
    candidates = [item for item in images if item["candidate"]]
    below = [item for item in images if item["below_threshold"]]
    abstained = [item for item in images if item["abstained"]]
    below_scores = _scores(below)
    abstained_scores = _scores(abstained)
    single_moment = [item for item in candidates if item["single_moment"]]
    candidate_scores = _scores(candidates)
    candidate_detectors = _detectors(candidates)
    return {
        **_partition(images),
        "candidate_images_by_band": _tally(candidates, "band", BANDS),
        "candidate_images_by_source": _tally(candidates, "source", SOURCES),
        "candidate_images_single_moment": len(single_moment),
        "candidate_images_ge_960_single_moment": sum(1 for item in single_moment
                                                     if item["band"] == "ge_960"),
        "candidate_images_ge_075": sum(1 for value in candidate_scores if value >= 0.75),
        "candidate_detector_score_median": _median(candidate_detectors),
        "candidate_detector_score_min": min(candidate_detectors, default=None),
        "candidate_score_median": _median(candidate_scores),
        "candidate_score_max": max(candidate_scores, default=None),
        "score_bands": _histogram(candidate_scores),
        "below_threshold_score_max": max(below_scores, default=None),
        # The band is the artifact's own threshold, so an unknown threshold stays unknown
        # instead of becoming "nothing was near the floor".
        "below_threshold_near_floor": (
            sum(1 for value in below_scores if value >= near_floor)
            if near_floor is not None else None),
        "abstained_score_max": max(abstained_scores, default=None),
    }


def aggregate_rows(covers_dir: Path, *, near_floor: float | None = None) -> dict[str, Any]:
    """Fold the per-film rows into counts; no row and no identifier survives."""
    folded = _fold_rows(covers_dir)
    images = list(folded["images"].values())
    figures = {key: value for key, value in folded.items() if key != "images"}
    figures["unique_images"] = len(images)
    figures.update(_image_figures(images, near_floor=near_floor))
    figures["rows_digest_prefix"] = _digest_prefix(covers_dir / "candidates.jsonl")
    return figures


def _digest_prefix(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()[:16]


# ------------------------------------------------------------------ consistency


def _mismatch(label: str, declared: Any, counted: Any, noun: str) -> str | None:
    if declared is None or declared == counted:
        return None
    return f"READY {label} {declared} != {noun} {counted}"


def _ready_disagreements(ready: dict[str, Any], rows: dict[str, Any]) -> list[str]:
    """Every count the scan marker declares that the rows do not show."""
    candidates = rows["levels"].get("candidate", 0)
    checks = (
        _mismatch("films", _int(ready.get("films")), rows["films"], "rows read"),
        _mismatch("unique_images", _int(ready.get("unique_images")),
                  rows["unique_images"], "distinct rows"),
        _mismatch("candidates", _int(ready.get("candidates")), candidates, "counted candidates"),
        _mismatch("independent images", _int(ready.get("candidate_independent_images")),
                  rows["images_with_candidate"], "counted evidence owners"),
        _mismatch("auto", _int(ready.get("auto")), rows["levels"].get("auto", 0),
                  "counted auto rows"),
    )
    return [problem for problem in checks if problem]


def _bucket_disagreements(rows: dict[str, Any]) -> list[str]:
    """The snapshot publishes its buckets as a partition, so they have to close."""
    problems: list[str] = []
    if sum(rows["levels"].values()) != rows["films"]:
        problems.append(f"level counts {sum(rows['levels'].values())} do not add up to "
                        f"{rows['films']} rows")
    if sum(rows["reasons"].values()) != rows["films"]:
        problems.append(f"reason counts {sum(rows['reasons'].values())} do not add up to "
                        f"{rows['films']} rows")
    if rows["images_candidate"] + rows["images_no_result"] != rows["unique_images"]:
        problems.append(f"image buckets {rows['images_candidate']}+{rows['images_no_result']} "
                        f"do not add up to {rows['unique_images']} unique images")
    if rows["images_abstained"] > rows["images_no_result"]:
        problems.append("abstained images exceed the no_result bucket they belong to")
    if rows["images_with_candidate"] > rows["images_candidate"]:
        problems.append("more evidence owners than candidate images")
    return problems


def _level_disagreements(summary: dict[str, Any], rows: dict[str, Any],
                         ready: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    levels = {key: _int(value) for key, value in (summary.get("levels") or {}).items()
              if _is_number(value)}
    if levels and levels != rows["levels"]:
        problems.append(f"summary levels {sorted(levels)} != counted {sorted(rows['levels'])}")
    declared_films = _int(ready.get("films"))
    total = sum(levels.values())
    if total and declared_films is not None and total != declared_films:
        problems.append("summary levels do not add up to the film count")
    return problems


def _reason_disagreements(summary: dict[str, Any], rows: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    declared = {key: _int(value) for key, value in (summary.get("reasons") or {}).items()}
    for key, value in declared.items():
        if value is not None and rows["reasons"].get(key) != value:
            problems.append(f"summary reason {key} = {value} != counted {rows['reasons'].get(key)}")
    if sum(value for value in declared.values() if value) != sum(rows["reasons"].values()):
        problems.append("summary reasons do not add up to the counted reasons")
    return problems


def _run_disagreements(summary: dict[str, Any], rows: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    run = summary.get("run") or {}
    analysed = _int(run.get("unique_images_analysed"))
    calls = _int(run.get("sface_model_calls"))
    if analysed is not None and calls is not None and analysed != calls:
        problems.append("the scan counted an image as analysed twice or not at all")
    if calls is not None and rows["unique_images"] and calls != rows["unique_images"]:
        problems.append(f"model calls {calls} != distinct images {rows['unique_images']}")
    return problems


def _self_report_disagreements(summary: dict[str, Any]) -> list[str]:
    """A source that admits an invariant broke cannot be aggregated as if it held."""
    problems: list[str] = []
    for key, holds in (summary.get("consistency") or {}).items():
        if holds is not True:
            problems.append(f"source asserts {key} is false")
    for key, value in (summary.get("gates") or {}).items():
        if _int(value):
            problems.append(f"integrity gate {key} rejected {value} films; "
                            "the snapshot cannot claim zero")
    return problems


def check_consistency(summary: dict[str, Any], ready: dict[str, Any],
                      rows: dict[str, Any]) -> list[str]:
    """Return every way the sources disagree; an empty list means the snapshot may be built."""
    problems = _ready_disagreements(ready, rows) + _bucket_disagreements(rows)
    problems += _level_disagreements(summary, rows, ready)
    problems += _reason_disagreements(summary, rows)
    problems += _run_disagreements(summary, rows)
    return problems + _self_report_disagreements(summary)


# --------------------------------------------------------------------- assembly


def build_snapshot(*, covers_dir: Path, ranking_meta: Path,
                   now: str | None = None) -> dict[str, Any]:
    ready = require_ready(covers_dir)
    summary = _read_json(covers_dir / "summary.json", label="summary.json")
    dropped_rows = sum(1 for _ in _iter_rows(covers_dir / "dropped.jsonl", "dropped.jsonl"))
    # "Near the floor" is measured against the threshold this scan actually used, so the
    # panel can name the band without inventing it. No declared threshold means no band.
    declared_threshold = _float((summary.get("settings") or {}).get("threshold"))
    # Rounded so a cover exactly NEAR_FLOOR_MARGIN under the threshold is inside the band
    # that the panel describes, instead of lost to binary float error.
    near_floor = (round(declared_threshold - NEAR_FLOOR_MARGIN, 6)
                  if declared_threshold is not None else None)
    rows = aggregate_rows(covers_dir, near_floor=near_floor)

    problems = check_consistency(summary, ready, rows)
    declared_dropped = _int(_dropped_count(ready, summary))
    if declared_dropped is not None and declared_dropped != dropped_rows:
        problems.append(f"sources declare {declared_dropped} dropped films,"
                        f" {dropped_rows} were counted")
    if problems:
        raise SnapshotError("sources disagree: " + "; ".join(problems))

    meta = _read_json(ranking_meta, label="ranking.meta.json") if ranking_meta.is_file() else {}
    model = MODEL_VERSION_RE.search(str(summary.get("model_version", "")))
    if not model:
        raise SnapshotError("summary.json does not carry a recognised model version")

    settings = summary.get("settings") or {}
    criteria = meta.get("criteria") or {}
    run = summary.get("run") or {}
    gallery = summary.get("gallery") or {}
    scan_time = _file_mtime_iso(covers_dir / "summary.json")
    measured_at = scan_time or _file_mtime_iso(covers_dir / "READY")
    films_scanned = _int(meta.get("films_in_scope"))
    cohort_films = rows["films"]

    snapshot: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "built_at": now or _now_iso(),
        "scan": EXPECTED_SCAN,
        "measurement": {
            "measured_at": measured_at,
            "timestamp_source": "file_mtime" if scan_time else "unknown",
            "detector_measured_at": _iso_from_epoch(meta.get("generated_at_epoch")),
            "detector_timestamp_source": "artifact_field"
            if meta.get("generated_at_epoch") else "unknown",
        },
        "model": {
            "detector_pin": model.group(1)[:12],
            "recognizer_pin": model.group(2)[:12],
            "opencv": model.group(3),
            "pipeline": model.group(4),
        },
        "thresholds": {
            "similarity": _float(settings.get("threshold")),
            "margin": _float(settings.get("margin")),
            "minimum_support_frames": _int(settings.get("minimum_support_frames")),
            "minimum_frame_gap_seconds": _float(settings.get("minimum_frame_gap_seconds"), 1),
            "minimum_face_side_px": _int(settings.get("minimum_face_side")),
            "ambiguity_ratio": _float(settings.get("ambiguity_ratio")),
            "resolution_floor_px": _int(criteria.get("resolution_floor_px")),
            "high_resolution_px": _int(criteria.get("high_resolution_px")),
        },
        "coverage": {
            "films_scanned": films_scanned,
            "cohort_films": cohort_films,
            "cohort_unique_images": rows["unique_images"],
            "images_analysed": _int(run.get("unique_images_analysed")),
            "cohort_share_of_scanned": _ratio(cohort_films, films_scanned),
            "duplicate_cover_films": (
                cohort_films - rows["unique_images"]
                if rows["unique_images"] and cohort_films >= rows["unique_images"] else None),
            "max_films_sharing_one_cover": rows["shared_cover_max"] or None,
        },
        "detections": {
            "images_analysed": _int(run.get("unique_images_analysed")),
            "films_with_usable_face": rows["films_with_usable_face"],
            "images_with_usable_face": rows["images_with_usable_face"],
            "faces_usable_max": rows["faces_usable_max"],
            "detector_score_min": rows["detector_score_min"],
            "detector_score_median": rows["detector_score_median"],
            "candidate_detector_score_min": rows["candidate_detector_score_min"],
            "candidate_detector_score_median": rows["candidate_detector_score_median"],
            "bands": {band: rows["bands"].get(band) for band in BANDS},
            "sources": tally_or_null(rows["sources"], SOURCES),
            "model_calls": _int(run.get("sface_model_calls")),
            "bytes_read": _int(run.get("bytes_read_for_detection")),
            "wall_seconds": _float(run.get("wall_seconds"), 2),
            "cpu_seconds": _float(run.get("process_cpu_seconds"), 2),
        },
        "outcomes": {
            "levels": {level: rows["levels"].get(level, 0)
                       for level in ("auto", "candidate", "no_result")},
            "reasons": {key: rows["reasons"].get(key) for key in REASON_KEYS},
            "candidate_films": rows["levels"].get("candidate", 0),
            "candidate_unique_images": rows["images_with_candidate"],
            "unique_images": {
                "total": rows["unique_images"],
                "candidate": rows["images_candidate"],
                "no_result": rows["images_no_result"],
                "of_which_abstained": rows["images_abstained"],
            },
            "rejected_below_threshold": rows["reasons"].get("no_result/below_threshold"),
            "rejected_lookalike_group": rows["reasons"].get("no_result/lookalike_group"),
            "dropped_rows": dropped_rows,
            "integrity_gates": {key: _int(value) for key, value in
                                _safe_keys(summary.get("gates")).items()},
            "self_match_rejections": None,
            "candidate_rate": _ratio(rows["levels"].get("candidate", 0), cohort_films),
            "score_bands": rows["score_bands"],
            "candidate_images_by_band": rows["candidate_images_by_band"],
            "candidate_images_by_source": rows["candidate_images_by_source"],
            "candidate_images_single_moment": rows["candidate_images_single_moment"],
            "candidate_images_ge_960_single_moment": rows["candidate_images_ge_960_single_moment"],
            "candidate_images_ge_075": rows["candidate_images_ge_075"],
            "candidate_score_median": rows["candidate_score_median"],
            "candidate_score_max": rows["candidate_score_max"],
            "below_threshold_score_max": rows["below_threshold_score_max"],
            "below_threshold_near_floor": rows["below_threshold_near_floor"],
            "near_floor_margin": (NEAR_FLOOR_MARGIN if near_floor is not None else None),
            "abstained_score_max": rows["abstained_score_max"],
        },
        "confirmations": {
            "images_with_support_at_least_two": rows["confirmed_by_video"],
            "auto_level_rows": rows["levels"].get("auto", 0),
        },
        "gallery": {
            "ready_centroids": _int(gallery.get("ready_centroids")),
            "reference_shas_known": _int(gallery.get("reference_shas_known")),
            "lookalike_exclusions": _int(gallery.get("lookalike_exclusions")),
            "embedding_dimensions": _first_dimension(gallery.get("embedding_dimensions")),
        },
        "rows_digest_prefix": rows["rows_digest_prefix"],
        "consistency": dict.fromkeys(_safe_keys(summary.get("consistency")), True),
        "declares": {
            "individual_data_included": False,
            "snapshot_is_publicable": False,
            "writes_performed_by_the_scan": 0,
        },
    }
    _guard(snapshot)
    return snapshot


def _dropped_count(ready: dict[str, Any], summary: dict[str, Any]) -> Any:
    for source in (ready, summary):
        value = source.get("dropped")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return None


def _first_dimension(value: Any) -> int | None:
    if isinstance(value, list) and value:
        return _int(value[0])
    return _int(value)


def _iso_from_epoch(value: Any) -> str | None:
    seconds = _int(value)
    if seconds is None or seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------- the guard


PIN_KEYS = frozenset({"detector_pin", "recognizer_pin"})


def _guard(value: Any, *, key: str = "") -> None:
    """Reject anything the allowlist was meant to exclude, at every depth."""
    if key.lower() in FORBIDDEN_KEYS:
        raise SnapshotError(f"forbidden key reached the snapshot: {key}")
    if isinstance(value, dict):
        for inner_key, inner in value.items():
            _guard(inner, key=str(inner_key))
        return
    if isinstance(value, list):
        for inner in value:
            _guard(inner, key=key)
        return
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)) or float(value) < 0:
            raise SnapshotError(f"non-finite or negative number under {key or 'root'}")
        return
    _guard_text(str(value), key)


def _guard_text(text: str, key: str) -> None:
    lowered = text.lower()
    if any(token in lowered for token in FORBIDDEN_TEXT):
        raise SnapshotError(f"forbidden text reached the snapshot under {key or 'root'}")
    if FULL_HEX_RE.search(text):
        raise SnapshotError(f"a full-length digest reached the snapshot under {key or 'root'}")
    if key in PIN_KEYS and not PIN_RE.match(text):
        raise SnapshotError(f"{key} is not a 12-hex model pin")


def _is_checkout(path: Path) -> bool:
    git = path / ".git"
    # Sandboxes can mount an empty .git placeholder. Refuse every other
    # marker, including symlinks, incomplete repositories and malformed files.
    try:
        mode = git.lstat().st_mode
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SnapshotError(f"cannot inspect checkout marker at {path}") from exc
    if not stat.S_ISDIR(mode):
        return True
    try:
        with os.scandir(git) as entries:
            return next(entries, None) is not None
    except OSError as exc:
        raise SnapshotError(f"cannot inspect checkout directory at {path}") from exc


def _assert_outside_repository(path: Path) -> None:
    resolved = path.parent.resolve()
    if ".git" in resolved.parts or path.name == ".git":
        raise SnapshotError("refusing to write a snapshot to Git metadata")
    probe = resolved
    while probe != probe.parent:
        if _is_checkout(probe):
            raise SnapshotError(f"refusing to write a snapshot inside a checkout: {probe}")
        probe = probe.parent
    for root in (Path.cwd().resolve(), Path(__file__).resolve().parents[1]):
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        raise SnapshotError(f"refusing to write a snapshot inside the project tree: {root}")


def write_snapshot(snapshot: dict[str, Any], out: Path) -> None:
    out = out.expanduser()
    _assert_outside_repository(out)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    descriptor, temp_name = tempfile.mkstemp(dir=out.parent, prefix=".snapshot-", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, out)
    except OSError as exc:
        try:
            temp.unlink()
        except OSError:
            pass
        raise SnapshotError(f"snapshot could not be written to {out.parent}") from exc
    directory_fd = os.open(out.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--covers-dir", type=Path, default=COVERS_DIR)
    parser.add_argument("--ranking-meta", type=Path, default=RANKING_META)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the aggregate summary without writing the file")
    args = parser.parse_args(argv)

    try:
        snapshot = build_snapshot(covers_dir=args.covers_dir, ranking_meta=args.ranking_meta)
    except SnapshotError as exc:
        print(f"snapshot refused: {exc}", file=sys.stderr)
        return 2

    coverage, outcomes = snapshot["coverage"], snapshot["outcomes"]
    print(f"schema            {snapshot['schema']}")
    print(f"measured_at       {snapshot['measurement']['measured_at']} "
          f"({snapshot['measurement']['timestamp_source']})")
    print(f"cohort            {coverage['cohort_films']} films / "
          f"{coverage['cohort_unique_images']} unique images of "
          f"{coverage['films_scanned']} scanned")
    levels = outcomes["levels"]
    print(f"levels            auto={levels['auto']} "
          f"candidate={levels['candidate']} no_result={levels['no_result']}")
    print(f"candidates        {outcomes['candidate_films']} films / "
          f"{outcomes['candidate_unique_images']} independent images (share "
          f"{outcomes['candidate_rate']}, not an accuracy rate)")
    self_match = outcomes["self_match_rejections"]
    print(f"dropped           rows={outcomes['dropped_rows']} "
          f"gates={sum(v for v in outcomes['integrity_gates'].values() if v)} "
          f"self_match={'not recorded' if self_match is None else self_match}")
    print(f"video confirmations {snapshot['confirmations']['images_with_support_at_least_two']}")
    # The wording lives here, with the operator, not in the artifact the panel reads.
    for key in sorted(MEANINGS):
        print(f"note {key:12} {MEANINGS[key]}")

    if args.dry_run:
        print("dry run           nothing written")
        return 0
    try:
        write_snapshot(snapshot, args.out)
    except SnapshotError as exc:
        print(f"snapshot refused: {exc}", file=sys.stderr)
        return 2
    print(f"written           {args.out} (private, not for the repository)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
