"""Policy handling for the two legacy proposal queues (AUT06-AUT07).

``metadata_review_proposals`` and ``telegram_performer_proposals`` keep their
existing schema and producers, but gain one explicit disposition: a row can be
``deferred`` by policy instead of being left pending, rejected by a person, or
accepted/approved.  The distinct state and the columns added by migration 0052
make the audit trail durable without overloading a human decision.

The policy is deliberately conservative:

* pending ``metadata_review_proposals`` from sources the automatic scene backfill
  can process, and rows with a recorded retry error, stay pending for automation;
* pending known performer-name suggestions (and untrusted metadata suggestions)
  become history unless they are malformed or have an unknown reason, which stay
  pending and are reported as unknown;
* a manual override conflict is deferred with an explicit reason and audit record;
  the manual value is never changed;
* deferred rows are re-evaluated only when their substantive input fingerprint or
  the policy rule version changes; an unchanged sync does not create a new open
  row.

Nothing here approves a proposal, adds a performer, or changes an accepted or
human-rejected decision.  The batch API mirrors the unified queue's dry-run,
limit, cursor, audit and batch-revert contract.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from common.cast_merge import cast_names
from common.performer_catalog import normalize_name
from common.video_metadata import (
    MetadataValidationError,
    load_metadata_states,
    metadata_source_fingerprint,
    validate_override_patch,
)

METADATA_SOURCE = "metadata_review_proposals"
PERFORMER_SOURCE = "telegram_performer_proposals"
LEGACY_SOURCES = (METADATA_SOURCE, PERFORMER_SOURCE)
DEFERRED_STATUS = "deferred"

# Bump these only when the legacy policy rules themselves change; a rule change
# makes deferred rows eligible for one fresh evaluation.
LEGACY_POLICY_VERSION = 1
LEGACY_RULE_VERSION = 1

TRUSTED_METADATA_SOURCES = frozenset(
    f"{provider}:{method}"
    for provider in ("stashdb", "theporndb")
    for method in ("phash", "oshash", "title_exact", "linked_id",
                   "split_title_duration_v1", "performer_duration_v1")
)
KNOWN_PERFORMER_REASONS = frozenset({
    "uncatalogued_credit", "possible_typo", "ambiguous_catalog_alias",
})
DEFAULT_LIMIT = 200
MAX_LIMIT = 1000

_METADATA_COLUMNS = (
    "id", "video_id", "candidate_fingerprint", "changes", "source", "external_id",
    "source_url", "confidence", "expected_revision", "expected_source_fingerprint",
    "status", "attempt_count", "last_error", "policy_token", "policy_reason",
    "policy_batch_id", "created_at",
)
_PERFORMER_COLUMNS = (
    "id", "video_id", "candidate", "normalized", "matched_text", "source_field",
    "reason", "performer_id", "status", "policy_token", "policy_reason",
    "policy_batch_id", "created_at",
)


def _json_obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        try:
            loaded = json.loads(value)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _hash_material(material: dict[str, Any]) -> str:
    encoded = json.dumps(material, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _history_entry(action: str, *, actor: str, reason: str, **extra: Any) -> dict[str, Any]:
    entry = {"action": action, "actor": str(actor or "policy")[:120], "at": _now_iso(),
             "reason": str(reason or "")}
    entry.update(extra)
    return entry


def _append_history_sql(column_expression: str = "policy_history") -> str:
    return f"{column_expression} = {column_expression} || %s::jsonb"


def _cursor_parts(after: Any) -> tuple[str | None, int]:
    if not after:
        return None, 0
    stamp, _, raw_id = str(after).partition("|")
    try:
        row_id = int(raw_id)
    except (TypeError, ValueError):
        return None, 0
    return (stamp or None), row_id


def _cursor_value(created_at: Any, row_id: Any) -> str:
    stamp = created_at.isoformat() if isinstance(created_at, dt.datetime) else str(created_at or "")
    return f"{stamp}|{int(row_id)}"


def _cursor_sql(after: Any) -> tuple[str, tuple[Any, ...]]:
    stamp, row_id = _cursor_parts(after)
    if not stamp:
        return "", ()
    return (
        " AND (created_at > %s::timestamptz OR"
        " (created_at = %s::timestamptz AND id > %s))",
        (stamp, stamp, row_id),
    )


def _rows(conn, source: str, *, status: str, columns: tuple[str, ...],
          after: Any = None, limit: int | None = None, lock: bool = False) -> list[dict]:
    cursor_sql, params = _cursor_sql(after) if limit is not None else ("", ())
    query = (
        "SELECT " + ", ".join(columns) + f" FROM {source}"
        " WHERE status = %s" + cursor_sql +
        " ORDER BY created_at, id"
    )
    query_params: list[Any] = [status, *params]
    if limit is not None:
        query += " LIMIT %s"
        query_params.append(max(1, min(int(limit), MAX_LIMIT)))
    if lock:
        query += " FOR UPDATE SKIP LOCKED"
    rows = conn.execute(query, tuple(query_params)).fetchall()
    return [dict(zip(columns, row, strict=True)) for row in rows]


def _classify_metadata(conn, row: dict[str, Any]) -> dict[str, Any]:
    changes = _json_obj(row.get("changes"))
    try:
        normalized, resets = validate_override_patch(changes, [])
    except MetadataValidationError as exc:
        return {"action": "keep", "reason": "unknown_changes", "detail": str(exc),
                "token": _hash_material({"raw": row.get("changes")})}
    if resets or not normalized:
        return {"action": "keep", "reason": "unknown_changes",
                "token": _hash_material({"raw": row.get("changes")})}
    source = str(row.get("source") or "").strip().casefold()
    trusted = source in TRUSTED_METADATA_SOURCES
    error = bool(int(row.get("attempt_count") or 0)
                 or str(row.get("last_error") or "").strip())
    if error:
        return {"action": "keep", "reason": "automation_error"}
    if trusted:
        return {"action": "keep", "reason": "automation_trusted_source"}
    video_id = str(row.get("video_id") or "")
    states = load_metadata_states(conn, [video_id])
    state = states.get(video_id)
    if state is None:
        return {"action": "keep", "reason": "unknown_video"}
    overrides = state.get("overrides") if isinstance(state.get("overrides"), dict) else {}
    affected = sorted(normalized)
    manual_fields = [field for field in affected if field in overrides]
    current_fingerprint = metadata_source_fingerprint(state["source"])
    stale = (int(row.get("expected_revision") or 0) != int(state["revision"])
             or str(row.get("expected_source_fingerprint") or "") != current_fingerprint)
    material = {
        "policy_version": LEGACY_POLICY_VERSION,
        "rule_version": LEGACY_RULE_VERSION,
        "kind": "metadata",
        "row": {
            "candidate_fingerprint": str(row.get("candidate_fingerprint") or ""),
            "changes": normalized, "source": source,
            "external_id": str(row.get("external_id") or ""),
            "source_url": str(row.get("source_url") or ""),
            "confidence": float(row.get("confidence") or 0),
            "expected_revision": int(row.get("expected_revision") or 0),
            "expected_source_fingerprint": str(row.get("expected_source_fingerprint") or ""),
        },
        "video": {
            "video_id": video_id,
            "revision": int(state["revision"]),
            "source_fingerprint": current_fingerprint,
            "effective": {field: state["metadata"].get(field) for field in affected},
            "overrides": {field: overrides.get(field) for field in affected
                          if field in overrides},
        },
    }
    if manual_fields:
        reason = "manual_override"
    elif stale:
        reason = "stale_metadata"
    else:
        reason = "optional_metadata"
    return {
        "action": "defer", "reason": reason,
        "token": _hash_material(material),
        "details": {"manual_fields": manual_fields, "stale": stale},
    }


def _classify_performer(conn, row: dict[str, Any]) -> dict[str, Any]:
    reason = str(row.get("reason") or "").strip().casefold()
    candidate = str(row.get("candidate") or "").strip()
    normalized = str(row.get("normalized") or "").strip()
    if reason not in KNOWN_PERFORMER_REASONS:
        return {"action": "keep", "reason": "unknown_reason",
                "token": _hash_material({"reason": reason, "candidate": candidate})}
    if not candidate or not normalized:
        return {"action": "keep", "reason": "unknown_identity_fields"}
    video_id = str(row.get("video_id") or "")
    video = conn.execute(
        "SELECT performers FROM videos WHERE id = %s", (video_id,)
    ).fetchone()
    if video is None:
        return {"action": "keep", "reason": "unknown_video"}
    current_cast = cast_names(video[0])
    cast_keys = sorted({normalize_name(name) for name in current_cast if name})
    override = conn.execute(
        "SELECT fields, revision FROM video_metadata_overrides WHERE video_id = %s",
        (video_id,),
    ).fetchone()
    override_fields = _json_obj(override[0]) if override else {}
    manual_cast = isinstance(override_fields, dict) and "performers" in override_fields
    manual_value = override_fields.get("performers") if manual_cast else None
    manual_revision = int(override[1]) if override else 0
    candidate_key = normalize_name(normalized) or normalize_name(candidate)
    already_in_cast = candidate_key in cast_keys
    material = {
        "policy_version": LEGACY_POLICY_VERSION,
        "rule_version": LEGACY_RULE_VERSION,
        "kind": "performer_name",
        "row": {
            "video_id": video_id, "candidate": candidate, "normalized": normalized,
            "matched_text": str(row.get("matched_text") or ""),
            "source_field": str(row.get("source_field") or ""), "reason": reason,
            "performer_id": str(row.get("performer_id") or ""),
        },
        "video": {
            "cast_keys": cast_keys,
            "manual_cast": manual_cast, "manual_value": manual_value,
            "manual_revision": manual_revision,
        },
    }
    if manual_cast:
        reason_code = "manual_cast_override"
    elif already_in_cast:
        reason_code = "already_in_cast"
    else:
        reason_code = "optional_identity"
    return {
        "action": "defer", "reason": reason_code,
        "token": _hash_material(material),
        "details": {"manual_cast": manual_cast, "already_in_cast": already_in_cast},
    }


def classify_row(conn, source: str, row: dict[str, Any]) -> dict[str, Any]:
    if source == METADATA_SOURCE:
        return _classify_metadata(conn, row)
    if source == PERFORMER_SOURCE:
        return _classify_performer(conn, row)
    raise ValueError(f"Unknown legacy queue: {source}")


def _defer_pending_row(conn, source: str, row: dict[str, Any],
                       classification: dict[str, Any], *, actor: str,
                       batch_id: str | None) -> bool:
    entry = _history_entry(
        "policy_deferred", actor=actor, reason=classification["reason"],
        batch_id=batch_id, token=classification["token"],
        from_status="pending", to_status=DEFERRED_STATUS)
    cursor = conn.execute(
        f"UPDATE {source} SET status = 'deferred', deferred_at = CURRENT_TIMESTAMP,"
        " deferred_by = %s, policy_token = %s, policy_reason = %s,"
        " policy_batch_id = %s, policy_checked_at = CURRENT_TIMESTAMP,"
        f" {_append_history_sql()}"
        " WHERE id = %s AND status = 'pending'",
        (str(actor)[:120], classification["token"], classification["reason"], batch_id,
         json.dumps([entry], default=str), int(row["id"])),
    )
    return bool(getattr(cursor, "rowcount", 0))


def triage_pending_legacy(conn, source: str, *, dry_run: bool = True,
                          limit: int = DEFAULT_LIMIT, after: Any = None,
                          batch_id: str | None = None,
                          actor: str = "policy:triage") -> dict[str, Any]:
    """Evaluate one bounded batch of pending legacy suggestions."""
    if source not in LEGACY_SOURCES:
        raise ValueError(f"Unknown legacy queue: {source}")
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    columns = _METADATA_COLUMNS if source == METADATA_SOURCE else _PERFORMER_COLUMNS
    rows = _rows(conn, source, status="pending", columns=columns, after=after,
                 limit=safe_limit, lock=not dry_run)
    report: dict[str, Any] = {
        "source": source, "dry_run": bool(dry_run), "batch_id": batch_id,
        "scanned": 0, "archived": 0, "deferred": 0, "skipped_unsafe": 0,
        "kept_pending": 0, "skipped_unknown": 0, "skipped_automation": 0,
        "skipped_errors": 0, "skipped_breakdown": {}, "samples": [],
        "has_more": len(rows) >= safe_limit, "next_after": None,
    }
    for row in rows:
        report["scanned"] += 1
        classification = classify_row(conn, source, row)
        if classification["action"] == "defer":
            if dry_run or _defer_pending_row(
                    conn, source, row, classification, actor=actor, batch_id=batch_id):
                report["archived"] += 1
                report["deferred"] += 1
                if len(report["samples"]) < 20:
                    report["samples"].append({
                        "proposal_id": int(row["id"]), "video_id": row.get("video_id"),
                        "reason": classification["reason"],
                        "token": classification["token"],
                    })
            continue
        reason = str(classification["reason"])
        report["kept_pending"] += 1
        report["skipped_breakdown"][reason] = (
            report["skipped_breakdown"].get(reason, 0) + 1)
        if reason.startswith("unknown"):
            report["skipped_unknown"] += 1
        elif reason == "automation_error":
            report["skipped_errors"] += 1
        else:
            report["skipped_automation"] += 1
    if rows:
        report["next_after"] = _cursor_value(rows[-1]["created_at"], rows[-1]["id"])
    return report


def _reopen_one(conn, source: str, row: dict[str, Any],
                classification: dict[str, Any], *, dry_run: bool,
                actor: str) -> str:
    new_defer = classification["action"] == "defer" and (
        str(classification.get("token") or "") != str(row.get("policy_token") or "")
        or classification["reason"] != str(row.get("policy_reason") or ""))
    if not new_defer and classification["action"] == "defer":
        if not dry_run:
            conn.execute(
                f"UPDATE {source} SET policy_checked_at = CURRENT_TIMESTAMP"
                " WHERE id = %s AND status = 'deferred'", (int(row["id"]),))
        return "unchanged"
    if dry_run:
        return "reopened_deferred" if classification["action"] == "defer" else "reopened_pending"
    if classification["action"] == "defer":
        entry = _history_entry(
            "policy_reopened", actor=actor, reason=classification["reason"],
            batch_id=None, token=classification["token"],
            old_reason=row.get("policy_reason"), old_token=row.get("policy_token"),
            from_status=DEFERRED_STATUS, to_status=DEFERRED_STATUS)
        conn.execute(
            f"UPDATE {source} SET policy_token = %s, policy_reason = %s,"
            " policy_batch_id = NULL, policy_checked_at = CURRENT_TIMESTAMP,"
            f" {_append_history_sql()}"
            " WHERE id = %s AND status = 'deferred'",
            (classification["token"], classification["reason"],
             json.dumps([entry], default=str), int(row["id"])),
        )
        return "reopened_deferred"
    entry = _history_entry(
        "policy_reopened", actor=actor, reason=classification["reason"],
        batch_id=None, old_reason=row.get("policy_reason"), old_token=row.get("policy_token"),
        from_status=DEFERRED_STATUS, to_status="pending")
    cursor = conn.execute(
        f"UPDATE {source} SET status = 'pending', deferred_at = NULL, deferred_by = NULL,"
        " policy_token = '', policy_reason = '', policy_batch_id = NULL,"
        " policy_checked_at = NULL,"
        f" {_append_history_sql()}"
        " WHERE id = %s AND status = 'deferred'",
        (json.dumps([entry], default=str), int(row["id"])),
    )
    return "reopened_pending" if getattr(cursor, "rowcount", 0) else "conflict"


def reopen_deferred_legacy(conn, *, dry_run: bool = False, limit: int = DEFAULT_LIMIT,
                           source: str = "all", actor: str = "policy") -> dict[str, Any]:
    """Re-evaluate deferred rows when their data or policy rule fingerprint changes."""
    if source not in ("all", *LEGACY_SOURCES):
        raise ValueError(f"Unknown legacy queue: {source}")
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    sources = LEGACY_SOURCES if source == "all" else (source,)
    reports: dict[str, Any] = {}
    for name in sources:
        columns = _METADATA_COLUMNS if name == METADATA_SOURCE else _PERFORMER_COLUMNS
        query = (
            "SELECT " + ", ".join(columns) + f" FROM {name} WHERE status = 'deferred'"
            " ORDER BY policy_checked_at NULLS FIRST, id LIMIT %s"
        )
        if not dry_run:
            query += " FOR UPDATE SKIP LOCKED"
        rows = [dict(zip(columns, row, strict=True))
                for row in conn.execute(query, (safe_limit,)).fetchall()]
        report: dict[str, Any] = {
            "source": name, "dry_run": bool(dry_run), "scanned": len(rows),
            "checked_unchanged": 0, "reopened": 0, "reopened_deferred": 0,
            "reopened_pending": 0, "conflicts": 0, "has_more": len(rows) >= safe_limit,
        }
        for row in rows:
            classification = classify_row(conn, name, row)
            outcome = _reopen_one(conn, name, row, classification, dry_run=dry_run,
                                  actor=actor)
            if outcome == "unchanged":
                report["checked_unchanged"] += 1
            elif outcome == "conflict":
                report["conflicts"] += 1
            else:
                report["reopened"] += 1
                report[outcome] = report.get(outcome, 0) + 1
        reports[name] = report
    return {"dry_run": bool(dry_run), "sources": reports,
            "reopened": sum(int(part["reopened"]) for part in reports.values()),
            "checked_unchanged": sum(int(part["checked_unchanged"])
                                     for part in reports.values())}


def revert_deferred_batch(conn, batch_id: str, *, dry_run: bool = True,
                          actor: str = "policy") -> dict[str, Any]:
    """Reopen deferred legacy rows written by one explicit policy batch."""
    restored: dict[str, int] = {}
    conflicts: list[dict[str, Any]] = []
    for source in LEGACY_SOURCES:
        columns = ("id", "status")
        query = (
            "SELECT " + ", ".join(columns) + f" FROM {source}"
            " WHERE policy_batch_id = %s ORDER BY id"
        )
        if not dry_run:
            query += " FOR UPDATE"
        rows = conn.execute(query, (str(batch_id),)).fetchall()
        count = 0
        for raw in rows:
            row_id, status = int(raw[0]), str(raw[1])
            if status != DEFERRED_STATUS:
                conflicts.append({"source": source, "proposal_id": row_id,
                                  "reason": "changed_since_policy", "status": status})
                continue
            if dry_run:
                count += 1
                continue
            entry = _history_entry(
                "policy_reverted", actor=actor, reason="batch_revert",
                batch_id=str(batch_id), from_status=DEFERRED_STATUS, to_status="pending")
            cursor = conn.execute(
                f"UPDATE {source} SET status = 'pending', deferred_at = NULL,"
                " deferred_by = NULL, policy_token = '', policy_reason = '',"
                " policy_batch_id = NULL, policy_checked_at = NULL,"
                f" {_append_history_sql()}"
                " WHERE id = %s AND status = 'deferred'",
                (json.dumps([entry], default=str), row_id),
            )
            if getattr(cursor, "rowcount", 0):
                count += 1
            else:
                conflicts.append({"source": source, "proposal_id": row_id,
                                  "reason": "changed_since_policy"})
        restored[source] = count
    return {"restored": restored, "restored_total": sum(restored.values()),
            "conflicts": conflicts}


def run_legacy_policy(conn, *, dry_run: bool = False, limit: int = DEFAULT_LIMIT,
                      actor: str = "automation") -> dict[str, Any]:
    """Normal-pass entry point: defer new optional rows, then reopen changed ones."""
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    from common import catalog_automation_control

    if catalog_automation_control.is_stopped(conn):
        return {"dry_run": bool(dry_run), "stopped": True, "pending": {},
                "reopen": {"sources": {}, "reopened": 0, "checked_unchanged": 0},
                "deferred": 0, "reopened": 0, "kept_pending": 0}
    pending = {
        source: triage_pending_legacy(
            conn, source, dry_run=dry_run, limit=safe_limit, after=None,
            batch_id=None, actor=actor)
        for source in LEGACY_SOURCES
    }
    reopened = reopen_deferred_legacy(
        conn, dry_run=dry_run, limit=safe_limit, source="all", actor=actor)
    return {
        "dry_run": bool(dry_run),
        "pending": pending,
        "reopen": reopened,
        "deferred": sum(int(part["deferred"]) for part in pending.values()),
        "reopened": int(reopened.get("reopened") or 0),
        "kept_pending": sum(int(part["kept_pending"]) for part in pending.values()),
    }


def legacy_policy_summary(conn) -> dict[str, Any]:
    """Counts that show policy history apart from open and human decisions."""
    out: dict[str, Any] = {}
    for source, prefix in ((METADATA_SOURCE, "metadata_review"),
                           (PERFORMER_SOURCE, "telegram_performer")):
        rows = conn.execute(
            f"SELECT status, count(*) FROM {source} GROUP BY status").fetchall()
        counts = {str(status): int(count) for status, count in rows}
        out[f"{prefix}_pending"] = counts.get("pending", 0)
        out[f"{prefix}_deferred"] = counts.get("deferred", 0)
        out[f"{prefix}_human_decided"] = sum(
            count for status, count in counts.items()
            if status in ("accepted", "rejected", "approved"))
    trusted = sorted(TRUSTED_METADATA_SOURCES)
    row = conn.execute(
        "SELECT count(*) FROM metadata_review_proposals WHERE status = 'pending'"
        " AND lower(source) = ANY(%s)", (trusted,)).fetchone()
    out["metadata_review_automation_pending"] = int(row[0] or 0) if row else 0
    row = conn.execute(
        "SELECT count(*) FROM metadata_review_proposals WHERE status = 'pending'"
        " AND (attempt_count > 0 OR btrim(last_error) <> '')").fetchone()
    out["metadata_review_error_pending"] = int(row[0] or 0) if row else 0
    rows = conn.execute(
        "SELECT reason, count(*) FROM telegram_performer_proposals"
        " WHERE status = 'pending' GROUP BY reason").fetchall()
    out["telegram_performer_unknown_pending"] = sum(
        int(count) for reason, count in rows
        if str(reason or "").strip().casefold() not in KNOWN_PERFORMER_REASONS)
    return out
