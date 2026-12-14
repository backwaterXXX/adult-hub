"""Shadow biometric decision support for the pHash worker.

Detection runs inside the isolated ``phash_subprocess_entry`` child process
right after Stage 5 extracts ML frames, and only compact observations cross the
process boundary via JSON.  The parent ``phash_worker`` loads reference
galleries read-only, runs ``common.performer_gallery_matching.decide()``, and
logs the sanitized decision without writing to the database or failing pHash.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable

from common import db
from common.performer_gallery_matching import (
    NO_RESULT,
    FrameObservation,
    MatchSettings,
    decide,
)
from common.performer_gallery_index import decision_inputs
from common.video_face_decisions import FaceDecisionRecord, record_decision
from common.video_face_observations import FrameInput, observe_frames, read_frame

LOGGER = logging.getLogger("resolver.face_shadow")

# Gallery inputs cost a full lookalike pass (~1-2 s on 500 galleries), so reuse
# them across jobs for a short while instead of paying it per pHash job.
GALLERY_CACHE_SECONDS = 600.0
_GALLERY_CACHE: dict[str, Any] = {"inputs": None, "loaded_at": 0.0}


def face_shadow_enabled() -> bool:
    """Return True only when ``PHASH_FACE_SHADOW_ENABLED`` is explicitly true."""
    return os.getenv("PHASH_FACE_SHADOW_ENABLED", "false").strip().lower() == "true"


def collect_shadow_observations(
    frames: list[dict[str, Any]],
    detector: Any,
    *,
    settings: MatchSettings | None = None,
) -> dict[str, Any]:
    """Run face detection on Stage 5 frames and return JSON-safe observations."""
    inputs: list[FrameInput] = []
    for frame in frames:
        data = read_frame(str(frame.get("path", "")))
        if data is None:
            continue
        inputs.append(FrameInput(timestamp=float(frame.get("timestamp", 0.0)), image_bytes=data))
    observations = observe_frames(inputs, detector, settings=settings)
    return {
        "status": "ok",
        "frames": observations.summary(),
        "observations": [
            {
                "timestamp": item.timestamp,
                "embedding": list(item.embedding),
                "detector_score": item.detector_score,
                "box_min_side": item.box_min_side,
            }
            for item in observations.observations
        ],
    }


def make_shadow_callback(
    *,
    detector_factory: Callable[[], Any] | None = None,
    settings: MatchSettings | None = None,
    video_id: str = "",
) -> tuple[Callable[[list[dict[str, Any]]], None] | None, dict[str, Any]]:
    """Build a Stage 5 callback for child-side face detection, or skip safely."""
    try:
        if detector_factory is None:
            from resolver.biometric_faces import FaceExtractor

            detector = FaceExtractor()
        else:
            detector = detector_factory()
    except Exception as exc:
        return None, {"status": "skipped", "reason": type(exc).__name__}

    state: dict[str, Any] = {
        "status": "skipped",
        "reason": "no_frames_extracted",
        "video_id": str(video_id),
        "model_version": str(getattr(detector, "model_version", "unknown")),
    }

    def _callback(frames: list[dict[str, Any]]) -> None:
        identity = {"video_id": state["video_id"], "model_version": state["model_version"]}
        try:
            state.clear()
            state.update(collect_shadow_observations(frames, detector, settings=settings))
        except Exception as exc:
            state.clear()
            state.update({"status": "skipped", "reason": type(exc).__name__})
        state.update(identity)

    return _callback, state


def _load_gallery_inputs(conn: Any) -> tuple[dict[str, tuple[float, ...]], set[str]]:
    names, galleries, excluded = decision_inputs(conn)
    del names
    return galleries, excluded


def gallery_inputs_cached(
    db_url: str | None,
    *,
    gallery_loader: Callable[[Any], tuple[dict[str, tuple[float, ...]], set[str]]] | None = None,
    now: float | None = None,
) -> tuple[dict[str, tuple[float, ...]], set[str]]:
    """Gallery inputs, reloaded at most once per ``GALLERY_CACHE_SECONDS``."""
    stamp = time.monotonic() if now is None else now
    cached = _GALLERY_CACHE["inputs"]
    if cached is not None and stamp - float(_GALLERY_CACHE["loaded_at"]) < GALLERY_CACHE_SECONDS:
        return cached
    conn = db.connect(db_url)
    try:
        inputs = (gallery_loader or _load_gallery_inputs)(conn)
        conn.rollback()
    finally:
        conn.close()
    _GALLERY_CACHE["inputs"] = inputs
    _GALLERY_CACHE["loaded_at"] = stamp
    return inputs


def _reconstruct_observations(raw_observations: list[dict[str, Any]]) -> list[FrameObservation]:
    observations: list[FrameObservation] = []
    for item in raw_observations:
        observations.append(FrameObservation(
            timestamp=float(item["timestamp"]),
            embedding=tuple(float(value) for value in item["embedding"]),
            detector_score=float(item.get("detector_score", 0.0)),
            box_min_side=int(item.get("box_min_side", 0)),
        ))
    return observations


def _format_frames_summary(frames: dict[str, Any]) -> str:
    return (
        f"in={int(frames.get('frames_in', 0))},"
        f"usable={int(frames.get('faces_usable', 0))},"
        f"no_face={int(frames.get('frames_without_face', 0))},"
        f"multi={int(frames.get('frames_multiple_faces', 0))},"
        f"small={int(frames.get('frames_small_face', 0))},"
        f"invalid={int(frames.get('frames_invalid', 0))}"
    )


def store_decision(db_url: str | None, job_id: str, shadow_payload: dict[str, Any],
                   summary: dict[str, Any], *, settings: MatchSettings | None = None,
                   logger: logging.Logger | None = None) -> bool:
    """Persist the decision, never failing the pHash job when storage hiccups."""
    log = logger or LOGGER
    active = settings or MatchSettings()
    video_id = str(shadow_payload.get("video_id") or "").strip()
    if not video_id:
        return False
    try:
        record = FaceDecisionRecord.from_decision(
            job_id=job_id,
            video_id=video_id,
            model_version=str(shadow_payload.get("model_version") or "unknown"),
            threshold=active.threshold,
            required_margin=active.margin,
            decision=summary,
            frames=dict(summary.get("frames") or {}),
        )
        conn = db.connect(db_url)
        try:
            stored = record_decision(conn, record)
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Face shadow job %s decision not stored (%s)", job_id, type(exc).__name__)
        return False
    return stored


def evaluate_face_shadow(
    db_url: str | None,
    job_id: str,
    shadow_payload: dict[str, Any],
    *,
    gallery_loader: Callable[[Any], tuple[dict[str, tuple[float, ...]], set[str]]] | None = None,
    settings: MatchSettings | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Score child face observations against galleries read-only and log the decision."""
    log = logger or LOGGER
    frames_summary = dict(shadow_payload.get("frames") or {})
    if shadow_payload.get("status") != "ok":
        reason = str(shadow_payload.get("reason") or "unavailable")
        log.info("Face shadow job %s skipped (%s)", job_id, reason)
        return {"level": "skipped", "reason": reason, "frames": frames_summary}

    observations = _reconstruct_observations(shadow_payload.get("observations") or [])
    if not observations:
        decision = {"level": NO_RESULT, "reason": "no_usable_face", "score": None, "margin": None, "support": 0}
    else:
        galleries, excluded = gallery_inputs_cached(db_url, gallery_loader=gallery_loader)
        if not galleries:
            decision = {"level": NO_RESULT, "reason": "no_galleries", "score": None, "margin": None, "support": 0}
        else:
            decision = decide(
                observations,
                galleries,
                settings=settings or MatchSettings(),
                excluded_performers=excluded,
            )

    summary = {
        "level": decision.get("level", NO_RESULT),
        "reason": decision.get("reason", ""),
        # The stored row must name the performer the decision was about, otherwise
        # the shadow table cannot be used to measure how often the matcher is right.
        "performer_id": decision.get("performer_id"),
        "score": decision.get("score"),
        "margin": decision.get("margin"),
        "support": int(decision.get("support", 0) or 0),
        "frames": frames_summary,
    }
    log.info(
        "Face shadow job %s decision=%s reason=%s score=%s margin=%s support=%d frames=[%s]",
        job_id,
        summary["level"],
        summary["reason"],
        summary["score"],
        summary["margin"],
        summary["support"],
        _format_frames_summary(frames_summary),
    )
    store_decision(db_url, job_id, shadow_payload, summary, settings=settings, logger=log)
    return summary
