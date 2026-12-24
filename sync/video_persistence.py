from __future__ import annotations

import json
import logging
from common import db
from common.duration import passes_minimum_video_duration
from common.performer_catalog import normalize_name
from common.performers import is_known_non_performer_label
from common.metadata_enrichment_guard import guarded_exists, live_guard_sql
from sync.studio_tags import looks_like_channel_label
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


@dataclass
class VideoPersistenceServices:
    stable_media_basename: Callable[[str], str]
    map_categories: Callable[..., Set[str]]
    normalize_performers: Callable[[List[str]], List[str]]
    thumbnail_urls: Callable[[Optional[str]], Tuple[str, str]]
    download_image: Callable[[str, Path], None]
    sync_unique_video: Callable[..., Any]
    persist_prepared_video: Callable[[db.Connection, Dict[str, Any]], None]
    logger: logging.Logger
    time_fn: Callable[[], float] = time.time


def _merge_list_field(existing: Dict[str, Any], new: Dict[str, Any], key: str) -> None:
    old = existing.get(key) or []
    if not isinstance(old, list):
        old = [old]
    seen = set(old)
    merged = list(old)
    new_vals = new.get(key) or []
    if not isinstance(new_vals, list):
        new_vals = [new_vals]
    for v in new_vals:
        if v and v not in seen:
            seen.add(v)
            merged.append(v)
    if len(merged) != len(old):
        existing[key] = merged


def _merge_performer_proposals(existing: Dict[str, Any], new: Dict[str, Any]) -> None:
    old_proposals = existing.get("performer_proposals") or []
    proposal_keys = {(p.get("matched_text"), p.get("reason")) for p in old_proposals}
    for proposal in new.get("performer_proposals") or []:
        key = (proposal.get("matched_text"), proposal.get("reason"))
        if key not in proposal_keys:
            old_proposals.append(proposal)
            proposal_keys.add(key)
    if old_proposals:
        existing["performer_proposals"] = old_proposals


def _merge_performer_resolution(existing: Dict[str, Any], new: Dict[str, Any]) -> None:
    new_resolution = new.get("performer_resolution") or {}
    old_resolution = existing.get("performer_resolution") or {}
    if new_resolution and int(new_resolution.get("priority") or 0) >= int(old_resolution.get("priority") or -1):
        existing["performer_resolution"] = new_resolution
        if new.get("performers"):
            existing["performers"] = new["performers"]


def _merge_video_fields(existing: Dict[str, Any], new: Dict[str, Any]) -> None:
    """Union performers/categories from a duplicate sighting (order-preserving).

    The same video can surface in several sections/categories with partial
    metadata each time; merging avoids losing performers found elsewhere.
    """
    for key in ("performers", "categories"):
        _merge_list_field(existing, new, key)
    for key in ("source_text", "source_filename"):
        if not existing.get(key) and new.get(key):
            existing[key] = new[key]
    _merge_performer_proposals(existing, new)
    _merge_performer_resolution(existing, new)


