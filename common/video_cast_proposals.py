"""One place where every cast source proposes, and a reviewer decides.

OCR, pHash, StashDB, duplicate detection, title matching, experimental matchers
and hand edits all produce the same object: a performer that is probably in a
film. They call :func:`upsert_proposal` with the source that produced the claim;
the row keeps the evidence, the confidence and the status, and every status change
is appended to the history so a decision can be explained and reverted.

A proposal is only a claim, and no source can promote its own claim: a reviewer
approves or rejects it. Only then does :func:`apply_approved_cast` turn the
approved claims of one film into cast entries, and only by adding names that are
missing - biometric claims never reach the cast on their own, because a wrong
performer on an adult film is expensive to undo.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterable

SOURCES = ("ocr", "phash", "stashdb", "duplicate", "title", "experiment", "manual")
STATUSES = ("pending", "approved", "rejected", "withdrawn", "skipped")
# Sources whose claim may never be applied without a human decision.
NEEDS_REVIEW = ("ocr", "phash", "experiment", "duplicate")


class UnknownVideo(ValueError):
    """The film a cast write names does not exist."""


_COLUMNS = ("proposal_id", "video_id", "performer_id", "performer_name", "source",
            "status", "confidence", "evidence", "note", "created_at", "updated_at",
            "decided_at", "decided_by", "applied_at", "applied_by", "decision_job_id")
# The review queue adds the film's name to every row, so the panel never has to
# show a provider id to the person reading it.
_QUEUE_COLUMNS = _COLUMNS + ("video_title",)

# Approved claims of one film, with the state of the cast write they led to.
_UNAPPLIED_APPROVED_SQL = """
    SELECT proposal_id, performer_id, performer_name, source, confidence, applied_at
    FROM video_cast_proposals
    WHERE video_id = %s AND status = 'approved'
    ORDER BY lower(performer_name)
"""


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
                    actor: str = "system", decision_job_id: str | None = None) -> str:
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
    previous = conn.execute(
        "SELECT proposal_id, status, decided_by FROM video_cast_proposals"
        " WHERE video_id = %s AND source = %s"
        "   AND coalesce(performer_id, '') = coalesce(%s, '')"
        "   AND lower(performer_name) = lower(%s) FOR UPDATE",
        (video, resolved_source, performer_id, name),
    ).fetchone()
    expected_actor = _policy_actor_for(
        conn, video_id=video, performer_id=performer_id, performer_name=name,
        source=resolved_source, confidence=confidence, evidence=evidence or {})
    changed_evidence = (
        "(video_cast_proposals.evidence IS DISTINCT FROM EXCLUDED.evidence"
        " OR video_cast_proposals.confidence IS DISTINCT FROM EXCLUDED.confidence)"
    )
    reopen_condition = (
        "video_cast_proposals.status = 'skipped'"
        " AND video_cast_proposals.decided_by LIKE 'policy:%%'"
        f" AND {changed_evidence}"
    )
    row = conn.execute(
        f"""
        INSERT INTO video_cast_proposals
            (proposal_id, video_id, performer_id, performer_name, source,
             confidence, evidence, note, decision_job_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
        ON CONFLICT (video_id, source, coalesce(performer_id, ''), lower(performer_name))
        DO UPDATE SET
            confidence = EXCLUDED.confidence,
            evidence = EXCLUDED.evidence,
            note = COALESCE(EXCLUDED.note, video_cast_proposals.note),
            decision_job_id = COALESCE(EXCLUDED.decision_job_id,
                                       video_cast_proposals.decision_job_id),
            status = CASE WHEN {reopen_condition}
                          THEN 'pending' ELSE video_cast_proposals.status END,
            decided_at = CASE WHEN {reopen_condition}
                              THEN NULL ELSE video_cast_proposals.decided_at END,
            decided_by = CASE WHEN {reopen_condition}
                              THEN NULL ELSE video_cast_proposals.decided_by END,
            updated_at = CURRENT_TIMESTAMP
        RETURNING proposal_id, status
        """,
        (proposal_id, video, performer_id, name, resolved_source,
         None if confidence is None else float(confidence), payload, note,
         None if decision_job_id is None else str(decision_job_id).strip() or None),
    ).fetchone()
    stored_id = str(row[0])
    returned_status = str(row[1]) if len(row) > 1 else "pending"
    if stored_id == proposal_id:
        _record_event(conn, stored_id, "created", None, "pending", actor, note)
    elif (previous is not None and len(previous) >= 3
          and str(previous[1]) == "skipped"
          and str(previous[2] or "").startswith("policy:")
          and str(previous[2] or "") != expected_actor
          and returned_status == "pending"):
        _record_event(conn, stored_id, "reverted", "skipped", "pending", "policy",
                      "policy reopen: new claim fingerprint or rule version")
    return stored_id


def _policy_actor_for(conn, *, video_id: str, performer_id: str | None,
                      performer_name: str, source: str, confidence: float | None,
                      evidence: dict[str, Any]) -> str:
    from common.proposals import policy_actor, policy_closure_token

    token = policy_closure_token(
        conn, kind="cast", video_id=str(video_id), performer_id=performer_id,
        payload={"performer_name": str(performer_name)},
        evidence=evidence or {}, confidence=confidence, source=source, source_ref=None)
    return policy_actor("review.identity_assignment", token)


def _row(conn_row, columns: tuple[str, ...] = _COLUMNS) -> dict[str, Any]:
    """One proposal as a mapping, with the evidence decoded.

    psycopg hands jsonb back as text, and the review screen needs the parts of the
    evidence (score, margin, support), not a quoted blob.
    """
    record = dict(zip(columns, conn_row, strict=True))
    record["applied"] = record.get("applied_at") is not None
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
    """Approve, reject or skip one proposal; returns False when nothing changed."""
    target = str(status or "").strip().lower()
    if target not in ("approved", "rejected", "skipped"):
        raise ValueError("A decision is approved, rejected or skipped")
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
        WHERE proposal_id = %s AND status IN ('approved', 'rejected', 'skipped')
        RETURNING status
        """,
        (proposal_id,),
    ).fetchone()
    if row is None:
        return False
    _record_event(conn, proposal_id, "reverted", None, "pending", actor, note)
    return True


