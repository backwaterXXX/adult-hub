"""Read-only PostgreSQL queries and projections for the Admin catalog."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any
import logging

from common import db
from common.managed_sources import canonical_channel_id
from resolver.admin_catalog_serialization import (
    _local_file_status,
    _resolve_local_artwork_path,
    _row_value,
    _serialize_video,
)
from resolver.admin_catalog_pagination import (
    cursor_condition as _cursor_condition_impl,
    cursor_value_expression as _cursor_value_expression_impl,
    encode_catalog_cursor as _encode_catalog_cursor,
    reverse_sort_clause as _reverse_sort_clause_impl,
    sort_clause as _sort_clause_impl,
    sort_value_expression as _sort_value_expression_impl,
)
from resolver.desktop_streaming import _collect_stream_candidate_ids
from resolver.catalog_search import append_name_search
from resolver.playback_attempts import last_playback_attempt

logger = logging.getLogger(__name__)

# Original common.db.connect, so test patches of ``db.connect`` keep working
# while production borrows pooled sessions for per-request catalog reads.
_DEFAULT_DB_CONNECT = db.connect


def _catalog_connect(db_url: str | None):
    """Open a catalog session through the shared pool when one is available."""
    if db.connect is not _DEFAULT_DB_CONNECT or not hasattr(db, "pooled_connect"):
        return db.connect(db_url)
    return db.pooled_connect(db_url)


_MISSING_FIELDS = {"title", "performers", "studio", "plot", "thumbnail"}
_VIDEO_OPTIONAL_COLUMNS = {
    "provider", "title", "duration", "file_size_bytes", "thumbnail", "performers", "categories",
    "tags", "playable", "studio", "channel_name", "plot", "date_released", "first_seen", "last_seen",
    "scene_match_source", "scene_match_external_id", "scene_match_url",
}


class CatalogUnavailable(Exception):
    """The database or required catalog table cannot serve this request."""


def _is_artwork_missing(root: Path, raw_path: Any) -> bool:
    """Return True if a registered poster file is missing."""
    if (not isinstance(raw_path, str) or not raw_path or raw_path in {".", ".."}
            or "/" in raw_path or "\\" in raw_path
            or any(ord(char) < 32 for char in raw_path)
            or not raw_path.lower().endswith(".jpg")):
        return False
    try:
        artwork_info = (root / f"{Path(raw_path).stem}.jpg").lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISLNK(artwork_info.st_mode) or not stat.S_ISREG(artwork_info.st_mode)


def _missing_local_artwork_ids(conn, media_root: str | os.PathLike[str],
                               video_ids: list[str] | None = None) -> list[str] | None:
    """Return videos whose registered artwork file is missing.

    ``video_ids`` bounds the filesystem work to the rows that already matched
    the other filters, so a narrow search does not stat the whole library.
    """
    try:
        root = Path(media_root).resolve()
        if not stat.S_ISDIR(root.stat().st_mode):
            return None
        with os.scandir(root):
            pass
        if video_ids is not None:
            if not video_ids:
                return []
            rows = conn.execute(
                "SELECT video_id,file_path FROM synced_files WHERE video_id = ANY(%s)",
                (list(video_ids),),
            ).fetchall()
        else:
            rows = conn.execute("SELECT video_id,file_path FROM synced_files").fetchall()
    except (OSError, TypeError, ValueError):
        return None

    missing = {str(row[0]) for row in rows if _is_artwork_missing(root, row[1])}
    return sorted(missing)


def _missing_clause(field: str, columns: set[str]) -> str:
    if field not in columns:
        return "TRUE"
    if field in {"performers", "tags"}:
        return f"(v.{field} IS NULL OR v.{field} = '[]'::jsonb)"
    return f"NULLIF(BTRIM(COALESCE(v.{field}::text, '')), '') IS NULL"


def _effective_text(field: str, columns: set[str], has_overrides: bool) -> str:
    source = f"v.{field}" if field in columns else "NULL"
    if has_overrides and field in {"title", "plot"}:
        return f"CASE WHEN COALESCE(mo.fields, '{{}}'::jsonb) ? '{field}' THEN mo.fields->>'{field}' ELSE {source}::text END"
    return f"{source}::text"


def _effective_value(field: str, columns: set[str], has_overrides: bool) -> str:
    source = f"v.{field}" if field in columns else "NULL"
    if not has_overrides:
        return source
    if field in {"performers", "tags"}:
        return f"CASE WHEN COALESCE(mo.fields, '{{}}'::jsonb) ? '{field}' THEN mo.fields->'{field}' ELSE {source} END"
    if field in {"title", "plot", "studio", "date_released"}:
        return f"CASE WHEN COALESCE(mo.fields, '{{}}'::jsonb) ? '{field}' THEN mo.fields->>'{field}' ELSE {source}::text END"
    return source


def _missing_effective_clause(field: str, columns: set[str], has_overrides: bool) -> str:
    if field in {"title", "plot", "studio", "date_released"}:
        return f"NULLIF(BTRIM(COALESCE({_effective_value(field, columns, has_overrides)}::text, '')), '') IS NULL"
    if field in {"performers", "tags"}:
        expr = _effective_value(field, columns, has_overrides)
        return f"({_effective_value(field, columns, has_overrides)} IS NULL OR {expr} = '[]'::jsonb)"
    return _missing_clause(field, columns)


def _availability_clauses(columns: set[str], has_dead_streams: bool) -> dict[str, str]:
    dead = "d.video_id IS NOT NULL" if has_dead_streams else "FALSE"
    playable = "v.playable" if "playable" in columns else "NULL"
    return {
        "available": f"({playable} = 1 AND NOT ({dead}))",
        "unavailable": f"({playable} = 0 OR ({dead}))",
        "unknown": f"({playable} IS NULL AND NOT ({dead}))",
    }


def _tables_and_columns(conn) -> tuple[set[str], set[str]]:
    try:
        tables = set(db.table_names(conn))
        if "videos" not in tables:
            raise CatalogUnavailable("The catalog table is unavailable.")
        columns = set(db.table_columns(conn, "videos"))
        if "id" not in columns:
            raise CatalogUnavailable("The catalog table is unavailable.")
        return tables, columns
    except CatalogUnavailable:
        raise
    except Exception as exc:
        raise CatalogUnavailable from exc


def _select_video_fields(columns: set[str], has_overrides: bool = False) -> str:
    expressions = ["v.id"]
    for col in sorted(_VIDEO_OPTIONAL_COLUMNS):
        if col in {"title", "plot", "studio", "date_released", "performers", "tags"}:
            expressions.append(f"{_effective_value(col, columns, has_overrides)} AS {col}")
        else:
            expressions.append(f"v.{col}" if col in columns else f"NULL AS {col}")
    expressions.extend([
        ("v.title" if "title" in columns else "NULL") + " AS source_title",
        ("v.plot" if "plot" in columns else "NULL") + " AS source_plot",
        ("v.studio" if "studio" in columns else "NULL") + " AS source_studio",
        ("v.performers" if "performers" in columns else "NULL") + " AS source_performers",
        ("v.tags" if "tags" in columns else "NULL") + " AS source_tags",
        ("v.date_released" if "date_released" in columns else "NULL") + " AS source_date_released",
        "COALESCE(mo.fields, '{}'::jsonb) AS metadata_overrides" if has_overrides else "'{}'::jsonb AS metadata_overrides",
        "COALESCE(mo.revision, 0) AS metadata_revision" if has_overrides else "0 AS metadata_revision",
    ])
    return ", ".join(expressions)


def _sort_clause(sort: str, columns: set[str], has_overrides: bool = False) -> str:
    return _sort_clause_impl(sort, columns, has_overrides, effective_text_fn=_effective_text)


def _sort_value_expression(sort: str, columns: set[str], has_overrides: bool) -> str:
    return _sort_value_expression_impl(
        sort, columns, has_overrides, effective_text_fn=_effective_text,
    )


def _cursor_value_expression(sort: str, columns: set[str], has_overrides: bool) -> str:
    return _cursor_value_expression_impl(
        sort, columns, has_overrides, effective_text_fn=_effective_text,
    )


def _cursor_condition(sort: str, columns: set[str], has_overrides: bool,
                      cursor: dict[str, Any], direction: str) -> tuple[str, list[Any]]:
    return _cursor_condition_impl(
        sort, columns, has_overrides, cursor, direction,
        effective_text_fn=_effective_text,
    )


def _reverse_sort_clause(sort: str, columns: set[str], has_overrides: bool) -> str:
    return _reverse_sort_clause_impl(
        sort, columns, has_overrides, effective_text_fn=_effective_text,
    )


def _run_catalog_query(
    db_url: str | None,
    query: dict[str, Any],
    media_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    try:
        conn = _catalog_connect(db_url)
    except Exception as exc:
        raise CatalogUnavailable from exc
    conn.row_factory = db.Record
    try:
        return _query_catalog_page(conn, query, media_root)
    except CatalogUnavailable:
        raise
    except Exception as exc:
        raise CatalogUnavailable from exc
    finally:
        conn.close()


def _query_catalog_page(conn, query: dict[str, Any], media_root) -> dict[str, Any]:
    tables, columns = _tables_and_columns(conn)
    has_files = "synced_files" in tables
    has_dead = "dead_streams" in tables
    has_overrides = "video_metadata_overrides" in tables
    missing_local_artwork = None
    conditions: list[str] = []
    params: list[Any] = []
    local_artwork_requested = (
        "thumbnail" in query["missing"] and has_files and media_root is not None
    )
    _add_search_condition(conditions, params, query["q"], columns, has_overrides, conn, tables)
    _add_filter_conditions(
        conditions, params, query, columns, has_overrides, has_dead, None,
        skip_missing={"thumbnail"} if local_artwork_requested else (),
    )
    _add_channel_condition(conn, conditions, params, query, tables)
    if local_artwork_requested:
        join_dead = " LEFT JOIN dead_streams d ON d.video_id = v.id" if has_dead else ""
        join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""
        base_where = " WHERE " + " AND ".join(conditions) if conditions else ""
        candidate_ids = [
            str(row[0]) for row in conn.execute(
                f"SELECT v.id FROM videos v{join_overrides}{join_dead}{base_where}", params,
            ).fetchall()
        ]
        missing_local_artwork = _missing_local_artwork_ids(conn, media_root, candidate_ids)
    _add_missing_conditions(
        conditions, params, [field for field in query["missing"] if field == "thumbnail"],
        columns, has_overrides, missing_local_artwork,
    )

    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    join_dead = " LEFT JOIN dead_streams d ON d.video_id = v.id" if has_dead else ""
    join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""
    cursor_data = query.get("cursor_data")
    cursor_direction = query.get("cursor_direction", "after")
    total_exact = bool(query.get("total_exact", True))
    total = None
    if total_exact:
        count_row = conn.execute(
            f"SELECT count(*) AS total FROM videos v{join_overrides}{join_dead}{where}", params
        ).fetchone()
        total = int(count_row["total"] if hasattr(count_row, "keys") else count_row[0])

    row_conditions = list(conditions)
    row_params = list(params)
    if cursor_data is not None:
        cursor_filter, cursor_params = _cursor_condition(
            query["sort"], columns, has_overrides, cursor_data, cursor_direction,
        )
        row_conditions.append(cursor_filter)
        row_params.extend(cursor_params)
    row_where = " WHERE " + " AND ".join(row_conditions) if row_conditions else ""
    cursor_mode = cursor_data is not None or not total_exact
    projection = _row_projection(columns, query, has_files, has_dead, has_overrides, cursor_mode)
    order = _page_order(query, columns, has_overrides, cursor_data, cursor_direction)
    rows = conn.execute(
        f"SELECT {projection} FROM videos v{join_overrides}{join_dead}{_file_join(has_files)}{row_where} "
        f"ORDER BY {order} LIMIT %s OFFSET %s",
        [*row_params, query["limit"] + (1 if cursor_mode else 0),
         0 if cursor_data is not None else query["offset"]],
    ).fetchall()
    rows, has_more, has_previous = _page_window(
        rows, query, cursor_mode, cursor_data, cursor_direction, total,
    )
    parked_ids = _parked_artwork_ids(conn)
    items = [
        _serialize_video(row, detail=False, artwork_parked=_row_value(row, "id") in parked_ids)
        for row in rows
    ]
    next_cursor = _encode_catalog_cursor(query["sort"], rows[-1]) if cursor_mode and has_more and rows else None
    previous_cursor = _encode_catalog_cursor(query["sort"], rows[0]) if cursor_mode and has_previous and rows else None
    return {
        "ok": True,
        "items": items,
        "page": {
            "limit": query["limit"], "offset": query["offset"],
            "total": total, "total_exact": total_exact, "has_more": has_more,
            "has_previous": has_previous, "next_cursor": next_cursor,
            "previous_cursor": previous_cursor,
        },
    }


def _page_window(rows: list, query: dict[str, Any], cursor_mode: bool, cursor_data,
                 cursor_direction: str, total) -> tuple[list, bool, bool]:
    """Trim the over-fetched row and return (rows, has_more, has_previous)."""
    limit = query["limit"]
    if not cursor_mode:
        return rows, query["offset"] + len(rows) < total, False
    has_extra = len(rows) > limit
    rows = rows[:limit]
    if cursor_data is not None and cursor_direction == "before":
        rows.reverse()
        return rows, bool(rows), has_extra
    has_previous = bool(rows) and (cursor_data is not None or query["offset"] > 0)
    return rows, has_extra, has_previous


def _page_order(query: dict[str, Any], columns: set[str], has_overrides: bool,
                cursor_data, cursor_direction: str) -> str:
    if cursor_data is not None and cursor_direction == "before":
        return _reverse_sort_clause(query["sort"], columns, has_overrides)
    return _sort_clause(query["sort"], columns, has_overrides)


def _file_join(has_files: bool) -> str:
    return (
        " LEFT JOIN LATERAL (SELECT count(*) AS file_count, "
        "array_agg(DISTINCT category ORDER BY category) FILTER (WHERE category IS NOT NULL) AS file_categories "
        "FROM synced_files WHERE video_id = v.id) sf ON TRUE"
        if has_files else ""
    )


def _row_projection(columns: set[str], query: dict[str, Any], has_files: bool, has_dead: bool,
                    has_overrides: bool, cursor_mode: bool) -> str:
    fields = _select_video_fields(columns, has_overrides)
    if cursor_mode:
        fields += ", " + _cursor_value_expression(query["sort"], columns, has_overrides) + " AS __sort_value"
    file_fields = (", COALESCE(sf.file_count, 0) AS file_count, sf.file_categories AS file_categories"
                   if has_files else ", 0 AS file_count, NULL AS file_categories")
    has_local = "(COALESCE(sf.file_count, 0) > 0) AS has_local_files" if has_files else "FALSE AS has_local_files"
    dead_field = "(d.video_id IS NOT NULL) AS dead_stream" if has_dead else "FALSE AS dead_stream"
    unavailable_fields = (", d.reason AS unavailable_reason, d.detected_at AS unavailable_detected_at"
                          if has_dead else ", NULL AS unavailable_reason, NULL AS unavailable_detected_at")
    return f"{fields}{file_fields}, {has_local}, {dead_field}{unavailable_fields}"


def _add_filter_conditions(conditions: list[str], params: list[Any], query: dict[str, Any],
                           columns: set[str], has_overrides: bool, has_dead: bool,
                           missing_local_artwork, *, skip_missing=()) -> None:
    _add_text_condition(conditions, params, "studio", query["studio"], columns, has_overrides)
    _add_text_condition(conditions, params, "performers", query["performer"], columns, has_overrides)
    _add_tag_condition(conditions, params, query["tag"], columns, has_overrides)
    _add_availability_condition(conditions, query["availability"], columns, has_dead)
    _add_missing_conditions(conditions, params, query["missing"], columns, has_overrides,
                            missing_local_artwork, skip_missing=skip_missing)
    _add_duration_conditions(conditions, params, query, columns)


def _parked_artwork_ids(conn) -> set[str]:
    """Return videos whose artwork extraction already exhausted its retry budget."""
    from common.artwork_parking import parked_artwork_ids

    return parked_artwork_ids(conn)


def _add_duration_conditions(conditions: list[str], params: list[Any], query: dict[str, Any],
                             columns: set[str]) -> None:
    """Bound the stored duration in seconds; a video with no duration never matches a bound."""
    minimum = query.get("min_duration")
    maximum = query.get("max_duration")
    if minimum is None and maximum is None:
        return
    if "duration" not in columns:
        conditions.append("FALSE")
        return
    if minimum is not None:
        conditions.append("v.duration >= %s")
        params.append(minimum)
    if maximum is not None:
        conditions.append("v.duration <= %s")
        params.append(maximum)


def _add_search_condition(conditions: list[str], params: list[Any], q, columns: set[str],
                          has_overrides: bool, conn, tables) -> None:
    if not q:
        return
    pattern = f"%{q}%"
    clauses: list[str] = []
    if "id" in columns:
        clauses.append("COALESCE(v.id, '') ILIKE %s")
        params.append(pattern)
    if "title" in columns:
        if has_overrides:
            # Split the override case so the base-title branch remains a plain
            # trigram-indexable predicate; the effective value is preserved.
            clauses.append(
                "(((mo.fields IS NULL OR NOT (mo.fields ? 'title')) "
                "AND COALESCE(v.title::text, '') ILIKE %s) "
                "OR ((mo.fields ? 'title') AND COALESCE(mo.fields->>'title', '') ILIKE %s))"
            )
            params.extend([pattern, pattern])
        else:
            clauses.append("COALESCE(v.title::text, '') ILIKE %s")
            params.append(pattern)
    for name in ("performers", "studio", "plot", "tags"):
        if name in columns:
            clauses.append(f"COALESCE({_effective_value(name, columns, has_overrides)}::text, '') ILIKE %s")
            params.append(pattern)
    append_name_search(clauses, params, q, tables, columns, has_overrides, conn)
    if clauses:
        conditions.append("(" + " OR ".join(clauses) + ")")


def _escape_channel_like_pattern(cid: str) -> str:
    escaped = cid.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"telegram:{escaped}:%"


def _add_channel_condition(conn, conditions: list[str], params: list[Any], query: dict[str, Any],
                           tables: set[str]) -> None:
    raw_channels = query.get("channel_ids") or ([query["channel_id"]] if query.get("channel_id") else [])
    has_access = "telegram_channel_access" in tables
    from resolver.client_catalog import _extract_disabled_channel_ids

    disabled = {canonical_channel_id(channel).lstrip("@").casefold()
                for channel in _extract_disabled_channel_ids()}
    if has_access:
        disabled.update(str(row[0]).lstrip("@").casefold() for row in conn.execute(
            "SELECT channel_id FROM telegram_channel_access WHERE status IN ('hidden','withdrawn')"
        ).fetchall())
    blocked_ids = sorted(disabled)
    primary = "regexp_replace(lower(split_part(v.id, ':', 2)), '^(-100|-|@)', '')"
    alternate = "regexp_replace(lower(btrim(vs.channel_id)), '^(-100|-|@)', '')"
    has_backups = "video_sources" in tables
    access_join = f""" JOIN telegram_channel_access access
        ON regexp_replace(lower(access.channel_id), '^(-100|-|@)', '') = {alternate}
        AND access.status = 'accessible'""" if has_access else ""
    backup_query = f"""SELECT 1 FROM video_sources vs{access_join}
        WHERE vs.video_id = v.id AND vs.source_id <> v.id AND vs.provider = 'telegram'
            AND vs.is_active = 1"""
    if raw_channels:
        channel_ids = [
            channel for channel in list(dict.fromkeys(raw_channels))[:50]
            if canonical_channel_id(channel).lstrip("@").casefold() not in disabled
        ]
        if not channel_ids:
            conditions.append("FALSE")
            return
        condition = "v.id LIKE ANY(%s)"
        params.append([_escape_channel_like_pattern(cid) for cid in channel_ids])
        if blocked_ids and has_backups:
            condition = (f"({condition} OR ({primary} = ANY(%s) "
                         f"AND EXISTS ({backup_query} AND {alternate} = ANY(%s))))")
            params.extend((blocked_ids, sorted({canonical_channel_id(cid).lstrip("@").casefold()
                                               for cid in channel_ids})))
        conditions.append(condition)
        return
    if not disabled:
        return
    condition = f"(split_part(v.id, ':', 1) <> 'telegram' OR NOT ({primary} = ANY(%s))"
    params.append(blocked_ids)
    if has_backups:
        condition += f" OR EXISTS ({backup_query} AND NOT ({alternate} = ANY(%s)))"
        params.append(blocked_ids)
    conditions.append(condition + ")")


def _add_text_condition(conditions: list[str], params: list[Any], field: str, value,
                        columns: set[str], has_overrides: bool) -> None:
    """Case-insensitive substring match on one effective text column."""
    if not value:
        return
    if field not in columns:
        conditions.append("FALSE")
    else:
        conditions.append(f"COALESCE({_effective_value(field, columns, has_overrides)}::text, '') ILIKE %s")
        params.append(f"%{value}%")


def _add_tag_condition(conditions: list[str], params: list[Any], tag, columns: set[str],
                       has_overrides: bool) -> None:
    if not tag:
        return
    if "tags" not in columns:
        conditions.append("FALSE")
        return
    tag_values = _effective_value("tags", columns, has_overrides)
    conditions.append(f"EXISTS (SELECT 1 FROM jsonb_array_elements_text(CASE "
                      f"WHEN jsonb_typeof({tag_values}) = 'array' THEN {tag_values} ELSE '[]'::jsonb END) t(value) "
                      "WHERE t.value ILIKE %s)")
    params.append(f"%{tag}%")


def _add_availability_condition(conditions: list[str], availability: str, columns: set[str],
                                has_dead: bool) -> None:
    if availability != "all":
        condition = _availability_clauses(columns, has_dead).get(availability)
        if condition:
            conditions.append(condition)


def _add_missing_conditions(conditions: list[str], params: list[Any], missing, columns: set[str],
                            has_overrides: bool, missing_local_artwork, *, skip_missing=()) -> None:
    for field in missing:
        if field in skip_missing:
            continue
        if field == "thumbnail" and missing_local_artwork is not None:
            conditions.append(
                f"({_missing_effective_clause(field, columns, has_overrides)} OR v.id = ANY(%s))"
            )
            params.append(missing_local_artwork)
        else:
            conditions.append(_missing_effective_clause(field, columns, has_overrides))


def _get_video(db_url: str | None, video_id: str, media_root: str | os.PathLike[str] = "/media/adult") -> dict[str, Any] | None:
    try:
        conn = _catalog_connect(db_url)
    except Exception as exc:
        raise CatalogUnavailable from exc
    conn.row_factory = db.Record
    try:
        tables, columns = _tables_and_columns(conn)
        has_files = "synced_files" in tables
        has_overrides = "video_metadata_overrides" in tables
        fields = _select_video_fields(columns, has_overrides)
        file_join = (
            " LEFT JOIN LATERAL (SELECT count(*) AS file_count, "
            "array_agg(DISTINCT category ORDER BY category) FILTER (WHERE category IS NOT NULL) AS file_categories "
            "FROM synced_files WHERE video_id = v.id) sf ON TRUE"
            if has_files else ""
        )
        file_fields = (", COALESCE(sf.file_count, 0) AS file_count, sf.file_categories AS file_categories, "
                       "(COALESCE(sf.file_count, 0) > 0) AS has_local_files" if has_files
                       else ", 0 AS file_count, NULL AS file_categories, FALSE AS has_local_files")
        join_dead = " LEFT JOIN dead_streams d ON d.video_id = v.id" if "dead_streams" in tables else ""
        join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""
        dead_field = "(d.video_id IS NOT NULL) AS dead_stream" if "dead_streams" in tables else "FALSE AS dead_stream"
        unavailable_fields = (", d.reason AS unavailable_reason, d.detected_at AS unavailable_detected_at"
                              if "dead_streams" in tables else ", NULL AS unavailable_reason, NULL AS unavailable_detected_at")
        row = conn.execute(
            f"SELECT {fields}{file_fields}, {dead_field}{unavailable_fields} FROM videos v{join_overrides}{file_join}{join_dead} WHERE v.id = %s",
            (video_id,),
        ).fetchone()
        if row is None:
            return None
        registered_files = []
        if has_files:
            registered_files = [entry["file_path"] if hasattr(entry, "keys") else entry[0]
                                for entry in conn.execute(
                                    "SELECT file_path FROM synced_files WHERE video_id = %s ORDER BY file_path",
                                    (video_id,),
                                ).fetchall()]
        local_files = _local_file_status(registered_files, media_root)
        video = _serialize_video(row, detail=True, local_files=local_files,
                                 artwork_parked=video_id in _parked_artwork_ids(conn))
        fingerprints = {"oshash": None, "phash": None}
        if "video_fingerprints" in tables:
            for algorithm, fingerprint in conn.execute(
                "SELECT algorithm, fingerprint FROM video_fingerprints "
                "WHERE video_id=%s AND algorithm IN ('OSHASH','PHASH')", (video_id,)
            ).fetchall():
                key = str(algorithm or "").lower()
                value = str(fingerprint or "").lower()
                if key in fingerprints and re.fullmatch(r"[0-9a-f]{16}", value):
                    fingerprints[key] = value
        video.update(fingerprints)
        if "video_sources" in tables:
            source_rows = conn.execute(
                "SELECT provider, provider_ref, channel_id, priority, is_active "
                "FROM video_sources WHERE video_id = %s ORDER BY is_active DESC, priority, id",
                (video_id,),
            ).fetchall()
            video["sources"] = [{
                "provider": source["provider"],
                "provider_ref": source["provider_ref"],
                "channel_id": source["channel_id"],
                "priority": int(source["priority"] or 0),
                "active": bool(source["is_active"]),
            } for source in source_rows]
        candidates = _collect_stream_candidate_ids(conn, video_id, video_id, tables) if video.get("sources") else []
        video["playback_diagnostics"] = {
            "last_attempt": last_playback_attempt(video_id),
            "fallback_candidates": [source_id for source_id in candidates if source_id != video_id],
        }
        return video
    except CatalogUnavailable:
        raise
    except Exception as exc:
        raise CatalogUnavailable from exc
    finally:
        conn.close()


def _get_video_artwork_path(db_url: str | None, video_id: str, media_root: str | os.PathLike[str] = "/media/adult") -> Path | None:
    """Find the local artwork file Path for video_id if it exists, else None."""
    if not video_id or not isinstance(video_id, str):
        return None
    try:
        conn = _catalog_connect(db_url)
    except Exception:
        logger.debug("Ignored exception in _get_video_artwork_path", exc_info=True)
        return None
    try:
        tables = db.table_names(conn)
        if "synced_files" not in tables:
            return None
        rows = conn.execute(
            "SELECT file_path FROM synced_files WHERE video_id = %s ORDER BY file_path",
            (video_id,),
        ).fetchall()
        file_names = [entry["file_path"] if hasattr(entry, "keys") else entry[0] for entry in rows]
        return _resolve_local_artwork_path(file_names, media_root)
    except Exception:
        logger.debug("Ignored exception in _get_video_artwork_path", exc_info=True)
        return None
    finally:
        conn.close()


def _get_target_artwork_path(db_url: str | None, video_id: str, media_root: str | os.PathLike[str] = "/media/adult") -> Path | None:
    """Find the destination Path where artwork for video_id should be saved."""
    if not video_id or not isinstance(video_id, str):
        return None
    try:
        conn = _catalog_connect(db_url)
    except Exception:
        logger.debug("Ignored exception in _get_target_artwork_path", exc_info=True)
        return None
    try:
        tables = db.table_names(conn)
        if "synced_files" not in tables:
            return None
        rows = conn.execute(
            "SELECT file_path FROM synced_files WHERE video_id = %s ORDER BY file_path",
            (video_id,),
        ).fetchall()
        for row in rows:
            raw_name = row["file_path"] if hasattr(row, "keys") else row[0]
            if isinstance(raw_name, str) and raw_name.lower().endswith(".jpg"):
                stem = raw_name.rsplit(".", 1)[0]
                root = Path(media_root).resolve()
                candidate = (root / f"{stem}.jpg").resolve()
                if candidate.parent == root:
                    return candidate
        return None
    except Exception:
        logger.debug("Ignored exception in _get_target_artwork_path", exc_info=True)
        return None
    finally:
        conn.close()