def _positive_dimension(value: Any) -> int | None:
    """Return a usable pixel dimension, or None when the provider reported nothing."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def persist_prepared_video(
    conn: db.Connection,
    prepared: Dict[str, Any],
    time_fn: Callable[[], float] = time.time,
) -> None:
    """Persist one media-prepared video inside the caller's DB transaction."""
    if not passes_minimum_video_duration((prepared.get("video") or {}).get("duration")):
        raise ValueError("Videos shorter than 420 seconds cannot be saved to the catalog")
    comp_id = prepared["comp_id"]
    provider = prepared["provider"]
    video = prepared["video"]
    mapped_genres = prepared["genres"]
    tags = prepared.get("tags") or []
    now = int(time_fn())
    clean_tags = []
    for t in tags:
        st = str(t).strip()
        if st and st.lower() not in ("telegram", "t.me") and not st.startswith("-100"):
            clean_tags.append(st)
    tags_json = json.dumps(sorted(set(clean_tags)))

    # §10.2: a field an approved enrichment batch filled reads as operator-owned,
    # so the flush keeps the stored value instead of re-deriving it from the catalog.
    guard_title = live_guard_sql("title")
    guard_categories = live_guard_sql("categories")
    guard_tags = live_guard_sql("tags")
    guard_studio = live_guard_sql("studio")
    conn.execute(f"""
        INSERT INTO videos (id, provider, title, slug, duration, thumbnail, performers, categories, tags, embed_host, playable, studio, first_seen, last_seen, source_text, source_filename, performer_resolution, width, height)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
        ON CONFLICT(id) DO UPDATE SET
            title=CASE WHEN {guard_title} THEN videos.title ELSE excluded.title END,
            duration=excluded.duration,
            thumbnail=excluded.thumbnail,
            performers=CASE WHEN excluded.performer_resolution IS NOT NULL
                    AND NOT EXISTS (
                        SELECT 1 FROM video_metadata_overrides o
                        WHERE o.video_id=videos.id AND o.fields ? 'performers'
                    )
                    AND COALESCE((excluded.performer_resolution->>'priority')::integer,0)
                        >= COALESCE((videos.performer_resolution->>'priority')::integer,-1)
                THEN excluded.performers
                WHEN excluded.performers IS NULL OR excluded.performers = '[]'::jsonb
                THEN videos.performers ELSE excluded.performers END,
            performer_resolution=CASE WHEN EXISTS (
                    SELECT 1 FROM video_metadata_overrides o
                    WHERE o.video_id=videos.id AND o.fields ? 'performers'
                ) THEN videos.performer_resolution
                WHEN excluded.performer_resolution IS NOT NULL
                     AND COALESCE((excluded.performer_resolution->>'priority')::integer,0)
                         >= COALESCE((videos.performer_resolution->>'priority')::integer,-1)
                THEN excluded.performer_resolution ELSE videos.performer_resolution END,
            categories=CASE WHEN {guard_categories} THEN videos.categories ELSE excluded.categories END,
            tags=CASE WHEN {guard_tags} THEN videos.tags ELSE excluded.tags END,
            embed_host=COALESCE(NULLIF(excluded.embed_host, ''), videos.embed_host),
            playable=COALESCE(excluded.playable, videos.playable),
            studio=CASE WHEN {guard_studio} THEN videos.studio
                    ELSE COALESCE(NULLIF(excluded.studio, ''), videos.studio) END,
            last_seen=excluded.last_seen,
            source_text=CASE WHEN excluded.source_text <> '' THEN excluded.source_text ELSE videos.source_text END,
            source_filename=CASE WHEN excluded.source_filename <> '' THEN excluded.source_filename ELSE videos.source_filename END,
            -- Telegram reports the encoded resolution with every document; keep
            -- the last known value when a message no longer carries one.
            width=COALESCE(excluded.width, videos.width),
            height=COALESCE(excluded.height, videos.height)
    """, (comp_id, provider, prepared["title"], video.get("slug", ""),
          video.get("duration", 0), video.get("thumbnail"),
          json.dumps(video.get("performers", [])),
          json.dumps(sorted(mapped_genres)), tags_json,
          video.get("embed_host", ""), video.get("playable"),
          prepared["studio"] or None, now, now,
          video.get("source_text") or video.get("description") or "",
          video.get("source_filename") or "",
          json.dumps(video.get("performer_resolution"), ensure_ascii=False)
          if video.get("performer_resolution") is not None else None,
          _positive_dimension(video.get("width")),
          _positive_dimension(video.get("height"))))
    for proposal in video.get("performer_proposals") or []:
        candidate = str(proposal.get("candidate") or "").strip()
        normalized = normalize_name(candidate)
        if not normalized:
            continue
        matched_text = str(proposal.get("matched_text") or "")
        source_field = str(proposal.get("source_field") or "")
        reason = str(proposal.get("reason") or "")
        performer_id = proposal.get("performer_id")
        changed = (
            "telegram_performer_proposals.candidate IS DISTINCT FROM EXCLUDED.candidate"
            " OR telegram_performer_proposals.matched_text IS DISTINCT FROM EXCLUDED.matched_text"
            " OR telegram_performer_proposals.source_field IS DISTINCT FROM EXCLUDED.source_field"
            " OR telegram_performer_proposals.reason IS DISTINCT FROM EXCLUDED.reason"
            " OR telegram_performer_proposals.performer_id IS DISTINCT FROM EXCLUDED.performer_id"
        )
        reopen = f"telegram_performer_proposals.status = 'deferred' AND ({changed})"
        conn.execute(f"""
            INSERT INTO telegram_performer_proposals
                (video_id,candidate,normalized,matched_text,source_field,reason,performer_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(video_id,normalized) DO UPDATE SET
                candidate=CASE WHEN {reopen} THEN EXCLUDED.candidate
                               ELSE telegram_performer_proposals.candidate END,
                matched_text=EXCLUDED.matched_text, source_field=EXCLUDED.source_field,
                reason=EXCLUDED.reason, performer_id=EXCLUDED.performer_id,
                status=CASE WHEN {reopen} THEN 'pending'
                            ELSE telegram_performer_proposals.status END,
                deferred_at=CASE WHEN {reopen} THEN NULL
                                 ELSE telegram_performer_proposals.deferred_at END,
                deferred_by=CASE WHEN {reopen} THEN NULL
                                 ELSE telegram_performer_proposals.deferred_by END,
                policy_token=CASE WHEN {reopen} THEN ''
                                  ELSE telegram_performer_proposals.policy_token END,
                policy_reason=CASE WHEN {reopen} THEN ''
                                   ELSE telegram_performer_proposals.policy_reason END,
                policy_batch_id=CASE WHEN {reopen} THEN NULL
                                     ELSE telegram_performer_proposals.policy_batch_id END,
                policy_checked_at=CASE WHEN {reopen} THEN NULL
                                       ELSE telegram_performer_proposals.policy_checked_at END,
                policy_history=CASE WHEN {reopen} THEN
                    telegram_performer_proposals.policy_history || jsonb_build_array(
                        jsonb_build_object('action','policy_reopened','actor','sync',
                            'at',to_jsonb(CURRENT_TIMESTAMP),'reason','sync_data_changed',
                            'batch_id',NULL,'from_status','deferred','to_status','pending'))
                    ELSE telegram_performer_proposals.policy_history END
            WHERE telegram_performer_proposals.status='pending' OR {reopen}
        """, (comp_id, candidate, normalized, matched_text, source_field, reason,
              performer_id))
    # A page flush deletes the junction for the whole batch up front and marks
    # each item here, so only single-video writes pay the per-row delete.
    categories_predeleted = bool(prepared.pop("_categories_predeleted", False))
    # The junction mirrors videos.categories, so a guarded category set is neither
    # cleared nor extended: the flush leaves that listing exactly as enrichment wrote it.
    keep_categories = guarded_exists("categories", "%s")
    if not categories_predeleted:
        conn.execute(
            f"DELETE FROM video_categories WHERE video_id = %s AND NOT {keep_categories}",
            (comp_id, comp_id))
    genre_rows = [(comp_id, genre) for genre in mapped_genres
                  if genre and not genre.startswith("Browse")]
    if genre_rows:
        conn.executemany(
            f"INSERT INTO video_categories (video_id, category)"
            f" SELECT %s, %s WHERE NOT {keep_categories} ON CONFLICT DO NOTHING",
            [(comp_id, genre, comp_id) for _vid, genre in genre_rows])
    _record_primary_video_source(conn, comp_id, provider, video, time_fn=time_fn)