def archive_policy_proposal(conn, proposal_id: str, *,
                            batch_id: str | None = None) -> bool:
    """Archive one optional legacy cast suggestion as policy history.

    The existing ``skipped`` status and ``decided_by`` field already distinguish a
    policy closure from a human rejection, so no schema change is needed.  The
    fingerprint in ``decided_by`` lets a later claim with new evidence reopen it.
    """
    row = conn.execute(
        "SELECT video_id, performer_id, performer_name, source, status, confidence,"
        "       evidence, decided_by FROM video_cast_proposals"
        " WHERE proposal_id = %s FOR UPDATE",
        (str(proposal_id),),
    ).fetchone()
    if row is None:
        return False
    status, decided_by = str(row[4]), row[7]
    if status not in ("pending", "skipped"):
        return False
    if status == "skipped" and not str(decided_by or "").startswith("policy:"):
        return False
    evidence = row[6]
    if isinstance(evidence, (str, bytes)):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            evidence = {}
    expected = _policy_actor_for(
        conn, video_id=str(row[0]), performer_id=row[1], performer_name=str(row[2]),
        source=str(row[3]), confidence=row[5], evidence=evidence or {})
    if status == "skipped" and str(decided_by or "") == expected:
        return False
    conn.execute(
        "UPDATE video_cast_proposals SET status = 'skipped', decided_at = CURRENT_TIMESTAMP,"
        " decided_by = %s, updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
        (expected, str(proposal_id)),
    )
    if status == "pending":
        from common.automation_attention import POLICY_VERSION

        note_body = {"rule_id": "review.identity_assignment",
                     "policy_version": int(POLICY_VERSION)}
        if batch_id:
            note_body["batch_id"] = str(batch_id)
        _record_event(conn, str(proposal_id), "skipped", "pending", "skipped",
                      "policy", json.dumps(note_body, sort_keys=True))
    return True


def reopen_policy_proposal(conn, proposal_id: str, *, actor: str = "policy",
                           note: str | None = None) -> bool:
    """Undo a legacy policy archive without touching a human skip/reject."""
    row = conn.execute(
        "SELECT status, decided_by FROM video_cast_proposals"
        " WHERE proposal_id = %s FOR UPDATE", (str(proposal_id),),
    ).fetchone()
    if row is None or str(row[0]) != "skipped" or not str(row[1] or "").startswith("policy:"):
        return False
    conn.execute(
        "UPDATE video_cast_proposals SET status = 'pending', decided_at = NULL,"
        " decided_by = NULL, updated_at = CURRENT_TIMESTAMP WHERE proposal_id = %s",
        (str(proposal_id),),
    )
    _record_event(conn, str(proposal_id), "reverted", "skipped", "pending",
                  str(actor)[:120] or "policy", note)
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
        clauses.append("p.video_id = %s")
        params.append(str(video_id))
    if status:
        clauses.append("p.status = %s")
        params.append(str(status).strip().lower())
    if source:
        clauses.append("p.source = %s")
        params.append(_validate_source(source))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    # A reviewer recognises a film by its name, not by the provider id it happens to
    # live under, so the queue carries the title (and the file name behind it).
    rows = conn.execute(
        "SELECT " + ", ".join(f"p.{column}" for column in _COLUMNS)
        + ", COALESCE(NULLIF(btrim(v.title), ''), NULLIF(btrim(v.source_filename), ''))"
        " FROM video_cast_proposals AS p LEFT JOIN videos AS v ON v.id = p.video_id"
        + where + " ORDER BY p.created_at DESC LIMIT %s",
        tuple(params),
    ).fetchall()
    return [_row(row, _QUEUE_COLUMNS) for row in rows]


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


