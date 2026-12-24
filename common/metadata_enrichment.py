"""Stage 6A/6B/6C/6D metadata enrichment orchestration using existing PostgreSQL tables.

Lock ordering invariant (strictly identical in ``apply`` and ``rollback``):
1. ``admin_operation_plans`` row (``FOR UPDATE``)
2. ``videos`` rows (``ORDER BY id FOR UPDATE``) — keeper + referenced donors
3. ``video_metadata_overrides`` rows (``ORDER BY video_id FOR UPDATE``)
4. ``video_fingerprints`` PHASH rows (``ORDER BY video_id FOR SHARE``)
5. ``video_duplicate_decisions`` rows (``ORDER BY keeper_id, loser_id FOR UPDATE``) + post-lock re-probe
6. ``automation_rules`` row (``FOR SHARE``) and sorted 64-bit advisory locks per proposal ``dedupe_key``

Note on ``READ COMMITTED``: post-lock re-probe closes the race window for decisions
committed before snapshot reads, while uncoordinated external writers doing brand-new
``INSERT INTO video_duplicate_decisions`` cannot be prevented without writer-side
locking or ``SERIALIZABLE`` isolation.

Plan state transitions (reusing ``admin_operation_plans`` CHECK states ``previewed``/``queued``/``expired``):
- ``approve``: ``state='previewed'``, ``result.status='approved'``
- ``apply``: requires ``state IN ('previewed','queued')``, ``expires_at > clock_timestamp()``,
  ``schema_version == 3``, ``policy_version == 'stage6-v3'``, valid ``plan_hash``.
  Transitions to ``state='queued'``, ``result.status='applied'`` only when nothing is deferred;
  keeps ``state='previewed'`` with ``result.status='deferred'``/``'partial'`` while retryable.
  Completed ``applied`` retry is a no-op. ``rolled_back`` / ``expired`` refuse writes.
- ``rollback``: locks plan FIRST; allowed even after ``expires_at``; writes ``result.status='rolled_back'``
  and refuses to mark unexecuted batches as ``rolled_back``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from common.managed_sources import canonical_channel_id
from common.material_relation import IDENTICAL
from common.metadata_enrichment_guard import install_guards, release_guards
from common.metadata_enrichment_quality import (
    AUTO_ENRICHABLE_FIELDS,
    FIELD_POLICY_MAP,
    LIST_FIELDS,
    PLAN_SCHEMA_VERSION,
    POLICY_VERSION,
    canonical_plan_hash,
    canonicalize_approved_aliases,
    classify_duplicate_relation,
    is_empty_value,
    normalize_value,
    parse_json_obj,
    parse_list,
    plan_cast_review_suggestions,
    plan_field_decision,
    plan_thumbnail_suggestion,
    validate_batch_id,
)
from common.processing_state import _as_seconds, input_version, should_process, states_for

OPERATION_TYPE = "metadata_enrichment_batch"
DEFAULT_SCAN_LIMIT = 200
MAX_SCAN_LIMIT = 1000
DEFAULT_VIDEO_LIMIT = 25
MAX_VIDEO_LIMIT = 500
DEFAULT_CONFLICT_LIMIT = 50
MAX_CONFLICT_LIMIT = 500
DEFAULT_SUGGESTION_LIMIT = 50
MAX_SUGGESTION_LIMIT = 500
DEFAULT_MAX_DUPS_PER_KEEPER = 50
MAX_DUPS_PER_KEEPER = 500
MAX_PROPOSAL_LIMIT = 100


def _automation_policy_enabled(conn, *, for_share: bool = False) -> bool:
    suffix = " FOR SHARE" if for_share else ""
    row = conn.execute(
        f"SELECT enabled FROM automation_rules WHERE rule_id = 'auto_apply.published_metadata'{suffix}"
    ).fetchone()
    return True if row is None else bool(row[0])


def _load_duplicate_groups_paged(
    conn,
    *,
    scan_limit: int,
    max_dups_per_keeper: int = DEFAULT_MAX_DUPS_PER_KEEPER,
    after_video_id: str | None = None,
    video_ids: list[str] | None = None,
) -> tuple[list[str], dict[str, list[dict[str, Any]]], set[str], bool]:
    """Load a bounded, keyset-paginated slice of keepers and capped duplicate rows.

    Returns ``(keeper_ids, groups, incomplete_keepers, has_more_keepers)``.
    If a keeper has more than ``max_dups_per_keeper`` active duplicates, it is added
    to ``incomplete_keepers`` so callers DEFER instead of inheriting from partial evidence.
    """
    if video_ids and after_video_id:
        raise ValueError("Cannot combine video_ids with after_video_id cursor.")
    params: list[Any] = []
    clauses = ["d.state = 'active'", "d.snapshot IS NOT NULL"]
    if video_ids:
        clauses.append("d.keeper_id = ANY(%s)")
        params.append(list(dict.fromkeys(str(v) for v in video_ids)))
    elif after_video_id:
        clauses.append("d.keeper_id > %s")
        params.append(str(after_video_id))
    where = " AND ".join(clauses)
    keeper_rows = conn.execute(
        f"SELECT DISTINCT d.keeper_id FROM video_duplicate_decisions d "
        f"JOIN videos v ON v.id = d.keeper_id WHERE {where} "
        f"ORDER BY d.keeper_id LIMIT %s",
        (*params, scan_limit + 1),
    ).fetchall()
    has_more = len(keeper_rows) > scan_limit
    keeper_ids = [str(row[0]) for row in keeper_rows[:scan_limit]]
    if not keeper_ids:
        return [], {}, set(), False

    probe_cap = max_dups_per_keeper + 1
    dup_rows = conn.execute(
        """
        WITH ranked AS (
            SELECT d.keeper_id, d.loser_id, d.evidence, d.snapshot,
                   ROW_NUMBER() OVER (PARTITION BY d.keeper_id ORDER BY d.loser_id) AS rn
            FROM video_duplicate_decisions d
            WHERE d.state = 'active' AND d.snapshot IS NOT NULL AND d.keeper_id = ANY(%s)
        )
        SELECT r.keeper_id, r.loser_id, r.evidence, r.snapshot,
               lv.id IS NOT NULL AS live_exists,
               lv.title, lv.plot, lv.categories, lv.performers, lv.thumbnail,
               lv.studio, lv.tags, lv.date_released, lv.duration,
               lv.source_text, lv.source_filename, lv.scene_match_source,
               lv.scene_match_external_id, lv.channel_name,
               lo.fields AS live_override_fields,
               coalesce(lo.revision, 0) AS live_override_rev,
               (SELECT f.fingerprint FROM video_fingerprints f
                WHERE f.video_id = r.loser_id AND f.algorithm = 'PHASH') AS loser_phash
        FROM ranked r
        LEFT JOIN videos lv ON lv.id = r.loser_id
        LEFT JOIN video_metadata_overrides lo ON lo.video_id = r.loser_id
        WHERE r.rn <= %s
        ORDER BY r.keeper_id, r.loser_id
        """,
        (keeper_ids, probe_cap),
    ).fetchall()

    groups: dict[str, list[dict[str, Any]]] = {}
    incomplete_keepers: set[str] = set()
    for row in dup_rows:
        keeper_id = str(row[0])
        bucket = groups.setdefault(keeper_id, [])
        if len(bucket) >= max_dups_per_keeper:
            incomplete_keepers.add(keeper_id)
            continue
        bucket.append(_build_dup_entry(row))
    _populate_missing_snapshot_channel_names(conn, groups)
    return keeper_ids, groups, incomplete_keepers, has_more


def _extract_telegram_channel_id(video_id: str) -> str | None:
    clean = str(video_id or "").strip()
    if not clean.startswith("telegram:"):
        return None
    ref = clean[len("telegram:"):]
    parts = ref.rsplit(":", 2)
    if len(parts) == 3 and parts[0]:
        return canonical_channel_id(parts[0])
    head = ref.split(":", 1)[0].strip()
    return canonical_channel_id(head) if head else None


def _lookup_channel_names_by_source(conn, source_ids: list[str]) -> dict[str, str]:
    if not source_ids:
        return {}
    rows = conn.execute(
        """
        SELECT DISTINCT ON (vs.source_id) vs.source_id, btrim(v.channel_name)
        FROM video_sources vs
        JOIN videos v ON v.id = vs.video_id
        WHERE vs.source_id = ANY(%s)
          AND v.channel_name IS NOT NULL AND btrim(v.channel_name) <> ''
        ORDER BY vs.source_id, vs.is_active DESC, vs.priority ASC, vs.id ASC
        """,
        (source_ids,),
    ).fetchall()
    return {str(r[0]): str(r[1]) for r in rows if r[1]}


def _lookup_channel_names_by_channel_id(conn, channel_ids: list[str]) -> dict[str, str]:
    if not channel_ids:
        return {}
    rows = conn.execute(
        """
        SELECT DISTINCT ON (stable_cid)
               regexp_replace(coalesce(vs.channel_id, ''), '^-100', '') AS stable_cid,
               btrim(v.channel_name)
        FROM video_sources vs
        JOIN videos v ON v.id = vs.video_id
        WHERE regexp_replace(coalesce(vs.channel_id, ''), '^-100', '') = ANY(%s)
          AND v.channel_name IS NOT NULL AND btrim(v.channel_name) <> ''
        ORDER BY stable_cid, vs.is_active DESC, vs.priority ASC, vs.id ASC
        """,
        (channel_ids,),
    ).fetchall()
    return {str(r[0]): str(r[1]) for r in rows if r[1]}


def _missing_snapshot_entries(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    return [
        entry
        for entries in groups.values()
        for entry in entries
        if (
            entry.get("donor_origin") == "historical_snapshot"
            and isinstance(entry.get("video"), dict)
            and entry["video"]
            and not str(entry["video"].get("channel_name") or "").strip()
        )
    ]


def _populate_missing_snapshot_channel_names(conn, groups: dict[str, list[dict[str, Any]]]) -> None:
    """Backfill channel_name on old historical snapshots from video_sources/videos."""
    missing = _missing_snapshot_entries(groups)
    if not missing:
        return

    loser_ids = list(dict.fromkeys(str(e["loser_id"]) for e in missing if e.get("loser_id")))
    by_source_id = _lookup_channel_names_by_source(conn, loser_ids)

    unresolved: list[tuple[dict[str, Any], str]] = []
    for entry in missing:
        lid = str(entry.get("loser_id") or "")
        if lid in by_source_id:
            entry["video"]["channel_name"] = by_source_id[lid]
            continue
        raw_cid = str(entry["video"].get("channel_id") or "").strip()
        stable_cid = canonical_channel_id(raw_cid) if raw_cid else _extract_telegram_channel_id(lid)
        if stable_cid:
            unresolved.append((entry, stable_cid))

    by_channel_id = _lookup_channel_names_by_channel_id(
        conn, list(dict.fromkeys(cid for _, cid in unresolved))
    )
    for entry, stable_cid in unresolved:
        resolved = by_channel_id.get(stable_cid)
        if resolved:
            entry["video"]["channel_name"] = resolved


def _build_dup_entry(row) -> dict[str, Any]:
    loser_id = str(row[1])
    evidence = str(row[2] or "")
    snapshot = parse_json_obj(row[3])
    live_exists = bool(row[4])
    if live_exists:
        video = {
            "id": loser_id,
            "title": row[5],
            "plot": row[6],
            "categories": row[7],
            "performers": row[8],
            "thumbnail": row[9],
            "studio": row[10],
            "tags": row[11],
            "date_released": row[12],
            "duration": row[13] or 0,
            "source_text": row[14] or "",
            "source_filename": row[15] or "",
            "scene_match_source": row[16],
            "scene_match_external_id": row[17],
            "channel_name": row[18] or "",
        }
        overrides = parse_json_obj(row[19])
        override_rev = int(row[20] or 0)
        donor_origin = "live_video"
    else:
        video = parse_json_obj(snapshot.get("video"))
        if video and not str(video.get("channel_name") or "").strip():
            snap_channel = str(snapshot.get("channel_name") or "").strip()
            if snap_channel:
                video["channel_name"] = snap_channel
        overrides = parse_json_obj((snapshot.get("metadata_overrides") or {}).get("fields"))
        override_rev = int((snapshot.get("metadata_overrides") or {}).get("revision") or 0)
        donor_origin = "historical_snapshot"
    loser_phash = row[21]
    if loser_phash and not video.get("phash"):
        video["phash"] = str(loser_phash)
    return {
        "loser_id": loser_id,
        "evidence": evidence,
        "visual_confirmed": bool(snapshot.get("visual_confirmed")),
        "donor_origin": donor_origin,
        "donor_override_revision": override_rev,
        "video": video,
        "overrides": overrides,
        "thumbnail_metrics": parse_json_obj(snapshot.get("thumbnail_metrics")),
    }


def _load_keepers(conn, keeper_ids: list[str], *, for_update: bool = False) -> dict[str, dict[str, Any]]:
    if not keeper_ids:
        return {}
    ordered_ids = sorted({str(vid) for vid in keeper_ids})
    lock = " FOR UPDATE" if for_update else ""
    rows = conn.execute(
        "SELECT id, title, plot, categories, performers, thumbnail, "
        "studio, tags, date_released, duration, source_text, source_filename, "
        "scene_match_source, scene_match_external_id, channel_name, "
        "(SELECT f.fingerprint FROM video_fingerprints f WHERE f.video_id = videos.id AND f.algorithm = 'PHASH') "
        f"FROM videos WHERE id = ANY(%s) ORDER BY id{lock}",
        (ordered_ids,),
    ).fetchall()
    override_rows = conn.execute(
        f"SELECT video_id, fields, coalesce(revision, 0) FROM video_metadata_overrides "
        f"WHERE video_id = ANY(%s) ORDER BY video_id{lock}",
        (ordered_ids,),
    ).fetchall()
    overrides_by_id = {str(r[0]): (parse_json_obj(r[1]), int(r[2] or 0)) for r in override_rows}
    phash_by_id: dict[str, str] | None = None
    if for_update:
        fp_rows = conn.execute(
            "SELECT video_id, fingerprint FROM video_fingerprints "
            "WHERE video_id = ANY(%s) AND algorithm = 'PHASH' "
            "ORDER BY video_id FOR SHARE",
            (ordered_ids,),
        ).fetchall()
        phash_by_id = {str(r[0]): str(r[1]) for r in fp_rows if r[1]}
    keepers: dict[str, dict[str, Any]] = {}
    for row in rows:
        vid = str(row[0])
        ov_fields, ov_rev = overrides_by_id.get(vid, ({}, 0))
        phash = phash_by_id.get(vid, "") if phash_by_id is not None else (str(row[15]) if row[15] else "")
        keepers[vid] = {
            "id": vid,
            "title": row[1],
            "plot": row[2],
            "categories": row[3],
            "performers": row[4],
            "thumbnail": row[5],
            "studio": row[6],
            "tags": row[7],
            "date_released": row[8],
            "duration": row[9] or 0,
            "source_text": row[10] or "",
            "source_filename": row[11] or "",
            "scene_match_source": row[12],
            "scene_match_external_id": row[13],
            "channel_name": row[14] or "",
            "phash": phash,
            "overrides": ov_fields,
            "override_revision": ov_rev,
        }
    return keepers


def _keeper_fingerprint(keeper: dict[str, Any]) -> str:
    payload = {field: normalize_value(field, keeper.get(field)) for field in (*AUTO_ENRICHABLE_FIELDS, "performers", "thumbnail")}
    payload["override_revision"] = int(keeper.get("override_revision") or 0)
    payload["override_keys"] = sorted(parse_json_obj(keeper.get("overrides")).keys())
    return canonical_plan_hash(payload)


def _evaluate_keeper(
    keeper: dict[str, Any],
    duplicates: list[dict[str, Any]],
    *,
    policy_enabled: bool,
    approved_aliases: dict[str, str] | None,
    evidence_incomplete: bool = False,
) -> dict[str, Any]:
    if evidence_incomplete:
        return {
            "fills": [],
            "conflicts": [],
            "review_suggestions": [],
            "rejected_junk": 0,
            "deferred_no_proof": 0,
            "deferred_incomplete_evidence": 1,
            "ignored_subsets": 0,
            "source_fingerprint": _keeper_fingerprint(keeper),
        }
    enriched_dups = [
        {
            **dup,
            "relation": classify_duplicate_relation(
                keeper, dup, visual_confirmed=bool(dup.get("visual_confirmed"))
            ),
        }
        for dup in duplicates
        if dup.get("video")
    ]
    fills: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    rejected_junk = 0
    deferred_no_proof = 0
    ignored_subsets = 0
    for field in AUTO_ENRICHABLE_FIELDS:
        decision = plan_field_decision(
            keeper, enriched_dups, field,
            policy_enabled=policy_enabled, approved_aliases=approved_aliases,
        )
        rejected_junk += int(decision.get("rejected_junk") or 0)
        deferred_no_proof += int(decision.get("deferred_no_proof") or 0)
        ignored_subsets += int(decision.get("ignored_subset") or 0)
        if decision["action"] == "fill":
            fills.append(decision["fill"])
        elif decision["action"] == "conflict":
            conflicts.append(decision["conflict"])

    review_suggestions = plan_cast_review_suggestions(keeper, enriched_dups)
    thumb_suggestion = plan_thumbnail_suggestion(keeper, enriched_dups)
    if thumb_suggestion is not None:
        review_suggestions.append(thumb_suggestion)

    return {
        "fills": fills,
        "conflicts": conflicts,
        "review_suggestions": review_suggestions,
        "rejected_junk": rejected_junk,
        "deferred_no_proof": deferred_no_proof,
        "deferred_incomplete_evidence": 0,
        "ignored_subsets": ignored_subsets,
        "source_fingerprint": _keeper_fingerprint(keeper),
    }


def _build_plan_body(
    batch_id: str,
    candidates: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    review_suggestions: list[dict[str, Any]],
    *,
    max_dups_per_keeper: int = DEFAULT_MAX_DUPS_PER_KEEPER,
    approved_aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "batch_id": batch_id,
        "max_dups_per_keeper": max(1, min(int(max_dups_per_keeper), MAX_DUPS_PER_KEEPER)),
        "candidates": candidates,
        "conflicts": conflicts,
        "review_suggestions": review_suggestions,
        "source_fingerprints": {
            item["video_id"]: item["source_fingerprint"]
            for item in candidates
            if isinstance(item, dict) and item.get("video_id") and item.get("source_fingerprint")
        },
    }
    canon_aliases = canonicalize_approved_aliases(approved_aliases)
    if canon_aliases:
        body["approved_aliases"] = canon_aliases
    return body


def _validate_video_ids_filter(
    video_ids: list[str] | None,
    *,
    video_limit: int,
    scan_limit: int,
    after_video_id: str | None,
) -> list[str] | None:
    if video_ids is None:
        return None
    if after_video_id:
        raise ValueError("Cannot combine video_ids with after_video_id cursor.")
    unique_ids = list(dict.fromkeys(str(v) for v in video_ids))
    if len(unique_ids) > video_limit:
        raise ValueError(
            f"video_ids filter ({len(unique_ids)}) exceeds video_limit ({video_limit}); "
            "split the ID list into smaller batches or raise --limit."
        )
    if len(unique_ids) > scan_limit:
        raise ValueError(
            f"video_ids filter ({len(unique_ids)}) exceeds scan_limit ({scan_limit}); "
            "split the ID list into smaller batches or raise --scan-limit."
        )
    return unique_ids


def _empty_preview_result(
    safe_batch: str,
    *,
    safe_scan_limit: int,
    safe_video_limit: int,
    safe_conflict_limit: int,
    safe_suggestion_limit: int,
    safe_max_dups: int,
    canon_aliases: dict[str, str],
) -> dict[str, Any]:
    plan_body = _build_plan_body(
        safe_batch, [], [], [], max_dups_per_keeper=safe_max_dups, approved_aliases=canon_aliases
    )
    out: dict[str, Any] = {
        "ok": True,
        "mode": "preview",
        "batch_id": safe_batch,
        "schema_version": PLAN_SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "policy_enabled": True,
        "max_dups_per_keeper": safe_max_dups,
        "plan_hash": canonical_plan_hash(plan_body),
        "next_cursor": None,
        "candidates": [],
        "conflicts": [],
        "review_suggestions": [],
        "summary": {
            "scope": "explicit_empty_filter",
            "keepers_scanned": 0,
            "scan_limit": safe_scan_limit,
            "video_limit": safe_video_limit,
            "conflict_limit": safe_conflict_limit,
            "suggestion_limit": safe_suggestion_limit,
            "max_dups_per_keeper": safe_max_dups,
            "videos_to_update": 0,
            "fields_to_update": 0,
            "conflicts_seen_in_window": 0,
            "conflicts_returned": 0,
            "conflicts_truncated": 0,
            "review_suggestions_seen_in_window": 0,
            "review_suggestions_returned": 0,
            "review_suggestions_truncated": 0,
            "rejected_junk": 0,
            "deferred_no_proof": 0,
            "deferred_incomplete_evidence": 0,
            "ignored_subsets": 0,
            "stopped_at_video_limit": False,
        },
    }
    if "approved_aliases" in plan_body:
        out["approved_aliases"] = plan_body["approved_aliases"]
    return out


def plan_enrichment_batch(
    conn,
    *,
    batch_id: str | None = None,
    video_limit: int = DEFAULT_VIDEO_LIMIT,
    scan_limit: int = DEFAULT_SCAN_LIMIT,
    conflict_limit: int = DEFAULT_CONFLICT_LIMIT,
    suggestion_limit: int = DEFAULT_SUGGESTION_LIMIT,
    max_dups_per_keeper: int = DEFAULT_MAX_DUPS_PER_KEEPER,
    after_video_id: str | None = None,
    video_ids: list[str] | None = None,
    approved_aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only, keyset-paginated preview that never skips fillable candidates beyond ``video_limit``."""
    safe_batch = validate_batch_id(batch_id) if batch_id is not None else f"enrich-{uuid.uuid4().hex[:12]}"
    safe_video_limit = max(1, min(int(video_limit), MAX_VIDEO_LIMIT))
    safe_scan_limit = max(1, min(int(scan_limit), MAX_SCAN_LIMIT))
    safe_conflict_limit = max(0, min(int(conflict_limit), MAX_CONFLICT_LIMIT))
    safe_suggestion_limit = max(0, min(int(suggestion_limit), MAX_SUGGESTION_LIMIT))
    safe_max_dups = max(1, min(int(max_dups_per_keeper), MAX_DUPS_PER_KEEPER))
    canon_aliases = canonicalize_approved_aliases(approved_aliases)
    unique_video_ids = _validate_video_ids_filter(
        video_ids, video_limit=safe_video_limit, scan_limit=safe_scan_limit, after_video_id=after_video_id
    )
    if unique_video_ids == []:
        return _empty_preview_result(
            safe_batch,
            safe_scan_limit=safe_scan_limit,
            safe_video_limit=safe_video_limit,
            safe_conflict_limit=safe_conflict_limit,
            safe_suggestion_limit=safe_suggestion_limit,
            safe_max_dups=safe_max_dups,
            canon_aliases=canon_aliases,
        )
    policy_enabled = _automation_policy_enabled(conn)

    keeper_ids, groups, incomplete_keepers, has_more_keepers = _load_duplicate_groups_paged(
        conn,
        scan_limit=safe_scan_limit,
        max_dups_per_keeper=safe_max_dups,
        after_video_id=after_video_id,
        video_ids=unique_video_ids,
    )
    keepers = _load_keepers(conn, keeper_ids)
    candidates: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []
    tallies = {
        "conflicts_seen": 0,
        "suggestions_seen": 0,
        "rejected_junk": 0,
        "deferred_no_proof": 0,
        "deferred_incomplete_evidence": 0,
        "ignored_subsets": 0,
        "keepers_processed": 0,
    }
    stopped_early = False
    last_processed_id: str | None = None

    for idx, keeper_id in enumerate(keeper_ids):
        keeper = keepers.get(keeper_id)
        if keeper is None:
            last_processed_id = keeper_id
            continue
        evaluated = _evaluate_keeper(
            keeper,
            groups.get(keeper_id, []),
            policy_enabled=policy_enabled,
            approved_aliases=canon_aliases or None,
            evidence_incomplete=keeper_id in incomplete_keepers,
        )
        tallies["keepers_processed"] += 1
        tallies["rejected_junk"] += evaluated["rejected_junk"]
        tallies["deferred_no_proof"] += evaluated["deferred_no_proof"]
        tallies["deferred_incomplete_evidence"] += evaluated["deferred_incomplete_evidence"]
        tallies["ignored_subsets"] += evaluated["ignored_subsets"]
        tallies["conflicts_seen"] += len(evaluated["conflicts"])
        tallies["suggestions_seen"] += len(evaluated["review_suggestions"])
        if len(conflicts) < safe_conflict_limit:
            conflicts.extend(evaluated["conflicts"][: safe_conflict_limit - len(conflicts)])
        if len(suggestions) < safe_suggestion_limit:
            suggestions.extend(evaluated["review_suggestions"][: safe_suggestion_limit - len(suggestions)])
        last_processed_id = keeper_id
        if evaluated["fills"]:
            candidates.append({
                "video_id": keeper_id,
                "source_fingerprint": evaluated["source_fingerprint"],
                "override_revision": keeper["override_revision"],
                "fills": evaluated["fills"],
            })
            if len(candidates) >= safe_video_limit:
                stopped_early = idx < len(keeper_ids) - 1 or has_more_keepers
                break

    next_cursor: str | None = None
    if not video_ids and (stopped_early or has_more_keepers) and last_processed_id:
        next_cursor = last_processed_id if last_processed_id != after_video_id else None

    plan_body = _build_plan_body(
        safe_batch, candidates, conflicts, suggestions,
        max_dups_per_keeper=safe_max_dups, approved_aliases=canon_aliases,
    )
    plan_hash = canonical_plan_hash(plan_body)
    result_preview: dict[str, Any] = {
        "ok": True,
        "mode": "preview",
        "batch_id": safe_batch,
        "schema_version": PLAN_SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "policy_enabled": policy_enabled,
        "max_dups_per_keeper": safe_max_dups,
        "plan_hash": plan_hash,
        "next_cursor": next_cursor,
        "candidates": candidates,
        "conflicts": conflicts,
        "review_suggestions": suggestions,
        "summary": {
            "scope": "bounded_scan",
            "keepers_scanned": tallies["keepers_processed"],
            "scan_limit": safe_scan_limit,
            "video_limit": safe_video_limit,
            "conflict_limit": safe_conflict_limit,
            "suggestion_limit": safe_suggestion_limit,
            "max_dups_per_keeper": safe_max_dups,
            "videos_to_update": len(candidates),
            "fields_to_update": sum(len(item["fills"]) for item in candidates),
            "conflicts_seen_in_window": tallies["conflicts_seen"],
            "conflicts_returned": len(conflicts),
            "conflicts_truncated": max(0, tallies["conflicts_seen"] - len(conflicts)),
            "review_suggestions_seen_in_window": tallies["suggestions_seen"],
            "review_suggestions_returned": len(suggestions),
            "review_suggestions_truncated": max(0, tallies["suggestions_seen"] - len(suggestions)),
            "rejected_junk": tallies["rejected_junk"],
            "deferred_no_proof": tallies["deferred_no_proof"],
            "deferred_incomplete_evidence": tallies["deferred_incomplete_evidence"],
            "ignored_subsets": tallies["ignored_subsets"],
            "stopped_at_video_limit": stopped_early,
        },
    }
    if "approved_aliases" in plan_body:
        result_preview["approved_aliases"] = plan_body["approved_aliases"]
    return result_preview