def _record_primary_video_source(
    conn: db.Connection,
    comp_id: str,
    provider: str,
    video: Dict[str, Any],
    time_fn: Callable[[], float] = time.time,
) -> None:
    """Record primary playable source in video_sources for Telegram videos in the same transaction."""
    if provider != "telegram":
        return

    channel_id = str(video.get("channel_id") or "").strip()
    message_id = str(video.get("message_id") or "").strip()
    parts = comp_id.split(":")
    if not channel_id and len(parts) >= 2:
        channel_id = parts[1]
    if not message_id and len(parts) >= 3:
        message_id = parts[2]
    channel_id = channel_id or None

    source_url = str(video.get("source_url") or "").strip()
    if not source_url:
        if (
            channel_id
            and channel_id.startswith("-100")
            and channel_id[4:].isdigit()
            and message_id
            and message_id.isdigit()
        ):
            source_url = f"https://t.me/c/{channel_id[4:]}/{message_id}"
        else:
            source_url = ""

    provider_ref = str(video.get("provider_ref") or comp_id)
    now = int(time_fn())

    cur = conn.execute("""
        INSERT INTO video_sources (
            video_id, source_id, provider, provider_ref, source_url, channel_id, priority, is_active, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, 1, 1, %s)
        ON CONFLICT (source_id) DO UPDATE SET
            provider = EXCLUDED.provider,
            provider_ref = EXCLUDED.provider_ref,
            source_url = COALESCE(NULLIF(EXCLUDED.source_url, ''), video_sources.source_url),
            channel_id = COALESCE(NULLIF(EXCLUDED.channel_id, ''), video_sources.channel_id)
        WHERE video_sources.video_id = EXCLUDED.video_id
        RETURNING video_sources.video_id
    """, (comp_id, comp_id, provider, provider_ref, source_url, channel_id, now))

    row = cur.fetchone()
    if row is None:
        raise RuntimeError(
            f"video_sources conflict: source_id '{comp_id}' is already owned by another video"
        )


