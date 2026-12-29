"""Caption-based title and StashDB performer matching for Telegram scenes."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

from sync import scene_scrapers as _core  # noqa: E402
from sync.scene_scraper_models import PART_MARKER_SQL  # noqa: E402
from common.external_metadata import RETRY_SLOT_SHARE  # noqa: E402


def _load_official_stashdb_performers(conn: Any) -> list[dict]:
    """Load only active StashDB identities and their approved official aliases."""
    try:
        people = conn.execute(
            """SELECT id,name FROM performer_catalog
               WHERE source='stashdb' AND active=TRUE ORDER BY name"""
        ).fetchall()
        aliases = conn.execute(
            """SELECT a.performer_id,a.alias FROM performer_catalog_aliases a
               JOIN performer_catalog p ON p.id=a.performer_id
               WHERE p.source='stashdb' AND p.active=TRUE
                 AND a.origin='stashdb' AND a.approved=TRUE
               ORDER BY length(a.alias) DESC"""
        ).fetchall()
    except Exception as exc:
        _core.logger.debug("Official StashDB performer catalogue unavailable: %s", type(exc).__name__)
        return []

    catalog = {
        str(performer_id): {
            "id": str(performer_id), "name": str(name), "aliases": [],
            "trusted_aliases": [], "_persisted": True,
        }
        for performer_id, name in people
    }
    for performer_id, alias in aliases:
        record = catalog.get(str(performer_id))
        if record and str(alias or "").strip():
            record["aliases"].append(str(alias).strip())
    return list(catalog.values())


def _fetch_caption_title_rows(conn: Any, attempt_source: str, limit: int):
    """Candidate videos for caption title lookup. None when the query is unavailable."""
    batch_limit = max(1, int(limit))
    # `NULLS FIRST` puts every film that was never attempted ahead of a film waiting on its
    # backoff, so with an unattempted backlog measured in thousands a caption retry whose one-hour
    # error backoff expired never reached the batch. A bounded share of each batch now goes to the
    # matured error retries, and the whole batch when there are not enough other candidates to
    # spend it on. Films due for a scheduled re-look keep the rank they always had. Eligibility,
    # the ordering inside each class and the LIMIT are what the shipped query already had, so the
    # pass still makes exactly as many upstream lookups - only which films come first changes.
    retry_slots = max(1, batch_limit // RETRY_SLOT_SHARE)
    try:
        return conn.execute(
            f"""WITH candidates AS (
               SELECT v.id,v.source_text,v.duration,
                      COALESCE(a.outcome = 'error'
                               AND a.next_attempt_at<=CURRENT_TIMESTAMP, false) AS matured,
                      ROW_NUMBER() OVER (
                          PARTITION BY COALESCE(a.outcome = 'error'
                                                AND a.next_attempt_at<=CURRENT_TIMESTAMP, false)
                          ORDER BY a.last_attempt_at ASC NULLS FIRST,v.first_seen ASC,v.id ASC
                      ) AS slot
               FROM videos v LEFT JOIN external_metadata_attempts a
                 ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s
               WHERE v.provider='telegram' AND v.source_text IS NOT NULL AND v.source_text<>''
                 AND COALESCE((v.performer_resolution->>'priority')::integer,0)<70
                 AND v.scene_match_external_id IS NULL
                 AND NOT {PART_MARKER_SQL}
                 AND (a.entity_key IS NULL OR a.next_attempt_at<=CURRENT_TIMESTAMP)
           ), pool AS (
               SELECT count(*) FILTER (WHERE NOT matured) AS unattempted FROM candidates
           )
           SELECT c.id,c.source_text,c.duration
           FROM candidates c CROSS JOIN pool p
           WHERE (c.matured AND c.slot <= GREATEST(%s, %s - p.unattempted))
              OR (NOT c.matured AND c.slot <= %s)
           ORDER BY c.matured DESC, c.slot, c.id ASC
           LIMIT %s""",
            (attempt_source, retry_slots, batch_limit, batch_limit, batch_limit),
        ).fetchall()
    except Exception as exc:
        _core.logger.debug("Caption title query unavailable: %s", type(exc).__name__)
        return None


def _import_caption_title_helpers():
    """(extract_telegram_metadata, search_scene_by_exact_title), or None when unavailable."""
    try:
        from common.telegram_metadata import extract_telegram_metadata
        from sync.scene_scraper_text_sources import search_scene_by_exact_title
    except ImportError as exc:
        _core.logger.warning("Caption title lookup unavailable (%s)", type(exc).__name__)
        return None
    return extract_telegram_metadata, search_scene_by_exact_title


def _process_caption_title_row(conn: Any, media_dir: Path, video_id, source_text, duration, *,
                               now: int, http_client: Optional[Any], extract, search,
                               attempt_source: str) -> int:
    """Look up one caption title, apply a match and record the attempt. Returns 1 when a scene was applied."""
    updated = 0
    metadata = extract(str(source_text or ""))
    title = str(metadata.get("title") or "").strip()
    try:
        scene = search(
            title, duration=int(duration or 0), http_client=http_client,
            duration_tolerance=2,
        ) if title else None
        if scene:
            with conn:
                updated += int(_core._apply_matched_scene(
                    conn, media_dir, str(video_id), scene,
                    http_client=http_client, now=now,
                ))
            outcome = "found"
        else:
            outcome = "no_match"
        if _core.record_attempt:
            _core.record_attempt(conn, "video", video_id, attempt_source, outcome)
    except Exception as exc:
        if _core.record_attempt:
            try:
                _core.record_attempt(conn, "video", video_id, attempt_source, "error", error=exc)
            except Exception:
                _core.logger.debug("Could not save title retry state for %s", video_id)
        _core.logger.warning("Caption title lookup failed for %s (%s)", video_id, type(exc).__name__)
    return updated


def _backfill_caption_title_matches(
    conn: Any,
    media_dir: Path,
    *,
    limit: int,
    sleep_sec: float,
    http_client: Optional[Any],
) -> Tuple[int, int]:
    """Use deterministic caption title extraction plus exact title/runtime lookup."""
    attempt_source = "telegram_caption_title_exact_v1"
    rows = _fetch_caption_title_rows(conn, attempt_source, limit)
    if not rows:
        return 0, 0

    helpers = _import_caption_title_helpers()
    if helpers is None:
        return 0, 0
    extract, search = helpers

    checked = 0
    updated = 0
    now = int(_core.time.time())
    for index, (video_id, source_text, duration) in enumerate(rows):
        if index and sleep_sec > 0:
            _core.time.sleep(sleep_sec)
        checked += 1
        updated += _process_caption_title_row(
            conn, media_dir, video_id, source_text, duration, now=now, http_client=http_client,
            extract=extract, search=search, attempt_source=attempt_source,
        )
    return checked, updated


FUZZY_ATTEMPT_SOURCE = "telegram_caption_title_fuzzy_v1"


def _fuzzy_title_feature_enabled() -> bool:
    return _core._fingerprint_feature_enabled("TELEGRAM_FUZZY_TITLE_MATCH", default=True)


def _import_fuzzy_title_helpers():
    """(extract_telegram_metadata, lookup_title_variants, fuzzy search), or None."""
    try:
        from common.telegram_metadata import extract_telegram_metadata
        from common.scene_titles import lookup_title_variants
        from sync.scene_scraper_text_sources import search_stashdb_scene_by_fuzzy_title
    except ImportError as exc:
        _core.logger.warning("Fuzzy title lookup unavailable (%s)", type(exc).__name__)
        return None
    return extract_telegram_metadata, lookup_title_variants, search_stashdb_scene_by_fuzzy_title


def _process_fuzzy_title_row(conn: Any, media_dir: Path, video_id, source_text, duration, *,
                             now: int, http_client: Optional[Any], extract, variants, search,
                             attempt_source: str) -> int:
    """Try near-title spellings for one caption; apply a unique runtime match."""
    updated = 0
    try:
        metadata = extract(str(source_text or ""))
        title = str(metadata.get("title") or "").strip()
        scene = None
        for variant in variants(title):
            scene = search(
                variant, duration=int(duration or 0), http_client=http_client,
            )
            if scene is not None:
                break
        if scene is not None:
            with conn:
                updated += int(_core._apply_matched_scene(
                    conn, media_dir, str(video_id), scene,
                    http_client=http_client, now=now,
                ))
            outcome = "found"
            _core.logger.info("Fuzzy title matched %s as %r", video_id, scene.title)
        else:
            outcome = "no_match"
        if _core.record_attempt:
            _core.record_attempt(conn, "video", video_id, attempt_source, outcome)
    except Exception as exc:
        if _core.record_attempt:
            try:
                _core.record_attempt(conn, "video", video_id, attempt_source, "error", error=exc)
            except Exception:
                _core.logger.debug("Could not save fuzzy title retry state for %s", video_id)
        _core.logger.warning("Fuzzy title lookup failed for %s (%s)", video_id, type(exc).__name__)
    return updated


def _backfill_fuzzy_title_matches(
    conn: Any,
    media_dir: Path,
    *,
    limit: int,
    sleep_sec: float,
    http_client: Optional[Any],
) -> Tuple[int, int]:
    """Retry caption titles with a near-title + runtime lookup on StashDB."""
    if not _fuzzy_title_feature_enabled():
        return 0, 0
    rows = _fetch_caption_title_rows(conn, FUZZY_ATTEMPT_SOURCE, limit)
    if not rows:
        return 0, 0

    helpers = _import_fuzzy_title_helpers()
    if helpers is None:
        return 0, 0
    extract, variants, search = helpers

    checked = 0
    updated = 0
    now = int(_core.time.time())
    for index, (video_id, source_text, duration) in enumerate(rows):
        if index and sleep_sec > 0:
            _core.time.sleep(sleep_sec)
        checked += 1
        updated += _process_fuzzy_title_row(
            conn, media_dir, video_id, source_text, duration,
            now=now, http_client=http_client, extract=extract, variants=variants,
            search=search, attempt_source=FUZZY_ATTEMPT_SOURCE,
        )
    return checked, updated


def _backfill_stashdb_caption_matches(conn: Any, *, limit: int) -> Tuple[int, int]:
    """Resolve caption mentions only through unique, conservative official aliases.

    Existing Telegram performer fields are deliberately not used as evidence. A
    higher-priority hash/catalog resolution always wins; legacy model results
    are not used as matching evidence by this deterministic pass.
    """
    try:
        rows = conn.execute(
            """SELECT id,source_text,performer_resolution
               FROM videos
               WHERE provider='telegram' AND source_text IS NOT NULL AND source_text<>''
                 AND COALESCE((performer_resolution->>'priority')::integer,0) < 70
                 AND COALESCE(performer_resolution->>'method','') <> 'stashdb_caption_alias_v1'
               ORDER BY first_seen ASC,id ASC LIMIT %s""",
            (max(1, int(limit)),),
        ).fetchall()
    except Exception as exc:
        _core.logger.debug("Caption performer matching query unavailable: %s", type(exc).__name__)
        return 0, 0
    if not rows:
        return 0, 0

    try:
        from common.performer_catalog import match_catalog, prepare_catalog
        catalog = _load_official_stashdb_performers(conn)
        if not catalog:
            return 0, 0
        prepared = prepare_catalog(catalog)
    except Exception as exc:
        _core.logger.warning("Could not prepare official StashDB performer aliases (%s)", type(exc).__name__)
        return 0, 0

    checked = 0
    updated = 0
    for video_id, source_text, old_resolution in rows:
        checked += 1
        matches, _proposals = match_catalog(
            [("telegram_caption", str(source_text or "")[:12000])], catalog, prepared=prepared,
        )
        if isinstance(old_resolution, str):
            try:
                old_resolution = json.loads(old_resolution)
            except (TypeError, ValueError):
                old_resolution = {}
        old_resolution = old_resolution if isinstance(old_resolution, dict) else {}
        names = [str(row.get("name") or "").strip() for row in matches]
        names = list(dict.fromkeys(name for name in names if name))
        evidence = [{
            "performer_id": str(row.get("id") or ""),
            "name": str(row.get("name") or ""),
            "matched_alias": str(row.get("alias") or row.get("name") or ""),
        } for row in matches]
        resolution = {
            "status": "resolved" if names else "unresolved",
            "method": "stashdb_caption_alias_v1",
            "source": "stashdb_official_alias",
            "priority": 60,
            "performer_ids": [item["performer_id"] for item in evidence],
            "performer_names": names,
            "evidence": evidence,
            "previous_resolution": {
                "method": str(old_resolution.get("method") or ""),
                "source": str(old_resolution.get("source") or ""),
            } if old_resolution else None,
            "version": 1,
        }
        with conn:
            cursor = conn.execute(
                """UPDATE videos SET performer_resolution=%s::jsonb,
                       performers=CASE WHEN %s::boolean AND NOT EXISTS (
                           SELECT 1 FROM video_metadata_overrides o
                           WHERE o.video_id=videos.id AND o.fields ? 'performers'
                       ) THEN %s::jsonb ELSE performers END
                   WHERE id=%s AND COALESCE((performer_resolution->>'priority')::integer,0)<70
                     AND COALESCE(performer_resolution->>'method','') <> 'stashdb_caption_alias_v1'""",
                (json.dumps(resolution, ensure_ascii=False), bool(names),
                 json.dumps(names, ensure_ascii=False), video_id),
            )
            updated += int(getattr(cursor, "rowcount", 0) == 1 and bool(names))
    return checked, updated


