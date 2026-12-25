#!/usr/bin/env python3
"""Backfill artwork measurements for historical ``unknown`` provenance rows.

Usage:
    python3 tools/backfill_artwork_metadata.py scan \
        --database-url "$ADULT_HUB_BACKFILL_DATABASE_URL" \
        --media-dir /media/adult --limit 500 --plan-out /tmp/backfill-plan.json
    python3 tools/backfill_artwork_metadata.py apply \
        --database-url "$ADULT_HUB_BACKFILL_DATABASE_URL" \
        --media-dir /media/adult \
        --plan /tmp/backfill-plan.json --plan-id <plan_id> --apply-limit 25

The tool measures the exact bytes currently published under each
``synced_files.file_path`` (SHA-256 plus pixel width/height) and fills only
the three measurement columns of rows whose ``artwork_source`` is still the
historical ``unknown`` and whose measurements are all NULL. ``artwork_source``
is never changed by this tool: no durable, independent evidence exists in the
repository that ties any historical file to a specific publication (see
``SOURCE_RESOLUTION_NOTE``), and guessing a source - or propagating a source
between films that merely share bytes - is exactly what the provenance
contract forbids.

What is missing for a source resolution: a publication-time record that binds
video id + stored file_path + the exact published bytes (SHA-256) + the
originating URL/provider message id + timestamp, written atomically with the
file publication itself. Only ``record_artwork_metadata`` (0.8.14+) produces
such claims, and only for rows published after migration 0054. Historical
rows predate every label, so they stay ``unknown``.

Modes and safety:
- ``scan`` is the default mode and is a verified READ ONLY dry run. Each
  batch is fetched in its own short READ ONLY transaction (``SET TRANSACTION
  READ ONLY`` + ``SHOW transaction_read_only`` confirmed + statement
  timeout); file measurement happens between transactions, so no scan ever
  holds database locks while reading the media catalog. Nothing is written to
  the database or to any cache, no image is downloaded, and no media file is
  created, modified or removed.
- Batches are deterministic keyset portions over the ``synced_files`` primary
  key ``file_path`` (``WHERE file_path > cursor ORDER BY file_path LIMIT
  n``). ``--cursor-out`` writes the resume cursor, ``--after-cursor`` reads
  it; ``--max-rows`` bounds a full pass. Batch-level and run-level content
  uniqueness are reported separately.
- ``apply`` is explicit and writes only for an approved small batch: it takes
  a plan document (``plan_version``, ``plan_id``, entries), requires the
  matching ``--plan-id``, refuses a plan whose ``media_dir`` differs, and caps
  ``--apply-limit`` at ``MAX_APPLY_LIMIT`` (25; the scan-side ``--limit`` is
  not an apply knob). Every entry re-verifies the
  file (path safety, regular file, size, decodability, placeholder/black/
  bumper rules, SHA-256 and dimensions against the plan) and the row (owner
  ``video_id`` and the exact expected NULL-measurement state) inside one short
  transaction, then issues a conditional UPDATE keyed on file_path, video_id
  and the expected state. A changed file, a re-assigned video_id, a row that
  moved on (including an R2 invalidation or a concurrent publication) or a
  zero-rowcount update is reported as a conflict and never overwritten.

The database URL must be given explicitly (``--database-url`` or
``ADULT_HUB_BACKFILL_DATABASE_URL``); the tool never falls back to the
application connection, ``.env`` or any default database.

Output is one aggregate JSON document on stdout: counters, skip/review
reasons, an ``eligibility_preview`` (how much verified ``unknown``-source
content reaches the pilot's 480 px floor, as measurement evidence only - no
source is ever implied or changed by it) and a cursor fingerprint - never
titles, URLs, identifiers or raw bytes. The plan document (when
``--plan-out`` is given) is written mode 0600 because it carries stored paths;
it is an operator artifact, not a cache.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import psycopg  # noqa: E402 - the checkout is added to sys.path above

from common.artwork_placeholder import looks_like_placeholder  # noqa: E402
from common.image_utils import (  # noqa: E402
    compute_content_dhash,
    is_black_image,
    is_bumper_hash,
    load_bumper_hashes,
    resolve_bumper_cache_path,
)
from sync.artwork_metadata import (  # noqa: E402
    ARTWORK_SOURCE_UNKNOWN,
    artwork_metadata_from_bytes,
)
from sync.media_files import resolve_media_path  # noqa: E402

DEFAULT_STATEMENT_TIMEOUT = 30
MAX_STATEMENT_TIMEOUT = 300
DEFAULT_SCAN_LIMIT = 500
MAX_SCAN_LIMIT = 5000
DEFAULT_APPLY_LIMIT = 25
MAX_APPLY_LIMIT = 25
MAX_FILE_BYTES_DEFAULT = 8 * 1024 * 1024
MAX_PIXELS_DEFAULT = 20_000_000
MAX_SIDE_DEFAULT = 8192
BUMPER_MAX_DISTANCE = 4
PLAN_VERSION = 1
DATABASE_URL_ENV = "ADULT_HUB_BACKFILL_DATABASE_URL"
# Resolution bands mirror the SHADOW pilot floor in
# tools/preview_artwork_face_quality.py: longer side, 480 px floor,
# 960 px high band.
RESOLUTION_FLOOR_PX = 480
HIGH_RESOLUTION_PX = 960
ELIGIBILITY_BANDS = ("lt_480", "480_959", "ge_960")

# Every file-level rejection stage, in evaluation order. Counters are
# mutually exclusive: a row is counted once, at its first failure.
FILE_SKIP_REASONS = (
    "unsafe_path",
    "file_missing",
    "special_file",
    "file_too_large",
    "unreadable",
    "corrupt_image",
    "side_too_large",
    "pixel_limit_exceeded",
    "placeholder_image",
    "black_image",
    "bumper_cache_unavailable",
    "known_bumper",
)
REVIEW_REASONS = (
    "partial_measurements",
    "measurements_conflict",
    "existing_unverifiable",
    "labeled_without_measurements",
)

SOURCE_RESOLUTION_NOTE = (
    "No source was resolved: the repository holds no durable, independent "
    "evidence tying a historical file to a specific publication (video id + "
    "stored path + identical bytes + origin URL/message id + timestamp at "
    "publication time). Measurement backfill leaves artwork_source='unknown'; "
    "sources are never propagated between films by a shared hash."
)
ELIGIBILITY_PREVIEW_NOTE = (
    "Counts only verified measurements of rows whose artwork_source is still "
    "'unknown', bucketed by the longer image side at the pilot's 480 px floor. "
    "It measures what bytes exist, never where they came from: no count here "
    "is evidence of a publication source and nothing here authorizes a source "
    "change or a media download."
)


@dataclass(frozen=True)
class MeasurementLimits:
    max_file_bytes: int
    max_pixels: int
    max_side: int


def _read_capped(path: Path, limits: MeasurementLimits):
    """Return ``(reason, data)``; ``data`` is at most ``max_file_bytes``."""
    try:
        declared_size = path.stat().st_size
    except OSError:
        return "unreadable", None
    if declared_size > limits.max_file_bytes:
        return "file_too_large", None
    try:
        data = path.read_bytes()
    except OSError:
        return "unreadable", None
    if len(data) > limits.max_file_bytes:
        return "file_too_large", None
    return None, data


def _content_reason(data: bytes, limits: MeasurementLimits):
    """Return ``(reason, measurement|None)`` from decode to content gates."""
    measurement = artwork_metadata_from_bytes(data)
    if measurement is None:
        return "corrupt_image", None
    width, height = int(measurement["width"]), int(measurement["height"])
    if max(width, height) > limits.max_side:
        return "side_too_large", None
    if width * height > limits.max_pixels:
        return "pixel_limit_exceeded", None
    if looks_like_placeholder(data):
        return "placeholder_image", None
    if is_black_image(data):
        return "black_image", None
    return None, measurement


def measure_artwork_file(stored_path: str, media_dir: Path, *,
                         limits: MeasurementLimits,
                         bumper_hashes: Optional[set]):
    """Measure one published file: ``(reason, None)`` or ``(None, measurement)``.

    ``file_path`` semantics follow the existing ``sync.media_files``
    boundary: stored values are relative to the media directory (legacy
    ``/media/adult/`` prefixes and absolute paths are normalized there),
    symlinks and escapes are refused, and only ``.jpg`` results are accepted.
    The SHA-256 covers the final bytes without any re-encoding. Exactly one
    image is held in memory at a time.
    """
    try:
        path = resolve_media_path(stored_path, media_dir)
    except (ValueError, OSError):
        return "unsafe_path", None
    try:
        mode = path.stat().st_mode
    except OSError:
        return "file_missing", None
    if not stat.S_ISREG(mode):
        return "special_file", None
    reason, data = _read_capped(path, limits)
    if reason is not None:
        return reason, None
    try:
        reason, measurement = _content_reason(data, limits)
        if reason is None:
            if bumper_hashes is None:
                reason = "bumper_cache_unavailable"
            elif is_bumper_hash(compute_content_dhash(data), bumper_hashes,
                                max_distance=BUMPER_MAX_DISTANCE):
                reason = "known_bumper"
    finally:
        data = None
    return reason, measurement


def load_bumper_hashes_for_run(explicit_path: Optional[str]):
    """The known-bumper hash set, or None when no cache file exists.

    None (no cache anywhere) fails closed: an image that cannot be checked
    against known bumpers is not measured. An existing but empty or
    contract-mismatched cache yields an empty set, which the local bumper rule
    itself treats as "no known bumpers", exactly like ``sync.thumbnails``.
    """
    path = Path(explicit_path) if explicit_path else resolve_bumper_cache_path()
    if path is None or not path.is_file():
        return None
    return load_bumper_hashes(path)


def _all_present(sha, width, height) -> bool:
    return sha is not None and width is not None and height is not None


def _any_present(sha, width, height) -> bool:
    return sha is not None or width is not None or height is not None


def classify_row(row: tuple, *, media_dir: Path, limits: MeasurementLimits,
                 bumper_hashes: Optional[set]) -> dict:
    """Fold one ``synced_files`` row into a verdict.

    Verdicts: ``plan`` (unknown row, all measurements NULL, file verified -
    eligible for a measurement backfill), ``skip`` (a labeled row - sources
    other than ``unknown`` are never measured, so even values that would
    disagree with the bytes stay a skip and never reach review; only a labeled
    row with all measurement columns NULL goes to review as
    ``labeled_without_measurements`` - or an unknown row whose existing
    measurements already agree with the bytes) and ``review`` (partial or
    conflicting data on an unknown row that a person must verify). Existing
    labels and measurements are never proposed for a write.
    """
    file_path, video_id, source, sha, width, height = row
    if source != ARTWORK_SOURCE_UNKNOWN:
        if not _any_present(sha, width, height):
            return {"verdict": "review", "reason": "labeled_without_measurements"}
        return {"verdict": "skip", "reason": "labeled_source"}
    if _any_present(sha, width, height) and not _all_present(sha, width, height):
        return {"verdict": "review", "reason": "partial_measurements"}
    reason, measurement = measure_artwork_file(file_path, media_dir,
                                                limits=limits,
                                                bumper_hashes=bumper_hashes)
    if reason is not None:
        if _any_present(sha, width, height):
            return {"verdict": "review", "reason": "existing_unverifiable"}
        return {"verdict": "skip", "reason": reason}
    if _all_present(sha, width, height):
        consistent = (sha == measurement["sha256"]
                      and int(width) == measurement["width"]
                      and int(height) == measurement["height"])
        if consistent:
            return {"verdict": "skip", "reason": "measurements_consistent",
                    "width": int(width), "height": int(height)}
        return {"verdict": "review", "reason": "measurements_conflict"}
    return {"verdict": "plan", "reason": None, "video_id": video_id,
            "file_path": file_path, "measured": measurement}


def build_plan_id(media_dir: str, entries: list) -> str:
    canonical = json.dumps({"media_dir": media_dir, "entries": entries},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_plan(media_dir: Path, entries: list, cursor_after: str) -> dict:
    """The approved-batch document; deterministic for identical content."""
    media_dir_value = str(media_dir)
    return {
        "plan_version": PLAN_VERSION,
        "plan_id": build_plan_id(media_dir_value, entries),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "media_dir": media_dir_value,
        "cursor_after": cursor_after,
        "entries": entries,
    }


_SCAN_SQL = (
    "SELECT file_path, video_id, artwork_source, artwork_sha256,"
    " artwork_width, artwork_height"
    " FROM synced_files WHERE file_path > %s ORDER BY file_path LIMIT %s"
)


def _fetch_batch(conn, cursor_after: str, limit: int, statement_timeout: int) -> list:
    """One short READ ONLY transaction: confirm, bound, fetch, release."""
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('statement_timeout', %s, true)",
                     (f"{statement_timeout}s",))
        confirmed = str(conn.execute("SHOW transaction_read_only").fetchone()[0]).lower()
        if confirmed != "on":
            raise RuntimeError("PostgreSQL did not confirm a read-only transaction")
        rows = conn.execute(_SCAN_SQL, (cursor_after, limit)).fetchall()
    return [tuple(row) for row in rows]


def _count_content(sha: str, batch_unique: set, run_unique: dict) -> int:
    """Register one measured content; 1 when this sha was already seen in the run."""
    batch_unique.add(sha)
    if sha in run_unique:
        run_unique[sha] += 1
        return 1
    run_unique[sha] = 1
    return 0


def _eligibility_band(width: int, height: int) -> str:
    """Band of the longer image side, aligned with the pilot's 480 px floor."""
    long_side = max(int(width), int(height))
    if long_side >= HIGH_RESOLUTION_PX:
        return "ge_960"
    if long_side >= RESOLUTION_FLOOR_PX:
        return "480_959"
    return "lt_480"


