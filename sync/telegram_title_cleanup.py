"""Resumable cleanup of Telegram titles and caption hashtags."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
import logging

from common import db
from common.json_helpers import json_object as _json_object
from common.metadata_enrichment_guard import live_guard_sql
from common.title_cleaning import clean_title_text, extract_title_hashtags

logger = logging.getLogger(__name__)


TASK_ID = "telegram-title-cleanup"
TASK_VERSION = 6
TASK_BATCH_SIZE = 500
# A caption repeated this many times in one channel is a channel ad, not
# the title of the attached video; the filename is the real title source.
AD_CAPTION_REPEAT_THRESHOLD = 20
# A title shared by this many videos across the whole library is a channel
# promo or a placeholder, not the title of any one video.
GENERIC_TITLE_REPEAT_THRESHOLD = 20
_EPOCH = "1970-01-01T00:00:00+00:00"
STATUS_PATH = Path(os.getenv(
    "TELEGRAM_TITLE_CLEANUP_STATUS_PATH", "/data/cache/telegram-title-cleanup.json"
))
_CATALOG_SOURCES = ("stashdb", "fansdb", "theporndb", "tpdb")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso(value) -> str:
    """State-safe ISO string for a first_seen value.

    The db row wrapper returns epoch-seconds ints for timestamp columns, and
    the first v3 pass on production stored such an int; both shapes must
    normalize to ISO so the next keyset cast (%s::timestamptz) parses.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    text = str(value or _EPOCH)
    if text.isdigit():
        return datetime.fromtimestamp(int(text), tz=timezone.utc).isoformat()
    return text


def _read_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)


def _text_list(value) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = []
    if not isinstance(value, (list, tuple, set)):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _merge_values(existing, additions) -> tuple[list[str], int]:
    merged = _text_list(existing)
    seen = {value.casefold() for value in merged}
    added = 0
    for value in additions:
        item = str(value).strip()
        key = item.casefold()
        if item and key not in seen:
            merged.append(item)
            seen.add(key)
            added += 1
    return merged, added


def _channel_number_title(channel_name: str, video_id: str) -> str:
    """Last-resort title: the posting channel plus the per-channel media index.

    A unique, findable name beats any channel-wide ad caption, so an ad with
    no filename words and no performers still gets a title the user can tell
    apart. The channel name is display data straight from the database and
    must not pass through ``clean_title_text`` (which strips channel
    branding like "GYMRAT KINK" from captions).
    """
    parts = str(video_id or "Telegram").split(":")
    channel = re.sub(r"\s+", " ", str(channel_name or "")).strip()
    if channel and len(parts) > 2:
        return f"{channel} {parts[-2]}"[:120]
    if channel:
        return channel[:120]
    return clean_title_text(f"Telegram {parts[-1]}", max_length=120)


def _fallback_title(source_filename: str, video_id: str, channel_name: str = "") -> str:
    if source_filename:
        stem = Path(source_filename).name.rsplit(".", 1)[0]
        fallback = re.sub(r"[_\-.]+", " ", stem)
        title = clean_title_text(fallback, max_length=120)
        if title:
            return title
    return _channel_number_title(channel_name, video_id)


def _meaningful_filename_title(source_filename: str) -> str:
    """Filename-derived title, but only when it carries real words.

    Machine filenames (long digit runs) must not replace even a promo
    caption: a wrong title is still better than garbage.
    """
    if not source_filename:
        return ""
    stem = Path(source_filename).name
    stem = stem.rsplit(".", 1)[0] if "." in stem else stem
    candidate = clean_title_text(re.sub(r"[_\-.]+", " ", stem), max_length=120)
    if not candidate:
        return ""
    if not re.search(r"[A-Za-z\u00C0-\u017F]{3,}", candidate):
        return ""
    return candidate