def _validate_plan_items(candidates: list[dict[str, Any]]) -> None:
    if not isinstance(candidates, list):
        raise ValueError("Invalid plan candidates.")
    for item in candidates:
        if not isinstance(item, dict) or not isinstance(item.get("video_id"), str) or not item["video_id"]:
            raise ValueError("Invalid video entry in plan.")
        fills = item.get("fills")
        if not isinstance(fills, list):
            raise ValueError("Invalid fills entry in plan.")
        for fill in fills:
            if not isinstance(fill, dict):
                raise ValueError("Invalid fill object in plan.")
            field = str(fill.get("field") or "")
            if field not in AUTO_ENRICHABLE_FIELDS:
                raise ValueError(f"Field {field!r} is not allowed for automatic enrichment.")
            if fill.get("policy_field") and fill.get("policy_field") != FIELD_POLICY_MAP[field]:
                raise ValueError(f"Invalid policy field mapping for {field!r}.")
            ev = fill.get("evidence") or {}
            if not ev.get("loser_id") or not ev.get("donor_value_hash"):
                raise ValueError("Plan lacks required donor evidence (requires fresh preview).")


def approve_enrichment_plan(conn, preview: dict[str, Any], *, expected_hash: str) -> dict[str, Any]:
    """Persist an immutable schema-v3 plan in ``admin_operation_plans`` after version & hash checks."""
    batch_id = validate_batch_id(preview.get("batch_id"))
    schema_version = preview.get("schema_version")
    policy_version = str(preview.get("policy_version") or "")
    if schema_version != PLAN_SCHEMA_VERSION or policy_version != POLICY_VERSION:
        raise ValueError(
            f"Unsupported plan version (got schema={schema_version!r}, policy={policy_version!r}; "
            f"expected schema={PLAN_SCHEMA_VERSION}, policy={POLICY_VERSION!r}). Generate a fresh preview."
        )
    plan_body = _build_plan_body(
        batch_id,
        preview.get("candidates") or [],
        preview.get("conflicts") or [],
        preview.get("review_suggestions") or [],
        max_dups_per_keeper=int(preview.get("max_dups_per_keeper") or DEFAULT_MAX_DUPS_PER_KEEPER),
        approved_aliases=preview.get("approved_aliases"),
    )
    computed_hash = canonical_plan_hash(plan_body)
    if computed_hash != str(expected_hash or "").strip():
        raise ValueError("Plan hash mismatch: preview changed or expected_hash is invalid.")
    _validate_plan_items(plan_body["candidates"])

    with conn:
        existing = conn.execute(
            "SELECT operation_type, scope, state "
            "FROM admin_operation_plans WHERE plan_id = %s FOR UPDATE",
            (batch_id,),
        ).fetchone()
        if existing is not None:
            is_expired = bool(conn.execute(
                "SELECT (expires_at <= clock_timestamp()) FROM admin_operation_plans WHERE plan_id = %s",
                (batch_id,),
            ).fetchone()[0])
            if str(existing[0]) != OPERATION_TYPE:
                raise ValueError("batch_id is already used by a different operation type.")
            if str(existing[2]) == "expired" or is_expired:
                raise ValueError("batch_id already exists and has expired; choose a new batch_id.")
            if parse_json_obj(existing[1]).get("plan_hash") != computed_hash:
                raise ValueError("batch_id already exists with different plan content.")
            return {"ok": True, "batch_id": batch_id, "plan_hash": computed_hash, "state": str(existing[2]), "reused": True}

        scope = {
            "batch_id": batch_id,
            "plan_hash": computed_hash,
            "schema_version": PLAN_SCHEMA_VERSION,
            "policy_version": POLICY_VERSION,
            "video_ids": [item["video_id"] for item in plan_body["candidates"]],
        }
        revisions = {
            item["video_id"]: {
                "override_revision": int(item.get("override_revision") or 0),
                "source_fingerprint": item["source_fingerprint"],
            }
            for item in plan_body["candidates"]
        }
        conn.execute(
            "INSERT INTO admin_operation_plans (plan_id, operation_type, state, scope, revisions, preview, result, expires_at) "
            "VALUES (%s, %s, 'previewed', %s, %s, %s, %s, CURRENT_TIMESTAMP + interval '7 days')",
            (
                batch_id, OPERATION_TYPE, Jsonb(scope), Jsonb(revisions), Jsonb(plan_body),
                Jsonb({"status": "approved", "applied_videos": [], "skipped": []}),
            ),
        )
    return {"ok": True, "batch_id": batch_id, "plan_hash": computed_hash, "state": "previewed", "reused": False}


