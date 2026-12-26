"""Keep the decision the shadow matcher took for one face-analysis task.

The task is a pHash job or a face-only analysis row, and ``common.face_job_identity``
is what tells them apart; the row names whichever one measured the film.

Only the outcome is stored - level, reason, score, margin, support and the frame
counters - never a face embedding, image or URL. That keeps the table useful for
measuring the matcher over thousands of films while the biometric plan's rule
("never persist face vectors") still holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from common import face_job_identity
from common.face_run_attribution import normalize_run_token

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
    #: The run that wrote this row (``common.face_run_attribution``). ``None`` means the
    #: caller names no run, which is what history and pre-0060 writers look like.
    run_token: str | None = None

    @classmethod
    def from_decision(cls, *, job_id: str, video_id: str, model_version: str,
                      threshold: float, required_margin: float,
                      decision: dict[str, Any], frames: dict[str, Any],
                      include_performer_id: bool = True,
                      run_token: str | None = None) -> "FaceDecisionRecord":
        """Build a record from the matcher result and the frame counters.

        ``include_performer_id`` exists for SHADOW: a measurement run keeps the
        result (level, reason, score, frame counters) but must not leave a
        permanent candidate-film link, so the id is dropped instead of stored.
        """
        return cls(
            job_id=job_id,
            video_id=video_id,
            model_version=model_version,
            threshold=float(threshold),
            required_margin=float(required_margin),
            level=str(decision.get("level") or "no_result"),
            reason=str(decision.get("reason") or "unknown"),
            performer_id=(decision.get("performer_id") or None) if include_performer_id else None,
            score=_optional_float(decision.get("score")),
            score_margin=_optional_float(decision.get("margin")),
            support=int(decision.get("support") or 0),
            frames_in=int(frames.get("frames_in") or 0),
            frames_without_face=int(frames.get("frames_without_face") or 0),
            frames_multiple_faces=int(frames.get("frames_multiple_faces") or 0),
            frames_small_face=int(frames.get("frames_small_face") or 0),
            frames_invalid=int(frames.get("frames_invalid") or 0),
            faces_usable=int(frames.get("faces_usable") or 0),
            run_token=run_token,
        )


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


# A first attempt that never reached the frames says nothing about the film: the
# detector may have been missing, the analysis may have timed out, or the process
# may have been restarted. Keeping that row while a later attempt produced a real
# verdict leaves the table disagreeing with the log, so a skipped row is replaced -
# and a real row is only ever replaced by another real verdict. The direction is the
# whole rule: an error may not overwrite a measurement, and a measurement may.
SKIPPED_REASON_PREFIX = "skipped"


GATE_VALUES = ("would_apply", "already_in_cast", "blocked", "failed")
_GATE_REASON = re.compile(r"[^a-z0-9_]")

# The auto-cast gates answer one question per film: would a write have happened,
# and if not, why. That answer is a code on this row - never a name, a candidate
# id or a cast list - so a SHADOW pilot can be counted without recording people.
def gate_reason_code(value: Any) -> str:
    """Reduce a gate outcome to a countable code the schema accepts."""
    code = _GATE_REASON.sub("_", str(value or "").strip().lower()).strip("_")[:64]
    return code or "other"


def record_auto_gate(conn, job_id: str, verdict: str, reason: Any, *,
                     run_token: str | None = None) -> bool:
    """Attach the auto-cast verdict to this job's decision row.

    With a run token the gate can only land on the row that run wrote: an auto-cast
    verdict about this attempt must not be filed under a decision some earlier attempt
    made, because the reviewer of that row would be shown a gate they cannot trace.
    """
    if verdict not in GATE_VALUES:
        raise ValueError(f"Unsupported auto gate verdict: {verdict}")
    token = normalize_run_token(run_token)
    sql = ("UPDATE video_face_decisions SET auto_gate = %s, auto_gate_reason = %s"
           " WHERE job_id = %s")
    params: tuple[Any, ...] = (verdict, gate_reason_code(reason), str(job_id or "").strip())
    if token is not None:
        sql += " AND run_token = %s"
        params = (*params, token)
    row = conn.execute(sql + " RETURNING job_id", params).fetchone()
    return row is not None


def record_decision(conn, record: FaceDecisionRecord) -> bool:
    """Insert the decision once per job, replacing only what this run may replace.

    The task that measured the film is named before the row is written, so a decision
    can only ever hang off a job this database actually holds - a fingerprint task or a
    face-only analysis row - and never off an id nobody owns. The row is keyed by the id
    that resolution settled on, not by whatever spacing the caller handed over: a padded
    key would be a decision no reader asks for, and one the parent check refuses anyway.

    The row also carries the run that wrote it, and the return value says whether this
    write put that mark down. A ``False`` is not a dropped insert to be forgotten: it
    means the durable row is still some earlier run's, and the caller who intended to
    report a fresh measurement has to know that it did not make one.

    Two writes replace a stored row: one from a run the row does not already belong to,
    and one that lands on a ``skipped:`` placeholder. A restatement under the same mark -
    which includes two writes from a caller that carries no attribution at all - may not
    quietly move the goalposts, because the row a reviewer is shown would be whichever
    attempt happened to speak last rather than the one that measured the film.
    """
    if record.level not in ALLOWED_LEVELS:
        raise ValueError(f"Unsupported decision level: {record.level}")
    run_token = normalize_run_token(record.run_token)
    parents = face_job_identity.resolve(conn, record.job_id)
    if parents["video_id"] and parents["video_id"] != str(record.video_id):
        raise ValueError(
            f"Decision {record.job_id} names film {record.video_id} but its task"
            f" belongs to {parents['video_id']}")
    cursor = conn.execute(
        """
        INSERT INTO video_face_decisions
            (job_id, phash_job_id, analysis_job_id, video_id, model_version, threshold,
             required_margin, level, reason,
             performer_id, score, score_margin, support, frames_in, frames_without_face,
             frames_multiple_faces, frames_small_face, frames_invalid, faces_usable,
             run_token)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (job_id) DO UPDATE SET
            phash_job_id = EXCLUDED.phash_job_id,
            analysis_job_id = EXCLUDED.analysis_job_id,
            model_version = EXCLUDED.model_version,
            threshold = EXCLUDED.threshold,
            required_margin = EXCLUDED.required_margin,
            level = EXCLUDED.level,
            reason = EXCLUDED.reason,
            performer_id = EXCLUDED.performer_id,
            score = EXCLUDED.score,
            score_margin = EXCLUDED.score_margin,
            support = EXCLUDED.support,
            frames_in = EXCLUDED.frames_in,
            frames_without_face = EXCLUDED.frames_without_face,
            frames_multiple_faces = EXCLUDED.frames_multiple_faces,
            frames_small_face = EXCLUDED.frames_small_face,
            frames_invalid = EXCLUDED.frames_invalid,
            faces_usable = EXCLUDED.faces_usable,
            run_token = EXCLUDED.run_token,
            created_at = CURRENT_TIMESTAMP
        WHERE video_face_decisions.reason LIKE %s
           OR (EXCLUDED.reason NOT LIKE %s
               AND EXCLUDED.run_token IS DISTINCT FROM video_face_decisions.run_token)
        """,
        (parents["job_id"], parents["phash_job_id"], parents["analysis_job_id"],
         record.video_id, record.model_version, record.threshold,
         record.required_margin, record.level, record.reason, record.performer_id,
         record.score, record.score_margin, record.support, record.frames_in,
         record.frames_without_face, record.frames_multiple_faces, record.frames_small_face,
         record.frames_invalid, record.faces_usable, run_token,
         SKIPPED_REASON_PREFIX + ":%", SKIPPED_REASON_PREFIX + ":%"),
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