def _performer_list_title(performers_raw) -> str:
    """Title built from the performer list when nothing else identifies the video.

    Catalog-quality names ("Dom King", "Alfonso Osnaya") still beat a
    channel ad caption; tried only when the filename has no real words
    either. One name stays as-is, two join with "&", three or more use
    "A, B & C".
    """
    names: list[str] = []
    seen: set[str] = set()
    for name in _text_list(performers_raw):
        key = name.casefold()
        if key not in seen:
            seen.add(key)
            names.append(name)
    if not names:
        return ""
    if len(names) == 1:
        joined = names[0]
    elif len(names) == 2:
        joined = f"{names[0]} & {names[1]}"
    else:
        joined = ", ".join(names[:-1]) + f" & {names[-1]}"
    return clean_title_text(joined, max_length=120)


def _load_repeated_captions(conn, threshold: int) -> set:
    """(channel, caption) pairs repeated often enough to be channel ads."""
    rows = conn.execute(
        "SELECT COALESCE(channel_name, ''), source_text FROM videos "
        "WHERE provider='telegram' AND source_text <> '' "
        "GROUP BY COALESCE(channel_name, ''), source_text HAVING COUNT(*) >= %s",
        (threshold,),
    ).fetchall()
    return {(str(row[0]), str(row[1])) for row in rows}


def _load_generic_titles(conn, threshold: int) -> set:
    """Cleaned titles shared by many videos across the whole library.

    A caption syndicated as a channel ad is caught per-channel by
    `_load_repeated_captions`, but a promo can also be stored as the title
    of posts whose own captions are unique (the sync picked the promo line
    from elsewhere). Only the exact-same title repeating across unrelated
    videos marks it as generic; real scene titles do not repeat like that.
    """
    rows = conn.execute(
        "SELECT title FROM videos WHERE provider='telegram' "
        "GROUP BY title HAVING COUNT(*) >= %s",
        (threshold,),
    ).fetchall()
    generic = set()
    for row in rows:
        cleaned = clean_title_text(str(row[0] or ""), max_length=120)
        if cleaned:
            generic.add(cleaned)
    return generic


def _caption_line_titles(source_text: str) -> set:
    """Cleaned single-line fragments of a caption."""
    titles = set()
    for line in (source_text or "").splitlines():
        cleaned = clean_title_text(line, max_length=120)
        if cleaned:
            titles.add(cleaned)
    whole = clean_title_text(source_text, max_length=120)
    if whole:
        titles.add(whole)
    return titles


def _display_title(title: str, performers: list[str], slug: str) -> str:
    try:
        from sync.display_titles import clean_display_title
        return clean_display_title(title, performers=performers,
                                   provider="telegram", slug=slug) or title
    except Exception:
        logger.debug("Ignored exception in _display_title", exc_info=True)
        return title


def _fetch_title_batch(conn, cursor_seen: str, cursor_id: str, size: int) -> tuple[list, bool]:
    """Return (rows for this batch, whether more rows follow) using a keyset cursor.

    The keyset walks (first_seen, id): unlike the video id, first_seen grows
    monotonically, so rows inserted behind the previous cursor (a channel
    whose id sorts early) are still picked up on the next pass.
    """
    guard_title = live_guard_sql("title", row="v")
    rows = conn.execute(f"""
        SELECT v.id, v.title, v.slug, v.source_text, v.source_filename, v.performers,
               v.categories, v.tags, v.scene_match_source, o.fields,
               COALESCE(v.channel_name, ''), v.first_seen,
               {guard_title}
        FROM videos v
        LEFT JOIN video_metadata_overrides o ON o.video_id=v.id
        WHERE v.provider='telegram'
          AND (COALESCE(v.first_seen, TIMESTAMPTZ '-infinity'), v.id) > (%s::timestamptz, %s)
        ORDER BY COALESCE(v.first_seen, TIMESTAMPTZ '-infinity'), v.id
        LIMIT %s
    """, (cursor_seen, cursor_id, size + 1)).fetchall()
    return rows[:size], len(rows) > size


