"""Keep the decision the shadow matcher took for one pHash job.

Only the outcome is stored - level, reason, score, margin, support and the frame
counters - never a face embedding, image or URL. That keeps the table useful for
measuring the matcher over thousands of films while the biometric plan's rule
("never persist face vectors") still holds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ALLOWED_LEVELS = ("auto", "candidate", "no_result")


@dataclass(frozen=True)
class FaceDecisionRecord:
    """One recorded decision, shaped exactly like the ``decide()`` result."""

    job_id: str
    video_id: str
    model_version: str
    threshold: float
    required_margin: float
    level: str
    reason: str
    performer_id: str | None = None
    score: float | None = None
    score_margin: float | None = None
    support: int = 0
    frames_in: int = 0
    frames_without_face: int = 0
    frames_multiple_faces: int = 0
    frames_small_face: int = 0
    frames_invalid: int = 0
    faces_usable: int = 0

    @classmethod
    def from_decision(cls, *, job_id: str, video_id: str, model_version: str,
                      threshold: float, required_margin: float,
                      decision: dict[str, Any], frames: dict[str, Any]) -> "FaceDecisionRecord":
        """Build a record from the matcher result and the frame counters."""
        return cls(
            job_id=job_id,
            video_id=video_id,
            model_version=model_version,
            threshold=float(threshold),
            required_margin=float(required_margin),
            level=str(decision.get("level") or "no_result"),
            reason=str(decision.get("reason") or "unknown"),
            performer_id=decision.get("performer_id") or None,
            score=_optional_float(decision.get("score")),
            score_margin=_optional_float(decision.get("margin")),
            support=int(decision.get("support") or 0),
            frames_in=int(frames.get("frames_in") or 0),
            frames_without_face=int(frames.get("frames_without_face") or 0),
            frames_multiple_faces=int(frames.get("frames_multiple_faces") or 0),
            frames_small_face=int(frames.get("frames_small_face") or 0),
            frames_invalid=int(frames.get("frames_invalid") or 0),
            faces_usable=int(frames.get("faces_usable") or 0),
        )


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def record_decision(conn, record: FaceDecisionRecord) -> bool:
    """Insert the decision once per job; a repeated attempt keeps the first row."""
    if record.level not in ALLOWED_LEVELS:
        raise ValueError(f"Unsupported decision level: {record.level}")
    cursor = conn.execute(
        """
        INSERT INTO video_face_decisions
            (job_id, video_id, model_version, threshold, required_margin, level, reason,
             performer_id, score, score_margin, support, frames_in, frames_without_face,
             frames_multiple_faces, frames_small_face, frames_invalid, faces_usable)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (job_id) DO NOTHING
        """,
        (record.job_id, record.video_id, record.model_version, record.threshold,
         record.required_margin, record.level, record.reason, record.performer_id,
         record.score, record.score_margin, record.support, record.frames_in,
         record.frames_without_face, record.frames_multiple_faces, record.frames_small_face,
         record.frames_invalid, record.faces_usable),
    )
    return bool(getattr(cursor, "rowcount", 0))


def decision_summary(conn, *, since_days: int = 7) -> dict[str, Any]:
    """Aggregate stored decisions so the matcher can be judged over time."""
    interval = max(1, int(since_days))
    rows = conn.execute(
        """
        SELECT level, count(*) AS decisions,
               coalesce(round(avg(score)::numeric, 3), 0) AS mean_score,
               coalesce(round(avg(score_margin)::numeric, 3), 0) AS mean_margin,
               coalesce(round(avg(support)::numeric, 2), 0) AS mean_support
        FROM video_face_decisions
        WHERE created_at > CURRENT_TIMESTAMP - make_interval(days => %s)
        GROUP BY level ORDER BY level
        """, (interval,)).fetchall()
    reasons = conn.execute(
        """
        SELECT reason, count(*) AS decisions
        FROM video_face_decisions
        WHERE created_at > CURRENT_TIMESTAMP - make_interval(days => %s)
        GROUP BY reason ORDER BY decisions DESC
        """, (interval,)).fetchall()
    return {
        "since_days": interval,
        "by_level": [{"level": str(row[0]), "decisions": int(row[1]),
                      "mean_score": float(row[2]), "mean_margin": float(row[3]),
                      "mean_support": float(row[4])} for row in rows],
        "by_reason": [{"reason": str(row[0]), "decisions": int(row[1])} for row in reasons],
    }
