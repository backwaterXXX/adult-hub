"""The face a match compared, kept so a reviewer can see what the machine saw.

A decision that names a performer is a claim about a face that existed for a few
seconds inside a temporary directory. Without that face the reviewer has only a
cosine and a name, and approving it means approving a number. This module keeps
one cropped face per decision: small enough to store beside the decision, bounded
enough that a runaway worker cannot fill the disk, and deletable on its own
schedule because it is biometric data about a film, not catalog metadata.

Nothing here decides anything: it stores the crop the detector box produced and
reads it back for the review screen.
"""

from __future__ import annotations

import hashlib
from typing import Any

# A cropped face at 200 px is tens of kilobytes; anything near this limit is not
# a crop and is refused rather than stored.
MAX_EVIDENCE_BYTES = 200_000


class EvidenceError(ValueError):
    """The crop cannot be stored as it is."""


def store_evidence(conn, *, job_id: str, video_id: str, timestamp_seconds: float,
                   box_min_side: int, image_bytes: bytes, detector_score: float | None = None,
                   model_version: str | None = None) -> bool:
    """Keep the crop for one decision; a rerun replaces it instead of stacking up."""
    job = str(job_id or "").strip()
    video = str(video_id or "").strip()
    if not job or not video:
        raise EvidenceError("Evidence needs the job and the film it came from")
    if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
        raise EvidenceError("Evidence image is empty")
    data = bytes(image_bytes)
    if len(data) > MAX_EVIDENCE_BYTES:
        raise EvidenceError("Evidence image is too large")
    digest = hashlib.sha256(data).hexdigest()
    conn.execute(
        """
        INSERT INTO video_face_evidence
            (job_id, video_id, timestamp_seconds, box_min_side, detector_score,
             image_bytes, image_sha256, model_version)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (job_id) DO UPDATE SET
            video_id = EXCLUDED.video_id,
            timestamp_seconds = EXCLUDED.timestamp_seconds,
            box_min_side = EXCLUDED.box_min_side,
            detector_score = EXCLUDED.detector_score,
            image_bytes = EXCLUDED.image_bytes,
            image_sha256 = EXCLUDED.image_sha256,
            model_version = EXCLUDED.model_version,
            created_at = CURRENT_TIMESTAMP
        """,
        (job, video, max(0.0, float(timestamp_seconds)), max(0, int(box_min_side)),
         None if detector_score is None else float(detector_score), data, digest,
         None if model_version is None else str(model_version)[:200]),
    )
    return True


def load_evidence(conn, job_id: str) -> dict[str, Any] | None:
    """The crop stored for one decision, or None when it was never kept."""
    if not str(job_id or "").strip():
        return None
    row = conn.execute(
        "SELECT job_id, video_id, timestamp_seconds, box_min_side, detector_score,"
        "       image_bytes, image_sha256, model_version, created_at"
        "  FROM video_face_evidence WHERE job_id = %s",
        (str(job_id).strip(),),
    ).fetchone()
    if row is None:
        return None
    return {"job_id": str(row[0]), "video_id": str(row[1]),
            "timestamp_seconds": float(row[2]), "box_min_side": int(row[3]),
            "detector_score": None if row[4] is None else float(row[4]),
            "image_bytes": bytes(row[5]), "image_sha256": str(row[6]),
            "model_version": row[7], "created_at": row[8]}


def purge_evidence(conn, *, older_than_days: int = 90) -> int:
    """Drop crops older than the retention window; the decisions stay."""
    days = max(1, min(int(older_than_days), 3650))
    cursor = conn.execute(
        "DELETE FROM video_face_evidence"
        " WHERE created_at < now() - make_interval(days => %s)"
        " RETURNING job_id",
        (days,),
    )
    return len(cursor.fetchall())
