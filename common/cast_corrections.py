"""Confirmed spelling corrections for an existing cast entry (AUD09 R1-R2).

The correction is intentionally narrower than a fuzzy match:

* only an existing slot in ``videos.performers`` is rewritten - no performer is
  added, removed, or reordered;
* the identity must be confirmed by a ``reviewed``/``manual`` catalogue alias or a
  merge alias that maps to one active catalogue person, and the target spelling is
  that person's canonical catalogue name;
* a hand-written ``performers`` override, a rejected name, an ambiguous alias, or a
  target already present in the same list is left untouched;
* every write is journaled in ``automation_decisions`` with the before/after cast,
  so the existing :func:`common.automation.revert_decision` restores it only while
  the film still holds the value the correction wrote.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from common.cast_merge import cast_names, flatten_name
from common.performer_catalog import normalize_name

RULE_ID = "auto_apply.canonical_credit_spelling"
DEFAULT_LIMIT = 200
MAX_LIMIT = 1000


def _rule_enabled(conn) -> bool:
    try:
        row = conn.execute(
            "SELECT enabled FROM automation_rules WHERE rule_id = %s", (RULE_ID,)
        ).fetchone()
    except Exception:
        return True
    return True if row is None else bool(row[0])


def _active_catalog(conn) -> tuple[dict[str, str], dict[str, set[str]]]:
    rows = conn.execute(
        "SELECT id, name FROM performer_catalog WHERE active = TRUE").fetchall()
    active: dict[str, str] = {}
    owners: dict[str, set[str]] = defaultdict(set)
    for performer_id, name in rows:
        pid, canonical = str(performer_id or ""), str(name or "").strip()
        if pid and canonical:
            active[pid] = canonical
            owners[normalize_name(canonical)].add(pid)
    return active, owners


def _confirmed_alias_candidates(conn, active: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    rows = conn.execute(
        "SELECT performer_id, alias, origin FROM performer_catalog_aliases"
        " WHERE approved = TRUE AND origin IN ('reviewed', 'manual')"
        " ORDER BY performer_id, lower(alias)"
    ).fetchall()
    entries: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    for performer_id, alias, origin in rows:
        pid, alias_text = str(performer_id or ""), str(alias or "").strip()
        canonical = active.get(pid)
        if not canonical or not alias_text:
            continue
        key = normalize_name(alias_text)
        if not key or (pid, key) in seen:
            continue
        seen.add((pid, key))
        entries[key].append({
            "performer_id": pid, "alias": alias_text, "canonical": canonical,
            "origin": str(origin or "reviewed"),
        })
    return entries


def load_confirmed_aliases(conn) -> dict[str, dict[str, Any]]:
    """Build the unambiguous ``normalized alias -> canonical target`` index.

    Only approved catalogue aliases with the explicit ``reviewed``/``manual``
    origin are used.  Two people sharing an alias, an alias colliding with another
    person's canonical name, or an ambiguous canonical spelling are omitted rather
    than guessed.
    """
    active, canonical_owners = _active_catalog(conn)
    entries = _confirmed_alias_candidates(conn, active)
    index: dict[str, dict[str, Any]] = {}
    for key, candidates in entries.items():
        owner_ids = {candidate["performer_id"] for candidate in candidates}
        canonical_ids = canonical_owners.get(key, set())
        if len(owner_ids) != 1 or (canonical_ids and canonical_ids != owner_ids):
            continue
        pid = next(iter(owner_ids))
        canonical = active.get(pid) or ""
        if not canonical or canonical_owners.get(normalize_name(canonical), set()) != {pid}:
            continue
        index[key] = candidates[0]
    return index


def resolve_cast_credit(credit: str, index: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Return the confirmed canonical correction for one existing credit, if any."""
    key = normalize_name(credit)
    if not key:
        return None
    candidate = index.get(key)
    if candidate is None:
        return None
    canonical = str(candidate["canonical"])
    if str(credit).strip() == canonical:
        return None
    return candidate


def _manual_cast(conn, video_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM video_metadata_overrides WHERE video_id = %s"
        " AND fields ? 'performers'", (str(video_id),),
    ).fetchone()
    return row is not None


def _rejected_keys(conn, video_id: str) -> set[str]:
    from common.cast_merge import rejected_names

    names = rejected_names(conn, video_id)
    keys = {normalize_name(name) for name in names}
    keys |= {flatten_name(name) for name in names}
    return {key for key in keys if key}


def _plan_for_cast(before: list[str], index: dict[str, dict[str, Any]],
                   rejected: set[str]) -> tuple[list[str], list[dict[str, Any]]]:
    after = list(before)
    corrections: list[dict[str, Any]] = []
    present = {normalize_name(name) for name in before}
    replaced: set[int] = set()
    candidates: list[tuple[int, dict[str, Any]]] = []
    for position, credit in enumerate(before):
        if normalize_name(credit) in rejected or flatten_name(credit) in rejected:
            continue
        candidate = resolve_cast_credit(credit, index)
        if candidate is None:
            continue
        target_key = normalize_name(str(candidate["canonical"]))
        if target_key in present:
            continue
        candidates.append((position, candidate))
    target_counts: dict[str, int] = defaultdict(int)
    for _position, candidate in candidates:
        target_counts[normalize_name(str(candidate["canonical"]))] += 1
    for position, candidate in candidates:
        canonical = str(candidate["canonical"])
        target_key = normalize_name(canonical)
        # Two different slots asking for the same target could collapse a duplicate;
        # leave that decision alone rather than guessing which slot to keep.
        if target_counts[target_key] != 1:
            continue
        if position in replaced or target_key in present:
            continue
        old = before[position]
        after[position] = canonical
        present.add(target_key)
        replaced.add(position)
        corrections.append({
            "position": position, "from": old, "to": canonical,
            "performer_id": candidate["performer_id"],
            "alias": candidate["alias"], "origin": candidate["origin"],
        })
    return after, corrections


