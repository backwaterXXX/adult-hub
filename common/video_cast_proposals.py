"""One place where every cast source proposes, and a reviewer decides.

OCR, pHash, StashDB, duplicate detection, title matching, experimental matchers
and hand edits all produce the same object: a performer that is probably in a
film. They call :func:`upsert_proposal` with the source that produced the claim;
the row keeps the evidence, the confidence and the status, and every status change
is appended to the history so a decision can be explained and reverted.

Nothing here writes cast entries. A proposal is only a claim: a reviewer approves
or rejects it, and the caller that finally writes ``video_performers`` reads
:func:`approved_performers`. Biometric claims are deliberately not allowed to
promote themselves - a wrong performer on an adult film is expensive to undo.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterable

SOURCES = ("ocr", "phash", "stashdb", "duplicate", "title", "experiment", "manual")
STATUSES = ("pending", "approved", "rejected", "withdrawn")
# Sources whose claim may never be applied without a human decision.
NEEDS_REVIEW = ("ocr", "phash", "experiment", "duplicate")

_COLUMNS = ("proposal_id", "video_id", "performer_id", "performer_name", "source",
            "status", "confidence", "evidence", "note", "created_at", "updated_at",
            "decided_at", "decided_by")


def _validate_source(source: str) -> str:
    value = str(source or "").strip().lower()
    if value not in SOURCES:
        raise ValueError(f"Unsupported proposal source: {source}")
    return value


def _evidence(payload: Any) -> str:
    if payload is None:
        return "{}"
    if not isinstance(payload, dict):
        raise ValueError("Proposal evidence must be a mapping")
    return json.dumps(payload, sort_keys=True)


def upsert_proposal(conn, *, video_id: str, performer_name: str, source: str,
                    performer_id: str | None = None, confidence: float | None = None,
                    evidence: dict[str, Any] | None = None, note: str | None = None,
                    actor: str = "system") -> str:
    """Record one claim, or refresh the evidence of an identical one.

    A repeated claim from the same source for the same video and performer keeps a
    single row: an approved or rejected proposal is never silently reopened, so a
    rerun of a matcher cannot undo a reviewer's decision.
    """
    video = str(video_id or "").strip()
    name = str(performer_name or "").strip()
    if not video or not name:
        raise ValueError("A proposal needs a video id and a performer name")
    if confidence is not None and not 0.0 <= float(confidence) <= 1.0:
        raise ValueError("Proposal confidence must be between 0 and 1")
    resolved_source = _validate_source(source)
    proposal_id = f"prop-{uuid.uuid4().hex}"
    payload = _evidence(evidence)

    row = conn.execute(
        """
        INSERT INTO video_cast_proposals
            (proposal_id, video_id, performer_id, performer_name, source,
             confidence, evidence, note)
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
        ON CONFLICT (video_id, source, coalesce(performer_id, ''), lower(performer_name))
        DO UPDATE SET
            confidence = EXCLUDED.confidence,
            evidence = EXCLUDED.evidence,
            note = COALESCE(EXCLUDED.note, video_cast_proposals.note),
            updated_at = CURRENT_TIMESTAMP
        RETURNING proposal_id
        """,
        (proposal_id, video, performer_id, name, resolved_source,
         None if confidence is None else float(confidence), payload, note),
    ).fetchone()
    stored_id = str(row[0])
    if stored_id == proposal_id:
        _record_event(conn, stored_id, "created", None, "pending", actor, note)
    return stored_id


def _row(conn_row) -> dict[str, Any]:
    """One proposal as a mapping, with the evidence decoded.

    psycopg hands jsonb back as text, and the review screen needs the parts of the
    evidence (score, margin, support), not a quoted blob.
    """
    record = dict(zip(_COLUMNS, conn_row, strict=True))
    if isinstance(record.get("evidence"), (str, bytes)):
        try:
            record["evidence"] = json.loads(record["evidence"])
        except ValueError:
            record["evidence"] = {}
    return record


def _record_event(conn, proposal_id: str, action: str, from_status: str | None,
                  to_status: str, actor: str | None, note: str | None) -> None:
    conn.execute(
        """
        INSERT INTO video_cast_proposal_events
            (proposal_id, action, from_status, to_status, actor, note)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (proposal_id, action, from_status, to_status, actor, note),
    )


def decide_proposal(conn, proposal_id: str, *, status: str, actor: str = "reviewer",
                    note: str | None = None) -> bool:
    """Approve or reject one proposal; returns False when nothing changed."""
    target = str(status or "").strip().lower()
    if target not in ("approved", "rejected"):
        raise ValueError("A decision is either approved or rejected")
    row = conn.execute(
        """
        UPDATE video_cast_proposals
        SET status = %s,
            decided_at = CURRENT_TIMESTAMP,
            decided_by = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE proposal_id = %s AND status = 'pending'
        RETURNING status
        """,
        (target, actor, proposal_id),
    ).fetchone()
    if row is None:
        return False
    _record_event(conn, proposal_id, target, "pending", target, actor, note)
    return True


