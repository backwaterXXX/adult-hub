"""SHADOW aggregation for all usable faces of a video, not just the largest one.

The deepseek Etap-5 report (``docs/local/raport-deepseek-etap5-multi-2412.md``)
showed that ``frames_multiple_faces`` counts *skipped* frames, not multi-face
videos, so multi-person coverage was unmeasurable. This module provides the
measurement half of that fix: a second, per-face view of the same detection pass
whose output is a set of aggregate counters only.

Deliberate limits of this SHADOW view:

* it never stores a performer id, a face embedding, a crop or a proposal; the
  only durable output is the aggregate counter ledger (a small JSON file) plus
  one structured log line, so it cannot change cast, identity records, photos
  or the ``auto`` path;
* per-face verdicts keep faces apart: two faces in one frame are two moments'
  worth of *nothing* - support is counted per distinct frame - and two people
  in one frame produce a conflict counter, never one merged track;
* every stage is bounded (faces per frame, faces per video, scoring deadline,
  external cancellation) because this runs beside live traffic.

The flag ``FACE_MULTIFACE_SHADOW_ENABLED`` defaults to off; with it off this
module is never consulted and the legacy path behaves exactly as before.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from common.performer_gallery_matching import (
    MatchSettings,
    FrameObservation,
    _distinct_moments,
    score_frames,
)

LOGGER = logging.getLogger("common.face_multiface_shadow")

ENV_ENABLED = "FACE_MULTIFACE_SHADOW_ENABLED"
ENV_MAX_FACES_PER_FRAME = "FACE_MULTIFACE_MAX_FACES_PER_FRAME"
ENV_MAX_FACES_PER_VIDEO = "FACE_MULTIFACE_MAX_FACES_PER_VIDEO"
ENV_METRICS_PATH = "FACE_MULTIFACE_SHADOW_METRICS_PATH"
LEDGER_SCHEMA_VERSION = 1
# Scoring is numpy-cheap per face, but galleries are in the thousands; checking
# cancellation between chunks keeps a stop from having to wait out a whole film.
SCORE_CHUNK = 32


def multiface_shadow_enabled() -> bool:
    """Return True only when ``FACE_MULTIFACE_SHADOW_ENABLED`` is explicitly true."""
    return os.getenv(ENV_ENABLED, "false").strip().lower() == "true"


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(value, high))


def multiface_limits() -> tuple[int, int]:
    """(faces per frame, faces per video) accepted by the SHADOW pass."""
    return (_bounded_int(ENV_MAX_FACES_PER_FRAME, 8, 1, 32),
            _bounded_int(ENV_MAX_FACES_PER_VIDEO, 120, 1, 1000))


def multiface_metrics_path() -> str:
    """Aggregate ledger file; never contains identities, ids or media."""
    from common.phash_schedule_face import face_worker_status_path

    default = str(Path(face_worker_status_path()).with_name("face-multiface-shadow-metrics.json"))
    return os.getenv(ENV_METRICS_PATH, default)


def _empty_groups() -> dict[str, dict[str, int]]:
    return {
        "frames": {"frames_in": 0, "frames_without_face": 0, "frames_multi_face": 0,
                   "frames_invalid": 0},
        "skipped": {"frames_skipped_deadline": 0, "frames_skipped_cancelled": 0,
                    "faces_below_size": 0, "faces_over_frame_limit": 0,
                    "faces_over_total_limit": 0, "faces_received": 0,
                    "faces_not_scored": 0, "legacy_ambiguous_frames": 0},
        "faces": {"faces_detected": 0, "faces_kept": 0, "faces_scored": 0,
                  "faces_below_threshold": 0, "faces_named": 0,
                  "faces_uncertain_margin": 0, "faces_lookalike_excluded": 0},
        "candidates": {"performers_named": 0, "performers_supported": 0,
                       "conflicting_frames": 0, "conflict": 0},
        "cost": {"aborted": 0},
    }


def _merge_groups(groups: dict[str, dict[str, int]], flat: dict[str, int]) -> None:
    for section in groups.values():
        for key in section:
            if key in flat:
                section[key] = int(flat[key] or 0)


def _verdict_face(item: dict[str, Any], result: dict[str, Any], settings: MatchSettings,
                  excluded_performers: Any, groups: dict[str, dict[str, int]],
                  named: dict[str, list[dict[str, Any]]]) -> None:
    """Classify one scored face; uncertain hits never join the candidate pool."""
    if result["score"] < settings.threshold:
        groups["faces"]["faces_below_threshold"] += 1
        return
    if str(result["performer_id"]) in excluded_performers:
        groups["faces"]["faces_lookalike_excluded"] += 1
        return
    if result["margin"] < settings.margin:
        groups["faces"]["faces_uncertain_margin"] += 1
        return
    groups["faces"]["faces_named"] += 1
    raw_index = item.get("frame_index")
    named.setdefault(str(result["performer_id"]), []).append({
        "frame_index": int(raw_index) if raw_index is not None else -1,
        "timestamp": float(item.get("timestamp") or 0.0),
    })


def _as_observations(chunk: list[dict[str, Any]]) -> list[FrameObservation]:
    return [FrameObservation(
        timestamp=float(item.get("timestamp") or 0.0),
        embedding=tuple(float(value) for value in item.get("embedding") or ()),
        detector_score=float(item.get("detector_score") or 0.0),
        box_min_side=int(item.get("box_min_side") or 0),
    ) for item in chunk]


def _performer_tracks(named: dict[str, list[dict[str, Any]]],
                      settings: MatchSettings) -> tuple[dict[str, int], dict[int, set[str]]]:
    """Per-performer distinct moments and which performers each frame names.

    Distinct frames only: two faces in one frame are one sighting of one
    person, never two supporting moments; two people in one frame stay in
    separate tracks.
    """
    tracks: dict[str, int] = {}
    frame_owners: dict[int, set[str]] = {}
    for performer_id, hits in named.items():
        by_frame: dict[int, float] = {}
        for hit in hits:
            by_frame.setdefault(hit["frame_index"], hit["timestamp"])
        tracks[performer_id] = _distinct_moments(list(by_frame.values()),
                                                 settings.minimum_frame_gap_seconds)
        for frame_index in by_frame:
            frame_owners.setdefault(frame_index, set()).add(performer_id)
    return tracks, frame_owners


def evaluate_multiface_faces(
    faces: Iterable[Any],
    galleries: dict[str, tuple[float, ...]],
    *,
    settings: MatchSettings | None = None,
    excluded_performers: set[str] | frozenset[str] = frozenset(),
    counters: dict[str, int] | None = None,
    deadline: float | None = None,
    cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Reduce per-face observations to aggregate counters; keeps no identities.

    ``faces`` are multiface observations (``frame_index`` and ``timestamp``
    required); ``counters`` are the child-side frame/face counters from the
    scan, folded into the same metric groups. A face is *named* only when it
    clears the threshold and the margin; margin-only hits count as uncertain
    and are rejected from the candidate pool, exactly like the matcher's rule
    for automatic assignment. Support per performer counts distinct frames
    ``minimum_frame_gap_seconds`` apart, so a second face in the same frame
    never doubles it and two different people never share a track.
    """
    settings = settings or MatchSettings()
    groups = _empty_groups()
    if counters:
        _merge_groups(groups, counters)
        groups["skipped"]["legacy_ambiguous_frames"] = int(
            counters.get("legacy_frames_multiple_faces") or 0)

    face_list = [item for item in faces if isinstance(item, dict)]
    groups["skipped"]["faces_received"] = len(face_list)
    if not face_list:
        return {"metrics": groups, "scored": 0, "aborted": False}
    if not galleries:
        groups["skipped"]["faces_not_scored"] = len(face_list)
        return {"metrics": groups, "scored": 0, "aborted": False}

    named: dict[str, list[dict[str, Any]]] = {}
    scored = 0
    aborted = False
    for start in range(0, len(face_list), SCORE_CHUNK):
        if (deadline is not None and time.monotonic() >= deadline) or (
                cancel is not None and cancel()):
            aborted = True
            break
        chunk = face_list[start:start + SCORE_CHUNK]
        results = score_frames(_as_observations(chunk), galleries, settings)
        scored += len(chunk)
        for item, result in zip(chunk, results):
            _verdict_face(item, result, settings, excluded_performers, groups, named)

    if aborted:
        groups["cost"]["aborted"] = 1
        groups["skipped"]["faces_not_scored"] = len(face_list) - scored
    groups["faces"]["faces_scored"] = scored

    tracks, frame_owners = _performer_tracks(named, settings)
    groups["candidates"]["performers_named"] = len(named)
    groups["candidates"]["performers_supported"] = sum(
        1 for moments in tracks.values() if moments >= settings.minimum_support_frames)
    conflicts = sum(1 for owners in frame_owners.values() if len(owners) >= 2)
    groups["candidates"]["conflicting_frames"] = conflicts
    groups["candidates"]["conflict"] = 1 if conflicts else 0
    return {"metrics": groups, "scored": scored, "aborted": aborted}