def register_media_file(conn: db.Connection, prepared: Dict[str, Any],
                        time_fn: Callable[[], float] = time.time, *,
                        reset_provenance: bool = False) -> None:
    """Keep the poster path available to artwork and catalog maintenance code.

    A path rebound to another video (or registered while its file is absent)
    loses the previous publication's provenance in this same upsert, so a new
    owner never inherits a stale hash, source or dimensions. Re-registering the
    same video over an unchanged file keeps the recorded metadata.
    """
    reset = reset_provenance
    conn.execute("""INSERT INTO synced_files (file_path, video_id, category, created_at,
            artwork_source, artwork_sha256, artwork_width, artwork_height)
        VALUES (%s, %s, %s, %s, 'unknown', NULL, NULL, NULL)
        ON CONFLICT (file_path) DO UPDATE SET
            video_id = EXCLUDED.video_id,
            category = EXCLUDED.category,
            created_at = EXCLUDED.created_at,
            artwork_source = CASE
                WHEN %s OR EXCLUDED.video_id IS DISTINCT FROM synced_files.video_id
                    THEN 'unknown' ELSE synced_files.artwork_source END,
            artwork_sha256 = CASE
                WHEN %s OR EXCLUDED.video_id IS DISTINCT FROM synced_files.video_id
                    THEN NULL ELSE synced_files.artwork_sha256 END,
            artwork_width = CASE
                WHEN %s OR EXCLUDED.video_id IS DISTINCT FROM synced_files.video_id
                    THEN NULL ELSE synced_files.artwork_width END,
            artwork_height = CASE
                WHEN %s OR EXCLUDED.video_id IS DISTINCT FROM synced_files.video_id
                    THEN NULL ELSE synced_files.artwork_height END""",
                 (prepared["jpg_file"].name,
                  prepared["comp_id"],
                  ", ".join(sorted(prepared.get("genres") or [])),
                  int(time_fn()),
                  reset, reset, reset, reset))


_EXISTING_VIDEO_ROW_COLUMNS = (
    "v.first_seen, v.studio, v.performers, v.plot, v.date_released,\n"
    "                      v.performer_resolution,\n"
    "                      EXISTS(SELECT 1 FROM video_metadata_overrides o\n"
    "                             WHERE o.video_id=v.id AND o.fields ? 'performers'),\n"
    "                      v.title, v.scene_match_source, v.scene_match_external_id,\n"
    "                      v.scene_match_url,\n"
    "                      EXISTS(SELECT 1 FROM video_metadata_overrides o\n"
    "                             WHERE o.video_id=v.id AND o.fields ? 'title')"
)


def load_existing_video_rows(conn: db.Connection, comp_ids) -> dict:
    """Batch-load the merge-preservation rows for a whole page in one query.

    Values share the layout of :func:`_load_existing_video_row` output and are
    keyed by video id, so a page of N videos costs one round trip instead of N.
    """
    ids = [str(value) for value in comp_ids if value]
    if not ids:
        return {}
    try:
        rows = conn.execute(
            f"SELECT v.id, {_EXISTING_VIDEO_ROW_COLUMNS} "
            "FROM videos v WHERE v.id = ANY(%s)", (ids,)).fetchall()
    except (db.UndefinedColumn, db.UndefinedTable):
        # Old catalog without the newer projection columns: the same narrow
        # fallback the per-video read used, for every row at once.
        rows = conn.execute(
            "SELECT id, first_seen, studio, performers FROM videos WHERE id = ANY(%s)",
            (ids,)).fetchall()
    return {str(row[0]): row[1:] for row in rows}