def _clean_title_row(conn, row, map_category, ad_captions, generic_titles) -> tuple:
    """Clean one video's title, categories and tags; return (title changed, tags added,
    categories added)."""
    (video_id, raw_title, slug, source_text, source_filename, performers_raw,
     categories_raw, tags_raw, scene_source, overrides_raw, channel_name, _first_seen,
     title_guarded) = row
    video_id = str(video_id)
    overrides = _json_object(overrides_raw)
    source_text = str(source_text or "")
    channel_name = str(channel_name or "")
    hashtags = extract_title_hashtags(
        source_text + "\n" + str(raw_title or "") + "\n" + str(source_filename or "")
    )

    cleaned_title = clean_title_text(raw_title, max_length=120)
    if not cleaned_title:
        cleaned_title = _fallback_title(str(source_filename or ""), video_id, channel_name)
    is_catalog_title = (
        bool(str(scene_source or "").strip())
        and any(source in str(scene_source).casefold() for source in _CATALOG_SOURCES)
    )
    # §10.2: an enrichment-approved title is operator-owned just like an override.
    can_change_title = (
        "title" not in overrides and not is_catalog_title and not bool(title_guarded)
    )
    # A caption repeated across many posts of one channel is an ad, and a
    # title that merely repeats one of its lines carries no information about
    # THIS video. The same holds for a title that repeats across unrelated
    # videos library-wide (channel promo stored as title on unique-caption
    # posts). Fall back to the filename when it has real words to offer,
    # then to the performer list (a machine filename still loses to real
    # names); a video with neither takes the channel name plus media index
    # rather than keeping the ad caption.
    if (
        can_change_title
        and (
            ((channel_name, source_text) in ad_captions
             and cleaned_title in _caption_line_titles(source_text))
            or cleaned_title in generic_titles
        )
    ):
        filename_title = _meaningful_filename_title(str(source_filename or ""))
        if filename_title and filename_title != cleaned_title:
            cleaned_title = filename_title
        else:
            performer_title = _performer_list_title(performers_raw)
            if performer_title and performer_title != cleaned_title:
                cleaned_title = performer_title
            else:
                cleaned_title = _channel_number_title(channel_name, video_id)
    title_changed = can_change_title and cleaned_title != str(raw_title or "")

    mapped = {value for value in (map_category("#" + name) for name in hashtags) if value}
    categories, category_count = _merge_values(categories_raw, sorted(mapped))
    tags = _text_list(tags_raw)
    if "tags" in overrides:
        new_tags, tag_count = tags, 0
    else:
        new_tags, tag_count = _merge_values(tags, ["#" + name for name in hashtags])

    if title_changed or categories != _text_list(categories_raw) or new_tags != tags:
        with conn:
            conn.execute(
                "UPDATE videos SET title=%s,categories=%s::jsonb,tags=%s::jsonb WHERE id=%s",
                (cleaned_title if can_change_title else raw_title,
                 json.dumps(categories, ensure_ascii=False),
                 json.dumps(new_tags, ensure_ascii=False), video_id),
            )
            for category in mapped:
                conn.execute(
                    "INSERT INTO video_categories(video_id,category) VALUES (%s,%s) "
                    "ON CONFLICT DO NOTHING", (video_id, category),
                )

    return title_changed, tag_count, category_count


