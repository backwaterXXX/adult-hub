"""Copy the legacy proposal queues into the shared one.

Stage 6.2 reads ``video_proposals``; before that read can be trusted the rows the
old tables already hold have to be there too. Nothing here deletes or edits the
source tables - the copy is additive, and re-running it imports nothing twice.

Three properties make the copy safe to run on a live database:

* the imported row keeps a ``proposal_id`` derived from the kind and the source
  row's id, so a repeated run recognises what it already wrote;
* the original ``created_at``, decision, decider and applied time travel with it,
  because a queue that resets history is worse than no queue;
* ``dedupe_key`` is computed by the same function as live writes, so the next
  claim about an imported thesis refreshes this row instead of stacking a rival
  pending one beside it.

A row whose status the new model does not know is reported, not guessed at.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, NamedTuple

from common.proposals import dedupe_key, ensure_kinds

# Legacy statuses that mean the same thing under a different name.
STATUS_MAP = {
    "pending": "pending",
    "approved": "approved",
    "accepted": "approved",
    "rejected": "rejected",
    "skipped": "skipped",
    "deferred": "skipped",
    "withdrawn": "withdrawn",
}

_JSON = (str, bytes)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, _JSON) else value


class LegacyClaim(NamedTuple):
    """One row of a legacy queue, in the shape the shared queue understands."""

    kind: str
    source_ref: str
    video_id: str
    performer_id: str | None
    source: str
    payload: dict[str, Any]
    evidence: dict[str, Any]
    confidence: float | None
    status: str
    created_at: Any
    decided_at: Any = None
    decided_by: str | None = None
    applied_at: Any = None
    applied_by: str | None = None
    claim: dict[str, Any] = {}

    @property
    def proposal_id(self) -> str:
        return hashlib.md5(f"{self.kind}:{self.source_ref}".encode("utf-8")).hexdigest()

    @property
    def dedupe(self) -> str:
        return dedupe_key(self.kind, video_id=self.video_id, performer_id=self.performer_id,
                          claim=self.claim)


def _cast_row(row) -> LegacyClaim:
    performer_id = row[2]
    return LegacyClaim(
        kind="cast", source_ref=str(row[0]), video_id=str(row[1]), performer_id=performer_id,
        source=str(row[4]),
        payload={"performer_id": performer_id, "performer_name": row[3],
                 "decision_job_id": row[6]},
        evidence=_json(row[5]) or {}, confidence=None if row[7] is None else float(row[7]),
        status=str(row[8]), created_at=row[9], decided_at=row[10], decided_by=row[11],
        applied_at=row[12], applied_by=row[13], claim={"performer_id": performer_id},
    )


def _performer_name_row(row) -> LegacyClaim:
    status = str(row[7])
    deferred = status == "deferred"
    return LegacyClaim(
        kind="performer_name", source_ref=str(row[0]), video_id=str(row[1]),
        performer_id=row[8], source=str(row[5] or "title"),
        payload={"candidate": row[2], "normalized": row[3], "matched_text": row[4],
                 "source_field": row[5], "reason": row[6]},
        evidence={"source_field": row[5], "reason": row[6], "matched_text": row[4]},
        confidence=None, status=status, created_at=row[9],
        decided_at=row[10] if deferred else None,
        decided_by=(f"policy:legacy:{row[12]}:{row[13]}" if deferred else None),
        claim={"normalized": row[3]},
    )


def _metadata_row(row) -> LegacyClaim:
    status = str(row[8])
    deferred = status == "deferred"
    return LegacyClaim(
        kind="metadata", source_ref=str(row[0]), video_id=str(row[1]), performer_id=None,
        source=str(row[4] or "").split(":")[0] or "stashdb",
        payload={"changes": _json(row[3]) or {}, "expected_revision": row[6],
                 "candidate_fingerprint": row[2]},
        evidence={"external_id": row[5], "confidence": row[7],
                  "candidate_fingerprint": row[2], "expected_revision": row[6]},
        confidence=None if row[7] is None else float(row[7]),
        status=status, created_at=row[9],
        decided_at=row[11] if deferred else row[10],
        decided_by=(f"policy:legacy:{row[13]}:{row[14]}" if deferred else "legacy"),
        claim={"candidate_fingerprint": row[2]},
    )


_QUEUES: dict[str, tuple[str, Callable[[Any], LegacyClaim]]] = {
    "cast": (
        """SELECT proposal_id, video_id, performer_id, performer_name, source, evidence,
                  decision_job_id, confidence, status, created_at, decided_at, decided_by,
                  applied_at, applied_by
           FROM video_cast_proposals ORDER BY created_at""",
        _cast_row,
    ),
    "performer_name": (
        """SELECT id, video_id, candidate, normalized, matched_text, source_field, reason,
                  status, performer_id, created_at, deferred_at, deferred_by,
                  policy_reason, policy_token
           FROM telegram_performer_proposals ORDER BY id""",
        _performer_name_row,
    ),
    "metadata": (
        """SELECT id, video_id, candidate_fingerprint, changes, source, external_id,
                  expected_revision, confidence, status, created_at, reviewed_at,
                  deferred_at, deferred_by, policy_reason, policy_token
           FROM metadata_review_proposals ORDER BY id""",
        _metadata_row,
    ),
}

KINDS = tuple(_QUEUES)


def _event(conn, proposal_id: str, action: str, from_status: str | None, to_status: str,
           actor: str | None, note: str, at: Any) -> None:
    conn.execute(
        "INSERT INTO video_proposal_events (proposal_id, action, from_status, to_status,"
        " actor, note, at) VALUES (%s, %s, %s, %s, %s, %s,"
        " COALESCE(to_timestamp(%s), CURRENT_TIMESTAMP))",
        (proposal_id, action, from_status, to_status, actor, note, at),
    )


def _skip_reason(conn, kind: str, claim: LegacyClaim, status: str) -> str | None:
    """Why this row must not be imported, or None when it should be.

    Three things stop an import: the row was already copied, the film it points at
    no longer exists (``video_cast_proposals`` carries no foreign key, so a deleted
    film leaves its claims behind), or a live source has already filed the same
    thesis as a pending claim.
    """
    if conn.execute("SELECT 1 FROM video_proposals WHERE kind = %s AND source_ref = %s"
                    " LIMIT 1", (kind, claim.source_ref)).fetchone():
        return "kept"
    if not conn.execute("SELECT 1 FROM videos WHERE id = %s", (claim.video_id,)).fetchone():
        return "skipped_video"
    if status == "pending" and conn.execute(
            "SELECT 1 FROM video_proposals WHERE dedupe_key = %s AND status = 'pending'"
            " LIMIT 1", (claim.dedupe,)).fetchone():
        # A live claim already waits for this thesis, and two pending rows for one
        # claim is exactly what the queue exists to prevent.
        return "merged"
    return None


def backfill(conn, kind: str, *, dry_run: bool = False, batch_size: int = 500) -> dict[str, Any]:
    """Import one legacy queue; returns what happened to every row it read."""
    if kind not in _QUEUES:
        raise ValueError(f"Unknown legacy queue: {kind}")
    query, mapper = _QUEUES[kind]
    ensure_kinds(conn)
    counts = {"kind": kind, "read": 0, "inserted": 0, "kept": 0, "merged": 0,
              "skipped_video": 0}
    since_commit = 0
    for raw in conn.execute(query).fetchall():
        counts["read"] += 1
        claim = mapper(raw)
        try:
            status = STATUS_MAP[claim.status]
        except KeyError:
            raise ValueError(f"{kind} row {claim.source_ref} has an unknown status:"
                             f" {claim.status!r}") from None
        reason = _skip_reason(conn, kind, claim, status)
        if reason is not None:
            counts[reason] += 1
            continue
        counts["inserted"] += 1
        if dry_run:
            continue
        decided = status != "pending"
        conn.execute(
            "INSERT INTO video_proposals"
            " (proposal_id, kind, video_id, performer_id, source, source_ref, payload,"
            "  evidence, confidence, status, dedupe_key, created_at, updated_at, decided_at,"
            "  decided_by, applied_at, applied_by)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s,"
            "         COALESCE(to_timestamp(%s), CURRENT_TIMESTAMP),"
            "         COALESCE(to_timestamp(%s), CURRENT_TIMESTAMP),"
            "         to_timestamp(%s), %s, to_timestamp(%s), %s)",
            (claim.proposal_id, kind, claim.video_id, claim.performer_id, claim.source,
             claim.source_ref, json.dumps(claim.payload, default=str),
             json.dumps(claim.evidence, default=str), claim.confidence, status, claim.dedupe,
             claim.created_at, claim.created_at,
             claim.decided_at if decided else None,
             (claim.decided_by or "legacy") if decided else None,
             claim.applied_at, claim.applied_by),
        )
        _event(conn, claim.proposal_id, "created", None, "pending", "backfill",
               f"imported from the {kind} queue", claim.created_at)
        if decided:
            _event(conn, claim.proposal_id, status, "pending", status,
                   claim.decided_by or "legacy", "decision imported with the row",
                   claim.decided_at or claim.created_at)
        since_commit += 1
        if since_commit >= max(1, int(batch_size)):
            conn.commit()
            since_commit = 0
    if not dry_run:
        conn.commit()
    return counts


def backfill_all(conn, *, dry_run: bool = False) -> list[dict[str, Any]]:
    """Import every legacy queue, oldest history first."""
    return [backfill(conn, kind, dry_run=dry_run) for kind in KINDS]