def _load_existing_video_row(conn: db.Connection, comp_id: str,
                             _existing_rows: Optional[dict] = None):
    if _existing_rows is not None:
        return _existing_rows.get(comp_id)
    try:
        return conn.execute(
            f"""SELECT {_EXISTING_VIDEO_ROW_COLUMNS}
               FROM videos v WHERE v.id = %s""", (comp_id,)).fetchone()
    except (db.UndefinedColumn, db.UndefinedTable):
        pass
    except db.Error:
        # A database failure must surface: treating it as "no stored row" would
        # overwrite preserved performers/studio/title on the write path.
        raise
    except Exception:
        # Non-database stubs keep the historical degrade behaviour: retry with
        # the narrow projection, then give up as "no stored row".
        pass
    try:
        return conn.execute(
            "SELECT first_seen, studio, performers FROM videos WHERE id = %s", (comp_id,)).fetchone()
    except (db.UndefinedColumn, db.UndefinedTable):
        return None
    except db.Error:
        raise
    except Exception:
        return None


def _backfill_from_row(video: Dict[str, Any], _row, studio_val: str) -> str:
    """Fill studio, plot and release date from the stored row when the listing lacks them."""
    if not studio_val and _row and len(_row) > 1 and _row[1]:
        studio_val = _row[1]
    if _row and len(_row) > 3 and _row[3] and not video.get("plot"):
        video["plot"] = _row[3]
    if _row and len(_row) > 4 and _row[4] and not video.get("date_released"):
        video["date_released"] = _row[4]
    return studio_val


def _apply_scene_match_provenance(video: Dict[str, Any], _row) -> None:
    # Preserve scene-match provenance so sync writes never drop catalog IDs.
    if _row and len(_row) > 9 and _row[9]:
        video["scene_match_source"] = _row[8]
        video["scene_match_external_id"] = _row[9]
        if len(_row) > 10 and _row[10]:
            video["scene_match_url"] = _row[10]


def _apply_catalog_title(video: Dict[str, Any], title: str, provider: str, _row) -> str:
    # Title: a confirmed StashDB/ThePornDB scene match is the canonical title
    # source (matching _apply_matched_scene). A fresh Telegram listing must not
    # revert it to the channel caption, otherwise clients lose the catalog
    # title on every sync pass. Explicit operator overrides take precedence.
    provider_title = title
    catalog_title = ""
    if _row and len(_row) > 7 and _row[7]:
        catalog_title = str(_row[7]).strip()
    scene_source = str(_row[8] or "").casefold() if _row and len(_row) > 8 else ""
    has_catalog_match = any(
        provider in scene_source for provider in ("stashdb", "fansdb", "theporndb", "tpdb")
    )
    title_overridden = bool(_row and len(_row) > 11 and _row[11])
    if has_catalog_match:
        _apply_scene_match_provenance(video, _row)
    if has_catalog_match and catalog_title and not title_overridden:
        title = catalog_title
        # Zachowaj podpis dostawcy w <originaltitle> jako proweniencje.
        video["original_title"] = provider_title
        video["title"] = catalog_title
    return title


def _listing_performers(video: Dict[str, Any], services: VideoPersistenceServices) -> list:
    fresh_perfs = services.normalize_performers(video.get("performers", []))
    if video.get("performer_resolution"):
        fresh_perfs = list(dict.fromkeys(
            str(value).strip() for value in video.get("performers", []) if str(value).strip()
        ))
    return fresh_perfs


def _apply_stored_resolution(_row, fresh_perfs: list, effective_resolution):
    """A stored resolution with higher priority than the listing's replaces it, with its performers."""
    if _row and len(_row) > 6 and _row[5]:
        db_resolution = _row[5]
        if isinstance(db_resolution, str):
            try:
                db_resolution = json.loads(db_resolution)
            except (TypeError, ValueError):
                db_resolution = {}
        incoming_priority = int((effective_resolution or {}).get("priority") or -1)
        stored_priority = int(db_resolution.get("priority") or -1) if isinstance(db_resolution, dict) else -1
        if stored_priority > incoming_priority:
            effective_resolution = db_resolution
            if _row[2]:
                try:
                    _db_perfs = json.loads(_row[2]) if isinstance(_row[2], str) else _row[2]
                    fresh_perfs = list(dict.fromkeys(
                        str(value).strip() for value in _db_perfs
                        if str(value).strip() and not is_known_non_performer_label(value)
                    ))
                except Exception:
                    logger.debug("Ignored exception in sync_unique_video", exc_info=True)
    return fresh_perfs, effective_resolution