def _record_correction(conn, video_id: str, before: list[str], after: list[str],
                       corrections: list[dict[str, Any]], *, actor: str) -> int:
    from common.automation_attention import POLICY_VERSION

    details = {
        "cast": {"before": before, "after": after},
        "corrections": corrections,
        "policy_version": int(POLICY_VERSION),
        "mode": "confirmed_alias_spelling",
    }
    row = conn.execute(
        "INSERT INTO automation_decisions (proposal_id, video_id, kind, rule_id,"
        " rule_version, decision, outcome, reason, changed, details, actor)"
        " VALUES (NULL, %s, 'cast', %s, 1, 'auto_apply', 'applied', %s, TRUE,"
        "         %s::jsonb, %s) RETURNING decision_id",
        (str(video_id), RULE_ID,
         "Existing cast entry rewritten to its confirmed canonical spelling",
         json.dumps(details, ensure_ascii=False, default=str), str(actor)[:120]),
    ).fetchone()
    return int(row[0])


def _candidate_video_rows(conn, index: dict[str, dict[str, Any]], *, cursor: str,
                          limit: int, dry_run: bool) -> list[tuple]:
    alias_lower = sorted({
        str(item["alias"]).lower() for item in index.values() if item.get("alias")})
    base_query = (
        "SELECT v.id, v.performers FROM videos v"
        " WHERE v.performers IS NOT NULL AND v.performers <> '[]'::jsonb AND v.id > %s"
    )
    try:
        query = (
            base_query
            + " AND EXISTS (SELECT 1 FROM video_performers vp"
              " WHERE vp.video_id = v.id AND lower(vp.performer_name) = ANY(%s))"
              " ORDER BY v.id LIMIT %s"
        )
        if not dry_run:
            query += " FOR UPDATE OF v"
        return conn.execute(query, (cursor, alias_lower, limit)).fetchall()
    except Exception:
        query = base_query + " ORDER BY v.id LIMIT %s"
        if not dry_run:
            query += " FOR UPDATE"
        return conn.execute(query, (cursor, limit)).fetchall()


def _apply_video_correction(conn, video_id: str, before: list[str], after: list[str],
                            corrections: list[dict[str, Any]], *, dry_run: bool,
                            actor: str) -> int | None:
    if dry_run:
        return None
    conn.execute(
        "UPDATE videos SET performers = %s WHERE id = %s",
        (json.dumps(after, ensure_ascii=False), video_id),
    )
    return _record_correction(conn, video_id, before, after, corrections, actor=actor)


def correct_confirmed_cast_spellings(conn, *, dry_run: bool = True,
                                     limit: int = DEFAULT_LIMIT,
                                     after_id: str | None = None,
                                     actor: str = "cast-corrections") -> dict[str, Any]:
    """Correct existing cast slots whose confirmed alias has a canonical spelling.

    Returns a bounded, resumable report.  It never injects a new performer and
    never touches a manual override, rejected credit, ambiguous alias, or a later
    edit; ``dry_run=True`` is the default and reports candidates without writing.
    """
    safe_limit = max(1, min(int(limit), MAX_LIMIT))
    cursor = str(after_id or "")
    report: dict[str, Any] = {
        "dry_run": bool(dry_run), "rule_id": RULE_ID, "scanned": 0,
        "videos_changed": 0, "corrections": 0, "samples": [],
        "has_more": False, "next_after": cursor, "rule_enabled": _rule_enabled(conn),
        "stopped": False,
    }
    from common import catalog_automation_control

    if catalog_automation_control.is_stopped(conn):
        report["stopped"] = True
        report["skipped"] = "automation_stopped"
        return report
    if not report["rule_enabled"]:
        report["skipped"] = "rule_disabled"
        return report
    index = load_confirmed_aliases(conn)
    if not index:
        return report
    rows = _candidate_video_rows(
        conn, index, cursor=cursor, limit=safe_limit, dry_run=dry_run)
    report["has_more"] = len(rows) >= safe_limit
    if rows:
        report["next_after"] = str(rows[-1][0])
    for video_id, raw in rows:
        report["scanned"] += 1
        vid = str(video_id)
        before = cast_names(raw)
        if not before or _manual_cast(conn, vid):
            continue
        after, corrections = _plan_for_cast(before, index, _rejected_keys(conn, vid))
        if not corrections or after == before:
            continue
        report["videos_changed"] += 1
        report["corrections"] += len(corrections)
        decision_id = _apply_video_correction(
            conn, vid, before, after, corrections, dry_run=dry_run, actor=actor)
        if len(report["samples"]) < 20:
            report["samples"].append({
                "video_id": vid, "decision_id": decision_id,
                "before": before, "after": after, "corrections": corrections,
            })
    return report


def undo_cast_correction(conn, decision_id: int, *, dry_run: bool = True,
                         force: bool = False, actor: str = "cast-corrections") -> dict[str, Any]:
    """Restore one journaled spelling correction through the shared revert guard."""
    from common.automation import revert_decision

    report = revert_decision(conn, int(decision_id), dry_run=dry_run,
                             actor=actor, force=force)
    if report.get("rule_id") not in (None, RULE_ID):
        report["ok"] = False
        report["reason"] = "not_a_cast_correction"
    return report