def _load_approved_plan_for_apply(conn, batch_id: str, expected_hash: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    row = conn.execute(
        "SELECT operation_type, state, scope, preview, result "
        "FROM admin_operation_plans WHERE plan_id = %s FOR UPDATE",
        (batch_id,),
    ).fetchone()
    if row is None or str(row[0]) != OPERATION_TYPE:
        raise ValueError(f"No approved enrichment plan found for batch_id={batch_id!r}.")
    # Evaluate expiry using wall-clock time STRICTLY AFTER FOR UPDATE lock acquisition.
    is_expired = bool(conn.execute(
        "SELECT (expires_at <= clock_timestamp()) FROM admin_operation_plans WHERE plan_id = %s",
        (batch_id,),
    ).fetchone()[0])
    state = str(row[1])
    scope = parse_json_obj(row[2])
    plan_body = parse_json_obj(row[3])
    result = parse_json_obj(row[4])

    if result.get("status") == "rolled_back":
        raise ValueError(f"Batch {batch_id!r} was already rolled back and cannot be re-applied.")
    if plan_body.get("schema_version") != PLAN_SCHEMA_VERSION or plan_body.get("policy_version") != POLICY_VERSION:
        raise ValueError("Plan version is obsolete; generate and approve a fresh preview.")
    stored_hash = str(scope.get("plan_hash") or "")
    computed_hash = canonical_plan_hash(plan_body)
    if not stored_hash or stored_hash != computed_hash or computed_hash != str(expected_hash or "").strip():
        raise ValueError("Plan integrity check failed: hash mismatch.")
    _validate_plan_items(plan_body.get("candidates") or [])
    if state == "expired" or is_expired:
        raise ValueError(f"Batch {batch_id!r} has expired; generate and approve a fresh preview.")
    if state not in {"previewed", "queued"}:
        raise ValueError(f"Invalid plan state {state!r} for apply.")
    return plan_body, result, state


def _probe_bounded_donors(
    conn,
    ordered_keepers: list[str],
    *,
    max_dups_per_keeper: int,
) -> tuple[dict[str, list[str]], set[str]]:
    """Query at most ``max_dups_per_keeper + 1`` loser IDs per keeper in SQL without snapshots."""
    probe_cap = max_dups_per_keeper + 1
    rows = conn.execute(
        """
        WITH ranked AS (
            SELECT d.keeper_id, d.loser_id,
                   ROW_NUMBER() OVER (PARTITION BY d.keeper_id ORDER BY d.loser_id) AS rn
            FROM video_duplicate_decisions d
            WHERE d.keeper_id = ANY(%s) AND d.state = 'active' AND d.snapshot IS NOT NULL
        )
        SELECT keeper_id, loser_id FROM ranked WHERE rn <= %s ORDER BY keeper_id, loser_id
        """,
        (ordered_keepers, probe_cap),
    ).fetchall()
    by_keeper: dict[str, list[str]] = {}
    incomplete: set[str] = set()
    for keeper_id_raw, loser_id_raw in rows:
        keeper_id = str(keeper_id_raw)
        bucket = by_keeper.setdefault(keeper_id, [])
        if len(bucket) >= max_dups_per_keeper:
            incomplete.add(keeper_id)
            continue
        bucket.append(str(loser_id_raw))
    return by_keeper, incomplete


def _verify_post_lock_donors(
    conn,
    final_keepers: list[str],
    reprobed_by_keeper: dict[str, list[str]],
    incomplete_keepers: set[str],
    *,
    max_dups_per_keeper: int,
) -> list[str]:
    """Catch duplicate rows committed between step 2 and step 5 before snapshot reads."""
    post_by_keeper, post_incomplete = _probe_bounded_donors(
        conn, final_keepers, max_dups_per_keeper=max_dups_per_keeper
    )
    incomplete_keepers |= post_incomplete
    for k in final_keepers:
        if k not in incomplete_keepers and set(post_by_keeper.get(k, ())) != set(reprobed_by_keeper.get(k, ())):
            incomplete_keepers.add(k)
    return [k for k in final_keepers if k not in incomplete_keepers]


def _attach_locked_phash(entry: dict[str, Any], keepers: dict[str, dict[str, Any]]) -> None:
    if entry["donor_origin"] == "live_video" and entry["loser_id"] in keepers:
        locked_phash = keepers[entry["loser_id"]].get("phash") or ""
        if locked_phash:
            entry["video"]["phash"] = locked_phash
        else:
            entry["video"].pop("phash", None)


def _lock_batch_resources(
    conn,
    keeper_ids: list[str],
    *,
    max_dups_per_keeper: int = DEFAULT_MAX_DUPS_PER_KEEPER,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], set[str], set[str]]:
    """Enforce bounded donor cap in SQL and canonical lock order: videos -> overrides -> fingerprints -> duplicates."""
    ordered_keepers = sorted({str(vid) for vid in keeper_ids})
    safe_cap = max(1, min(int(max_dups_per_keeper), MAX_DUPS_PER_KEEPER))
    if not ordered_keepers:
        return {}, {}, set(), set()

    # Bounded unlocked probe (limit + 1 per keeper, NO full snapshots fetched).
    probed_by_keeper, incomplete_keepers = _probe_bounded_donors(
        conn, ordered_keepers, max_dups_per_keeper=safe_cap
    )
    eligible_keepers = [k for k in ordered_keepers if k not in incomplete_keepers]
    prelocked_losers = {lid for k in eligible_keepers for lid in probed_by_keeper.get(k, ())}
    all_video_ids = sorted(set(eligible_keepers) | prelocked_losers)

    # Step 2-4: lock ALL eligible keepers + bounded donors, overrides, and PHASH rows in sorted ID order.
    keepers = _load_keepers(conn, all_video_ids, for_update=True)
    if not eligible_keepers:
        return keepers, {}, prelocked_losers, incomplete_keepers

    # Re-probe bounded counts after locking videos so growth past cap is caught BEFORE snapshot reads.
    reprobed_by_keeper, late_incomplete = _probe_bounded_donors(
        conn, eligible_keepers, max_dups_per_keeper=safe_cap
    )
    incomplete_keepers |= late_incomplete
    final_keepers = [k for k in eligible_keepers if k not in incomplete_keepers]
    if not final_keepers:
        return keepers, {}, prelocked_losers, incomplete_keepers

    target_pairs_losers = sorted({lid for k in final_keepers for lid in reprobed_by_keeper.get(k, ())})
    # Step 5: lock bounded duplicate rows for eligible keepers in sorted order.
    if target_pairs_losers:
        conn.execute(
            "SELECT keeper_id, loser_id FROM video_duplicate_decisions "
            "WHERE keeper_id = ANY(%s) AND loser_id = ANY(%s) "
            "  AND state = 'active' AND snapshot IS NOT NULL "
            "ORDER BY keeper_id, loser_id FOR UPDATE",
            (final_keepers, target_pairs_losers),
        ).fetchall()
    final_keepers = _verify_post_lock_donors(
        conn, final_keepers, reprobed_by_keeper, incomplete_keepers, max_dups_per_keeper=safe_cap
    )
    if not final_keepers:
        return keepers, {}, prelocked_losers, incomplete_keepers
    # Read full snapshots ONLY for bounded, eligible keeper/donor pairs (probe cap protects memory).
    joined = conn.execute(
        """
        WITH ranked AS (
            SELECT d.keeper_id, d.loser_id, d.evidence, d.snapshot,
                   ROW_NUMBER() OVER (PARTITION BY d.keeper_id ORDER BY d.loser_id) AS rn
            FROM video_duplicate_decisions d
            WHERE d.keeper_id = ANY(%s) AND d.state = 'active' AND d.snapshot IS NOT NULL
        )
        SELECT r.keeper_id, r.loser_id, r.evidence, r.snapshot,
               lv.id IS NOT NULL AS live_exists,
               lv.title, lv.plot, lv.categories, lv.performers, lv.thumbnail,
               lv.studio, lv.tags, lv.date_released, lv.duration,
               lv.source_text, lv.source_filename, lv.scene_match_source,
               lv.scene_match_external_id, lv.channel_name,
               lo.fields AS live_override_fields,
               coalesce(lo.revision, 0) AS live_override_rev,
               (SELECT f.fingerprint FROM video_fingerprints f
                WHERE f.video_id = r.loser_id AND f.algorithm = 'PHASH') AS loser_phash
        FROM ranked r
        LEFT JOIN videos lv ON lv.id = r.loser_id
        LEFT JOIN video_metadata_overrides lo ON lo.video_id = r.loser_id
        WHERE r.rn <= %s
        ORDER BY r.keeper_id, r.loser_id
        """,
        (final_keepers, safe_cap + 1),
    ).fetchall()
    dups_by_keeper: dict[str, list[dict[str, Any]]] = {}
    for row in joined:
        kid = str(row[0])
        bucket = dups_by_keeper.setdefault(kid, [])
        if len(bucket) >= safe_cap:
            incomplete_keepers.add(kid)
            dups_by_keeper.pop(kid, None)
            continue
        entry = _build_dup_entry(row)
        _attach_locked_phash(entry, keepers)
        bucket.append(entry)
    _populate_missing_snapshot_channel_names(conn, dups_by_keeper)
    return keepers, dups_by_keeper, prelocked_losers, incomplete_keepers


