"""Backend policy for optional suggestions and idempotent legacy triage.

This module is deliberately small: it does not evaluate rules or write film data.
It applies the disposition already defined in :mod:`common.automation_attention`
to suggestions that were evaluated before the policy existed, and it keeps the
distinction between a policy archive and a human rejection through the existing
``decided_by`` / event columns.  A policy archive is reversible in batches and is
re-evaluated when its claim fingerprint or the rules epoch changes.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any
from uuid import uuid4

from common import automation_attention
from common.proposals import (
    POLICY_ACTOR_PREFIX,
    archive_policy_proposal,
    is_policy_actor,
    policy_closure_token,
    reopen_policy_proposal,
)
from common.video_cast_proposals import (
    archive_policy_proposal as archive_legacy_cast,
    reopen_policy_proposal as reopen_legacy_cast,
)

DEFAULT_LIMIT = 200
MAX_LIMIT = 1000
_BATCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,120}$")


def optional_review_rules() -> list[str]:
    """The optional rule ids from the one classification table."""
    return sorted(rule_id for rule_id, kind in automation_attention.RULE_CLASS.items()
                  if kind == automation_attention.OPTIONAL)


def _validate_batch_id(batch_id: str | None) -> str:
    if batch_id is None:
        return "triage-" + uuid4().hex
    value = str(batch_id).strip()
    if not _BATCH_RE.match(value):
        raise ValueError("batch_id must be a short identifier without spaces or wildcards")
    return value


def _cursor_parts(after: Any) -> tuple[Any, str]:
    if not after:
        return None, ""
    if isinstance(after, dict):
        stamp, _, proposal_id = str(after.get("cursor") or "").partition("|")
        return stamp or None, proposal_id
    text = str(after)
    stamp, _, proposal_id = text.partition("|")
    if not stamp or not proposal_id:
        return None, ""
    return stamp, proposal_id


def _cursor_value(created_at: Any, proposal_id: str) -> str:
    if isinstance(created_at, dt.datetime):
        stamp = created_at.isoformat()
    else:
        stamp = str(created_at or "")
    return f"{stamp}|{proposal_id}"


def _like_cursor(clause_column: str, after: Any) -> tuple[str, tuple[Any, ...]]:
    """Build a stable keyset condition for ``(created_at, proposal_id)``."""
    stamp, proposal_id = _cursor_parts(after)
    if not stamp:
        return "", ()
    # The database compares a timestamptz column; psycopg accepts the ISO string
    # after casting, and the id breaks ties for rows created in one transaction.
    return (
        f" AND ({clause_column} > %s::timestamptz"
        f" OR ({clause_column} = %s::timestamptz AND p.proposal_id > %s))",
        (stamp, stamp, proposal_id),
    )


def _decision_rule_version(conn, rule_id: str) -> int:
    try:
        row = conn.execute(
            "SELECT rule_version FROM automation_rules WHERE rule_id = %s", (rule_id,)
        ).fetchone()
        return int(row[0] or 1) if row else 1
    except Exception:
        return 1


def _record_policy_decision(conn, *, record: dict[str, Any], rule_id: str,
                            batch_id: str, token: str) -> None:
    from common.automation_attention import POLICY_VERSION

    details = {
        "policy_archived": True,
        "policy_version": int(POLICY_VERSION),
        "rule_id": rule_id,
        "batch_id": batch_id,
        "token": token,
    }
    conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id,"
        " rule_version, decision, outcome, reason, changed, details, actor)"
        " VALUES (%s, %s, %s, %s, %s, 'review', 'closed', %s, FALSE, %s::jsonb, %s)",
        (str(record["proposal_id"]), record.get("video_id"),
         str(record.get("kind") or ""), rule_id,
         _decision_rule_version(conn, rule_id),
         "Optional suggestion archived as policy history",
         json.dumps(details, sort_keys=True, default=str), f"policy:triage:{batch_id}"),
    )


def _has_cast(raw: Any) -> bool:
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError:
            return False
    return isinstance(raw, list) and any(str(name).strip() for name in raw)


def _triage_video_proposals(conn, *, dry_run: bool, limit: int, after: Any,
                            batch_id: str) -> dict[str, Any]:
    from common.proposals import _decode_json

    optional = optional_review_rules()
    cursor_sql, cursor_params = _like_cursor("p.created_at", after)
    sql = (
        "SELECT p.proposal_id, p.kind, p.video_id, p.performer_id, p.source,"
        "       p.source_ref, p.payload, p.evidence, p.confidence, p.created_at,"
        "       s.rule_id, v.performers"
        " FROM video_proposals p"
        " JOIN automation_proposal_state s ON s.proposal_id = p.proposal_id"
        " LEFT JOIN videos v ON v.id = p.video_id"
        " WHERE p.status = 'pending' AND s.decision = 'review'"
        "   AND s.rule_id = ANY(%s)" + cursor_sql +
        " ORDER BY p.created_at, p.proposal_id LIMIT %s"
    )
    params = [optional, *cursor_params, limit]
    if not dry_run:
        sql += " FOR UPDATE OF p SKIP LOCKED"
    rows = conn.execute(sql, tuple(params)).fetchall()
    report: dict[str, Any] = {
        "source": "video_proposals", "dry_run": bool(dry_run), "batch_id": batch_id,
        "scanned": 0, "archived": 0, "skipped_unsafe": 0, "samples": [],
        "has_more": len(rows) >= limit, "next_after": None,
    }
    last_created, last_id = None, None
    for row in rows:
        (proposal_id, kind, video_id, performer_id, source, source_ref, raw_payload,
         raw_evidence, confidence, created_at, rule_id, raw_cast) = row
        last_created, last_id = created_at, str(proposal_id)
        report["scanned"] += 1
        if str(rule_id) == "review.cast_conflict" and not _has_cast(raw_cast):
            report["skipped_unsafe"] += 1
            continue
        payload = _decode_json(raw_payload)
        evidence = _decode_json(raw_evidence)
        token = policy_closure_token(
            conn, kind=str(kind or ""), video_id=video_id, performer_id=performer_id,
            payload=payload, evidence=evidence, confidence=confidence,
            source=source, source_ref=source_ref)
        if not dry_run:
            archived = archive_policy_proposal(
                conn, proposal_id=str(proposal_id), rule_id=str(rule_id), token=token,
                batch_id=batch_id, actor=f"policy:triage:{batch_id}")
            if not archived:
                continue
            _record_policy_decision(
                conn, record={"proposal_id": str(proposal_id), "video_id": video_id,
                              "kind": kind}, rule_id=str(rule_id),
                batch_id=batch_id, token=token)
        report["archived"] += 1
        if len(report["samples"]) < 20:
            report["samples"].append({
                "proposal_id": str(proposal_id), "video_id": video_id,
                "rule_id": str(rule_id), "token": token,
            })
    if last_created is not None and last_id is not None:
        report["next_after"] = _cursor_value(last_created, last_id)
    return report


def _triage_cast_proposals(conn, *, dry_run: bool, limit: int, after: Any,
                           batch_id: str) -> dict[str, Any]:
    stamp, proposal_id_cursor = _cursor_parts(after)
    cursor_sql = ""
    params: list[Any] = []
    if stamp:
        cursor_sql = (
            " AND (p.created_at > %s::timestamptz"
            " OR (p.created_at = %s::timestamptz AND p.proposal_id > %s))"
        )
        params = [stamp, stamp, proposal_id_cursor]
    sql = (
        "SELECT p.proposal_id, p.video_id, p.created_at"
        " FROM video_cast_proposals p WHERE p.status = 'pending'" + cursor_sql +
        " ORDER BY p.created_at, p.proposal_id LIMIT %s"
    )
    params.append(limit)
    if not dry_run:
        sql += " FOR UPDATE OF p SKIP LOCKED"
    rows = conn.execute(sql, tuple(params)).fetchall()
    report: dict[str, Any] = {
        "source": "video_cast_proposals", "dry_run": bool(dry_run), "batch_id": batch_id,
        "scanned": 0, "archived": 0, "skipped_unsafe": 0, "samples": [],
        "has_more": len(rows) >= limit, "next_after": None,
    }
    last_created, last_id = None, None
    for row in rows:
        proposal_id, video_id, created_at = str(row[0]), row[1], row[2]
        last_created, last_id = created_at, proposal_id
        report["scanned"] += 1
        if not dry_run:
            if archive_legacy_cast(conn, proposal_id, batch_id=batch_id):
                report["archived"] += 1
            else:
                continue
        else:
            report["archived"] += 1
        if len(report["samples"]) < 20:
            report["samples"].append({"proposal_id": proposal_id, "video_id": video_id})
    if last_created is not None and last_id is not None:
        report["next_after"] = _cursor_value(last_created, last_id)
    return report


def _migration_required_counts(conn) -> dict[str, Any]:
    """Compatibility marker: migration 0052 gives both legacy queues a policy state."""
    return {}


def triage_old_suggestions(conn, *, dry_run: bool = True, limit: int = DEFAULT_LIMIT,
                           after: Any = None, batch_id: str | None = None,
                           source: str = "all") -> dict[str, Any]:
    """Preview or archive old optional suggestions in bounded, resumable batches.

    ``source`` is ``all``, ``video_proposals``, ``video_cast_proposals``,
    ``metadata_review_proposals`` or ``telegram_performer_proposals``.
    """
    from common import legacy_proposal_policy

    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    batch = _validate_batch_id(batch_id)
    all_sources = (
        "video_proposals", "video_cast_proposals",
        legacy_proposal_policy.METADATA_SOURCE,
        legacy_proposal_policy.PERFORMER_SOURCE,
    )
    if source not in ("all", *all_sources):
        raise ValueError("source must be all or one of the proposal queues")
    reports: dict[str, Any] = {}
    remaining = safe_limit
    sources = list(all_sources) if source == "all" else [source]
    for position, name in enumerate(sources):
        if remaining <= 0:
            reports[name] = {"source": name, "skipped": "limit_reached", "has_more": True}
            continue
        source_after = None
        if isinstance(after, dict):
            source_after = after.get(name)
        elif source != "all" or position == 0:
            source_after = after
        if name == "video_proposals":
            part = _triage_video_proposals(
                conn, dry_run=dry_run, limit=remaining, after=source_after,
                batch_id=batch)
        elif name == "video_cast_proposals":
            part = _triage_cast_proposals(
                conn, dry_run=dry_run, limit=remaining, after=source_after,
                batch_id=batch)
        else:
            part = legacy_proposal_policy.triage_pending_legacy(
                conn, name, dry_run=dry_run, limit=remaining, after=source_after,
                batch_id=batch, actor=f"policy:triage:{batch}")
        reports[name] = part
        remaining -= int(part.get("scanned") or 0)
    return {
        "dry_run": bool(dry_run), "batch_id": batch, "limit": safe_limit,
        "sources": reports,
        "archived": sum(int(part.get("archived") or 0) for part in reports.values()),
        "scanned": sum(int(part.get("scanned") or 0) for part in reports.values()),
        "migration_required": _migration_required_counts(conn),
    }


def _validate_batch_marker(batch_id: str) -> str:
    value = str(batch_id or "").strip()
    if not _BATCH_RE.match(value):
        raise ValueError("Invalid batch id")
    return value


def _event_batch(note: Any) -> str | None:
    if isinstance(note, (str, bytes)):
        try:
            note = json.loads(note)
        except ValueError:
            return None
    if isinstance(note, dict):
        value = note.get("batch_id")
        return str(value) if value else None
    return None


def _undo_video_policy_batch(conn, batch: str, *, dry_run: bool,
                             actor: str) -> tuple[int, list[dict[str, Any]]]:
    restored = 0
    conflicts: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT p.proposal_id, p.status, p.decided_by FROM video_proposals p"
        " WHERE p.status = 'skipped' AND p.decided_by LIKE %s"
        "   AND EXISTS (SELECT 1 FROM video_proposal_events e"
        "               WHERE e.proposal_id = p.proposal_id"
        "                 AND e.action = 'policy_archived')"
        " ORDER BY p.updated_at, p.proposal_id LIMIT 2000",
        (POLICY_ACTOR_PREFIX + "%",),
    ).fetchall()
    for proposal_id, status, decided_by in rows:
        events = conn.execute(
            "SELECT note FROM video_proposal_events"
            " WHERE proposal_id = %s AND action = 'policy_archived'"
            " ORDER BY event_id DESC LIMIT 1", (str(proposal_id),),
        ).fetchall()
        if not events or _event_batch(events[0][0]) != batch:
            continue
        if str(status) != "skipped" or not is_policy_actor(decided_by):
            conflicts.append({"source": "video_proposals",
                              "proposal_id": str(proposal_id),
                              "reason": "changed_since_policy"})
            continue
        if dry_run:
            restored += 1
            continue
        if reopen_policy_proposal(conn, str(proposal_id), actor=actor,
                                  note=f"policy batch {batch} reverted"):
            conn.execute(
                "DELETE FROM automation_proposal_state WHERE proposal_id = %s",
                (str(proposal_id),),
            )
            restored += 1
        else:
            conflicts.append({"source": "video_proposals",
                              "proposal_id": str(proposal_id),
                              "reason": "changed_since_policy"})
    return restored, conflicts


def _undo_cast_policy_batch(conn, batch: str, *, dry_run: bool,
                            actor: str) -> tuple[int, list[dict[str, Any]]]:
    restored = 0
    conflicts: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT p.proposal_id, p.status, p.decided_by FROM video_cast_proposals p"
        " WHERE p.status = 'skipped' AND p.decided_by LIKE %s"
        " ORDER BY p.updated_at, p.proposal_id LIMIT 2000",
        (POLICY_ACTOR_PREFIX + "%",),
    ).fetchall()
    for proposal_id, status, decided_by in rows:
        events = conn.execute(
            "SELECT note FROM video_cast_proposal_events"
            " WHERE proposal_id = %s AND action = 'skipped'"
            " ORDER BY event_id DESC LIMIT 1", (str(proposal_id),),
        ).fetchall()
        if not events or _event_batch(events[0][0]) != batch:
            continue
        if str(status) != "skipped" or not is_policy_actor(decided_by):
            conflicts.append({"source": "video_cast_proposals",
                              "proposal_id": str(proposal_id),
                              "reason": "changed_since_policy"})
            continue
        if dry_run or reopen_legacy_cast(
                conn, str(proposal_id), actor=actor,
                note=f"policy batch {batch} reverted"):
            restored += 1
        else:
            conflicts.append({"source": "video_cast_proposals",
                              "proposal_id": str(proposal_id),
                              "reason": "changed_since_policy"})
    return restored, conflicts


def revert_archived_batch(conn, batch_id: str, *, dry_run: bool = True,
                          actor: str = "policy") -> dict[str, Any]:
    """Re-open only the policy-archived rows a specific triage batch wrote."""
    batch = _validate_batch_marker(batch_id)
    from common import legacy_proposal_policy

    videos, video_conflicts = _undo_video_policy_batch(
        conn, batch, dry_run=dry_run, actor=actor)
    casts, cast_conflicts = _undo_cast_policy_batch(
        conn, batch, dry_run=dry_run, actor=actor)
    legacy = legacy_proposal_policy.revert_deferred_batch(
        conn, batch, dry_run=dry_run, actor=actor)
    restored = {
        "video_proposals": videos, "video_cast_proposals": casts,
        **legacy["restored"],
    }
    return {"ok": True, "dry_run": bool(dry_run), "batch_id": batch,
            "restored": restored, "restored_total": sum(restored.values()),
            "conflicts": [*video_conflicts, *cast_conflicts, *legacy["conflicts"]]}


def policy_summary(conn) -> dict[str, Any]:
    """Operator-facing counts that distinguish work from policy history."""
    result: dict[str, Any] = {"queues": {}, "migration_required": _migration_required_counts(conn)}
    queries = {
        "video_proposals_pending": "SELECT count(*) FROM video_proposals WHERE status='pending'",
        "video_proposals_policy_archived": (
            "SELECT count(*) FROM video_proposals WHERE status='skipped'"
            " AND decided_by LIKE 'policy:%'"),
        "video_proposals_human_decided": (
            "SELECT count(*) FROM video_proposals WHERE status IN ('rejected','skipped')"
            " AND decided_by IS NOT NULL AND decided_by NOT LIKE 'automation:%'"
            " AND decided_by NOT LIKE 'policy:%'"),
        "video_cast_proposals_pending": (
            "SELECT count(*) FROM video_cast_proposals WHERE status='pending'"),
        "video_cast_proposals_policy_archived": (
            "SELECT count(*) FROM video_cast_proposals WHERE status='skipped'"
            " AND decided_by LIKE 'policy:%'"),
    }
    for name, sql in queries.items():
        try:
            row = conn.execute(sql).fetchone()
            result["queues"][name] = int(row[0] or 0) if row else 0
        except Exception:
            result["queues"][name] = None
    from common import legacy_proposal_policy

    try:
        result["queues"].update(legacy_proposal_policy.legacy_policy_summary(conn))
    except Exception:
        pass
    return result