def cleanup_telegram_titles(conn: db.Connection, media_dir: Path, *,
                            batch_size: int = TASK_BATCH_SIZE, status_path: Path = STATUS_PATH,
                            stop_requested=lambda: False, logger=None) -> dict:
    """Clean one bounded batch and persist a keyset cursor for the next sync."""
    state = _read_state(status_path)
    try:
        from sync.category_mapping import map_category

        if int(state.get("version") or 0) != TASK_VERSION:
            state = {
                "task_id": TASK_ID, "version": TASK_VERSION,
                "cursor_seen": _EPOCH, "cursor_id": "",
                "processed": 0, "total": None, "titles_changed": 0,
                "tags_added": 0, "categories_added": 0,
                "status": "pending", "last_result": None,
            }
        if state.get("status") == "complete":
            # Stay warm: rows first seen after the last pass (new posts)
            # restart the walk from the cursor instead of waiting for a
            # version bump.
            fresh = conn.execute(
                "SELECT 1 FROM videos WHERE provider='telegram' "
                "AND (COALESCE(first_seen, TIMESTAMPTZ '-infinity'), id) "
                "> (%s::timestamptz, %s) LIMIT 1",
                (_iso(state.get("cursor_seen") or _EPOCH), str(state.get("cursor_id") or "")),
            ).fetchone()
            if fresh is None:
                return state
            state["status"] = "pending"
            state["last_result"] = "new_rows"
            state["processed"] = 0

        started_at = _now()
        state.update({"task_id": TASK_ID, "version": TASK_VERSION,
                      "status": "running", "last_run_at": started_at,
                      "updated_at": started_at, "last_error": ""})
        _write_state(status_path, state)

        if state.get("total") is None:
            state["total"] = int(conn.execute(
                "SELECT count(*) FROM videos WHERE provider='telegram'"
            ).fetchone()[0])

        cursor_seen = _iso(state.get("cursor_seen") or _EPOCH)
        cursor_id = str(state.get("cursor_id") or "")
        size = max(1, min(int(batch_size), TASK_BATCH_SIZE))
        ad_captions = _load_repeated_captions(conn, AD_CAPTION_REPEAT_THRESHOLD)
        generic_titles = _load_generic_titles(conn, GENERIC_TITLE_REPEAT_THRESHOLD)
        batch, has_more = _fetch_title_batch(conn, cursor_seen, cursor_id, size)
        local_titles = local_tags = local_categories = 0
        processed = 0
        completed_cursor = cursor_id
        completed_seen = cursor_seen
        base_processed = int(state.get("processed") or 0)
        base_titles = int(state.get("titles_changed") or 0)
        base_tags = int(state.get("tags_added") or 0)
        base_categories = int(state.get("categories_added") or 0)
        interrupted = False

        for row in batch:
            if stop_requested():
                interrupted = True
                break
            title_changed, tag_count, category_count = _clean_title_row(
                conn, row, map_category, ad_captions, generic_titles,
            )
            local_titles += int(title_changed)
            local_tags += tag_count
            local_categories += category_count
            processed += 1
            completed_cursor = str(row[0])
            completed_seen = _iso(row[11])
            state.update({
                "cursor_seen": completed_seen,
                "cursor_id": completed_cursor,
                "cursor": completed_cursor,
                "processed": base_processed + processed,
                "titles_changed": base_titles + local_titles,
                "tags_added": base_tags + local_tags,
                "categories_added": base_categories + local_categories,
                "updated_at": _now(),
            })
            _write_state(status_path, state)

        state["cursor"] = completed_cursor
        state["cursor_seen"] = completed_seen if processed else cursor_seen
        state["cursor_id"] = completed_cursor if processed else cursor_id
        done = (not has_more or processed < len(batch)) and not interrupted
        state["status"] = "complete" if done else "pending"
        state["last_result"] = "done" if done else "processing"
        state["completed_at"] = _now() if done else state.get("completed_at")
        state["updated_at"] = _now()
        state["last_error"] = ""
        _write_state(status_path, state)
        if logger:
            logger.info(
                "Telegram title cleanup: %s/%s scanned, %s titles, %s tags, %s categories updated.",
                state["processed"], state["total"], local_titles, local_tags, local_categories,
            )
        return state
    except Exception as exc:
        state = _read_state(status_path)
        state.update({"task_id": TASK_ID, "version": TASK_VERSION, "status": "failed",
                      "last_result": "failed", "last_error": type(exc).__name__,
                      "updated_at": _now()})
        _write_state(status_path, state)
        raise