def _record_eligibility(eligibility_records: dict, eligibility_contents: dict,
                        band: str, sha: str) -> None:
    """Count one verified unknown-source image, by record and by unique content."""
    eligibility_records[band] += 1
    eligibility_contents[band].add(sha)


def _record_outcome(outcome: dict, row_sha: Optional[str], counters: dict,
                    batch_unique: set, run_unique: dict,
                    eligibility_records: Optional[dict] = None,
                    eligibility_contents: Optional[dict] = None) -> tuple:
    """Fold one row verdict into the counters; returns ``(entry|None, duplicate)``."""
    counters["rows_scanned"] += 1
    verdict, reason = outcome["verdict"], outcome["reason"]
    if verdict == "plan":
        sha = outcome["measured"]["sha256"]
        counters["planned"] += 1
        counters["files_measured"] += 1
        if eligibility_records is not None and eligibility_contents is not None:
            _record_eligibility(eligibility_records, eligibility_contents,
                                _eligibility_band(outcome["measured"]["width"],
                                                  outcome["measured"]["height"]), sha)
        duplicate = _count_content(sha, batch_unique, run_unique)
        entry = {"file_path": outcome["file_path"], "video_id": outcome["video_id"],
                 "expected": {"artwork_source": ARTWORK_SOURCE_UNKNOWN,
                              "artwork_sha256": None, "artwork_width": None,
                              "artwork_height": None},
                 "measured": {"sha256": sha, "width": outcome["measured"]["width"],
                              "height": outcome["measured"]["height"]}}
        return entry, duplicate
    if verdict == "skip":
        counters["skipped_total"] += 1
        counters["skip_reasons"][reason] += 1
        duplicate = 0
        if reason == "measurements_consistent":
            counters["files_measured"] += 1
            if eligibility_records is not None and eligibility_contents is not None:
                _record_eligibility(eligibility_records, eligibility_contents,
                                    _eligibility_band(outcome["width"], outcome["height"]),
                                    str(row_sha))
            duplicate = _count_content(str(row_sha), batch_unique, run_unique)
        return None, duplicate
    counters["review_total"] += 1
    counters["review_reasons"][reason] += 1
    return None, 0


