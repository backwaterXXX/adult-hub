"""Read-only candidate analysis for conflict-prone corrections (AUD09 R3-R5).

Nothing in this module writes a film, a proposal, an alias, a merge or a duplicate
decision.  It is the observation surface for the classes that remain dry-run in
0.8.5: the corrected edit-distance typos, confirmed-alias profile merges, and
exact-copy film groups.  The production engine deliberately does not call the
corrected typo matcher or the profile/duplicate merge writers from here.
"""

from __future__ import annotations

import json
from typing import Any

from common.duplicate_evidence import extract_part_identity
from common.performer_catalog import (
    _closest_typo_record,
    _edit_distance_one,
    load_catalog,
    normalize_name,
    prepare_catalog,
)
from common.performers import is_safe_alias

DEFAULT_LIMIT = 200
MAX_LIMIT = 1000


def analyze_corrected_typos(conn, *, limit: int = DEFAULT_LIMIT,
                            after_id: int = 0) -> dict[str, Any]:
    """Report typo candidates the corrected one-edit matcher would add or confirm.

    Only existing pending ``telegram_performer_proposals`` are inspected.  The
    report compares the corrected matcher's single candidate with the proposal's
    recorded reason/performer; it never creates a proposal or changes a cast.
    """
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    safe_after = max(0, int(after_id or 0))
    records = load_catalog(conn)
    prepared = prepare_catalog(records)
    index = prepared["index"]
    rows = conn.execute(
        "SELECT id, video_id, candidate, matched_text, reason, performer_id"
        " FROM telegram_performer_proposals"
        " WHERE status = 'pending' AND id > %s ORDER BY id LIMIT %s",
        (safe_after, safe_limit),
    ).fetchall()
    report: dict[str, Any] = {
        "mode": "dry_run", "source": "telegram_performer_proposals",
        "scanned": len(rows), "candidates": 0, "would_add_candidate": 0,
        "samples": [], "batch_complete": len(rows) < safe_limit,
        "next_after_id": int(rows[-1][0]) if rows else safe_after,
    }
    for proposal_id, video_id, candidate, matched_text, reason, performer_id in rows:
        text = str(matched_text or candidate or "").strip()
        key = normalize_name(text)
        if not key or len(key) < 10 or key in index:
            continue
        target = _closest_typo_record(key, prepared, index, matcher=_edit_distance_one)
        if not target or not target.get("persisted", True):
            continue
        already = (str(reason or "") == "possible_typo"
                   and str(performer_id or "") == str(target["id"]))
        report["candidates"] += 1
        if not already:
            report["would_add_candidate"] += 1
        if len(report["samples"]) < 20:
            report["samples"].append({
                "proposal_id": int(proposal_id), "video_id": str(video_id),
                "candidate": text, "target_id": str(target["id"]),
                "target_name": str(target["name"]),
                "current_reason": str(reason or ""),
                "already_proposed": already,
            })
    return report