def _donor_evidence_mismatch(live_ev: dict[str, Any], ev: dict[str, Any]) -> str | None:
    checks = (
        (live_ev.get("loser_id") != ev.get("loser_id"), "donor_missing_or_changed"),
        (live_ev.get("donor_origin") != ev.get("donor_origin"), "donor_origin_changed"),
        (live_ev.get("donor_provenance") != ev.get("donor_provenance"), "donor_provenance_changed"),
        (int(live_ev.get("donor_override_revision") or 0) != int(ev.get("donor_override_revision") or 0), "donor_override_changed"),
        (live_ev.get("donor_value_hash") != ev.get("donor_value_hash"), "donor_value_changed"),
        (live_ev.get("relation") != ev.get("relation"), "relation_changed"),
        (live_ev.get("relation_reason") != ev.get("relation_reason"), "relation_reason_changed"),
        (live_ev.get("scene") != ev.get("scene"), "scene_changed"),
        (live_ev.get("policy_field") != ev.get("policy_field"), "policy_field_changed"),
    )
    for failed, reason in checks:
        if failed:
            return reason
    return None


def _verify_live_fill(
    keeper: dict[str, Any],
    live_dups: list[dict[str, Any]],
    fill: dict[str, Any],
    *,
    policy_enabled: bool,
    approved_aliases: dict[str, str] | None = None,
) -> tuple[bool, str, Any]:
    """Re-evaluate fill against live locked state; return ``(ok, reason, verified_after)``."""
    field = str(fill["field"])
    if field in keeper["overrides"]:
        return False, "manual_override_present", None
    if not is_empty_value(field, keeper.get(field)):
        return False, "target_no_longer_empty", None
    if not policy_enabled:
        return False, "deferred_rule_disabled", None

    enriched = [
        {**dup, "relation": classify_duplicate_relation(keeper, dup, visual_confirmed=bool(dup.get("visual_confirmed")))}
        for dup in live_dups if dup.get("video")
    ]
    decision = plan_field_decision(
        keeper, enriched, field, policy_enabled=policy_enabled, approved_aliases=approved_aliases
    )
    if decision["action"] == "conflict":
        return False, "new_conflict_detected", None
    if decision["action"] != "fill":
        return False, str(decision.get("reason") or "donor_no_longer_eligible"), None

    live_fill = decision["fill"]
    mismatch = _donor_evidence_mismatch(live_fill.get("evidence") or {}, fill.get("evidence") or {})
    if mismatch:
        return False, mismatch, None
    if normalize_value(field, fill.get("after")) != normalize_value(field, live_fill.get("after")):
        return False, "plan_after_value_mismatch", None
    return True, "ok", live_fill["after"]


def _update_video_fields(conn, video_id: str, updates: dict[str, Any]) -> None:
    if not updates:
        return
    for field in updates:
        if field not in AUTO_ENRICHABLE_FIELDS:
            raise ValueError(f"Disallowed column update: {field!r}")
    assignments: list[str] = []
    params: list[Any] = []
    for field, value in sorted(updates.items()):
        assignments.append(f"{field} = %s")
        params.append(Jsonb(value) if field in LIST_FIELDS else value)
    params.append(video_id)
    conn.execute(f"UPDATE videos SET {', '.join(assignments)} WHERE id = %s", tuple(params))
    if "categories" in updates:
        conn.execute("DELETE FROM video_categories WHERE video_id = %s", (video_id,))
        for category in parse_list(updates["categories"]):
            conn.execute(
                "INSERT INTO video_categories (video_id, category) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (video_id, category),
            )


def _record_batch_audit(conn, *, event_key: str, video_id: str, changes: dict[str, dict[str, Any]]) -> bool:
    encoded = json.dumps(changes, ensure_ascii=False, default=str)
    if len(encoded.encode("utf-8")) > 32 * 1024:
        raise ValueError("Enrichment audit record exceeds the permitted size.")
    cursor = conn.execute(
        "INSERT INTO admin_audit_events "
        "(event_key, event_type, object_type, object_id, job_id, changes) "
        "VALUES (%s, 'metadata_update', 'video', %s, NULL, %s) "
        "ON CONFLICT (event_key) DO NOTHING",
        (event_key, video_id, Jsonb(json.loads(encoded))),
    )
    return cursor.rowcount == 1