def _apply_stored_performers(video: Dict[str, Any], _row, fresh_perfs: list,
                             services: VideoPersistenceServices) -> list:
    if _row and len(_row) > 6 and _row[6] and _row[2]:
        try:
            _db_perfs = json.loads(_row[2]) if isinstance(_row[2], str) else _row[2]
            fresh_perfs = services.normalize_performers(_db_perfs)
        except Exception:
            logger.debug("Ignored exception in sync_unique_video", exc_info=True)
    elif not video.get("performer_resolution") and not fresh_perfs and _row and len(_row) > 2 and _row[2]:
        try:
            _db_perfs = json.loads(_row[2]) if isinstance(_row[2], str) else []
            fresh_perfs = services.normalize_performers(_db_perfs)
        except Exception:
            logger.debug("Ignored exception in sync_unique_video", exc_info=True)
    return fresh_perfs


def _resolve_fresh_performers(video: Dict[str, Any], _row, services: VideoPersistenceServices):
    """Listing performers win, but an empty listing must not erase performers already stored (backfill/matcher)."""
    fresh_perfs = _listing_performers(video, services)
    effective_resolution = video.get("performer_resolution")
    fresh_perfs, effective_resolution = _apply_stored_resolution(_row, fresh_perfs, effective_resolution)
    fresh_perfs = _apply_stored_performers(video, _row, fresh_perfs, services)
    return fresh_perfs, effective_resolution


def _detect_studio_names(video: Dict[str, Any], title: str, tags) -> Tuple[Any, list]:
    prod_names = []
    try:
        from sync.studio_tags import detect_production_studios, detect_production_studio_names
        detected_studios = detect_production_studios(title, tags)
        if detected_studios:
            tags = set(tags) | set(detected_studios)
        prod_names = detect_production_studio_names(title, tags)
        if prod_names:
            video["production_studios"] = prod_names
    except Exception:
        logger.debug("Ignored exception in sync_unique_video", exc_info=True)
    return tags, prod_names


def _is_telegram_channel_studio(studio_val: str) -> bool:
    # Telegram items used to carry the source channel in ``studio``. The channel
    # has its own column now, so only the legacy markers are recognised here and
    # every other value is a production studio.
    return bool(studio_val and (
        studio_val.lower() in ("telegram", "t.me", "telegram (t.me)")
        or studio_val.startswith("-100")
        or (studio_val.startswith("-") and studio_val[1:].isdigit())
    ))


def _is_own_channel_label(studio_val: str, video: Dict[str, Any]) -> bool:
    """True when the studio value is just this item's channel name.

    Channels removed from the configuration no longer contribute a hint, so the
    only trace of the old copy is the value matching ``channel_name``. Known
    production studios are exempt: a channel may legitimately be named after the
    studio it publishes.
    """
    channel_name = str(video.get("channel_name") or "").strip()
    if not channel_name or studio_val.strip().casefold() != channel_name.casefold():
        return False
    return looks_like_channel_label(studio_val)


def _apply_studio_fields(video: Dict[str, Any], title: str, tags, provider: str, studio_val: str):
    """Set studio/channel on the video dict. Returns (tags, studio value stored in the DB)."""
    tags, prod_names = _detect_studio_names(video, title, tags)
    is_tg_chan = _is_telegram_channel_studio(studio_val) or _is_own_channel_label(studio_val, video)
    if is_tg_chan:
        video["channel"] = studio_val
        video["studio"] = prod_names[0] if prod_names else ""
    elif prod_names:
        video["studio"] = prod_names[0]

    db_studio = prod_names[0] if prod_names else (None if (provider == "telegram" and is_tg_chan) else (studio_val or None))
    return tags, db_studio