def run_scan(database_url: str, media_dir: Path, *, limits: MeasurementLimits,
             bumper_hashes: Optional[set], limit: int, max_rows: int,
             cursor_after: str, statement_timeout: int) -> tuple:
    """Dry-run pass: deterministic keyset batches, no writes anywhere."""
    counters = {
        "rows_scanned": 0,
        "planned": 0,
        "skipped_total": 0,
        "review_total": 0,
        "skip_reasons": dict.fromkeys(FILE_SKIP_REASONS + ("labeled_source",
                                                           "measurements_consistent"), 0),
        "review_reasons": dict.fromkeys(REVIEW_REASONS, 0),
        "files_measured": 0,
    }
    entries: list = []
    batch_unique: set = set()
    run_unique: dict = {}
    eligibility_records: dict = dict.fromkeys(ELIGIBILITY_BANDS, 0)
    eligibility_contents: dict = {band: set() for band in ELIGIBILITY_BANDS}
    duplicate_records = 0
    cursor = cursor_after
    complete = False
    with psycopg.connect(database_url, connect_timeout=10) as conn:
        while True:
            fetch = limit
            if max_rows:
                remaining = max_rows - counters["rows_scanned"]
                if remaining <= 0:
                    break
                # Hard cap: never fetch or measure more rows than remain
                # under --max-rows, even when --limit is larger.
                fetch = min(limit, remaining)
            batch = _fetch_batch(conn, cursor, fetch, statement_timeout)
            if not batch:
                complete = True
                break
            batch_unique = set()
            for row in batch:
                outcome = classify_row(row, media_dir=media_dir, limits=limits,
                                       bumper_hashes=bumper_hashes)
                entry, duplicate = _record_outcome(
                    outcome, row[3], counters, batch_unique, run_unique,
                    eligibility_records=eligibility_records,
                    eligibility_contents=eligibility_contents)
                duplicate_records += duplicate
                if entry is not None:
                    entries.append(entry)
            cursor = batch[-1][0]
            if len(batch) < fetch:
                complete = True
                break
    shared_groups = sum(1 for count in run_unique.values() if count > 1)
    totals_consistent = (
        counters["rows_scanned"]
        == counters["planned"] + counters["skipped_total"] + counters["review_total"]
        and sum(counters["skip_reasons"].values()) == counters["skipped_total"]
        and sum(counters["review_reasons"].values()) == counters["review_total"]
    )
    report = {
        "mode": "scan",
        "ok": True,
        "read_only_verified": True,
        "statement_timeout_seconds": statement_timeout,
        "limits": {"max_file_bytes": limits.max_file_bytes,
                   "max_pixels": limits.max_pixels, "max_side": limits.max_side},
        "bumper_cache": {"available": bumper_hashes is not None,
                         "hash_count": len(bumper_hashes) if bumper_hashes else 0},
        "rows": counters,
        "content": {
            "files_measured": counters["files_measured"],
            "unique_contents_batch": len(batch_unique),
            "unique_contents_run": len(run_unique),
            "duplicate_records": duplicate_records,
            "shared_image_groups": shared_groups,
        },
        "source_resolution": {"sources_with_evidence": 0, "source_changes_planned": 0,
                              "note": SOURCE_RESOLUTION_NOTE},
        "eligibility_preview": {
            "note": ELIGIBILITY_PREVIEW_NOTE,
            "resolution_bands_px": {"side": "longer image side",
                                    "floor": RESOLUTION_FLOOR_PX,
                                    "high": HIGH_RESOLUTION_PX},
            "records_by_band": dict(eligibility_records),
            "unique_contents_by_band": {band: len(eligibility_contents[band])
                                        for band in ELIGIBILITY_BANDS},
            "records_ge_floor": (eligibility_records["480_959"]
                                 + eligibility_records["ge_960"]),
            "unique_contents_ge_floor": len(eligibility_contents["480_959"]
                                            | eligibility_contents["ge_960"]),
        },
        "cursor": {
            # Fingerprint only: raw stored paths never appear on stdout. The
            # resume value lives in the 0600 --cursor-out file and the plan.
            "fingerprint": hashlib.sha256(cursor.encode()).hexdigest()[:12] if cursor else None,
            "complete": complete,
        },
        "plan_entries": len(entries),
        "totals_consistent": bool(totals_consistent),
    }
    return report, entries, cursor


