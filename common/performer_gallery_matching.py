"""Turn face observations from one video into a bounded performer decision.

This module is the decision layer the biometric plan requires before anything
may write a cast entry: a match is either unambiguous enough to be automatic,
weak enough to be only a suggestion, or absent. It holds no database code, no
model loading and no I/O, so the rules can be tested and reviewed on their own.

Callers supply already normalized embeddings (faces detected in the video) and
already normalized gallery centroids, plus the exclusion groups produced by
``tools/find_performer_lookalikes.py``. The rules come from
``docs/local/stage3-benchmark-protocol-2026-12-14.md``:

* a frame supports a performer when its cosine similarity reaches the threshold;
* automatic assignment additionally needs a margin over the runner-up gallery,
  support from several distinct moments of the video, a single winning
  performer, and a gallery outside the lookalike exclusion groups;
* everything else degrades to a suggestion or to no result, never to a guess.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

AUTO = "auto"
CANDIDATE = "candidate"
NO_RESULT = "no_result"


@dataclass(frozen=True)
class FrameObservation:
    """One detected face in one video frame."""

    timestamp: float
    embedding: tuple[float, ...]
    detector_score: float = 0.0
    box_min_side: int = 0
    # The detector box, so the face behind a decision can be shown to the person
    # reviewing it; the embedding alone cannot explain a match.
    box_xywh: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class MatchSettings:
    """Operating point; defaults follow the benchmark protocol."""

    threshold: float = 0.60
    # Every decision that named a performer on the pilot batch cleared a margin of
    # 0.20, so 0.10 gated nothing. 0.20 keeps the rule meaningful without moving
    # any decision measured so far.
    margin: float = 0.20
    minimum_support_frames: int = 2
    minimum_frame_gap_seconds: float = 1.0
    minimum_face_side: int = 64
    ambiguity_ratio: float = 0.9

    def __post_init__(self) -> None:
        if not 0.0 < self.threshold <= 1.0:
            raise ValueError("threshold must be above 0 and at most 1")
        if not 0.0 <= self.margin <= 1.0:
            raise ValueError("margin must be between 0 and 1")
        if self.minimum_support_frames < 1:
            raise ValueError("minimum_support_frames must be at least 1")
        if self.minimum_frame_gap_seconds < 0:
            raise ValueError("minimum_frame_gap_seconds cannot be negative")
        if self.minimum_face_side < 0:
            raise ValueError("minimum_face_side cannot be negative")
        if not 0.0 < self.ambiguity_ratio <= 1.0:
            raise ValueError("ambiguity_ratio must be above 0 and at most 1")


def _unit(vector) -> np.ndarray | None:
    values = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(values))
    if not np.isfinite(norm) or norm <= 0.0 or not np.isfinite(values).all():
        return None
    return values / norm


def score_frames(frames: list[FrameObservation], galleries: dict[str, tuple[float, ...]],
                 settings: MatchSettings) -> list[dict]:
    """Score every usable frame against every gallery, best first.

    Frames without a usable embedding, below the detector size floor or with a
    gallery set that has inconsistent dimensions are skipped rather than forced
    into a decision.
    """
    gallery_ids = list(galleries)
    if not gallery_ids:
        return []
    matrix = []
    dimensions = set()
    for performer_id in gallery_ids:
        unit = _unit(galleries[performer_id])
        if unit is None:
            return []
        dimensions.add(unit.size)
        matrix.append(unit)
    if len(dimensions) != 1:
        return []
    gallery_matrix = np.asarray(matrix, dtype=np.float32)

    scored = []
    for frame in frames:
        if settings.minimum_face_side and frame.box_min_side < settings.minimum_face_side:
            continue
        unit = _unit(frame.embedding)
        if unit is None or unit.size != gallery_matrix.shape[1]:
            continue
        similarities = gallery_matrix @ unit
        order = np.argsort(similarities)[::-1]
        best = int(order[0])
        runner_up = int(order[1]) if len(order) > 1 else best
        scored.append({
            "timestamp": float(frame.timestamp),
            "detector_score": float(frame.detector_score),
            "performer_id": gallery_ids[best],
            "score": float(similarities[best]),
            "runner_up_performer_id": gallery_ids[runner_up],
            "runner_up_score": float(similarities[runner_up]),
            "margin": float(similarities[best] - similarities[runner_up]),
        })
    return scored


def select_moment_timestamps(timestamps: list[float], gap: float) -> list[float]:
    """The stamps that are separate moments of the film, oldest first.

    This is the selection the support count is built from, exposed so the durable
    evidence ledger applies the *same* walk instead of inventing its own: two
    implementations of "one second apart" drift, and a drift here would mean a
    reviewer certifying moments the matcher never counted.
    """
    if gap <= 0:
        return sorted(float(stamp) for stamp in timestamps)
    moments: list[float] = []
    last = None
    for timestamp in sorted(float(stamp) for stamp in timestamps):
        if last is None or timestamp - last >= gap:
            moments.append(timestamp)
            last = timestamp
    return moments


def _distinct_moments(timestamps: list[float], gap: float) -> int:
    """Count supports that are at least ``gap`` seconds apart."""
    return len(select_moment_timestamps(timestamps, gap))


def decide(frames: list[FrameObservation], galleries: dict[str, tuple[float, ...]], *,
           settings: MatchSettings | None = None,
           excluded_performers: set[str] | frozenset[str] = frozenset()) -> dict:
    """Return the decision level for one video and the reason behind it."""
    settings = settings or MatchSettings()
    scored = score_frames(frames, galleries, settings)
    if not scored:
        return {"level": NO_RESULT, "performer_id": None, "reason": "no_usable_face",
                "support": 0, "score": None, "margin": None}

    supporting = [frame for frame in scored if frame["score"] >= settings.threshold]
    if not supporting:
        best = max(scored, key=lambda frame: frame["score"])
        return {"level": NO_RESULT, "performer_id": None, "reason": "below_threshold",
                "support": 0, "score": round(best["score"], 4),
                "margin": round(best["margin"], 4),
                "closest_performer_id": best["performer_id"]}

    per_performer: dict[str, list[dict]] = {}
    for frame in supporting:
        per_performer.setdefault(frame["performer_id"], []).append(frame)

    ranked = sorted(per_performer.items(),
                    key=lambda item: (len(item[1]), max(frame["score"] for frame in item[1])),
                    reverse=True)
    winner_id, winner_frames = ranked[0]
    rival_id = ranked[1][0] if len(ranked) > 1 else None
    support = _distinct_moments([frame["timestamp"] for frame in winner_frames],
                                settings.minimum_frame_gap_seconds)
    best_frame = max(winner_frames, key=lambda frame: frame["score"])
    result = {
        "performer_id": winner_id,
        "reason": "",
        "support": support,
        "score": round(best_frame["score"], 4),
        "margin": round(best_frame["margin"], 4),
        # The moment the score came from: the reviewer must see this frame, not
        # whichever face in the video happened to be the largest.
        "timestamp": round(float(best_frame["timestamp"]), 3),
        "frames_considered": len(scored),
        "runner_up_performer_id": best_frame["runner_up_performer_id"],
    }

    if rival_id is not None and len(per_performer[rival_id]) >= len(winner_frames):
        return {**result, "level": NO_RESULT, "reason": "conflicting_performers"}
    if winner_id in excluded_performers:
        return {**result, "level": NO_RESULT, "reason": "lookalike_group"}
    if best_frame["margin"] < settings.margin:
        return {**result, "level": CANDIDATE, "reason": "margin_too_small"}
    if support < settings.minimum_support_frames:
        return {**result, "level": CANDIDATE, "reason": "single_moment_support"}
    return {**result, "level": AUTO, "reason": "unambiguous"}