def _apply_one_candidate(
    conn,
    *,
    batch_id: str,
    item: dict[str, Any],
    locked: dict[str, Any] | None,
    live_dups: list[dict[str, Any]],
    prelocked_losers: set[str],
    policy_enabled: bool,
    approved_aliases: dict[str, str] | None,
) -> tuple[bool, int, list[dict[str, str]], dict[str, str]]:
    """Fill one video; return ``(applied, fields, skips, protection_per_field)``."""
    video_id = item["video_id"]
    event_key = f"metadata_enrichment:{batch_id}:{video_id}"
    if conn.execute("SELECT 1 FROM admin_audit_events WHERE event_key = %s", (event_key,)).fetchone():
        return False, 0, [{"video_id": video_id, "reason": "already_applied"}], {}
    if locked is None:
        return False, 0, [{"video_id": video_id, "reason": "video_missing"}], {}
    if _keeper_fingerprint(locked) != item.get("source_fingerprint"):
        return False, 0, [{"video_id": video_id, "reason": "source_changed_since_preview"}], {}
    if any(dup["loser_id"] not in prelocked_losers for dup in live_dups):
        return False, 0, [{"video_id": video_id, "reason": "duplicate_set_changed_during_lock"}], {}

    updates: dict[str, Any] = {}
    audit_changes: dict[str, dict[str, Any]] = {}
    skips: list[dict[str, str]] = []
    for fill in item["fills"]:
        ok, reason, verified_after = _verify_live_fill(
            locked, live_dups, fill, policy_enabled=policy_enabled, approved_aliases=approved_aliases
        )
        if not ok:
            skips.append({"video_id": video_id, "field": str(fill["field"]), "reason": reason})
            continue
        field = str(fill["field"])
        updates[field] = verified_after
        audit_changes[field] = {
            "before": normalize_value(field, locked.get(field)),
            "after": verified_after,
            "before_overridden": False,
            "after_overridden": False,
            "source": str(fill.get("source") or ""),
            "reason": str(fill.get("reason") or "filled_empty_from_identical_material"),
            "batch_id": batch_id,
        }
    if not updates:
        return False, 0, skips or [{"video_id": video_id, "reason": "no_eligible_fields"}], {}
    _update_video_fields(conn, video_id, updates)
    # §10.2: the written value must outlive this transaction, so record exactly which
    # fields it covers; sync paths skip a field only while this value is still present.
    protection = install_guards(conn, batch_id=batch_id, video_id=video_id, values=updates)
    for field, state in protection.items():
        audit_changes[field]["protection"] = state
    _record_batch_audit(conn, event_key=event_key, video_id=video_id, changes=audit_changes)
    return True, len(updates), skips, protection


def _queue_approved_conflicts(conn, conflicts: list[dict[str, Any]], *, batch_id: str, proposal_limit: int) -> int:
    if proposal_limit <= 0:
        return 0
    from common.proposals import dedupe_key, upsert_proposal

    # Sort by proposal dedupe_key and take 64-bit xact advisory locks to serialize
    # concurrent enrichment batches racing on the same conflict without AB-BA deadlocks.
    prepared: list[tuple[str, str, str, str, list[Any], dict[str, Any]]] = []
    for conflict in conflicts:
        video_id = str(conflict.get("video_id") or "")
        field = str(conflict.get("field") or "")
        candidates = conflict.get("candidates") or []
        if not video_id or not candidates:
            continue
        kind = "duplicate_cast" if field == "performers" else "metadata"
        claim = {"field": field, "candidates": candidates}
        key = dedupe_key(kind, video_id=video_id, performer_id=None, claim=claim)
        prepared.append((key, kind, video_id, field, candidates, conflict))
    prepared.sort(key=lambda item: item[0])

    queued = 0
    for key, kind, video_id, field, candidates, conflict in prepared:
        if queued >= proposal_limit:
            break
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"enrichment_proposal:{key}",),
        )
        res = upsert_proposal(
            conn,
            kind=kind,
            source="duplicate_conflict",
            video_id=video_id,
            source_ref=f"{batch_id}:{video_id}:{field}",
            payload={
                "field": field,
                "current": conflict.get("current"),
                "candidates": candidates,
                "requires_human_choice": True,
            },
            evidence={"batch_id": batch_id, "reason": conflict.get("reason"), "relation": IDENTICAL},
            confidence=0.5,
            claim={"field": field, "candidates": candidates},
            actor="enrichment",
        )
        if res.get("created") or res.get("updated"):
            queued += 1
    return queued


def _conflict_value_key(field: str, value: Any) -> Any:
    if field in LIST_FIELDS:
        return tuple(sorted(item.casefold() for item in parse_list(value)))
    return normalize_value(field, value)


def _index_conflict_candidates(candidates: list[dict[str, Any]], *, dup_reason: str) -> tuple[dict[str, dict[str, Any]] | None, str]:
    indexed: dict[str, dict[str, Any]] = {}
    for cand in candidates:
        ev = cand.get("evidence") or {}
        loser_id = str(ev.get("loser_id") or "")
        if not loser_id:
            return None, "conflict_missing_donor_id"
        if loser_id in indexed:
            return None, dup_reason
        indexed[loser_id] = cand
    return indexed, ""


def _compare_conflict_candidate_sets(
    field: str,
    planned_cands: list[dict[str, Any]],
    live_cands: list[dict[str, Any]],
) -> tuple[bool, str]:
    if not planned_cands:
        return False, "conflict_no_candidates"
    planned_map, err = _index_conflict_candidates(planned_cands, dup_reason="conflict_duplicate_planned_donor_id")
    if planned_map is None:
        return False, err
    live_map, err = _index_conflict_candidates(live_cands, dup_reason="conflict_duplicate_live_donor_id")
    if live_map is None:
        return False, err
    if set(live_map) - set(planned_map):
        return False, "conflict_new_candidate_added"
    if set(planned_map) - set(live_map):
        return False, "conflict_donor_missing_or_changed"
    for loser_id, planned in planned_map.items():
        live_cand = live_map[loser_id]
        mismatch = _donor_evidence_mismatch(live_cand.get("evidence") or {}, planned.get("evidence") or {})
        if mismatch:
            return False, mismatch
        if _conflict_value_key(field, planned.get("value")) != _conflict_value_key(field, live_cand.get("value")):
            return False, "conflict_value_changed"
    return True, "ok"