_CHECK_ROW_SQL = (
    "SELECT video_id, artwork_source, artwork_sha256, artwork_width, artwork_height"
    " FROM synced_files WHERE file_path = %s"
)
_UPDATE_SQL = (
    "UPDATE synced_files SET artwork_sha256 = %s, artwork_width = %s,"
    " artwork_height = %s"
    " WHERE file_path = %s AND video_id IS NOT DISTINCT FROM %s"
    " AND artwork_source = 'unknown' AND artwork_sha256 IS NULL"
    " AND artwork_width IS NULL AND artwork_height IS NULL"
)


def _row_verdict(row: tuple, entry: dict) -> tuple:
    """Classify the freshly read row against the plan entry's expectations."""
    video_id, source, sha, width, height = row
    measured = entry["measured"]
    if video_id != entry["video_id"]:
        return "conflict", "owner_changed"
    if source != ARTWORK_SOURCE_UNKNOWN:
        return "conflict", "source_changed"
    if _all_present(sha, width, height):
        if (sha == measured["sha256"] and int(width) == measured["width"]
                and int(height) == measured["height"]):
            return "already_applied", None
        return "conflict", "state_changed"
    if _any_present(sha, width, height):
        return "conflict", "state_changed"
    return None, None


def apply_entry(conn, entry: dict, *, media_dir: Path, limits: MeasurementLimits,
                bumper_hashes: Optional[set], statement_timeout: int) -> tuple:
    """Re-verify file and row, then conditionally update exactly this record.

    Returns ``(outcome, reason)`` with outcome in ``applied``, ``already_applied``
    or ``conflict``. Every check runs before the short write transaction; the
    conditional UPDATE restates the full expected state so a file swap, a
    re-assigned video_id, an R2 invalidation or any concurrent publication
    results in a reported conflict instead of an overwrite.
    """
    file_path = entry["file_path"]
    reason, measurement = measure_artwork_file(file_path, media_dir, limits=limits,
                                                bumper_hashes=bumper_hashes)
    if reason is not None:
        return "conflict", f"file_{reason}"
    measured = entry["measured"]
    if (measurement["sha256"] != measured["sha256"]
            or int(measurement["width"]) != int(measured["width"])
            or int(measurement["height"]) != int(measured["height"])):
        return "conflict", "file_changed"
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('statement_timeout', %s, true)",
                         (f"{statement_timeout}s",))
            row = conn.execute(_CHECK_ROW_SQL, (file_path,)).fetchone()
            if row is None:
                return "conflict", "row_missing"
            verdict, reason = _row_verdict(tuple(row), entry)
            if verdict is not None:
                return verdict, reason
            cur = conn.execute(_UPDATE_SQL,
                               (measured["sha256"], measured["width"],
                                measured["height"], file_path, entry["video_id"]))
            if getattr(cur, "rowcount", 0) == 1:
                return "applied", None
            return "conflict", "concurrent_write"
    except Exception:
        return "conflict", "database_error"