def _clean_sync_tags(tags) -> set:
    clean_tags = set()
    for t in tags:
        st = str(t).strip()
        if st and st.lower() not in ("telegram", "t.me") and not st.startswith("-100"):
            clean_tags.add(st)
    return clean_tags


def _persist_prepared_with_commit(services: VideoPersistenceServices, prepared: Dict[str, Any],
                                  conn: db.Connection, commit: bool) -> None:
    try:
        services.persist_prepared_video(conn, prepared)
        if commit:
            conn.commit()
    except Exception:
        if commit:
            try:
                conn.rollback()
            except Exception:
                logger.debug("Ignored exception in sync_unique_video", exc_info=True)
        raise


def sync_unique_video(
    video: Dict[str, Any],
    genres: Set[str],
    tags: Set[str],
    target_dir: Path,
    conn: db.Connection,
    commit: bool = True,
    *,
    _prepare_only: bool = False,
    _existing_rows: Optional[dict] = None,
    services: VideoPersistenceServices,
) -> Optional[Dict[str, Any]]:
    target_dir.mkdir(parents=True, exist_ok=True)
    vid_id = video.get("provider_video_id") or video.get("id", "").split(":")[-1]
    provider = video.get("provider", "telegram")
    comp_id = f"{provider}:{vid_id}"

    title = video.get("title", vid_id)
    base_name = services.stable_media_basename(comp_id)

    jpg_file = target_dir / f"{base_name}.jpg"

    mapped_genres = services.map_categories(genres, title=title)

    # Studio (per-source override); older rows without a studio are backfilled.
    _row = _load_existing_video_row(conn, comp_id, _existing_rows)
    studio_val = (video.get("studio") or "").strip()
    studio_val = _backfill_from_row(video, _row, studio_val)
    title = _apply_catalog_title(video, title, provider, _row)

    # Cast: fresh listings win, while empty listings never clear DB cast
    # (backfill/matcher) so cast is not lost until the next backfill.
    _fresh_perfs, effective_resolution = _resolve_fresh_performers(video, _row, services)

    # Normalize performers once so the published metadata stays consistent (deduped order).
    _perfs = _fresh_perfs
    public_thumb_url, download_thumb_url = services.thumbnail_urls(video.get("thumbnail"))
    video = {**video, "_video_id": comp_id, "performers": _perfs, "thumbnail": public_thumb_url,
             "studio": studio_val, "performer_resolution": effective_resolution}

    # Detect production studios and add as tags and production_studios
    tags, db_studio = _apply_studio_fields(video, title, tags, provider, studio_val)
    tags = _clean_sync_tags(tags)

    prepared = {
        "comp_id": comp_id, "provider": provider, "title": title,
        "video": video, "genres": mapped_genres, "tags": tags,
        "studio": db_studio,
        "jpg_file": jpg_file, "thumb_url": download_thumb_url,
    }

    if _prepare_only:
        return prepared

    # Record into DB with relative file path and composite video_id.
    _persist_prepared_with_commit(services, prepared, conn, commit)
    # The catalog row is durable; publish artwork only.
    write_media_files(services, prepared, conn, commit=commit)
    return None


def write_media_files(services: VideoPersistenceServices, prepared: Dict[str, Any],
                      conn: db.Connection, *, commit: bool = True) -> None:
    """Publish the thumbnail and register its stable artwork path."""
    thumb_url = prepared.get("thumb_url")
    jpg_file = prepared["jpg_file"]
    published_new_image = False
    if thumb_url and not jpg_file.exists():
        # Only a confirmed publication counts: a file that merely appeared
        # (another writer, a skipped retry) never inherits this download's URL.
        published_new_image = bool(services.download_image(thumb_url, jpg_file)) \
            and jpg_file.exists()
    register_media_file(
        conn, prepared, time_fn=services.time_fn,
        reset_provenance=not published_new_image and not jpg_file.exists(),
    )
    if published_new_image:
        from sync.artwork_metadata import download_source_for_url, record_artwork_metadata

        record_artwork_metadata(
            conn,
            stored_path=jpg_file.name,
            video_id=prepared["comp_id"],
            source=download_source_for_url(thumb_url),
            path=jpg_file,
        )
    if commit:
        conn.commit()


from sync.video_flush import flush_collected, publication_pending_ids, republish_pending_videos  # noqa: E402, F401