def _verify_live_conflict(
    keeper: dict[str, Any] | None,
    live_dups: list[dict[str, Any]],
    prelocked_losers: set[str],
    conflict: dict[str, Any],
    *,
    policy_enabled: bool,
    approved_aliases: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Re-verify a planned conflict's ``current`` value and full candidate set under lock."""
    if keeper is None:
        return False, "video_missing"
    if any(dup["loser_id"] not in prelocked_losers for dup in live_dups):
        return False, "duplicate_set_changed_during_lock"
    field = str(conflict.get("field") or "")
    if field not in AUTO_ENRICHABLE_FIELDS:
        return False, "field_not_allowlisted"
    enriched = [
        {**dup, "relation": classify_duplicate_relation(keeper, dup, visual_confirmed=bool(dup.get("visual_confirmed")))}
        for dup in live_dups if dup.get("video")
    ]
    decision = plan_field_decision(
        keeper, enriched, field, policy_enabled=policy_enabled, approved_aliases=approved_aliases
    )
    if decision["action"] != "conflict":
        return False, "conflict_no_longer_present"
    live_conflict = decision["conflict"]
    if _conflict_value_key(field, conflict.get("current")) != _conflict_value_key(field, live_conflict.get("current")):
        return False, "conflict_current_changed"
    return _compare_conflict_candidate_sets(
        field,
        list(conflict.get("candidates") or []),
        list(live_conflict.get("candidates") or []),
    )


def _filter_verified_conflicts(
    conn,
    planned_conflicts: list[dict[str, Any]],
    *,
    locked_videos: dict[str, dict[str, Any]],
    dups_by_keeper: dict[str, list[dict[str, Any]]],
    prelocked_losers: set[str],
    incomplete_keepers: set[str],
    approved_aliases: dict[str, str] | None,
    proposal_limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    if proposal_limit <= 0 or not planned_conflicts:
        return [], []
    eligible: list[dict[str, Any]] = []
    skips: list[dict[str, str]] = []
    policy_enabled = _automation_policy_enabled(conn, for_share=True)
    for conflict in planned_conflicts:
        cid = str(conflict.get("video_id") or "")
        if not cid:
            continue
        if cid in incomplete_keepers:
            skips.append({"video_id": cid, "field": str(conflict.get("field") or ""), "reason": "deferred_incomplete_duplicate_evidence"})
            continue
        ok, reason = _verify_live_conflict(
            locked_videos.get(cid), dups_by_keeper.get(cid, []), prelocked_losers,
            conflict, policy_enabled=policy_enabled, approved_aliases=approved_aliases,
        )
        if ok:
            eligible.append(conflict)
        else:
            skips.append({"video_id": cid, "field": str(conflict.get("field") or ""), "reason": reason})
    return eligible, skips


def apply_enrichment_batch(
    conn,
    *,
    batch_id: str,
    plan_hash: str,
    queue_conflicts: bool = False,
    proposal_limit: int = 0,
) -> dict[str, Any]:
    """Execute ONLY a persisted, unexpired, hash-verified immutable plan under shared locks."""
    safe_batch = validate_batch_id(batch_id)
    safe_proposal_limit = max(0, min(int(proposal_limit), MAX_PROPOSAL_LIMIT)) if queue_conflicts else 0
    with conn:
        plan_body, prior_result, _state = _load_approved_plan_for_apply(conn, safe_batch, plan_hash)
        if prior_result.get("status") == "applied":
            return {
                "ok": True,
                "mode": "apply",
                "status": "applied",
                "batch_id": safe_batch,
                "plan_hash": str(plan_hash),
                "already_completed": True,
                "applied_videos": 0,
                "applied_fields": 0,
                "guards_installed": int(prior_result.get("guards_installed") or 0),
                "guard_conflicts": int(prior_result.get("guard_conflicts") or 0),
                "total_applied_videos": len(prior_result.get("applied_videos") or []),
                "skipped": [],
                "conflicts_queued": 0,
            }
        ordered_candidates = sorted(plan_body.get("candidates") or [], key=lambda c: c["video_id"])
        applied_videos = list(prior_result.get("applied_videos") or [])
        applied_set = set(applied_videos)
        planned_conflicts = list(plan_body.get("conflicts") or [])
        pending_candidate_ids = {item["video_id"] for item in ordered_candidates if item["video_id"] not in applied_set}
        conflict_video_ids = (
            {str(c.get("video_id") or "") for c in planned_conflicts if c.get("video_id")}
            if safe_proposal_limit > 0
            else set()
        )
        pending_lock_ids = sorted(pending_candidate_ids | conflict_video_ids)
        raw_cap = plan_body.get("max_dups_per_keeper")
        effective_max_dups = max(1, min(int(raw_cap) if raw_cap is not None else DEFAULT_MAX_DUPS_PER_KEEPER, MAX_DUPS_PER_KEEPER))
        locked_videos, dups_by_keeper, prelocked_losers, incomplete_keepers = _lock_batch_resources(
            conn, pending_lock_ids, max_dups_per_keeper=effective_max_dups
        )
        approved_aliases = (
            canonicalize_approved_aliases(plan_body.get("approved_aliases"))
            if plan_body.get("approved_aliases") else None
        )
        applied_now = 0
        fields_now = 0
        guards_installed = 0
        guard_conflicts = 0
        skipped: list[dict[str, str]] = []
        for item in ordered_candidates:
            if item["video_id"] in applied_set:
                skipped.append({"video_id": item["video_id"], "reason": "already_applied"})
                continue
            if item["video_id"] in incomplete_keepers:
                skipped.append({"video_id": item["video_id"], "reason": "deferred_incomplete_duplicate_evidence"})
                continue
            # Re-read automation rule with FOR SHARE so concurrent disable blocks or stops cleanly.
            policy_enabled = _automation_policy_enabled(conn, for_share=True)
            did_apply, field_count, item_skips, protection = _apply_one_candidate(
                conn,
                batch_id=safe_batch,
                item=item,
                locked=locked_videos.get(item["video_id"]),
                live_dups=dups_by_keeper.get(item["video_id"], []),
                prelocked_losers=prelocked_losers,
                policy_enabled=policy_enabled,
                approved_aliases=approved_aliases,
            )
            skipped.extend(item_skips)
            if did_apply:
                applied_videos.append(item["video_id"])
                applied_set.add(item["video_id"])
                applied_now += 1
                fields_now += field_count
                guards_installed += sum(1 for state in protection.values() if state == "installed")
                guard_conflicts += sum(1 for state in protection.values() if state != "installed")
        eligible_conflicts, conflict_skips = _filter_verified_conflicts(
            conn,
            planned_conflicts,
            locked_videos=locked_videos,
            dups_by_keeper=dups_by_keeper,
            prelocked_losers=prelocked_losers,
            incomplete_keepers=incomplete_keepers,
            approved_aliases=approved_aliases,
            proposal_limit=safe_proposal_limit,
        )
        skipped.extend(conflict_skips)
        queued = _queue_approved_conflicts(
            conn, eligible_conflicts,
            batch_id=safe_batch, proposal_limit=safe_proposal_limit,
        )
        has_deferred = any(str(s.get("reason") or "").startswith("deferred_") for s in skipped)
        if has_deferred:
            next_status = "partial" if (applied_videos or queued > 0) else "deferred"
            next_state = "previewed"
        else:
            next_status = "applied"
            next_state = "queued"
        total_queued = int(prior_result.get("conflicts_queued") or 0) + queued
        conn.execute(
            "UPDATE admin_operation_plans SET state = %s, result = %s, consumed_at = CASE WHEN %s = 'applied' THEN CURRENT_TIMESTAMP ELSE consumed_at END "
            "WHERE plan_id = %s",
            (
                next_state,
                Jsonb({"status": next_status, "applied_videos": applied_videos, "skipped": skipped, "conflicts_queued": total_queued}),
                next_status,
                safe_batch,
            ),
        )
    return {
        "ok": True,
        "mode": "apply",
        "status": next_status,
        "batch_id": safe_batch,
        "plan_hash": str(plan_hash),
        "already_completed": False,
        "applied_videos": applied_now,
        "applied_fields": fields_now,
        "guards_installed": guards_installed,
        "guard_conflicts": guard_conflicts,
        "total_applied_videos": len(applied_videos),
        "skipped": skipped,
        "conflicts_queued": queued,
    }


def _has_newer_field_event(conn, *, video_id: str, field: str, batch_event_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM admin_audit_events "
        "WHERE object_type = 'video' AND object_id = %s AND id > %s AND changes ? %s LIMIT 1",
        (video_id, batch_event_id, field),
    ).fetchone()
    return row is not None


def _preserved_entry(cur_norm: Any, safe_batch: str, reason: str, *, overridden: bool) -> dict[str, Any]:
    return {
        "before": cur_norm,
        "after": cur_norm,
        "before_overridden": overridden,
        "after_overridden": overridden,
        "source": f"rollback:{safe_batch}",
        "reason": reason,
        "batch_id": safe_batch,
    }


def _rollback_field_decision(conn, *, video_id: str, field: str, entry: dict[str, Any],
                             locked: dict[str, Any], batch_event_id: int) -> tuple[Any, Any, str, bool]:
    """Classify one enriched field for rollback: (current, revert_to, reason, overridden).

    ``revert_to`` is None when the field must stay as it is; the reason names the
    keeper: a manual override, a newer edit, or a value this batch no longer owns.
    """
    cur_norm = normalize_value(field, locked.get(field))
    if field in locked["overrides"]:
        return cur_norm, None, "preserved_manual_override", True
    if _has_newer_field_event(conn, video_id=video_id, field=field, batch_event_id=batch_event_id):
        return cur_norm, None, "preserved_newer_edit", False
    if cur_norm != normalize_value(field, entry.get("after")):
        return cur_norm, None, "preserved_value_changed", False
    return cur_norm, normalize_value(field, entry.get("before")), "reverted_enrichment_batch", False


def _rollback_one_video(
    conn,
    *,
    safe_batch: str,
    video_id: str,
    batch_event_id: int,
    changes: dict[str, Any],
    locked: dict[str, Any] | None,
) -> tuple[int, int, int, int, int]:
    """Revert one video; return (reverted, manual, changed, guards_released, guards_held)."""
    rollback_key = f"metadata_enrichment_rollback:{safe_batch}:{video_id}"
    if locked is None:
        return 0, 0, 0, 0, 0
    updates: dict[str, Any] = {}
    rollback_changes: dict[str, dict[str, Any]] = {}
    manual_edits = 0
    changed_fields = 0
    for field, entry in sorted(changes.items()):
        if field not in AUTO_ENRICHABLE_FIELDS or not isinstance(entry, dict):
            continue
        cur_norm, before_val, reason, overridden = _rollback_field_decision(
            conn, video_id=video_id, field=field, entry=entry,
            locked=locked, batch_event_id=batch_event_id,
        )
        if before_val is None:
            manual_edits += int(overridden)
            changed_fields += int(not overridden)
            rollback_changes[field] = _preserved_entry(
                cur_norm, safe_batch, reason, overridden=overridden)
            continue
        updates[field] = before_val
        rollback_changes[field] = {
            "before": cur_norm,
            "after": before_val,
            "before_overridden": False,
            "after_overridden": False,
            "source": f"rollback:{safe_batch}",
            "reason": reason,
            "batch_id": safe_batch,
        }
    released: list[str] = []
    held: list[str] = []
    if updates:
        _update_video_fields(conn, video_id, updates)
        # Release protection for exactly the fields this batch wrote and is now
        # handing back; a row another batch owns stays, and a field that only
        # changed hands keeps the protection its new owner recorded.
        released, held = release_guards(
            conn, batch_id=safe_batch, video_id=video_id, fields=sorted(updates)
        )
        for field in released:
            rollback_changes[field]["protection"] = "released"
        for field in held:
            rollback_changes[field]["protection"] = "held_by_other_batch"
    # Always write per-video rollback marker so repeated rollback is strictly idempotent.
    if rollback_changes:
        _record_batch_audit(conn, event_key=rollback_key, video_id=video_id, changes=rollback_changes)
    return len(updates), manual_edits, changed_fields, len(released), len(held)


def _summarize_rollback_markers(conn, safe_batch: str) -> dict[str, Any]:
    """Reconstruct historical rollback counts from stored per-video rollback audit markers."""
    marker_rows = conn.execute(
        "SELECT changes FROM admin_audit_events "
        "WHERE event_type = 'metadata_update' AND object_type = 'video' "
        "AND split_part(event_key, ':', 1) = 'metadata_enrichment_rollback' "
        "AND split_part(event_key, ':', 2) = %s ORDER BY object_id",
        (safe_batch,),
    ).fetchall()
    reverted_videos = 0
    reverted_fields = 0
    preserved_manual = 0
    preserved_changed = 0
    guards_released = 0
    guards_held = 0
    for (changes_raw,) in marker_rows:
        video_reverted = 0
        for entry in parse_json_obj(changes_raw).values():
            if not isinstance(entry, dict):
                continue
            reason = str(entry.get("reason") or "")
            protection = str(entry.get("protection") or "")
            if protection == "released":
                guards_released += 1
            elif protection == "held_by_other_batch":
                guards_held += 1
            if reason == "preserved_manual_override":
                preserved_manual += 1
            elif reason in {"preserved_newer_edit", "preserved_value_changed"}:
                preserved_changed += 1
            else:
                reverted_fields += 1
                video_reverted += 1
        if video_reverted:
            reverted_videos += 1
    partial = (preserved_manual + preserved_changed) > 0
    return {
        "status": "rolled_back",
        "partial": partial,
        "reverted_videos": reverted_videos,
        "reverted_fields": reverted_fields,
        "preserved_manual_edits": preserved_manual,
        "preserved_changed_fields": preserved_changed,
        "guards_released": guards_released,
        "guards_held": guards_held,
    }


def _resolve_historical_rollback(
    conn,
    safe_batch: str,
    prior_result: dict[str, Any],
    *,
    newly_processed: bool,
    cur_reverted_videos: int,
    cur_reverted_fields: int,
    cur_manual: int,
    cur_changed: int,
    cur_guards_released: int,
    cur_guards_held: int,
) -> tuple[dict[str, Any], bool]:
    """Return ``(historical_summary, should_update_plan)`` preserving first rollback outcome."""
    has_stored = (
        prior_result.get("status") == "rolled_back"
        and "partial" in prior_result
        and "reverted_videos" in prior_result
    )
    if not newly_processed:
        if has_stored:
            summary = {
                "status": "rolled_back",
                "partial": bool(prior_result.get("partial")),
                "reverted_videos": int(prior_result.get("reverted_videos") or 0),
                "reverted_fields": int(prior_result.get("reverted_fields") or 0),
                "preserved_manual_edits": int(prior_result.get("preserved_manual_edits") or 0),
                "preserved_changed_fields": int(prior_result.get("preserved_changed_fields") or 0),
                "guards_released": int(prior_result.get("guards_released") or 0),
                "guards_held": int(prior_result.get("guards_held") or 0),
            }
            return summary, False
        summary = _summarize_rollback_markers(conn, safe_batch)
        return summary, True
    if has_stored:
        rev_v = int(prior_result.get("reverted_videos") or 0) + cur_reverted_videos
        rev_f = int(prior_result.get("reverted_fields") or 0) + cur_reverted_fields
        man = int(prior_result.get("preserved_manual_edits") or 0) + cur_manual
        chg = int(prior_result.get("preserved_changed_fields") or 0) + cur_changed
        rel = int(prior_result.get("guards_released") or 0) + cur_guards_released
        held = int(prior_result.get("guards_held") or 0) + cur_guards_held
        return {
            "status": "rolled_back",
            "partial": bool(prior_result.get("partial")) or (man + chg) > 0,
            "reverted_videos": rev_v,
            "reverted_fields": rev_f,
            "preserved_manual_edits": man,
            "preserved_changed_fields": chg,
            "guards_released": rel,
            "guards_held": held,
        }, True
    summary = _summarize_rollback_markers(conn, safe_batch)
    return summary, True


def rollback_enrichment_batch(conn, *, batch_id: str) -> dict[str, Any]:
    """Lock plan FIRST, then revert untouched changes; preserve first rollback outcome on retry."""
    safe_batch = validate_batch_id(batch_id)
    with conn:
        # Step 1 of canonical lock order: ALWAYS lock admin_operation_plans FIRST.
        plan_row = conn.execute(
            "SELECT operation_type, result FROM admin_operation_plans "
            "WHERE plan_id = %s FOR UPDATE",
            (safe_batch,),
        ).fetchone()
        if plan_row is not None and str(plan_row[0]) != OPERATION_TYPE:
            raise ValueError("batch_id belongs to a different operation type.")
        prior_result = parse_json_obj(plan_row[1]) if plan_row is not None else {}
        rows = conn.execute(
            "SELECT id, object_id, changes FROM admin_audit_events "
            "WHERE event_type = 'metadata_update' AND object_type = 'video' "
            "AND split_part(event_key, ':', 1) = 'metadata_enrichment' "
            "AND split_part(event_key, ':', 2) = %s ORDER BY object_id",
            (safe_batch,),
        ).fetchall()
        # Never mark an unexecuted batch as rolled_back.
        if not rows and prior_result.get("status") != "rolled_back":
            return {
                "ok": True,
                "mode": "rollback",
                "batch_id": safe_batch,
                "status": "not_executed",
                "videos_checked": 0,
                "reverted_videos": 0,
                "reverted_fields": 0,
                "preserved_manual_edits": 0,
                "preserved_changed_fields": 0,
                "guards_released": 0,
                "guards_held": 0,
                "already_rolled_back": 0,
                "proposal_policy_on_rollback": "existing_review_proposals_untouched",
            }
        # Step 2: lock ALL referenced videos and overrides in ONE sorted pass.
        locked_videos = _load_keepers(conn, [str(r[1]) for r in rows], for_update=True)
        reverted_videos = 0
        reverted_fields = 0
        preserved_manual_edits = 0
        preserved_changed_fields = 0
        guards_released = 0
        guards_held = 0
        already_rolled_back = 0
        newly_processed = False
        for event_id, video_id_raw, changes_raw in rows:
            video_id = str(video_id_raw)
            rollback_key = f"metadata_enrichment_rollback:{safe_batch}:{video_id}"
            if conn.execute("SELECT 1 FROM admin_audit_events WHERE event_key = %s", (rollback_key,)).fetchone():
                already_rolled_back += 1
                continue
            newly_processed = True
            reverted, manual, changed, released, held = _rollback_one_video(
                conn, safe_batch=safe_batch, video_id=video_id,
                batch_event_id=int(event_id), changes=parse_json_obj(changes_raw),
                locked=locked_videos.get(video_id),
            )
            preserved_manual_edits += manual
            preserved_changed_fields += changed
            guards_released += released
            guards_held += held
            if reverted:
                reverted_videos += 1
                reverted_fields += reverted
        hist, should_update = _resolve_historical_rollback(
            conn, safe_batch, prior_result,
            newly_processed=newly_processed,
            cur_reverted_videos=reverted_videos,
            cur_reverted_fields=reverted_fields,
            cur_manual=preserved_manual_edits,
            cur_changed=preserved_changed_fields,
            cur_guards_released=guards_released,
            cur_guards_held=guards_held,
        )
        if plan_row is not None and should_update:
            conn.execute(
                "UPDATE admin_operation_plans SET result = coalesce(result, '{}'::jsonb) || %s "
                "WHERE plan_id = %s AND operation_type = %s",
                (Jsonb(hist), safe_batch, OPERATION_TYPE),
            )
    return {
        "ok": True,
        "mode": "rollback",
        "batch_id": safe_batch,
        "status": "rolled_back_partial" if hist["partial"] else "rolled_back",
        "partial": hist["partial"],
        "videos_checked": len(rows),
        "reverted_videos": reverted_videos,
        "reverted_fields": reverted_fields,
        "preserved_manual_edits": preserved_manual_edits,
        "preserved_changed_fields": preserved_changed_fields,
        "guards_released": guards_released,
        "guards_held": guards_held,
        "already_rolled_back": already_rolled_back,
        "historical_result": hist,
        "current_call": {
            "reverted_videos": reverted_videos,
            "reverted_fields": reverted_fields,
            "preserved_manual_edits": preserved_manual_edits,
            "preserved_changed_fields": preserved_changed_fields,
            "guards_released": guards_released,
            "guards_held": guards_held,
            "already_rolled_back": already_rolled_back,
        },
        "proposal_policy_on_rollback": "existing_review_proposals_untouched",
    }


def filter_with_processing_state(
    conn,
    videos: list[dict[str, Any]],
    *,
    stage: str = "metadata_automation",
    algorithm_version: str = POLICY_VERSION,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Skip unchanged films using existing ``common.processing_state`` ledger."""
    ids = [str(item.get("id") or "") for item in videos if item.get("id")]
    states = states_for(conn, ids, stage)
    to_process: list[dict[str, Any]] = []
    skipped_reasons: dict[str, int] = {}
    for item in videos:
        vid = str(item.get("id") or "")
        ver = input_version(
            item.get("title"), item.get("plot"), item.get("studio"),
            item.get("categories"), item.get("tags"), item.get("date_released"),
        )
        decision = should_process(
            conn, vid, stage,
            input_version=ver, algorithm_version=algorithm_version, state=states.get(vid),
        )
        if decision["process"]:
            to_process.append(item)
        else:
            reason = str(decision.get("reason") or "skipped")
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
    return to_process, skipped_reasons


# Backward-compatible keys of the matched-gap reason totals.
# ``not_fetched_yet`` stays in the API but is always 0: attempt writes were
# best-effort/optional in earlier versions and retention prunes rows once they
# are overdue (error rows can disappear after roughly 10-17 days, no_match
# after ~40 days, found after ~190 days). Missing history therefore never
# proves that no lookup ran, and such films are classified as ``unknown``.
_MATCHED_GAP_REASON_KEYS = (
    "missing_at_provider", "not_fetched_yet", "mapping_error",
    "skipped_during_sync", "unknown", "lookup_error",
)

# Scene identity columns (raport 9D): a film counts as matched only with a full
# ``(scene_match_source, scene_match_external_id)`` pair after trim. A lone
# ``scene_matched_at`` is the legacy negative cache written in October 2026
# (checked, no match) and a lone half-pair is a partial identifier.
_SQL_HAS_SCENE_SOURCE = "coalesce(btrim(v.scene_match_source), '') <> ''"
_SQL_HAS_SCENE_EXT = "coalesce(btrim(v.scene_match_external_id), '') <> ''"
_SQL_IS_MATCHED_PAIR = f"({_SQL_HAS_SCENE_SOURCE} AND {_SQL_HAS_SCENE_EXT})"


def _matched_gap_attempt_reason(outcome: str | None) -> str:
    if outcome == "no_match":
        return "missing_at_provider"
    if outcome == "error":
        return "lookup_error"
    return "unknown"


def _classify_matched_gap_reasons(conn) -> dict[str, Any]:
    """Attribute one reason per matched film that has a metadata gap (9C).

    A film is matched only when both ``scene_match_source`` and
    ``scene_match_external_id`` are non-empty after trim; ``scene_matched_at``
    alone is the October-2026 negative cache and is excluded. Attempt evidence
    is limited to scene-identifying sources (media inspection and artwork
    fetches never identify a scene, see ``common.matching_overview``). Each film
    contributes exactly one reason; ties resolve deterministically by the most
    recent identifying attempt (``last_attempt_at DESC``, then ``source ASC``),
    considering only attempts recorded at or after the current match.

    ``processing_state`` stage ``scene_identify`` records a skip marker through
    ``outcome = 'skipped'`` only; ``reason`` is free-form text and is not
    inspected for the word "skip". A skip marker counts only when it can be
    shown to post-date the match and to be strictly newer than the latest
    identifying attempt. Ties and incomparable dates prefer the concrete
    identification outcome, while pairs without a match date are still
    supported by comparing the two event timestamps.

    Reason semantics:
    - ``skipped_during_sync``: a credible post-match skip marker newer than any
      identifying attempt since the match (or with no such attempt).
    - ``missing_at_provider``: the latest identifying attempt returned
      ``no_match`` after the current match — the lookup ran and the provider
      route produced nothing; this is NOT proof that a specific field is absent
      from an otherwise-known scene.
    - ``lookup_error``: the latest identifying attempt errored. Stored error
      codes cannot separate network/provider failures from mapping failures, so
      these are never reported as mapping errors.
    - ``unknown``: no conclusive evidence — the latest attempt succeeded yet the
      field is still empty (a ``found`` scene response is not stored, so field
      absence at the provider is unproven), or no identifying attempt row
      survives. Missing history is never positive evidence: earlier versions
      skipped attempt writes in some paths and retention eventually prunes
      error/no_match/found rows.
    - ``not_fetched_yet``: reserved (0) for API compatibility. No schema field
      or write path positively proves that a lookup has not happened yet.
    - ``mapping_error``: reserved (0). No recorded status evidences a confirmed
      mapping failure; classifying network errors as mapping errors is exactly
      the 9B false positive this report must avoid.
    """
    from common.matching_overview import _NOT_A_MATCHING_STRATEGY

    rows = conn.execute(
        f"""
        WITH gaps AS (
            SELECT * FROM (
                SELECT v.id, v.scene_matched_at,
                    (coalesce(nullif(btrim(coalesce(o.fields->>'plot', v.plot, '')), ''), '') = '') AS gap_plot,
                    ((CASE
                        WHEN o.fields ? 'performers' AND jsonb_typeof(o.fields->'performers') = 'array'
                            THEN jsonb_array_length(o.fields->'performers')
                        WHEN jsonb_typeof(v.performers) = 'array'
                            THEN jsonb_array_length(v.performers)
                        ELSE 0
                    END) = 0) AS gap_perf
                FROM videos v
                LEFT JOIN video_metadata_overrides o ON o.video_id = v.id
                WHERE {_SQL_HAS_SCENE_SOURCE}
                  AND {_SQL_HAS_SCENE_EXT}
            ) t
            WHERE gap_plot OR gap_perf
        ), latest AS (
            SELECT DISTINCT ON (a.entity_key)
                   a.entity_key,
                   a.outcome AS latest_outcome,
                   a.last_attempt_at AS latest_attempt_at
            FROM external_metadata_attempts a
            JOIN gaps g ON g.id = a.entity_key
            WHERE a.entity_type = 'video'
              AND NOT (a.source = ANY(%s))
              AND a.last_attempt_at >= coalesce(g.scene_matched_at, to_timestamp(0))
            ORDER BY a.entity_key, a.last_attempt_at DESC NULLS LAST, a.source ASC
        )
        SELECT g.id, g.gap_plot, g.gap_perf, g.scene_matched_at,
               l.latest_outcome, l.latest_attempt_at,
               p.outcome AS ledger_outcome, p.last_attempt_at AS ledger_attempt_at
        FROM gaps g
        LEFT JOIN latest l ON l.entity_key = g.id
        LEFT JOIN processing_state p ON p.video_id = g.id AND p.stage = 'scene_identify'
        """,
        (list(_NOT_A_MATCHING_STRATEGY),),
    ).fetchall()

    reasons = dict.fromkeys(_MATCHED_GAP_REASON_KEYS, 0)
    by_gap_class = {
        cls: dict.fromkeys(_MATCHED_GAP_REASON_KEYS, 0)
        for cls in ("plot_only", "perf_only", "both")
    }
    for (_vid, gap_plot, gap_perf, matched_at, latest_outcome, latest_attempt_at,
         ledger_outcome, ledger_attempt_at) in rows:
        matched_epoch = _as_seconds(matched_at)
        ledger_epoch = _as_seconds(ledger_attempt_at)
        attempt_epoch = _as_seconds(latest_attempt_at)
        skip_credible = ledger_outcome == "skipped"
        if skip_credible and matched_at is not None:
            # Without comparable timestamps a skip marker cannot be shown to
            # belong to the current match (date-less pairs keep matched_at NULL).
            skip_credible = (
                matched_epoch is not None
                and ledger_epoch is not None
                and ledger_epoch >= matched_epoch
            )
        if skip_credible and latest_outcome is None:
            reason = "skipped_during_sync"
        elif (
            skip_credible
            and ledger_epoch is not None
            and attempt_epoch is not None
            and ledger_epoch > attempt_epoch
        ):
            reason = "skipped_during_sync"
        else:
            # Concrete attempt outcome wins on ties, older skips, and
            # incomparable timestamps; absent evidence is unknown.
            reason = _matched_gap_attempt_reason(latest_outcome)
        gap_class = "both" if (gap_plot and gap_perf) else ("plot_only" if gap_plot else "perf_only")
        reasons[reason] += 1
        by_gap_class[gap_class][reason] += 1

    gap_split = {cls: sum(counts.values()) for cls, counts in by_gap_class.items()}
    gap_split["total"] = sum(reasons.values())
    return {
        "reasons": reasons,
        "gap_split": gap_split,
        "reasons_by_gap": by_gap_class,
    }


def _sql_norm_text_expr(expr: str) -> str:
    """PostgreSQL expression mirroring metadata_enrichment_quality._norm_text."""
    trimmed = f"regexp_replace(coalesce({expr}, ''), '^[^[:alnum:]_]+', '')"
    no_prefix = f"regexp_replace({trimmed}, '^aaen[[:space:]]+', '', 'i')"
    alnum_only = f"regexp_replace({no_prefix}, '[^[:alnum:]_]+', ' ', 'g')"
    return f"btrim(lower({alnum_only}))"


def compute_gap_report(conn, *, scan_limit: int = DEFAULT_SCAN_LIMIT) -> dict[str, Any]:
    """Read-only diagnostics separating global counts from bounded preview window."""
    norm_studio = _sql_norm_text_expr("v.studio")
    norm_channel = _sql_norm_text_expr("v.channel_name")
    row = conn.execute(
        f"""
        SELECT
            count(*) AS total,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR}) AS matched,
            count(*) FILTER (WHERE v.scene_matched_at IS NOT NULL
                              AND NOT {_SQL_IS_MATCHED_PAIR}) AS date_only_legacy,
            count(*) FILTER (WHERE ({_SQL_HAS_SCENE_SOURCE}) <> ({_SQL_HAS_SCENE_EXT})) AS partial_identifiers,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR} AND v.scene_matched_at IS NULL) AS matched_missing_date,
            count(*) FILTER (WHERE coalesce(nullif(btrim(coalesce(o.fields->>'title', v.title, '')), ''), '') = '') AS missing_title,
            count(*) FILTER (WHERE coalesce(nullif(btrim(coalesce(o.fields->>'plot', v.plot, '')), ''), '') = '') AS missing_plot,
            count(*) FILTER (WHERE jsonb_array_length(coalesce(v.categories, '[]'::jsonb)) = 0) AS missing_categories,
            count(*) FILTER (WHERE (
                CASE
                    WHEN o.fields ? 'performers' AND jsonb_typeof(o.fields->'performers') = 'array'
                        THEN jsonb_array_length(o.fields->'performers')
                    WHEN jsonb_typeof(v.performers) = 'array'
                        THEN jsonb_array_length(v.performers)
                    ELSE 0
                END
            ) = 0) AS missing_performers,
            count(*) FILTER (WHERE coalesce(nullif(btrim(coalesce(v.thumbnail, '')), ''), '') = '') AS missing_thumbnail,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR} AND coalesce(nullif(btrim(coalesce(o.fields->>'plot', v.plot, '')), ''), '') = '') AS matched_missing_plot,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR} AND (
                CASE
                    WHEN o.fields ? 'performers' AND jsonb_typeof(o.fields->'performers') = 'array'
                        THEN jsonb_array_length(o.fields->'performers')
                    WHEN jsonb_typeof(v.performers) = 'array'
                        THEN jsonb_array_length(v.performers)
                    ELSE 0
                END
            ) = 0) AS matched_missing_performers,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR}
                              AND coalesce(nullif(btrim(coalesce(o.fields->>'plot', v.plot, '')), ''), '') = ''
                              AND NOT (
                CASE
                    WHEN o.fields ? 'performers' AND jsonb_typeof(o.fields->'performers') = 'array'
                        THEN jsonb_array_length(o.fields->'performers')
                    WHEN jsonb_typeof(v.performers) = 'array'
                        THEN jsonb_array_length(v.performers)
                    ELSE 0
                END
            ) = 0) AS matched_plot_only,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR}
                              AND coalesce(nullif(btrim(coalesce(o.fields->>'plot', v.plot, '')), ''), '') <> ''
                              AND (
                CASE
                    WHEN o.fields ? 'performers' AND jsonb_typeof(o.fields->'performers') = 'array'
                        THEN jsonb_array_length(o.fields->'performers')
                    WHEN jsonb_typeof(v.performers) = 'array'
                        THEN jsonb_array_length(v.performers)
                    ELSE 0
                END
            ) = 0) AS matched_perf_only,
            count(*) FILTER (WHERE {_SQL_IS_MATCHED_PAIR}
                              AND coalesce(nullif(btrim(coalesce(o.fields->>'plot', v.plot, '')), ''), '') = ''
                              AND (
                CASE
                    WHEN o.fields ? 'performers' AND jsonb_typeof(o.fields->'performers') = 'array'
                        THEN jsonb_array_length(o.fields->'performers')
                    WHEN jsonb_typeof(v.performers) = 'array'
                        THEN jsonb_array_length(v.performers)
                    ELSE 0
                END
            ) = 0) AS matched_both,
            count(*) FILTER (WHERE o.video_id IS NOT NULL) AS videos_with_manual_overrides,
            count(*) FILTER (WHERE {norm_studio} <> '' AND {norm_studio} = {norm_channel}) AS junk_studio_matches_channel
        FROM videos v
        LEFT JOIN video_metadata_overrides o ON o.video_id = v.id
        """
    ).fetchone()
    total = int(row[0] or 0)
    matched = int(row[1] or 0)
    # Legacy negative-cache cohort and half-filled identifiers are reported
    # separately; ``unrecognized_videos`` stays total-minus-matched for consumers.
    date_only_legacy = int(row[2] or 0)
    partial_identifiers = int(row[3] or 0)
    matched_missing_date = int(row[4] or 0)
    unrecognized = max(0, total - matched)
    unrec_rows = conn.execute(
        f"""
        WITH primary_src AS (
            SELECT DISTINCT ON (video_id)
                video_id,
                regexp_replace(coalesce(channel_id, ''), '^-100', '') AS stable_channel_id
            FROM video_sources
            WHERE is_active = 1
            ORDER BY video_id, priority ASC, source_id ASC
        )
        SELECT
            coalesce(nullif(ps.stable_channel_id, ''), coalesce(nullif(v.provider, ''), 'unknown') || ':' || coalesce(nullif(v.channel_name, ''), 'unknown')) AS stable_id,
            coalesce(nullif(v.channel_name, ''), 'unknown') AS channel_label,
            count(*) AS cnt
        FROM videos v
        LEFT JOIN primary_src ps ON ps.video_id = v.id
        WHERE v.scene_matched_at IS NULL
          AND NOT ({_SQL_IS_MATCHED_PAIR})
        GROUP BY 1, 2
        ORDER BY cnt DESC, stable_id ASC
        LIMIT 4
        """
    ).fetchall()
    pending_reviews = int(conn.execute("SELECT count(*) FROM video_proposals WHERE status = 'pending'").fetchone()[0])
    preview_window = plan_enrichment_batch(conn, scan_limit=scan_limit, video_limit=MAX_VIDEO_LIMIT, conflict_limit=0, suggestion_limit=0)
    gap_diag = _classify_matched_gap_reasons(conn) or {}
    # Plain ``{reason: count}`` returns stay compatible with older patches.
    reasons = gap_diag.get("reasons") if isinstance(gap_diag.get("reasons"), dict) else gap_diag
    return {
        "ok": True,
        "scope_note": "global_counts cover the entire catalog; sample_enrichment_window is bounded by scan_limit.",
        "global_counts": {
            "total_videos": total,
            "matched_videos": matched,
            "unrecognized_videos": unrecognized,
            "missing": {
                "title": int(row[5] or 0),
                "plot": int(row[6] or 0),
                "categories": int(row[7] or 0),
                "performers": int(row[8] or 0),
                "thumbnail": int(row[9] or 0),
            },
            "missing_matched_only": {"plot": int(row[10] or 0), "performers": int(row[11] or 0)},
            "match_identifier_health": {
                "date_only_legacy": date_only_legacy,
                "partial_identifiers": partial_identifiers,
                "matched_missing_date": matched_missing_date,
            },
            "matched_gap_split": {
                "plot_only": int(row[12] or 0),
                "perf_only": int(row[13] or 0),
                "both": int(row[14] or 0),
                "complete": matched - int(row[12] or 0) - int(row[13] or 0) - int(row[14] or 0),
            },
            "videos_with_manual_overrides": int(row[15] or 0),
            "junk_studio_matches_channel": int(row[16] or 0),
            "pending_review_proposals": pending_reviews,
        },
        "matched_gap_reasons": reasons,
        "matched_gap_breakdown": {
            "gap_split": gap_diag.get("gap_split") or {},
            "reasons_by_gap": gap_diag.get("reasons_by_gap") or {},
        },
        "top_unrecognized_groups": [
            {
                "channel_key": str(r[0]),
                "channel_label": str(r[1]),
                "count": int(r[2]),
                "share_of_unrecognized": round(int(r[2]) / unrecognized, 4) if unrecognized else 0.0,
            }
            for r in unrec_rows
        ],
        "sample_enrichment_window": preview_window["summary"],
    }


def simulate_before_after_synthetic(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure synthetic before/after comparison helper (never claims live catalog improvement)."""
    before_missing = dict.fromkeys((*AUTO_ENRICHABLE_FIELDS, "performers"), 0)
    after_missing = dict.fromkeys((*AUTO_ENRICHABLE_FIELDS, "performers"), 0)
    filled_fields = 0
    junk_rejected = 0
    cast_blocked = 0
    for rec in records:
        keeper = rec.get("keeper") or {}
        dups = rec.get("duplicates") or []
        for field in before_missing:
            if is_empty_value(field, keeper.get(field)):
                before_missing[field] += 1
        after = dict(keeper)
        for field in AUTO_ENRICHABLE_FIELDS:
            res = plan_field_decision(keeper, dups, field)
            junk_rejected += int(res.get("rejected_junk") or 0)
            if res["action"] == "fill":
                after[field] = res["fill"]["after"]
                filled_fields += 1
        if plan_cast_review_suggestions(keeper, dups):
            cast_blocked += 1
        for field in after_missing:
            if is_empty_value(field, after.get(field)):
                after_missing[field] += 1
    return {
        "synthetic": True,
        "records": len(records),
        "before_missing": before_missing,
        "after_missing": after_missing,
        "auto_filled_fields": filled_fields,
        "junk_rejected": junk_rejected,
        "cast_routed_to_review_only": cast_blocked,
    }


__all__ = [
    "AUTO_ENRICHABLE_FIELDS",
    "FIELD_POLICY_MAP",
    "OPERATION_TYPE",
    "PLAN_SCHEMA_VERSION",
    "POLICY_VERSION",
    "apply_enrichment_batch",
    "approve_enrichment_plan",
    "classify_duplicate_relation",
    "compute_gap_report",
    "filter_with_processing_state",
    "plan_enrichment_batch",
    "rollback_enrichment_batch",
    "simulate_before_after_synthetic",
    "validate_batch_id",
]