def analyze_profile_merge_candidates(conn, *, limit: int = DEFAULT_LIMIT,
                                     after_id: int = 0) -> dict[str, Any]:
    """Preview confirmed-alias profile merges without executing any merge."""
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    safe_after = max(0, int(after_id or 0))
    rows = conn.execute(
        "SELECT a.id, a.performer_id, c.name, a.alias, a.origin,"
        "       o.id, o.name"
        " FROM performer_catalog_aliases a"
        " JOIN performer_catalog c ON c.id = a.performer_id AND c.active = TRUE"
        " JOIN performer_catalog o ON o.active = TRUE"
        "   AND lower(o.name) = lower(a.alias) AND o.id <> a.performer_id"
        " WHERE a.approved = TRUE AND a.origin IN ('reviewed', 'manual')"
        "   AND a.id > %s ORDER BY a.id LIMIT %s",
        (safe_after, safe_limit),
    ).fetchall()
    alias_owners: dict[str, set[str]] = {}
    for performer_id, alias in conn.execute(
            "SELECT performer_id, alias FROM performer_catalog_aliases"
            " WHERE approved = TRUE AND origin IN ('reviewed', 'manual')"
            " ORDER BY lower(alias), performer_id").fetchall():
        key = normalize_name(str(alias or ""))
        if key:
            alias_owners.setdefault(key, set()).add(str(performer_id or ""))
    report: dict[str, Any] = {
        "mode": "dry_run", "source": "performer_catalog_aliases",
        "scanned": len(rows), "candidates": 0, "blocked": 0, "samples": [],
        "batch_complete": len(rows) < safe_limit,
        "next_after_id": int(rows[-1][0]) if rows else safe_after,
    }
    for row in rows:
        alias_id, target_id, target_name, alias, origin, source_id, source_name = row
        alias_text, canonical = str(alias or "").strip(), str(target_name or "").strip()
        report["candidates"] += 1
        blocked_reason = None
        if len(alias_owners.get(normalize_name(alias_text), set())) > 1:
            blocked_reason = "alias_collision"
        elif not is_safe_alias(alias_text, canonical):
            blocked_reason = "unsafe_alias"
        else:
            try:
                override = conn.execute(
                    "SELECT lower(name) FROM performer_profile_overrides"
                    " WHERE lower(name) IN (lower(%s), lower(%s)) LIMIT 1",
                    (alias_text, canonical),
                ).fetchone()
                if override:
                    blocked_reason = "manual_profile_override"
            except Exception:
                override = None
        if blocked_reason:
            report["blocked"] += 1
        if len(report["samples"]) < 20:
            report["samples"].append({
                "alias_id": int(alias_id), "alias": alias_text,
                "alias_profile_id": str(source_id), "alias_profile_name": str(source_name or ""),
                "canonical_id": str(target_id), "canonical": canonical,
                "origin": str(origin or ""), "eligible_for_later_dry_run": not blocked_reason,
                "blocked_reason": blocked_reason,
            })
    return report


def _telegram_file_id(row: dict[str, Any]) -> str | None:
    from resolver.video_duplicate_scoring import _telegram_file_id as extract

    return extract(row)


def analyze_exact_copy_candidates(conn, *, limit: int = DEFAULT_LIMIT,
                                  after_id: str = "") -> dict[str, Any]:
    """Read Telegram rows and report repeated full file ids; never hides or merges."""
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    cursor = str(after_id or "")
    rows = conn.execute(
        "SELECT id, provider, title, duration, source_text, source_filename,"
        "       scene_match_source, scene_match_external_id, slug"
        " FROM videos WHERE provider = 'telegram' AND id > %s"
        " ORDER BY id LIMIT %s",
        (cursor, safe_limit),
    ).fetchall()
    columns = ("id", "provider", "title", "duration", "source_text", "source_filename",
               "scene_match_source", "scene_match_external_id", "slug")
    groups: dict[str, list[dict[str, Any]]] = {}
    for raw in rows:
        row = dict(zip(columns, raw, strict=True))
        file_id = _telegram_file_id(row)
        if file_id:
            groups.setdefault(file_id, []).append(row)
    report: dict[str, Any] = {
        "mode": "dry_run", "source": "videos", "scanned": len(rows),
        "groups": 0, "conflicting_parts": 0, "samples": [],
        "batch_complete": len(rows) < safe_limit,
        "next_after_id": str(rows[-1][0]) if rows else cursor,
        "note": "Exact-copy film merging remains dry-run in 0.8.5; nothing is hidden.",
    }
    for file_id, members in groups.items():
        if len(members) < 2:
            continue
        report["groups"] += 1
        parts = [extract_part_identity(member) for member in members]
        part_values = {json.dumps(value[1], sort_keys=True, default=str) for value in parts}
        conflict = len(part_values) > 1 or any(part[0] and part[1] is None for part in parts)
        if conflict:
            report["conflicting_parts"] += 1
        if len(report["samples"]) < 20:
            report["samples"].append({
                "telegram_file_id": file_id,
                "video_ids": [str(member["id"]) for member in members],
                "durations": [member.get("duration") for member in members],
                "part_identities": [part[1] for part in parts],
                "only_exact_copy_safe": not conflict,
            })
    return report


def dry_run_summary(conn, *, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """One read-only summary for the CLI; each section names its own limits."""
    return {
        "mode": "dry_run",
        "typos": analyze_corrected_typos(conn, limit=limit),
        "profile_merges": analyze_profile_merge_candidates(conn, limit=limit),
        "exact_copies": analyze_exact_copy_candidates(conn, limit=limit),
        "writes": 0,
    }