def revert_proposal(conn, proposal_id: str, *, actor: str = "reviewer",
                    note: str | None = None) -> bool:
    """Undo a decision and put the proposal back in the queue."""
    row = conn.execute(
        """
        UPDATE video_cast_proposals
        SET status = 'pending',
            decided_at = NULL,
            decided_by = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE proposal_id = %s AND status IN ('approved', 'rejected')
        RETURNING status
        """,
        (proposal_id,),
    ).fetchone()
    if row is None:
        return False
    _record_event(conn, proposal_id, "reverted", None, "pending", actor, note)
    return True


def withdraw_proposals(conn, video_id: str, *, source: str | None = None,
                       actor: str = "system", note: str | None = None) -> int:
    """Mark a video's pending proposals as withdrawn when the evidence is gone."""
    params: list[Any] = [str(video_id).strip()]
    clause = ""
    if source:
        clause = " AND source = %s"
        params.append(_validate_source(source))
    cursor = conn.execute(
        "UPDATE video_cast_proposals SET status = 'withdrawn', updated_at = CURRENT_TIMESTAMP"
        " WHERE video_id = %s AND status = 'pending'" + clause + " RETURNING proposal_id, source",
        tuple(params),
    )
    rows = cursor.fetchall()
    for proposal_id, proposal_source in rows:
        _record_event(conn, str(proposal_id), "withdrawn", "pending", "withdrawn",
                      actor, note or f"evidence gone ({proposal_source})")
    return len(rows)


def list_proposals(conn, *, video_id: str | None = None, status: str | None = None,
                   source: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Review queue: newest first, optionally narrowed to one video or one source."""
    clauses, params = [], []
    if video_id:
        clauses.append("video_id = %s")
        params.append(str(video_id))
    if status:
        clauses.append("status = %s")
        params.append(str(status).strip().lower())
    if source:
        clauses.append("source = %s")
        params.append(_validate_source(source))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    rows = conn.execute(
        "SELECT " + ", ".join(_COLUMNS) + " FROM video_cast_proposals"
        + where + " ORDER BY created_at DESC LIMIT %s",
        tuple(params),
    ).fetchall()
    return [_row(row) for row in rows]


def approved_performers(conn, video_id: str) -> list[dict[str, Any]]:
    """The approved claims for one film - the only proposals cast writes may use."""
    rows = conn.execute(
        """
        SELECT performer_id, performer_name, source, confidence, decided_by
        FROM video_cast_proposals
        WHERE video_id = %s AND status = 'approved'
        ORDER BY performer_name
        """,
        (str(video_id),),
    ).fetchall()
    return [{"performer_id": row[0], "performer_name": row[1], "source": row[2],
             "confidence": row[3], "decided_by": row[4]} for row in rows]


def proposal_stats(conn, *, since_hours: int = 168) -> dict[str, Any]:
    """Numbers the Admin V2 panel shows: how much came in, from where, how it ended."""
    hours = max(1, min(int(since_hours), 8760))
    by_source = conn.execute(
        """
        SELECT source, status, count(*) FROM video_cast_proposals
        WHERE created_at >= now() - make_interval(hours => %s)
        GROUP BY source, status ORDER BY source, status
        """,
        (hours,),
    ).fetchall()
    totals = conn.execute(
        """
        SELECT count(*) FILTER (WHERE status = 'pending'),
               count(*) FILTER (WHERE status = 'approved'),
               count(*) FILTER (WHERE status = 'rejected'),
               count(*) FILTER (WHERE status = 'withdrawn'),
               count(DISTINCT video_id)
        FROM video_cast_proposals
        WHERE created_at >= now() - make_interval(hours => %s)
        """,
        (hours,),
    ).fetchone()
    history = conn.execute(
        """
        SELECT action, count(*) FROM video_cast_proposal_events
        WHERE created_at >= now() - make_interval(hours => %s)
        GROUP BY action ORDER BY action
        """,
        (hours,),
    ).fetchall()
    return {
        "since_hours": hours,
        "totals": {"pending": int(totals[0]), "approved": int(totals[1]),
                   "rejected": int(totals[2]), "withdrawn": int(totals[3]),
                   "videos": int(totals[4])},
        "by_source": [{"source": row[0], "status": row[1], "proposals": int(row[2])}
                      for row in by_source],
        "history": [{"action": row[0], "events": int(row[1])} for row in history],
    }


def proposals_needing_review(conn, *, limit: int = 50) -> Iterable[dict[str, Any]]:
    """Pending proposals whose source may never be applied without a person."""
    rows = conn.execute(
        "SELECT " + ", ".join(_COLUMNS) + " FROM video_cast_proposals"
        " WHERE status = 'pending' AND source = ANY(%s)"
        " ORDER BY created_at DESC LIMIT %s",
        (list(NEEDS_REVIEW), max(1, min(int(limit), 500))),
    ).fetchall()
    return [_row(row) for row in rows]