def record_multiface_ledger(metrics: dict[str, Any], *, path: str | None = None,
                            logger: logging.Logger | None = None,
                            now: float | None = None) -> bool:
    """Add one run's aggregate counters to the persistent ledger, atomically.

    The ledger is sums and counts only - no video ids, no performer ids, no
    timestamps per row - so it carries no identity and no migration was
    needed for it. A failure here never fails the analysis job.
    """
    log = logger or LOGGER
    target = Path(path or multiface_metrics_path())
    try:
        totals: dict[str, int] = {}
        runs = 0
        try:
            previous = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(previous, dict):
                runs = int(previous.get("runs") or 0)
                for group, section in (previous.get("totals") or {}).items():
                    if isinstance(section, dict):
                        totals.update({f"{group}.{key}": int(value)
                                       for key, value in section.items()
                                       if isinstance(value, (int, float))})
        except (OSError, ValueError):
            pass
        # totals keyed by "<group>.<key>" keeps same-named keys in different
        # groups (none today, but the ledger outlives renames).
        merged: dict[str, dict[str, int]] = {}
        for group, section in (metrics or {}).items():
            merged[str(group)] = {}
            for key, value in (section or {}).items():
                flat = f"{group}.{key}"
                merged[str(group)][str(key)] = totals.get(flat, 0) + int(value or 0)
        payload = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "updated_at": float(time.time() if now is None else now),
            "runs": runs + 1,
            "totals": merged,
        }
        from common.phash_schedule_face import publish_service_status

        publish_service_status(target, payload)
    except Exception as exc:
        log.warning("Multiface shadow ledger not written (%s)", type(exc).__name__)
        return False
    return True


def format_multiface_summary(metrics: dict[str, Any]) -> str:
    """One log-safe line: counters only, no identifiers."""
    parts = []
    for group in ("frames", "faces", "candidates", "skipped", "cost"):
        section = metrics.get(group) or {}
        if section:
            rendered = ",".join(f"{key}={int(value)}" for key, value in sorted(section.items()))
            parts.append(f"{group}[{rendered}]")
    return " ".join(parts)