def _validate_plan_entries(entries: list) -> None:
    """Fail cleanly on structurally broken plan entries (never a KeyError).

    Messages carry only the entry index and the key name: stored paths and
    values are not echoed.
    """
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"plan entry {index} is not a JSON object")
        for key in ("file_path", "video_id"):
            value = entry.get(key)
            if not isinstance(value, str) or not value:
                raise ValueError(f"plan entry {index} lacks a non-empty string {key}")
        measured = entry.get("measured")
        if not isinstance(measured, dict):
            raise ValueError(f"plan entry {index} lacks a measured object")
        sha = measured.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64:
            raise ValueError(f"plan entry {index} has a malformed measured.sha256")
        for key in ("width", "height"):
            value = measured.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"plan entry {index} has a malformed measured.{key}")


def run_apply(database_url: str, media_dir: Path, *, plan: dict, plan_id: str,
              limit: int, limits: MeasurementLimits,
              bumper_hashes: Optional[set], statement_timeout: int) -> dict:
    """Apply one approved plan batch; at most ``limit`` (<= 25) records."""
    if limit < 1 or limit > MAX_APPLY_LIMIT:
        raise ValueError(f"apply limit must be between 1 and {MAX_APPLY_LIMIT}")
    if plan.get("plan_version") != PLAN_VERSION:
        raise ValueError("unsupported plan_version")
    entries = plan.get("entries") or []
    if not isinstance(entries, list):
        raise ValueError("plan entries must be a list")
    expected_id = build_plan_id(str(plan.get("media_dir", "")), entries)
    if expected_id != plan_id:
        raise ValueError("plan_id does not match the plan content")
    if Path(str(plan.get("media_dir", ""))).resolve() != media_dir.resolve():
        raise ValueError("plan media_dir differs from --media-dir")
    _validate_plan_entries(entries)
    batch = entries[:limit]
    deferred = len(entries) - len(batch)
    outcomes = {"applied": 0, "already_applied": 0}
    conflicts = dict.fromkeys([f"file_{reason}" for reason in FILE_SKIP_REASONS], 0)
    conflicts.update({"file_changed": 0, "owner_changed": 0, "source_changed": 0,
                      "state_changed": 0, "row_missing": 0, "concurrent_write": 0,
                      "database_error": 0})
    with psycopg.connect(database_url, connect_timeout=10) as conn:
        for entry in batch:
            outcome, reason = apply_entry(conn, entry, media_dir=media_dir,
                                          limits=limits, bumper_hashes=bumper_hashes,
                                          statement_timeout=statement_timeout)
            if outcome == "conflict":
                conflicts[reason] = conflicts.get(reason, 0) + 1
            else:
                outcomes[outcome] += 1
    conflict_total = sum(conflicts.values())
    return {
        "mode": "apply",
        "ok": True,
        "read_only_verified": False,
        "plan_id": plan_id,
        "limit": limit,
        "entries_in_plan": len(entries),
        "processed": len(batch),
        "deferred": deferred,
        "outcomes": outcomes,
        "conflicts": {key: value for key, value in conflicts.items() if value},
        "conflict_total": conflict_total,
        "statement_timeout_seconds": statement_timeout,
        "totals_consistent": bool(len(batch) == sum(outcomes.values()) + conflict_total
                                  and deferred + len(batch) == len(entries)),
    }