def _cast_names(value: Any) -> list[str]:
    """The names stored on ``videos.performers``, in the order the film shows them."""
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, (list, tuple)):
        return []
    return [str(name) for name in value if str(name or "").strip()]


def _catalog_name(conn, performer_id: str | None, performer_name: str) -> str | None:
    """The catalogue spelling of a claim, or None when the performer is unknown.

    Cast entries are names, and the panel resolves them through
    ``performer_catalog``; writing a name the catalogue does not know would put an
    unresolvable performer on a film, so such a claim is reported instead.
    """
    if performer_id:
        row = conn.execute("SELECT name FROM performer_catalog WHERE id = %s",
                           (str(performer_id),)).fetchone()
        name = str(row[0]).strip() if row else ""
        return name or None
    row = conn.execute("SELECT name FROM performer_catalog WHERE lower(name) = lower(%s)",
                       (str(performer_name).strip(),)).fetchone()
    name = str(row[0]).strip() if row else ""
    return name or None


def apply_approved_cast(conn, video_id: str, *, actor: str = "reviewer",
                        dry_run: bool = False) -> dict[str, Any]:
    """Write the approved claims of one film into its cast - the deliberate step.

    An approval is only a decision. This function is the single place that turns
    it into cast entries, and it only ever adds: existing names keep their order
    and nothing is removed, so a mistake costs an edit rather than a lost cast.
    Claims whose performer the catalogue does not know are reported, not written,
    and a rerun writes nothing: each applied proposal remembers when it reached
    the cast, so a name removed by hand later stays removed until somebody reverts
    the decision.
    """
    video = str(video_id or "").strip()
    if not video:
        raise ValueError("A video id is needed to write cast")
    row = conn.execute(
        "SELECT performers FROM videos WHERE id = %s" + ("" if dry_run else " FOR UPDATE"),
        (video,),
    ).fetchone()
    if row is None:
        raise UnknownVideo(f"Unknown video: {video}")

    current = _cast_names(row[0])
    present = {name.casefold() for name in current}
    rows = conn.execute(_UNAPPLIED_APPROVED_SQL, (video,)).fetchall()
    added: list[str] = []
    already_in_cast: list[str] = []
    skipped: list[dict[str, str]] = []
    applied_ids: list[str] = []
    for proposal_id, performer_id, performer_name, _source, _confidence, applied_at in rows:
        if applied_at is not None:
            skipped.append({"proposal_id": str(proposal_id),
                            "performer_name": str(performer_name),
                            "reason": "already_applied"})
            continue
        name = _catalog_name(conn, performer_id, performer_name)
        if name is None:
            skipped.append({"proposal_id": str(proposal_id),
                            "performer_name": str(performer_name),
                            "reason": "unknown_performer"})
            continue
        applied_ids.append(str(proposal_id))
        if name.casefold() in present:
            already_in_cast.append(name)
            continue
        present.add(name.casefold())
        added.append(name)

    cast = current + added
    if not dry_run:
        if added:
            conn.execute("UPDATE videos SET performers = %s WHERE id = %s",
                         (json.dumps(cast, ensure_ascii=False), video))
        if applied_ids:
            conn.execute(
                "UPDATE video_cast_proposals"
                " SET applied_at = CURRENT_TIMESTAMP, applied_by = %s,"
                "     updated_at = CURRENT_TIMESTAMP"
                " WHERE proposal_id = ANY(%s) AND applied_at IS NULL",
                (str(actor)[:120], applied_ids),
            )
    return {"video_id": video, "mode": "dry_run" if dry_run else "apply",
            "approved": len(rows), "added": added, "already_in_cast": already_in_cast,
            "skipped": skipped, "cast": cast, "changed": bool(added)}


def pending_application(conn, *, limit: int = 100) -> list[dict[str, Any]]:
    """Films whose approved claims have not reached the cast yet."""
    rows = conn.execute(
        """
        SELECT video_id, count(*) AS proposals
        FROM video_cast_proposals
        WHERE status = 'approved' AND applied_at IS NULL
        GROUP BY video_id
        ORDER BY count(*) DESC, video_id
        LIMIT %s
        """,
        (max(1, min(int(limit), 5000)),),
    ).fetchall()
    return [{"video_id": str(row[0]), "proposals": int(row[1])} for row in rows]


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
               count(*) FILTER (WHERE status = 'skipped'),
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
                   "skipped": int(totals[4]), "videos": int(totals[5])},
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