def _resolve_database_url(args) -> str:
    url = (args.database_url or os.environ.get(DATABASE_URL_ENV) or "").strip()
    if not url:
        raise ValueError("an explicit --database-url (or "
                         f"{DATABASE_URL_ENV}) is required; the application "
                         "connection, .env and default databases are never used")
    return url


def _error(message: str) -> str:
    return json.dumps({"error": message}, sort_keys=True)


def _read_cursor(path: Optional[Path]) -> str:
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        raise ValueError("the cursor file could not be read") from None


def _write_cursor(path: Path, value: str) -> None:
    try:
        path.write_text(value, encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        raise ValueError("the cursor file could not be written") from None


def _write_plan(path: Path, plan: dict) -> None:
    try:
        path.write_text(json.dumps(plan, sort_keys=True, indent=2), encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        raise ValueError("the plan file could not be written") from None


def _load_plan(path: Path) -> dict:
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("the plan file could not be read") from None
    if not isinstance(plan, dict):
        raise ValueError("the plan file is not a JSON object")
    return plan


def _common_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--database-url", default=None,
                        help=f"explicit database URL (or ${DATABASE_URL_ENV}); no defaults")
    parser.add_argument("--media-dir", required=True, type=Path,
                        help="media catalog root that stored file_path values resolve against")
    parser.add_argument("--statement-timeout", type=int, default=DEFAULT_STATEMENT_TIMEOUT,
                        help="seconds allowed per statement (1-300)")
    parser.add_argument("--max-file-bytes", type=int, default=MAX_FILE_BYTES_DEFAULT)
    parser.add_argument("--max-pixels", type=int, default=MAX_PIXELS_DEFAULT)
    parser.add_argument("--max-side", type=int, default=MAX_SIDE_DEFAULT)
    parser.add_argument("--bumper-cache", default=None,
                        help="explicit bumper dHash cache file; defaults to the "
                             "existing local cache lookup (fail-closed when absent)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backfill_artwork_metadata.py",
        description="Measure historical unknown-provenance poster bytes and "
                    "(apply, <=25 rows per approved plan) fill only the missing "
                    "SHA-256/width/height columns; artwork_source is never changed.",
        epilog="scan is the default mode and is a verified READ ONLY dry run with no "
               "database, cache or media writes. apply requires --plan and --plan-id "
               "and re-verifies every file and row before a conditional UPDATE.",
    )
    parser.add_argument("command", nargs="?", choices=("scan", "apply"), default="scan",
                        help="scan (default, dry run) or apply (explicit, capped)")
    _common_parser(parser)
    parser.add_argument("--limit", type=int, default=DEFAULT_SCAN_LIMIT,
                        help=f"scan rows per batch (1-{MAX_SCAN_LIMIT})")
    parser.add_argument("--max-rows", type=int, default=0,
                        help="total scan rows in this pass (0 = until exhausted)")
    parser.add_argument("--after-cursor", type=Path, default=None,
                        help="file holding the resume cursor value")
    parser.add_argument("--cursor-out", type=Path, default=None,
                        help="file to write the resume cursor value (mode 0600)")
    parser.add_argument("--plan-out", type=Path, default=None,
                        help="scan: file to write the plan document for a later apply")
    parser.add_argument("--plan", type=Path, default=None, help="apply: plan document")
    parser.add_argument("--plan-id", default=None, help="apply: expected plan identifier")
    parser.add_argument("--apply-limit", dest="apply_limit", type=int,
                        default=DEFAULT_APPLY_LIMIT,
                        help=f"apply rows per approved plan (1-{MAX_APPLY_LIMIT})")
    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except ValueError as exc:
        print(_error(str(exc)), file=sys.stderr)
        return 2
    except psycopg.Error as exc:
        # psycopg error text can carry connection details; only the type is safe
        # to surface, so the raw message is deliberately not printed.
        print(_error(f"the database operation failed ({type(exc).__name__})"),
              file=sys.stderr)
        return 3


def _run(args) -> int:
    media_dir = args.media_dir
    if not media_dir.is_dir():
        raise ValueError("the media directory is unavailable")
    statement_timeout = max(1, min(int(args.statement_timeout), MAX_STATEMENT_TIMEOUT))
    limits = MeasurementLimits(max_file_bytes=int(args.max_file_bytes),
                               max_pixels=int(args.max_pixels),
                               max_side=int(args.max_side))
    if limits.max_file_bytes < 1 or limits.max_pixels < 1 or limits.max_side < 1:
        raise ValueError("measurement limits must be positive")
    database_url = _resolve_database_url(args)
    bumper_hashes = load_bumper_hashes_for_run(args.bumper_cache)
    if args.command == "apply":
        if args.plan is None or not args.plan_id:
            raise ValueError("apply requires --plan and --plan-id")
        plan = _load_plan(args.plan)
        report = run_apply(database_url, media_dir, plan=plan,
                           plan_id=str(args.plan_id),
                           limit=int(args.apply_limit), limits=limits,
                           bumper_hashes=bumper_hashes,
                           statement_timeout=statement_timeout)
        print(json.dumps(report, sort_keys=True))
        return 0
    limit = max(1, min(int(args.limit), MAX_SCAN_LIMIT))
    max_rows = max(0, int(args.max_rows))
    cursor_after = _read_cursor(args.after_cursor)
    report, entries, cursor = run_scan(database_url, media_dir, limits=limits,
                                       bumper_hashes=bumper_hashes, limit=limit,
                                       max_rows=max_rows, cursor_after=cursor_after,
                                       statement_timeout=statement_timeout)
    if args.plan_out is not None:
        _write_plan(args.plan_out, build_plan(media_dir, entries, cursor))
    if args.cursor_out is not None:
        _write_cursor(args.cursor_out, cursor)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
