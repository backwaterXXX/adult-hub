"""Smallest independently safe PostgreSQL catalog query and DTO boundary for Adult Hub Client API v1.

Provides typed DTOs and read-only PostgreSQL queries for:
- GET /api/v1/catalog/videos (browse and search with filtering and deterministic pagination)
- GET /api/v1/catalog/videos/{video_id} (canonical detail with duplicate alias resolution)
- GET /api/v1/catalog/channels (Telegram source channels catalog with active video counts)
- GET /api/v1/catalog/channels/{channel_id} (channel detail and video counts)

Strictly enforces response allowlisting:
- No filesystem or local disk paths
- No private upstream Telegram URLs or credentials
- No internal admin-only audit or diagnostics data
- Preserves canonical video identity, existing duplicate merge/alias resolution,
  metadata overrides, and source-aware channel membership.
- No database writes, migrations, or user state operations.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Mapping, Sequence
import unicodedata
from urllib.parse import quote

from common.client_auth.service import BoundedValidationError
from common.db import Record
from common.db import table_columns as _db_table_columns
from common.db import table_names as _db_table_names
from common.managed_sources import canonical_channel_id, channel_aliases
from common.performers import is_known_non_performer_label
from resolver.admin_catalog_queries import CatalogUnavailable, _effective_value
from resolver.admin_catalog_serialization import _iso_time, _json_value, _row_value
from resolver.catalog_presentation import resolve_display_title
from resolver.catalog_recommendations import (
    diversify_and_rank,
    extract_video_features,
    score_related_candidate,
    tokenize_text,
)
from resolver.catalog_taxonomy import (  # noqa: F401 - re-exported public API
    query_catalog_categories,
    query_catalog_studios,
    query_catalog_tags,
)
from resolver.catalog_cache import (
    catalog_result_cache_get as _catalog_result_cache_get,
    catalog_result_cache_key as _catalog_result_cache_key,
    catalog_result_cache_put as _catalog_result_cache_put,
    catalog_total as _catalog_total,
    clear_query_caches,
)
from resolver.catalog_user_state import (
    _lookup_progress_map, _lookup_user_states, hidden_video_condition, lookup_hidden_ids, user_video_targets,
    unwatched_video_condition, watched_video_condition,
)
from resolver.catalog_search import name_search_arms
from common import performer_photos as performer_photo_files

# The catalog schema is fixed for the life of a deployment, but every read
# previously asked pg_catalog and information_schema for it again (two queries,
# ~3.5 ms). Snapshot it per database for a short TTL; callers that change the
# schema clear this cache through ``clear_catalog_count_cache``.
_SCHEMA_CACHE_TTL_SECONDS = float(os.getenv("CATALOG_SCHEMA_CACHE_TTL_SECONDS", "30"))
_SCHEMA_CACHE_MAX_ENTRIES = 32
_SCHEMA_CACHE: dict[str, tuple[float, set[str], set[str]]] = {}
_SCHEMA_CACHE_LOCK = threading.Lock()


def _cached_schema(conn: Any) -> tuple[set[str], set[str]]:
    """Return the table and ``videos`` column names for this database."""
    database = str(getattr(getattr(conn, "info", None), "dbname", "") or "")
    now = time.monotonic()
    with _SCHEMA_CACHE_LOCK:
        cached = _SCHEMA_CACHE.get(database)
        if cached is not None and now - cached[0] < _SCHEMA_CACHE_TTL_SECONDS:
            return set(cached[1]), set(cached[2])
    tables = set(_db_table_names(conn))
    columns = set(_db_table_columns(conn, "videos"))
    with _SCHEMA_CACHE_LOCK:
        if len(_SCHEMA_CACHE) >= _SCHEMA_CACHE_MAX_ENTRIES:
            _SCHEMA_CACHE.clear()
        _SCHEMA_CACHE[database] = (now, tables, columns)
    return set(tables), set(columns)


def _get_existing_tables(conn: Any) -> set[str]:
    """Return table names in the current schema."""
    return _cached_schema(conn)[0]


def _get_table_columns(conn: Any, table: str) -> set[str]:
    """Return column names for a table in the current schema."""
    if table == "videos":
        return _cached_schema(conn)[1]
    return set(_db_table_columns(conn, table))


def _tables_and_columns(conn: Any) -> tuple[set[str], set[str]]:
    """Return the filtered schema, refusing a catalog without ``videos.id``."""
    tables, columns = _cached_schema(conn)
    if "videos" not in tables or "id" not in columns:
        raise CatalogUnavailable("The catalog table is unavailable.")
    return tables, columns

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data Transfer Objects (DTOs) strictly aligned with OpenAPI v1 specification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PerformerRef:
    """Performer reference inside a VideoItem."""
    id: str
    name: str
    photo_url: str | None = None
    video_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
        }
        if self.photo_url is not None:
            data["photo_url"] = self.photo_url
        if self.video_count is not None:
            data["video_count"] = self.video_count
        return data


@dataclass(frozen=True)
class TaxonomyItem:
    """Taxonomy entry (category, studio, tag) with movie count."""
    name: str
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "count": self.count,
        }


@dataclass(frozen=True)
class PaginatedTaxonomy:
    """Paginated taxonomy response matching TaxonomyListResponse schema."""
    items: list[TaxonomyItem]
    total_count: int
    offset: int = 0
    limit: int = 100
    has_more: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [it.to_dict() for it in self.items],
            "total_count": self.total_count,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
        }


@dataclass(frozen=True)
class PerformerDetail:
    """Performer detail response matching PerformerDetail schema."""
    id: str
    name: str
    disambiguation: str | None = None
    photo_url: str | None = None
    video_count: int = 0
    bio: str | None = None
    nationality: str | None = None
    birth: str | None = None
    aliases: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "disambiguation": self.disambiguation,
            "photo_url": self.photo_url,
            "video_count": self.video_count,
            "bio": self.bio,
            "nationality": self.nationality,
            "birth": self.birth,
            "aliases": list(self.aliases),
        }


@dataclass(frozen=True)
class PaginatedPerformers:
    """Paginated performers response matching PerformerListResponse schema."""
    items: list[PerformerRef]
    total_count: int
    offset: int = 0
    limit: int = 50
    has_more: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [it.to_dict() for it in self.items],
            "total_count": self.total_count,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
        }


@dataclass(frozen=True)
class VideoItem:
    """Canonical video representation for Client API v1 browse and detail."""
    id: str
    title: str
    duration_seconds: int
    release_date: str | None = None
    date_added: str | None = None
    studio: str | None = None
    channel_name: str | None = None
    plot: str | None = None
    categories: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    performers: list[PerformerRef] = field(default_factory=list)
    poster_url: str | None = None
    backdrop_url: str | None = None
    file_size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    bitrate_kbps: int | None = None
    quality: str | None = None
    is_hd: bool | None = None
    user_state: dict[str, Any] | None = None
    reasons: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to allowlisted JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "duration_seconds": self.duration_seconds,
            "release_date": self.release_date,
            "date_added": self.date_added,
            "studio": self.studio,
            "channel_name": self.channel_name,
            "plot": self.plot,
            "categories": list(self.categories),
            "tags": list(self.tags),
            "performers": [p.to_dict() for p in self.performers],
            "poster_url": self.poster_url,
            "backdrop_url": self.backdrop_url,
            "file_size_bytes": self.file_size_bytes,
            "width": self.width,
            "height": self.height,
            "bitrate_kbps": self.bitrate_kbps,
            "quality": self.quality,
            "is_hd": self.is_hd,
        }
        if self.user_state is not None:
            data["user_state"] = self.user_state
        if self.reasons:
            data["reasons"] = list(self.reasons)
        return data


@dataclass(frozen=True)
class PaginatedVideos:
    """Paginated video collection matching VideoListResponse."""
    items: list[VideoItem]
    total_count: int
    offset: int
    limit: int
    has_more: bool
    seed: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "items": [item.to_dict() for item in self.items],
            "total_count": self.total_count,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
        }
        if self.seed is not None:
            payload["seed"] = self.seed
        return payload


@dataclass(frozen=True)
class ChannelItem:
    """Telegram source channel item matching ChannelItem schema."""
    id: str
    title: str
    video_count: int
    description: str | None = None
    icon_url: str | None = None
    is_enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "video_count": self.video_count,
            "is_enabled": self.is_enabled,
        }
        if self.description is not None:
            data["description"] = self.description
        if self.icon_url is not None:
            data["icon_url"] = self.icon_url
        return data


@dataclass(frozen=True)
class PaginatedChannels:
    """Paginated channels response matching PaginatedChannels schema."""
    items: list[ChannelItem]
    total_count: int
    offset: int
    limit: int
    has_more: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "total_count": self.total_count,
            "offset": self.offset,
            "limit": self.limit,
            "has_more": self.has_more,
        }


# ---------------------------------------------------------------------------
# Allowlisted serialization and projection helpers
# ---------------------------------------------------------------------------

_FIXED_PROJECTION_INDICES: dict[str, int] = {
    "id": 0,
    "title": 1,
    "duration": 2,
    "date_released": 3,
    "first_seen": 4,
    "studio": 5,
    "plot": 6,
    "categories": 7,
    "tags": 8,
    "performers": 9,
    "file_size_bytes": 10,
    "width": 11,
    "height": 12,
}


def _row_val(row: Any, key: str, fallback: Any = None) -> Any:
    val = _row_value(row, key, fallback=None)
    if val is not None:
        return val
    if type(row) is tuple and key in _FIXED_PROJECTION_INDICES:
        idx = _FIXED_PROJECTION_INDICES[key]
        if idx < len(row) and row[idx] is not None:
            return row[idx]
    return fallback


def _determine_is_hd(height: int | None, width: int | None) -> bool | None:
    """Determine HD status solely from actual selected dimensions, returning None (unknown) if absent."""
    if height is not None and height > 0:
        return height >= 720
    if width is not None and width > 0:
        return width >= 1280
    return None

# The library offers three quality tiers instead of the "HD only" flag the
# clients used to compute locally from a 300 MiB file size: the average bitrate
# (file size over duration, both recorded by the sync) is the one quality signal
# the catalogue actually has. 2.5 Mbit/s bounds a standard definition upload and
# 10 Mbit/s separates a well encoded 1080p from the high bitrate masters, which
# splits the production catalogue 25 / 61 / 14 percent.
QUALITY_TIERS: tuple[str, ...] = ("low", "medium", "high")
QUALITY_LOW_MAX_KBPS = 2500
QUALITY_HIGH_MIN_KBPS = 10000

_RAW_BITRATE_KBPS_SQL = (
    "CASE WHEN v.duration > 0 AND v.file_size_bytes > 0 "
    "THEN round(v.file_size_bytes * 8.0 / v.duration / 1000)::integer END"
)


def bitrate_kbps_sql(columns: set[str]) -> str:
    """Return the average bitrate expression, preferring the stored column."""
    if "bitrate_kbps" in columns:
        return "v.bitrate_kbps"
    return _RAW_BITRATE_KBPS_SQL


def quality_tier_sql(columns: set[str]) -> str:
    """Return the SQL that maps resolution and bitrate onto the quality tiers.

    The stored ``quality_tier`` column is authoritative when it exists (it is
    what the filter reads); the expression below reproduces it for databases
    that still run an older schema.
    """
    if "quality_tier" in columns:
        return "v.quality_tier"
    bitrate = bitrate_kbps_sql(columns)
    height = "v.height" if "height" in columns else "NULL"
    return (
        f"CASE WHEN {height} >= 2000 OR {bitrate} >= {QUALITY_HIGH_MIN_KBPS} THEN 'high' "
        f"WHEN {height} >= 700 OR {bitrate} >= {QUALITY_LOW_MAX_KBPS} THEN 'medium' "
        f"WHEN {height} IS NOT NULL OR {bitrate} IS NOT NULL THEN 'low' "
        "ELSE NULL END"
    )


def quality_tier_for(bitrate_kbps: int | None) -> str | None:
    """Return the quality tier of one average bitrate, or None when unknown."""
    if bitrate_kbps is None:
        return None
    if bitrate_kbps < QUALITY_LOW_MAX_KBPS:
        return "low"
    if bitrate_kbps < QUALITY_HIGH_MIN_KBPS:
        return "medium"
    return "high"


def normalize_quality_filter(quality: str | Sequence[str] | None) -> list[str]:
    """Validate the quality request parameter into an ordered list of tiers."""
    if quality is None:
        return []
    raw_tokens: list[str] = []
    if isinstance(quality, str):
        raw_tokens = quality.split(",")
    else:
        for entry in quality:
            raw_tokens.extend(str(entry).split(","))
    tiers: list[str] = []
    for token in raw_tokens:
        clean = token.strip().lower()
        if not clean:
            continue
        if clean not in QUALITY_TIERS:
            raise BoundedValidationError(
                "Invalid quality parameter. Must be 'low', 'medium', or 'high'."
            )
        if clean not in tiers:
            tiers.append(clean)
    return tiers


def _append_quality_filter(
    conditions: list[str],
    params: list[Any],
    quality: str | Sequence[str] | None,
    columns: set[str],
) -> None:
    """Restrict the page to the requested quality tiers; unknown bitrate never matches."""
    tiers = normalize_quality_filter(quality)
    if not tiers:
        return
    if "quality_tier" in columns:
        # The generated column holds the label the clients display, so filtering
        # on it can never disagree with what a card says.
        conditions.append(f"v.quality_tier IN ({', '.join(['%s'] * len(tiers))})")
        params.extend(tiers)
        return
    bitrate = bitrate_kbps_sql(columns)
    ranges: list[str] = []
    for tier in tiers:
        if tier == "low":
            ranges.append(f"({bitrate} < %s)")
            params.append(QUALITY_LOW_MAX_KBPS)
        elif tier == "medium":
            ranges.append(f"({bitrate} >= %s AND {bitrate} < %s)")
            params.extend((QUALITY_LOW_MAX_KBPS, QUALITY_HIGH_MIN_KBPS))
        else:
            ranges.append(f"({bitrate} >= %s)")
            params.append(QUALITY_HIGH_MIN_KBPS)
    conditions.append("(" + " OR ".join(ranges) + ")")


def _resolve_vetted_performer(
    catalog: Mapping[str, tuple[str, str] | str],
    raw_id: str,
    raw_name: str,
) -> tuple[str, str] | None:
    """Look up a performer in the vetted catalog map by raw ID, or by name when no ID is given."""
    val = None
    if raw_id and raw_id in catalog:
        val = catalog[raw_id]
    elif (not raw_id) and raw_name and raw_name.lower() in catalog:
        val = catalog[raw_name.lower()]
    if val is None:
        return None
    if isinstance(val, tuple) and len(val) >= 2:
        return str(val[0]), str(val[1])
    if isinstance(val, str):
        return str(val), raw_name or str(val)
    return None


def _vetted_performer_ref(v_id: str, v_name: str, base_artwork_url: str) -> PerformerRef:
    """Build a performer reference whose artwork points at the vetted catalog performer."""
    photo = f"{base_artwork_url}/performer/{quote(v_id, safe='')}"
    return PerformerRef(id=v_id, name=v_name, photo_url=photo)


def _performer_ref_from_mapping(
    item: dict,
    catalog: Mapping[str, tuple[str, str] | str],
    base_artwork_url: str,
) -> PerformerRef | None:
    """Format one performer object ({id, name}) as a reference, or None when it has neither."""
    raw_id = str(item.get("id") or "").strip()
    raw_name = str(item.get("name") or "").strip()
    vetted = _resolve_vetted_performer(catalog, raw_id, raw_name)
    if vetted:
        v_id, v_name = vetted
        return _vetted_performer_ref(v_id, v_name, base_artwork_url)
    if raw_id:
        # Unresolved raw_id: preserve distinct ID
        return PerformerRef(id=raw_id, name=raw_name or raw_id, photo_url=None)
    if raw_name:
        return PerformerRef(id=f"name:{raw_name}", name=raw_name, photo_url=None)
    # If no raw_name and no raw_id, ignore item
    return None


def _performer_ref_from_name(
    item: str,
    catalog: Mapping[str, tuple[str, str] | str],
    base_artwork_url: str,
) -> PerformerRef | None:
    """Format one bare performer name as a reference, or None when the name is blank."""
    clean_name = item.strip()
    if not clean_name:
        return None
    vetted = _resolve_vetted_performer(catalog, "", clean_name)
    if vetted:
        v_id, v_name = vetted
        return _vetted_performer_ref(v_id, v_name, base_artwork_url)
    return PerformerRef(id=f"name:{clean_name}", name=clean_name, photo_url=None)


def _format_performer_refs(
    raw_performers: Any,
    performers_catalog_map: Mapping[str, tuple[str, str] | str] | None = None,
    base_artwork_url: str = "/api/v1/artwork",
) -> list[PerformerRef]:
    """Format performer references, trusting only vetted catalog IDs and public display names.

    Never leaks stored or upstream URLs and only sets artwork for vetted catalog identifiers.
    Unvetted IDs are discarded; unmapped performers fall back to name:<name> with photo_url=None.
    """
    items = _json_value(raw_performers, [])
    if not isinstance(items, list):
        return []

    refs: list[PerformerRef] = []
    catalog = performers_catalog_map or {}

    for item in items:
        if isinstance(item, dict):
            ref = _performer_ref_from_mapping(item, catalog, base_artwork_url)
        elif isinstance(item, str):
            ref = _performer_ref_from_name(item, catalog, base_artwork_url)
        else:
            continue
        if ref is not None:
            refs.append(ref)

    return refs


def serialize_client_video(
    row: Any,
    *,
    performers_catalog_map: Mapping[str, tuple[str, str] | str] | None = None,
    base_artwork_url: str = "/api/v1/artwork",
    user_state: dict[str, Any] | None = None,
) -> VideoItem:
    """Serialize a PostgreSQL row into a strictly allowlisted VideoItem DTO."""
    video_id = str(_row_val(row, "id") or "")
    raw_title = _row_val(row, "title")
    duration = _row_val(row, "duration")
    duration_seconds = int(duration) if duration is not None else 0

    categories = _json_value(_row_val(row, "categories"), [])
    if not isinstance(categories, list):
        categories = []
    categories = [str(c) for c in categories if c]

    tags = _json_value(_row_val(row, "tags"), [])
    if not isinstance(tags, list):
        tags = []
    tags = [str(t) for t in tags if t]

    performers = _format_performer_refs(
        _row_val(row, "performers"),
        performers_catalog_map=performers_catalog_map,
        base_artwork_url=base_artwork_url,
    )

    width = _row_val(row, "width")
    height = _row_val(row, "height")
    width_int = int(width) if width is not None and int(width) > 0 else None
    height_int = int(height) if height is not None and int(height) > 0 else None
    title = resolve_display_title(
        str(raw_title) if raw_title is not None else None,
        source_text=_row_val(row, "source_text"),
        source_filename=_row_val(row, "source_filename"),
        duration_seconds=duration_seconds,
        height=height_int,
        width=width_int,
    )
    file_size = _row_val(row, "file_size_bytes")
    file_size_bytes = int(file_size) if file_size is not None and file_size >= 0 else None

    bitrate = _row_val(row, "bitrate_kbps")
    bitrate_kbps = int(bitrate) if bitrate is not None else None
    tier = _row_val(row, "quality")
    quality = str(tier) if tier is not None else quality_tier_for(bitrate_kbps)
    # The dimension check stays as a fallback for rows whose file size or
    # duration the sync never recorded; the tier is the real signal now.
    is_hd = (quality != "low") if quality is not None else _determine_is_hd(height_int, width_int)

    poster_url = f"{base_artwork_url}/video/{quote(video_id, safe='')}/poster" if video_id else None
    backdrop_url = f"{base_artwork_url}/video/{quote(video_id, safe='')}/backdrop" if video_id else None

    release_date = _row_val(row, "date_released")
    if release_date is not None:
        release_date = str(release_date)

    date_added = _iso_time(_row_val(row, "first_seen"))
    studio = _row_val(row, "studio")
    if studio is not None:
        studio = str(studio)
    channel_name = _row_val(row, "channel_name")
    if channel_name is not None:
        channel_name = str(channel_name).strip() or None
    plot = _row_val(row, "plot")
    if plot is not None:
        plot = str(plot)

    return VideoItem(
        id=video_id,
        title=title,
        duration_seconds=duration_seconds,
        release_date=release_date,
        date_added=date_added,
        studio=studio,
        channel_name=channel_name,
        plot=plot,
        categories=categories,
        tags=tags,
        performers=performers,
        poster_url=poster_url,
        backdrop_url=backdrop_url,
        file_size_bytes=file_size_bytes,
        width=width_int,
        height=height_int,
        bitrate_kbps=bitrate_kbps,
        quality=quality,
        is_hd=is_hd,
        user_state=user_state,
    )


# ---------------------------------------------------------------------------
# LIKE pattern escape helper
# ---------------------------------------------------------------------------

def _escape_like_pattern(text: str) -> str:
    """Escape special LIKE wildcards % and _ and backslash."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _escape_channel_like_pattern(cid: str) -> str:
    """Create a LIKE pattern for a Telegram channel prefix."""
    escaped = _escape_like_pattern(cid)
    return f"telegram:{escaped}:%"


def _get_configured_channel_metadata(
    config_sources: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Retrieve registered channel metadata from config_sources or active configuration."""
    if config_sources is not None:
        return list(config_sources)

    from pathlib import Path
    from common.config_loader import find_config_file
    from common.config import DEFAULT_CONFIG_PATH
    from resolver.admin_data import configured_sources

    cfg_path = find_config_file(optional=True) or Path(DEFAULT_CONFIG_PATH)
    if not Path(cfg_path).is_file():
        return []

    try:
        data = configured_sources(str(cfg_path))
    except Exception as exc:
        logger.warning("Failed to load configured sources from %s: %s", cfg_path, exc)
        return []

    channels = []
    for src in data.get("sources", []):
        if src.get("provider") == "telegram":
            src_enabled = bool(src.get("enabled", True))
            for ch in src.get("channels", []):
                ch_copy = dict(ch)
                if not src_enabled:
                    ch_copy["enabled"] = False
                channels.append(ch_copy)
    return channels


def _extract_disabled_channel_ids(
    configured: Sequence[Mapping[str, Any]] | None = None,
    explicit_disabled: set[str] | Sequence[str] | None = None,
) -> set[str]:
    """Collect all normalized channel IDs and aliases that are marked disabled.

    Never fails open: if configured is omitted, reads active configuration so that
    configured-disabled channels are always enforced.
    """
    disabled: set[str] = set()
    if explicit_disabled:
        for item in explicit_disabled:
            if item:
                s = str(item).strip()
                disabled.add(s)
                disabled.add(canonical_channel_id(s))
                disabled.update(channel_aliases(s))
    conf_list = configured if configured is not None else _get_configured_channel_metadata()
    for ch in conf_list:
        if ch.get("enabled") is False and ch.get("id"):
            s = str(ch.get("id")).strip()
            disabled.add(s)
            disabled.add(canonical_channel_id(s))
            disabled.update(channel_aliases(s))
    return disabled


# ---------------------------------------------------------------------------
# Shared Visibility Logic
# ---------------------------------------------------------------------------

def _hidden_channel_like_patterns(conn: Any) -> list[str] | None:
    """Precompute LIKE patterns for hidden/withdrawn channels (a tiny table).

    Lets the planner replace the per-row correlated EXISTS on
    telegram_channel_access with a single ANY check.
    """
    try:
        rows = conn.execute(
            "SELECT channel_id FROM telegram_channel_access WHERE status IN ('hidden', 'withdrawn')"
        ).fetchall()
    except Exception:
        return None
    aliases: set[str] = set()
    for row in rows:
        cid = str(row[0] or "").strip()
        if cid:
            aliases.update(channel_aliases(cid))
    return [_escape_channel_like_pattern(alias) for alias in sorted(aliases)]


def _build_visibility_conditions(  # noqa: C901 - SQL branches are kept together for one visibility contract
    tables: set[str],
    columns: set[str],
    *,
    disabled_channel_ids: set[str] | None = None,
    table_alias: str = "v",
    conn: Any = None,
    _precomputed_hidden_patterns: list[str] | None = None,
) -> tuple[list[str], list[Any]]:
    """Build shared, consistent visibility conditions across browse, detail, and counts.

    Guarantees:
    - Exclude retired duplicate losers
    - Exclude unplayable items (playable == 0)
    - Exclude dead streams
    - Check valid duration (duration IS NULL OR duration > 0)
    - Filter disabled channels: video is excluded if primary channel is disabled
      AND it has no active alternative Telegram source from an enabled channel.
      Note: secondary source membership is strictly verified through vs.provider = 'telegram'.
      Heuristic copying of duplicate loser channel membership without a verified source
      is prohibited; full canonical source reconciliation is a Stage 4.5 dependency.
    """
    conditions: list[str] = []
    params: list[Any] = []
    has_decisions = "video_duplicate_decisions" in tables
    has_dead = "dead_streams" in tables
    has_sources = "video_sources" in tables

    # 1. Canonical decisions (exclude active losers)
    if has_decisions:
        conditions.append(
            f"NOT EXISTS (SELECT 1 FROM video_duplicate_decisions d WHERE d.loser_id = {table_alias}.id AND d.state = 'active')"
        )

    # 2. Playable status
    if "playable" in columns:
        conditions.append(f"COALESCE({table_alias}.playable, 1) != 0")

    # 3. Dead streams
    if has_dead:
        conditions.append(
            f"NOT EXISTS (SELECT 1 FROM dead_streams ds WHERE ds.video_id = {table_alias}.id)"
        )

    # 4. Duration
    if "duration" in columns:
        conditions.append(f"({table_alias}.duration IS NULL OR {table_alias}.duration > 0)")

    # 5. Disabled channels with active alternate source support
    if disabled_channel_ids:
        all_disabled_aliases: set[str] = set()
        for dch in disabled_channel_ids:
            all_disabled_aliases.update(channel_aliases(dch))
        if all_disabled_aliases:
            disabled_patterns = [_escape_channel_like_pattern(a) for a in all_disabled_aliases]
            if has_sources:
                conditions.append(
                    f"""NOT (
                        {table_alias}.id LIKE ANY(%s)
                        AND NOT EXISTS (
                            SELECT 1 FROM video_sources vs
                            WHERE vs.video_id = {table_alias}.id
                              AND vs.provider = 'telegram'
                              AND vs.is_active = 1
                              AND vs.channel_id NOT IN (SELECT unnest(%s::text[]))
                        )
                    )"""
                )
                params.extend([disabled_patterns, list(all_disabled_aliases)])
            else:
                conditions.append(f"{table_alias}.id NOT LIKE ANY(%s)")
                params.append(disabled_patterns)

    # 6. Persisted unavailable (hidden/withdrawn) Telegram channels with confirmed accessible alternate source
    if "telegram_channel_access" in tables:
        hidden_patterns = (
            _precomputed_hidden_patterns
            if _precomputed_hidden_patterns is not None
            else (_hidden_channel_like_patterns(conn) if conn is not None else None)
        )
        if has_sources:
            if hidden_patterns is not None:
                hidden_head = f"{table_alias}.id LIKE ANY(%s)"
            else:
                hidden_head = """EXISTS (
                        SELECT 1 FROM telegram_channel_access tca
                        WHERE tca.status IN ('hidden', 'withdrawn')
                          AND (
                              {table_alias}.id LIKE ('telegram:' || tca.channel_id || ':%%')
                              OR {table_alias}.id LIKE ('telegram:-100' || tca.channel_id || ':%%')
                          )
                    )""".format(table_alias=table_alias)
            conditions.append(
                f"""NOT (
                    {hidden_head}
                    AND NOT EXISTS (
                        SELECT 1 FROM video_sources vs
                        JOIN telegram_channel_access tca2
                          ON tca2.channel_id = CASE
                              WHEN btrim(vs.channel_id) LIKE '-100%%' THEN substr(btrim(vs.channel_id), 5)
                              ELSE ltrim(btrim(vs.channel_id), '-')
                          END
                        WHERE vs.video_id = {table_alias}.id
                          AND vs.provider = 'telegram'
                          AND vs.is_active = 1
                          AND vs.source_id != {table_alias}.id
                          AND tca2.status = 'accessible'
                    )
                )"""
            )
            if hidden_patterns is not None:
                params.append(hidden_patterns)
            # Also hide videos whose primary source was deactivated unless a confirmed accessible backup exists.
            conditions.append(
                f"""NOT (
                    EXISTS (
                        SELECT 1 FROM video_sources vs_self
                        WHERE vs_self.video_id = {table_alias}.id
                          AND vs_self.source_id = {table_alias}.id
                          AND vs_self.provider = 'telegram'
                          AND vs_self.is_active = 0
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM video_sources vs
                        JOIN telegram_channel_access tca2
                          ON tca2.channel_id = CASE
                              WHEN btrim(vs.channel_id) LIKE '-100%%' THEN substr(btrim(vs.channel_id), 5)
                              ELSE ltrim(btrim(vs.channel_id), '-')
                          END
                        WHERE vs.video_id = {table_alias}.id
                          AND vs.provider = 'telegram'
                          AND vs.is_active = 1
                          AND vs.source_id != {table_alias}.id
                          AND tca2.status = 'accessible'
                    )
                )"""
            )
        else:
            if hidden_patterns is not None:
                conditions.append(f"{table_alias}.id NOT LIKE ANY(%s)")
                params.append(hidden_patterns)
            else:
                conditions.append(
                    f"""NOT EXISTS (
                    SELECT 1 FROM telegram_channel_access tca
                    WHERE tca.status IN ('hidden', 'withdrawn')
                      AND (
                          {table_alias}.id LIKE ('telegram:' || tca.channel_id || ':%%')
                          OR {table_alias}.id LIKE ('telegram:-100' || tca.channel_id || ':%%')
                      )
                )"""
                )

    # 7. Quarantined unavailable Telegram items unless a confirmed accessible alternate source is available
    if "telegram_unavailable_quarantine" in tables:
        if has_sources and "telegram_channel_access" in tables:
            conditions.append(
                f"""NOT (
                    EXISTS (
                        SELECT 1 FROM telegram_unavailable_quarantine tuq
                        WHERE tuq.video_id = {table_alias}.id
                          AND tuq.status = 'quarantined'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM video_sources vs
                        JOIN telegram_channel_access tca2
                          ON tca2.channel_id = CASE
                              WHEN btrim(vs.channel_id) LIKE '-100%%' THEN substr(btrim(vs.channel_id), 5)
                              ELSE ltrim(btrim(vs.channel_id), '-')
                          END
                        WHERE vs.video_id = {table_alias}.id
                          AND vs.provider = 'telegram'
                          AND vs.is_active = 1
                          AND vs.source_id != {table_alias}.id
                          AND tca2.status = 'accessible'
                    )
                )"""
            )
        elif has_sources:
            conditions.append(
                f"""NOT (
                    EXISTS (
                        SELECT 1 FROM telegram_unavailable_quarantine tuq
                        WHERE tuq.video_id = {table_alias}.id
                          AND tuq.status = 'quarantined'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM video_sources vs
                        WHERE vs.video_id = {table_alias}.id
                          AND vs.provider = 'telegram'
                          AND vs.is_active = 1
                          AND vs.source_id != {table_alias}.id
                    )
                )"""
            )
        else:
            conditions.append(
                f"NOT EXISTS (SELECT 1 FROM telegram_unavailable_quarantine tuq "
                f"WHERE tuq.video_id = {table_alias}.id AND tuq.status = 'quarantined')"
            )

    return conditions, params


# ---------------------------------------------------------------------------
# Performer catalog lookup helper
# ---------------------------------------------------------------------------

def _lookup_performers_catalog(
    conn: Any,
    tables: set[str],
    *,
    names: Sequence[str] = (),
    raw_ids: Sequence[str] = (),
) -> dict[str, tuple[str, str]]:
    """Resolve performer names and raw IDs to (vetted_id, canonical_name) from performer_catalog."""
    if "performer_catalog" not in tables:
        return {}
    clean_names = [n.strip() for n in names if n.strip()]
    clean_ids = [i.strip() for i in raw_ids if i.strip()]
    if not clean_names and not clean_ids:
        return {}

    result: dict[str, tuple[str, str]] = {}
    conds: list[str] = []
    params: list[Any] = []
    if clean_ids:
        conds.append("id = ANY(%s)")
        params.append(clean_ids)
    if clean_names:
        conds.append("lower(name) = ANY(%s)")
        params.append([n.lower() for n in clean_names])

    if conds:
        where_sql = "WHERE active = true AND (" + " OR ".join(conds) + ")"
        rows = conn.execute(
            f"SELECT id, name FROM performer_catalog {where_sql}",
            params,
        ).fetchall()
        for r in rows:
            p_id = str(r[0] if isinstance(r, (list, tuple)) else r["id"]).strip()
            p_name = str(r[1] if isinstance(r, (list, tuple)) else r["name"]).strip()
            result[p_id] = (p_id, p_name)
            result[p_name.lower()] = (p_id, p_name)

    unresolved_names = [n for n in clean_names if n.lower() not in result]
    if unresolved_names and "performer_catalog_aliases" in tables:
        alias_pairs, names_by_id = _resolve_alias_canonical_names(conn, unresolved_names)
        for p_id, alias in alias_pairs:
            c_name = names_by_id.get(p_id)
            if not c_name:
                continue
            result[alias.lower()] = (p_id, c_name)
            result[p_id] = (p_id, c_name)

    return result


def _resolve_alias_canonical_names(
    conn: Any,
    unresolved_names: Sequence[str],
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """Return approved alias rows and the canonical names of their performers.

    The alias rows are resolved first (covered by ``lower(alias)``) and the
    canonical performers are read only by primary key. Joining both tables in
    one statement made the planner hash a full scan of ``performer_catalog``
    (~15 ms) for every alias hit.
    """
    alias_rows = conn.execute(
        """
        SELECT a.performer_id, a.alias
        FROM performer_catalog_aliases a
        WHERE a.approved = true AND lower(a.alias) = ANY(%s)
        """,
        ([n.lower() for n in unresolved_names],),
    ).fetchall()
    alias_pairs: list[tuple[str, str]] = []
    for ar in alias_rows:
        p_id = str(ar[0] if isinstance(ar, (list, tuple)) else ar["performer_id"]).strip()
        alias = str(ar[1] if isinstance(ar, (list, tuple)) else ar["alias"]).strip()
        if p_id and alias:
            alias_pairs.append((p_id, alias))

    names_by_id: dict[str, str] = {}
    alias_ids = sorted({p_id for p_id, _ in alias_pairs})
    if alias_ids:
        for row in conn.execute(
            "SELECT id, name FROM performer_catalog WHERE active = true AND id = ANY(%s)",
            (alias_ids,),
        ).fetchall():
            names_by_id[
                str(row[0] if isinstance(row, (list, tuple)) else row["id"]).strip()
            ] = str(row[1] if isinstance(row, (list, tuple)) else row["name"]).strip()
    return alias_pairs, names_by_id


# ---------------------------------------------------------------------------
# Core Video Queries: Browse & Detail
# ---------------------------------------------------------------------------

# Omit unseeded "random" sort from independently supported paginated paths
_CLIENT_SORT_CLAUSES = {
    "latest": "v.first_seen DESC NULLS LAST, v.id ASC",
    "title": "lower(COALESCE({effective_title}, '')) ASC, v.id ASC",
    "duration": "v.duration DESC NULLS LAST, v.id ASC",
}


def client_sort_clause(
    sort: str,
    direction: str | None = None,
    *,
    effective_title: str,
    title_sort: str | None = None,
) -> str:
    """Build deterministic SQL ORDER BY clause with explicit or default ASC/DESC direction.

    Canonical tie-breaker v.id ASC is always appended. ``title_sort`` is the
    maintained lowercase column when the database has it; otherwise the clause
    falls back to wrapping the joined effective title expression.
    """
    chosen_sort = sort if sort in {"latest", "title", "duration"} else "latest"
    if direction is not None:
        clean_dir = direction.lower().strip()
        if clean_dir not in {"asc", "desc"}:
            clean_dir = "desc" if chosen_sort in {"latest", "duration"} else "asc"
    else:
        clean_dir = "desc" if chosen_sort in {"latest", "duration"} else "asc"

    dir_sql = "ASC" if clean_dir == "asc" else "DESC"
    if chosen_sort == "title":
        title_expr = title_sort or f"lower(COALESCE({effective_title}, ''))"
        return f"{title_expr} {dir_sql}, v.id ASC"
    elif chosen_sort == "duration":
        return f"v.duration {dir_sql} NULLS LAST, v.id ASC"
    else:  # latest
        return f"v.first_seen {dir_sql} NULLS LAST, v.id ASC"


def _append_channel_filter(
    conditions: list[str],
    params: list[Any],
    channel_id: str | None,
    disabled_set: set[str],
    has_sources: bool,
) -> None:
    """Append the explicit Telegram channel filter, honouring disabled channels and aliases."""
    if not channel_id:
        return
    canon_ch = canonical_channel_id(channel_id)
    disabled_canons = {canonical_channel_id(d) for d in disabled_set}
    if canon_ch in disabled_canons or channel_id in disabled_set:
        conditions.append("FALSE")
    else:
        aliases = list(channel_aliases(channel_id))
        patterns = [_escape_channel_like_pattern(a) for a in aliases]
        if has_sources:
            conditions.append(
                """(
                        (v.id LIKE ANY(%s))
                        OR EXISTS (
                            SELECT 1 FROM video_sources vs
                            WHERE vs.video_id = v.id
                              AND vs.provider = 'telegram'
                              AND vs.channel_id = ANY(%s)
                              AND vs.is_active = 1
                        )
                    )"""
            )
            params.extend([patterns, aliases])
        else:
            conditions.append("v.id LIKE ANY(%s)")
            params.append(patterns)


def _override_search_ids(conn: Any, term: str) -> list[str]:
    """Return the ids whose overridden title, studio or plot contains ``term``.

    Override values cannot be indexed (the override table is tiny, but the
    expression sits on the outer side of a join), so they would force a
    sequential scan if they stayed inside the search predicate. Resolving them
    once per request keeps the main predicate on the trigram indexes.
    """
    needle = term.lower()
    try:
        rows = conn.execute(
            "SELECT video_id, fields FROM video_metadata_overrides "
            "WHERE fields ?| ARRAY['title', 'plot', 'studio']"
        ).fetchall()
    except Exception:
        logger.debug("Could not read metadata overrides for search", exc_info=True)
        return []
    matched: list[str] = []
    for row in rows:
        fields = _row_val(row, "fields") or {}
        if isinstance(fields, str):
            # The database layer hands JSON back as text.
            try:
                fields = json.loads(fields)
            except ValueError:
                continue
        if not isinstance(fields, dict):
            continue
        for field_name in ("title", "plot", "studio"):
            value = fields.get(field_name)
            if isinstance(value, str) and needle in value.lower():
                matched.append(str(_row_val(row, "video_id") or ""))
                break
    return [video_id for video_id in matched if video_id]


def _append_search_filter(  # noqa: C901 - multi-arm UNION search kept together for index planning
    conditions: list[str],
    params: list[Any],
    q: str | None,
    tables: set[str],
    columns: set[str],
    has_overrides: bool,
    conn: Any,
    table_alias: str = "v",
) -> None:
    """Search public text, exact IDs, tolerant titles and vetted cast names.

    Phase one runs the match as a UNION of single-condition arms so the
    planner can drive every arm from its own trigram index; phase two filters
    the outer rows with one hashed ``id = ANY(...)``. A single big OR would
    force a sequential scan with per-row trigram evaluation over the catalog.
    """
    if not q or not str(q).strip():
        return
    search_term = unicodedata.normalize("NFC", str(q).strip())
    escaped_q = _escape_like_pattern(search_term)
    search_val = f"%{escaped_q}%"
    arms: list[str] = []
    arm_params: list[Any] = []
    for field_name in ("title", "plot", "studio"):
        if field_name not in columns:
            continue
        if has_overrides:
            arms.append(
                f"SELECT sv.id FROM videos sv "
                f"LEFT JOIN video_metadata_overrides smo ON smo.video_id = sv.id "
                f"WHERE (smo.fields IS NULL OR NOT (smo.fields ? '{field_name}')) "
                f"AND sv.{field_name} ILIKE %s ESCAPE '\\'"
            )
        else:
            arms.append(f"SELECT id FROM videos WHERE {field_name} ILIKE %s ESCAPE '\\'")
        arm_params.append(search_val)
    # Search source text, readable filenames, and channel names so metadata-free videos are findable.
    for raw_field in ("source_text", "source_filename", "channel_name"):
        if raw_field in columns:
            arms.append(f"SELECT id FROM videos WHERE {raw_field} ILIKE %s ESCAPE '\\'")
            arm_params.append(search_val)
    if "id" in columns:
        arms.append("SELECT id FROM videos WHERE id = %s")
        arm_params.append(search_term)
    if has_overrides:
        override_ids = _override_search_ids(conn, search_term)
        if override_ids:
            arms.append("SELECT id FROM videos WHERE id = ANY(%s)")
            arm_params.append(override_ids)
    tolerant_arms, tolerant_params = name_search_arms(
        search_term, tables, columns, has_overrides, conn, include_fuzzy=True,
    )
    arms.extend(tolerant_arms)
    arm_params.extend(tolerant_params)
    if not arms:
        return
    # Keep the UNION inside SQL using ANY(ARRAY(...)) so PostgreSQL hashes the
    # matched IDs once instead of nested-looping over a materialized UNION on broad terms.
    conditions.append(f"({table_alias}.id = ANY(ARRAY(" + " UNION ".join(arms) + ")))")
    params.extend(arm_params)


def _channel_ids_for_label(conn: Any, label: str) -> list[str]:
    """Return the channel ids of the videos carrying ``label``.

    The label is stored once per channel, so the id part of the video rows that
    carry it names the channel it belongs to. Merged duplicates keep that channel
    only in ``video_sources`` (the losing row is gone), which is why the filter
    needs the ids rather than just the label.
    """
    try:
        rows = conn.execute(
            "SELECT DISTINCT split_part(v.id, ':', 2) FROM videos v "
            "WHERE v.provider = 'telegram' "
            "AND lower(btrim(COALESCE(v.channel_name, ''))) = lower(%s)",
            (label,),
        ).fetchall()
    except Exception:
        logger.debug("Could not resolve the channel ids behind the label %r", label,
                     exc_info=True)
        return []
    return sorted({str(row[0]) for row in rows if row and row[0]})

def _append_channel_name_filter(conditions: list[str], params: list[Any], channel: str | None,
                                columns: set[str], conn: Any, has_sources: bool) -> None:
    """Filter by the display label of the source channel.

    The label lives in ``videos.channel_name``; a database synced before that
    column existed keeps the channel inside the id, so the fallback matches the id
    part instead of returning nothing. Videos merged from a duplicate of the same
    scene only carry their own label, so the source rows of the labelled videos
    widen the filter to every channel that shares a scene with them.
    """
    if not channel or not str(channel).strip():
        return
    label = str(channel).strip()
    if "channel_name" not in columns:
        conditions.append("lower(btrim(split_part(v.id, ':', 2))) = lower(%s)")
        params.append(label)
        return
    aliases: set[str] = set()
    if has_sources:
        for channel_id in _channel_ids_for_label(conn, label):
            aliases |= channel_aliases(channel_id)
    if not aliases:
        conditions.append("lower(btrim(COALESCE(v.channel_name, ''))) = lower(%s)")
        params.append(label)
        return
    conditions.append(
        "(lower(btrim(COALESCE(v.channel_name, ''))) = lower(%s) "
        "OR EXISTS (SELECT 1 FROM video_sources vs WHERE vs.video_id = v.id "
        "AND vs.provider = 'telegram' AND vs.is_active = 1 AND vs.channel_id = ANY(%s)))"
    )
    params.extend([label, sorted(aliases)])

_MIRROR_CACHE_TTL_SECONDS = 60.0
_MIRROR_CACHE: dict[str, tuple[float, bool]] = {}
_MIRROR_CACHE_LOCK = threading.Lock()


def _categories_mirror_complete(conn: Any) -> bool:
    """Tell whether every categorized video has rows in ``video_categories``.

    The sync writes both the JSON column and the mirror, but a freshly inserted
    test fixture (or a rebuild in progress) can leave videos without mirror rows.
    When that happens the filter must read the JSON column instead, so the
    catalog never silently loses videos. The answer is cached briefly because the
    probe scans the catalog once.
    """
    database = str(getattr(getattr(conn, "info", None), "dbname", "") or "")
    now = time.monotonic()
    with _MIRROR_CACHE_LOCK:
        cached = _MIRROR_CACHE.get(database)
        if cached is not None and now - cached[0] < _MIRROR_CACHE_TTL_SECONDS:
            return cached[1]
    complete = False
    try:
        row = conn.execute(
            "SELECT 1 FROM videos v WHERE "
            "jsonb_array_length(CASE WHEN jsonb_typeof(v.categories) = 'array' "
            "THEN v.categories ELSE '[]'::jsonb END) > 0 "
            "AND NOT EXISTS (SELECT 1 FROM video_categories vc WHERE vc.video_id = v.id) "
            "LIMIT 1"
        ).fetchone()
        complete = row is None
    except Exception:
        logger.debug("Could not verify the category mirror", exc_info=True)
    with _MIRROR_CACHE_LOCK:
        _MIRROR_CACHE[database] = (now, complete)
    return complete


def _append_exact_filters(
    conditions: list[str],
    params: list[Any],
    category: str | None,
    tag: str | None,
    studio: str | None,
    tables: set[str],
    columns: set[str],
    has_overrides: bool,
    conn: Any,
) -> None:
    """Append the exact-match category, tag and studio filters (case-insensitive)."""
    if category and str(category).strip():
        cat_val = str(category).strip()
        cat_expr = _effective_value("categories", columns, has_overrides)
        json_match = (
            "EXISTS (SELECT 1 FROM jsonb_array_elements_text("
            f"CASE WHEN jsonb_typeof({cat_expr}) = 'array' THEN {cat_expr} ELSE '[]'::jsonb END"
            ") elem WHERE lower(trim(elem)) = lower(%s))"
        )
        if "video_categories" in tables and _categories_mirror_complete(conn):
            # The sync keeps this table in step with videos.categories and the
            # lower() index answers "G" and "g" alike. Only when the mirror is
            # incomplete (fresh test fixtures, a partially rebuilt catalog) does
            # the filter fall back to the JSON column for every row.
            fast = (
                "v.id IN (SELECT vc.video_id FROM video_categories vc "
                "WHERE lower(vc.category) = lower(%s))"
            )
            if has_overrides:
                conditions.append(
                    f"(CASE WHEN mo.fields ? 'categories' THEN {json_match} ELSE {fast} END)"
                )
                params.extend([cat_val, cat_val])
            else:
                conditions.append(fast)
                params.append(cat_val)
        else:
            conditions.append(json_match)
            params.append(cat_val)

    if tag and str(tag).strip():
        tag_val = str(tag).strip()
        tag_expr = _effective_value("tags", columns, has_overrides)
        conditions.append(
            "EXISTS (SELECT 1 FROM jsonb_array_elements_text("
            f"CASE WHEN jsonb_typeof({tag_expr}) = 'array' THEN {tag_expr} ELSE '[]'::jsonb END"
            ") elem WHERE lower(trim(elem)) = lower(%s))"
        )
        params.append(tag_val)

    if studio and str(studio).strip():
        studio_val = str(studio).strip()
        studio_expr = _effective_value("studio", columns, has_overrides)
        # Exact studio matching (case-insensitive) without substring wildcards
        conditions.append(f"lower(COALESCE({studio_expr}::text, '')) = lower(%s)")
        params.append(studio_val)


def _performer_id_matches(conn: Any, tables: set[str], clean_pid: str) -> tuple[list[str], list[str]]:
    """Return the catalog IDs and display names that an ID-only performer filter should match."""
    matching_ids: list[str] = [clean_pid]
    matching_names: list[str] = []
    if "performer_catalog" in tables:
        p_rows = conn.execute(
            "SELECT name FROM performer_catalog WHERE id = %s AND active = true",
            (clean_pid,),
        ).fetchall()
        for pr in p_rows:
            matching_names.append(str(pr[0] if isinstance(pr, (list, tuple)) else pr["name"]))
    if "performer_catalog_aliases" in tables:
        a_rows = conn.execute(
            "SELECT c.id, c.name FROM performer_catalog_aliases a JOIN performer_catalog c ON c.id = a.performer_id WHERE a.performer_id = %s AND a.approved = true AND c.active = true",
            (clean_pid,),
        ).fetchall()
        for ar in a_rows:
            c_id = str(ar[0] if isinstance(ar, (list, tuple)) else ar["id"])
            if c_id not in matching_ids:
                matching_ids.append(c_id)
            matching_names.append(str(ar[1] if isinstance(ar, (list, tuple)) else ar["name"]))
    return matching_ids, matching_names


def _append_performer_filter(
    conditions: list[str],
    params: list[Any],
    conn: Any,
    tables: set[str],
    columns: set[str],
    has_overrides: bool,
    performer_id: str | None,
) -> None:
    """Append the performer filter for a 'name:' display name or a catalog/raw performer ID."""
    if performer_id and str(performer_id).strip():
        clean_pid = str(performer_id).strip()
        perf_expr = _effective_value("performers", columns, has_overrides)
        has_performers_table = "video_performers" in tables
        if clean_pid.startswith("name:"):
            target_name = clean_pid[5:].strip()
            # Explicit name filter: match string or ID-less object by name.
            json_match = f"""EXISTS (
                    SELECT 1 FROM jsonb_array_elements(
                        CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                    ) elem
                    WHERE (
                        (jsonb_typeof(elem) = 'string' AND lower(elem #>> '{{}}') = lower(%s))
                        OR (jsonb_typeof(elem) = 'object' AND (elem ->> 'id' IS NULL OR elem ->> 'id' = '') AND lower(elem ->> 'name') = lower(%s))
                    )
                )"""
            if has_performers_table:
                fast = (
                    "v.id IN (SELECT vp.video_id FROM video_performers vp "
                    "WHERE lower(vp.performer_name) = lower(%s))"
                )
                if has_overrides:
                    conditions.append(
                        f"(CASE WHEN mo.fields ? 'performers' THEN {json_match} ELSE {fast} END)"
                    )
                    params.extend([target_name, target_name, target_name])
                else:
                    conditions.append(fast)
                    params.append(target_name)
            else:
                conditions.append(json_match)
                params.extend([target_name, target_name])
        else:
            # ID-only lookup: find vetted catalog matches by ID (or vetted alias by ID)
            matching_ids, matching_names = _performer_id_matches(conn, tables, clean_pid)

            if matching_names:
                id_placeholders = ", ".join(["%s"] * len(matching_ids))
                name_placeholders = ", ".join(["%s"] * len(matching_names))
                json_match = f"""EXISTS (
                        SELECT 1 FROM jsonb_array_elements(
                            CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                        ) elem
                        WHERE (
                            (jsonb_typeof(elem) = 'object' AND elem ->> 'id' IN ({id_placeholders}))
                            OR ((jsonb_typeof(elem) = 'string' OR elem ->> 'id' IS NULL OR elem ->> 'id' = '') AND lower(COALESCE(elem ->> 'name', elem #>> '{{}}')) IN ({name_placeholders}))
                        )
                    )"""
                if has_performers_table:
                    # The name mapping mirrors the JSON array (trigger-maintained);
                    # the JSON path only runs for overridden rows.
                    fast = (
                        "v.id IN (SELECT vp.video_id FROM video_performers vp "
                        "WHERE lower(vp.performer_name) = ANY(%s))"
                    )
                    lowered_names = [n.lower() for n in matching_names]
                    if has_overrides:
                        conditions.append(
                            f"(CASE WHEN mo.fields ? 'performers' THEN {json_match} ELSE {fast} END)"
                        )
                        params.extend(matching_ids)
                        params.extend(lowered_names)
                        params.append(lowered_names)
                    else:
                        conditions.append(fast)
                        params.append(lowered_names)
                else:
                    conditions.append(json_match)
                    params.extend(matching_ids)
                    params.extend([n.lower() for n in matching_names])
            else:
                # Unresolved raw ID: ONLY match elem ->> 'id' = %s, never match by name!
                conditions.append(
                    f"""EXISTS (
                        SELECT 1 FROM jsonb_array_elements(
                            CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                        ) elem
                        WHERE jsonb_typeof(elem) = 'object' AND elem ->> 'id' = %s
                    )"""
                )
                params.append(clean_pid)


def _append_favorite_filter(
    conditions: list[str],
    params: list[Any],
    tables: set[str],
    has_sources: bool,
    user_id: str | None,
    is_favorite: bool | None,
) -> None:
    """Append the favorite or not-favorite filter scoped to the signed-in user.

    Each branch is a set-based ``IN`` over the user's own rows instead of a
    correlated ``EXISTS`` per catalog row: with a few favorites the optimizer
    resolves the sets once, while the per-row probe used to cost ~40 ms even
    when the user had none.
    """
    if is_favorite is None:
        return
    if not user_id or "client_user_favorites" not in tables:
        if is_favorite:
            conditions.append("FALSE")
        return
    branches = [
        "v.id IN (SELECT video_id FROM client_user_favorites WHERE user_id = %s)"
    ]
    if has_sources:
        branches.append(
            "v.id IN (SELECT vs.video_id FROM video_sources vs "
            "JOIN client_user_favorites cuf ON cuf.video_id = vs.source_id "
            "WHERE cuf.user_id = %s AND vs.is_active = 1)"
        )
    if "video_duplicate_decisions" in tables:
        branches.append(
            "v.id IN (SELECT vdd.keeper_id FROM video_duplicate_decisions vdd "
            "JOIN client_user_favorites cuf ON cuf.video_id = vdd.loser_id "
            "WHERE cuf.user_id = %s AND vdd.state = 'active')"
        )
    favorite_condition = "(" + " OR ".join(branches) + ")"
    params.extend([str(user_id).strip()] * len(branches))
    conditions.append(favorite_condition if is_favorite else f"NOT {favorite_condition}")


def _video_projection_sql(columns: set[str], has_overrides: bool) -> str:
    """Return the SELECT list for canonical catalog video rows."""
    select_fields = [
        "v.id",
        f"{_effective_value('title', columns, has_overrides)} AS title",
        "v.duration",
        f"{_effective_value('date_released', columns, has_overrides)} AS date_released",
        "v.first_seen",
        f"{_effective_value('studio', columns, has_overrides)} AS studio",
        f"{_effective_value('plot', columns, has_overrides)} AS plot",
        f"{_effective_value('categories', columns, has_overrides)} AS categories",
        f"{_effective_value('tags', columns, has_overrides)} AS tags",
        f"{_effective_value('performers', columns, has_overrides)} AS performers",
        "v.file_size_bytes",
        f"{bitrate_kbps_sql(columns)} AS bitrate_kbps",
        f"{quality_tier_sql(columns)} AS quality",
    ]
    if "width" in columns:
        select_fields.append("v.width")
    if "height" in columns:
        select_fields.append("v.height")
    if "channel_name" in columns:
        select_fields.append("v.channel_name")
    if "source_text" in columns:
        select_fields.append("v.source_text")
    if "source_filename" in columns:
        select_fields.append("v.source_filename")

    return ", ".join(select_fields)


def _performer_lookup_keys(rows: Any) -> tuple[set[str], set[str]]:
    """Collect performer display names and raw IDs from a page of video rows."""
    all_perf_names: set[str] = set()
    all_perf_ids: set[str] = set()
    for row in rows:
        perfs = _json_value(_row_val(row, "performers"), [])
        if isinstance(perfs, list):
            for p in perfs:
                if isinstance(p, str) and p.strip():
                    all_perf_names.add(p.strip())
                elif isinstance(p, dict):
                    if p.get("name") and str(p["name"]).strip():
                        all_perf_names.add(str(p["name"]).strip())
                    if p.get("id") and str(p["id"]).strip():
                        all_perf_ids.add(str(p["id"]).strip())
    return all_perf_names, all_perf_ids


def clear_catalog_count_cache() -> None:
    """Drop every cached catalog read so the next request rebuilds it.

    Covers exact pagination totals, taxonomy/channel snapshots, schema metadata
    and the category-mirror probe. Tests truncate the catalog between cases.
    """
    clear_query_caches()
    with _SCHEMA_CACHE_LOCK:
        _SCHEMA_CACHE.clear()
    with _MIRROR_CACHE_LOCK:
        _MIRROR_CACHE.clear()


def _append_duration_filters(conditions, params, min_duration, max_duration):
    if min_duration is not None and int(min_duration) > 0:
        conditions.append("v.duration >= %s")
        params.append(int(min_duration))
    if max_duration is not None and int(max_duration) > 0:
        conditions.append("v.duration <= %s")
        params.append(int(max_duration))


def _resolve_random_seed(
    seed: str | None,
    refresh: bool,
    user_id: str | None = None,
) -> str:
    """Return a deterministic shuffle seed: fresh on refresh, explicit if given, else hourly bucket."""
    if refresh:
        return secrets.token_hex(6)
    if seed is not None and str(seed).strip():
        return str(seed).strip()[:64]
    bucket = datetime.now(timezone.utc).strftime("%Y%m%d%H")
    if user_id:
        user_salt = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:6]
        return f"{bucket}-{user_salt}"
    return bucket


def _append_extended_filters(
    conditions: list[str],
    params: list[Any],
    *,
    year: int | None,
    min_height: int | None,
    recent_days: int | None,
    columns: set[str],
    has_overrides: bool,
) -> None:
    """Append optional year, resolution, and recent-days filters without excluding metadata-poor rows when unset."""
    if year is not None:
        if "date_released" in columns:
            date_expr = _effective_value("date_released", columns, has_overrides)
            conditions.append(f"COALESCE({date_expr}::text, '') LIKE %s")
            params.append(f"{int(year)}%")
        else:
            conditions.append("FALSE")
    if min_height is not None and int(min_height) > 0:
        if "height" in columns:
            conditions.append("v.height >= %s")
            params.append(int(min_height))
        else:
            conditions.append("FALSE")
    if recent_days is not None and int(recent_days) > 0:
        if "first_seen" in columns:
            conditions.append("v.first_seen >= now() - make_interval(days => %s)")
            params.append(int(recent_days))


def query_catalog_videos(  # noqa: C901 - central catalog query entry point
    conn: Any,
    *,
    q: str | None = None,
    channel_id: str | None = None,
    channel: str | None = None,
    category: str | None = None,
    performer_id: str | None = None,
    studio: str | None = None,
    tag: str | None = None,
    min_duration: int | None = None,
    max_duration: int | None = None,
    quality: str | Sequence[str] | None = None,
    year: int | None = None,
    min_height: int | None = None,
    recent_days: int | None = None,
    sort: str = "latest",
    direction: str | None = None,
    offset: int = 0,
    limit: int = 50,
    user_id: str | None = None,
    is_favorite: bool | None = None,
    hidden_only: bool = False,
    unwatched_only: bool = False,
    watched_only: bool = False,
    in_progress_only: bool = False,
    include_total: bool = True,
    exclude_video_id: str | None = None,
    seed: str | None = None,
    refresh: bool = False,
    disabled_channel_ids: set[str] | None = None,
    config_sources: Sequence[dict[str, Any]] | None = None,
    _precomputed_hidden_patterns: list[str] | None = None,
    _precomputed_has_hidden: bool | None = None,
) -> PaginatedVideos:
    """Query paginated canonical catalog videos with exact filtering and sorting."""
    if hasattr(conn, "row_factory") and conn.row_factory is not Record:
        conn.row_factory = Record

    tables, columns = _tables_and_columns(conn)
    has_overrides = "video_metadata_overrides" in tables
    has_sources = "video_sources" in tables

    disabled_set = _extract_disabled_channel_ids(
        configured=config_sources,
        explicit_disabled=disabled_channel_ids,
    )

    # 1. Base Canonical & Visibility Guarantees (shared logic)
    conditions, params = _build_visibility_conditions(
        tables,
        columns,
        disabled_channel_ids=disabled_set or None,
        table_alias="v",
        conn=conn,
        _precomputed_hidden_patterns=_precomputed_hidden_patterns,
    )

    # 2. Source-Aware Channel Filter (explicit Telegram provider only)
    _append_channel_filter(conditions, params, channel_id, disabled_set, has_sources)
    _append_channel_name_filter(conditions, params, channel, columns, conn, has_sources)

    # 3. Search Query (q) with literal LIKE wildcard escaping
    _append_search_filter(conditions, params, q, tables, columns, has_overrides, conn)

    # 4. Exact Filter Semantics
    _append_exact_filters(
        conditions, params, category, tag, studio, tables, columns, has_overrides, conn
    )
    _append_performer_filter(conditions, params, conn, tables, columns, has_overrides, performer_id)

    _append_duration_filters(conditions, params, min_duration, max_duration)

    _append_quality_filter(conditions, params, quality, columns)
    _append_extended_filters(
        conditions,
        params,
        year=year,
        min_height=min_height,
        recent_days=recent_days,
        columns=columns,
        has_overrides=has_overrides,
    )

    _append_favorite_filter(conditions, params, tables, has_sources, user_id, is_favorite)
    if _precomputed_has_hidden is not None:
        has_hidden = _precomputed_has_hidden
    else:
        has_hidden = bool(user_id and "client_user_hidden_videos" in tables and conn.execute(
            "SELECT 1 FROM client_user_hidden_videos WHERE user_id = %s LIMIT 1", (user_id,),
        ).fetchone())
    if hidden_only or has_hidden:
        condition, values = hidden_video_condition(tables, user_id, hidden_only)
        conditions.append(condition)
        params.extend(values)
    if unwatched_only and watched_only:
        conditions.append("FALSE")
    elif unwatched_only and user_id and "client_user_watch_progress" in tables:
        condition, values = unwatched_video_condition(tables, user_id)
        conditions.append(condition)
        params.extend(values)
    elif watched_only and user_id and "client_user_watch_progress" in tables:
        condition, values = watched_video_condition(tables, user_id)
        conditions.append(condition)
        params.extend(values)
    if exclude_video_id:
        conditions.append("v.id <> %s")
        params.append(exclude_video_id)

    watch_join = ""
    watch_history = sort == "last_watched"
    if watch_history:
        progress_table = "client_user_watch_progress"
        if not user_id or progress_table not in tables:
            return PaginatedVideos(items=[], total_count=0, offset=offset, limit=limit, has_more=False)
        targets, owner_params = user_video_targets(progress_table, user_id, tables)
        if in_progress_only:
            watch_join = f""" JOIN (
                SELECT target_id, last_watched_at FROM (
                    SELECT DISTINCT ON (target_id)
                        target_id,
                        wp.last_watched_at,
                        wp.is_played,
                        wp.played_percentage,
                        wp.position_seconds
                    FROM ({targets}) watched
                    JOIN {progress_table} wp ON wp.user_id = %s AND wp.video_id = watched.video_id
                    ORDER BY target_id, wp.last_watched_at DESC, wp.played_percentage DESC
                ) latest
                WHERE NOT is_played
                  AND played_percentage < 90.0
                  AND (position_seconds >= 30 OR played_percentage >= 2.0)
            ) history ON history.target_id = v.id"""
        else:
            watch_join = f""" JOIN (
                SELECT target_id, max(wp.last_watched_at) AS last_watched_at
                FROM ({targets}) watched
                JOIN {progress_table} wp ON wp.user_id = %s AND wp.video_id = watched.video_id
                WHERE wp.duration_seconds > 0 OR wp.position_seconds > 0
                GROUP BY target_id
            ) history ON history.target_id = v.id"""
        params = [*owner_params, user_id, *params]

    # WHERE and JOIN clauses
    where_sql = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""

    # Count Query for exact total (skipped when caller only needs the page items, e.g. Discover rows)
    total_count: int | None = None
    if include_total:
        count_sql = f"SELECT count(*) FROM videos v{join_overrides}{watch_join}{where_sql}"
        # A catalog-wide count stays shareable when no account filter is active.
        personal = is_favorite is not None or has_hidden or hidden_only
        total_count = _catalog_total(conn, count_sql, params, cache=not (personal or unwatched_only or watch_history))

    # Deterministic seeded shuffle supports stable pagination and manual refresh.
    effective_title_expr = _effective_value("title", columns, has_overrides)
    active_seed: str | None = None
    sort_params: list[Any] = []
    if watch_history:
        watch_direction = "ASC" if direction == "asc" else "DESC"
        sort_sql = f"history.last_watched_at {watch_direction}, v.id ASC"
    elif sort == "random":
        active_seed = _resolve_random_seed(seed, refresh, user_id=user_id)
        sort_sql = "md5(v.id || %s), v.id ASC"
        sort_params.append(active_seed)
    else:
        sort_sql = client_sort_clause(
            sort,
            direction,
            effective_title=effective_title_expr,
            title_sort="v.title_sort" if "title_sort" in columns else None,
        )

    # Exact API Paging
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(limit), 200))

    # Projection
    projection_sql = _video_projection_sql(columns, has_overrides)

    query_sql = f"""
        SELECT {projection_sql}
        FROM videos v{join_overrides}{watch_join}{where_sql}
        ORDER BY {sort_sql}
        LIMIT %s OFFSET %s
    """
    fetch_limit = safe_limit + 1
    rows = conn.execute(query_sql, [*params, *sort_params, fetch_limit, safe_offset]).fetchall()
    # Unseeded offset=0 random draws preserve has_more=False for existing random-sample callers;
    # explicit-seed or paged random queries report true has_more across pages.
    unseeded_sample = sort == "random" and seed is None and not refresh and safe_offset == 0
    has_more = False if unseeded_sample else len(rows) > safe_limit
    rows = rows[:safe_limit]

    # Performer names and raw IDs batch lookup
    all_perf_names, all_perf_ids = _performer_lookup_keys(rows)
    perf_catalog_map = _lookup_performers_catalog(
        conn, tables, names=list(all_perf_names), raw_ids=list(all_perf_ids)
    )

    user_states: dict[str, dict[str, Any]] = {}
    if user_id:
        row_ids = [str(_row_val(row, "id") or "") for row in rows]
        user_states = _lookup_user_states(conn, tables, str(user_id), row_ids)

    items = [
        serialize_client_video(
            row,
            performers_catalog_map=perf_catalog_map,
            user_state=user_states.get(str(_row_val(row, "id") or "")),
        )
        for row in rows
    ]

    return PaginatedVideos(
        items=items,
        total_count=len(items) if total_count is None else total_count,
        offset=safe_offset,
        limit=safe_limit,
        has_more=has_more,
        seed=active_seed,
    )


def _resolve_video_detail_target(conn: Any, tables: set[str], clean_id: str) -> str | None:
    """Return the canonical video ID for a requested ID, or None when the video is hidden."""
    if "video_duplicate_decisions" not in tables:
        return clean_id
    row = conn.execute(
        "SELECT keeper_id FROM video_duplicate_decisions WHERE loser_id = %s AND state = 'active'",
        (clean_id,),
    ).fetchone()
    if not row:
        return clean_id
    keeper_id = str(row[0] if isinstance(row, (list, tuple)) else row["keeper_id"])
    # If keeper_id == loser_id, item was quarantined/hidden -> unavailable
    if keeper_id == clean_id:
        return None
    return keeper_id


def _fetch_video_detail_row(
    conn: Any,
    tables: set[str],
    columns: set[str],
    target_id: str,
    disabled_channel_ids: set[str] | None,
    config_sources: Sequence[dict[str, Any]] | None,
):
    """Fetch the visible canonical video row for detail views, or None."""
    has_overrides = "video_metadata_overrides" in tables

    disabled_set = _extract_disabled_channel_ids(
        configured=config_sources,
        explicit_disabled=disabled_channel_ids,
    )
    vis_conditions, vis_params = _build_visibility_conditions(
        tables,
        columns,
        disabled_channel_ids=disabled_set,
        table_alias="v",
        conn=conn,
    )

    conditions = ["v.id = %s"] + vis_conditions
    params: list[Any] = [target_id] + vis_params

    where_sql = " WHERE " + " AND ".join(conditions)
    join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""

    projection_sql = _video_projection_sql(columns, has_overrides)

    query_sql = f"SELECT {projection_sql} FROM videos v{join_overrides}{where_sql} LIMIT 1"
    return conn.execute(query_sql, params).fetchone()


def _lookup_video_performers_catalog(conn: Any, tables: set[str], row: Any) -> dict:
    """Map the performers stored on a video row to their vetted catalog entries."""
    perf_catalog_map = {}
    perfs = _json_value(_row_val(row, "performers"), [])
    if isinstance(perfs, list):
        names = []
        raw_ids = []
        for p in perfs:
            if isinstance(p, str) and p.strip():
                names.append(p.strip())
            elif isinstance(p, dict):
                if p.get("name") and str(p["name"]).strip():
                    names.append(str(p["name"]).strip())
                if p.get("id") and str(p["id"]).strip():
                    raw_ids.append(str(p["id"]).strip())
        perf_catalog_map = _lookup_performers_catalog(
            conn, tables, names=names, raw_ids=raw_ids
        )
    return perf_catalog_map


def query_catalog_video_detail(
    conn: Any,
    video_id: str,
    *,
    user_id: str | None = None,
    disabled_channel_ids: set[str] | None = None,
    config_sources: Sequence[dict[str, Any]] | None = None,
) -> VideoItem | None:
    """Query full video details by canonical ID, resolving duplicate merge aliases."""
    if not video_id or not str(video_id).strip():
        return None

    if hasattr(conn, "row_factory") and conn.row_factory is not Record:
        conn.row_factory = Record

    clean_id = str(video_id).strip()
    tables, columns = _tables_and_columns(conn)

    # 1. Alias Resolution for Merged Duplicates
    target_id = _resolve_video_detail_target(conn, tables, clean_id)
    if target_id is None:
        return None

    # 2. Query target canonical video using shared visibility conditions
    row = _fetch_video_detail_row(
        conn, tables, columns, target_id, disabled_channel_ids, config_sources,
    )
    if not row:
        return None

    # Performer catalog lookup
    perf_catalog_map = _lookup_video_performers_catalog(conn, tables, row)

    user_state = None
    if user_id:
        st_map = _lookup_user_states(conn, tables, str(user_id), [target_id])
        user_state = st_map.get(target_id)

    return serialize_client_video(
        row,
        performers_catalog_map=perf_catalog_map,
        user_state=user_state,
    )


def _recommendation_features(item: VideoItem) -> tuple[set[str], set[str], set[str], str]:
    def names(values: Sequence[str]) -> set[str]:
        return {value.strip().casefold() for value in values if value and value.strip()}

    return (names([p.id for p in item.performers]), names(item.categories),
            names(item.tags), (item.studio or "").strip().casefold())


def _recommendation_score(left: tuple, right: tuple) -> int:
    return (12 * bool(left[0] & right[0]) + 4 * min(2, len(left[1] & right[1]))
            + 2 * min(3, len(left[2] & right[2]))
            + 2 * bool(left[3] and left[3] == right[3]))


def _recent_recommendation_ids(conn: Any, tables: set[str], user_id: str, table: str, order: str, extra: str = "") -> list[str]:
    if table not in tables:
        return []
    result = conn.execute(
        f"SELECT video_id FROM {table} WHERE user_id = %s {extra} ORDER BY {order} DESC, video_id LIMIT 50",
        (user_id,),
    ).fetchall()
    result_ids = [str(_row_val(row, "video_id", row[0] if isinstance(row, tuple) else "")) for row in result]
    if not result_ids:
        return []
    aliases: dict[str, str] = {}
    if "video_sources" in tables:
        for row in conn.execute("SELECT source_id, video_id FROM video_sources WHERE is_active = 1 AND source_id = ANY(%s)", (result_ids,)).fetchall():
            aliases[str(row[0])] = str(row[1])
    if "video_duplicate_decisions" in tables:
        for row in conn.execute("SELECT loser_id, keeper_id FROM video_duplicate_decisions WHERE state = 'active' AND loser_id = ANY(%s)", (result_ids,)).fetchall():
            aliases[str(row[0])] = str(row[1])
    return [aliases.get(vid, vid) for vid in result_ids]


# The similar-videos candidate OR (every category/tag/studio/performer of the
# target) can match a large slice of the catalog on broad entries, so the pool
# is bounded in SQL before rows are materialized and serialized in Python.
# first_seen DESC feeds the ranking's recency tie-break first, keeping the
# candidates the score cannot separate — and the client ultimately sorts by —
# inside the bounded pool.
_SIMILAR_CANDIDATE_LIMIT = 3000


def _fetch_similar_pool(
    conn: Any,
    join: str,
    base_conditions: list[str],
    base_params: list[Any],
    fields: list[str],
    pool_clauses: list[str],
    pool_params: list[Any],
    order_by: str,
    limit: int,
) -> list[Any]:
    conds = [*base_conditions, "(" + " OR ".join(pool_clauses) + ")"]
    where = " WHERE " + " AND ".join(conds)
    return conn.execute(
        f"SELECT {', '.join(fields)} FROM videos v{join}{where} ORDER BY {order_by} LIMIT %s",
        [*base_params, *pool_params, limit],
    ).fetchall()


def _resolve_batch_performer_keys(  # noqa: C901
    conn: Any,
    tables: set[str],
    performers: Sequence[PerformerRef],
) -> tuple[list[str], list[str]]:
    raw_names: list[str] = []
    catalog_ids: list[str] = []
    for perf in performers:
        pid = (perf.id or "").strip()
        if pid.startswith("name:"):
            if pid[5:].strip():
                raw_names.append(pid[5:].strip())
        elif pid:
            catalog_ids.append(pid)
        elif perf.name and perf.name.strip():
            raw_names.append(perf.name.strip())

    all_ids = list(dict.fromkeys(catalog_ids))
    all_names_lower = [n.lower() for n in raw_names]
    if catalog_ids and "performer_catalog" in tables:
        for row in conn.execute(
            "SELECT id, name FROM performer_catalog WHERE id = ANY(%s) AND active = true",
            (catalog_ids,),
        ).fetchall():
            name_val = str(row[1] if isinstance(row, (list, tuple)) else row["name"])
            if name_val:
                all_names_lower.append(name_val.lower())
    if catalog_ids and "performer_catalog_aliases" in tables:
        for row in conn.execute(
            "SELECT c.id, c.name FROM performer_catalog_aliases a "
            "JOIN performer_catalog c ON c.id = a.performer_id "
            "WHERE a.performer_id = ANY(%s) AND a.approved = true AND c.active = true",
            (catalog_ids,),
        ).fetchall():
            cid = str(row[0] if isinstance(row, (list, tuple)) else row["id"])
            cname = str(row[1] if isinstance(row, (list, tuple)) else row["name"])
            if cid and cid not in all_ids:
                all_ids.append(cid)
            if cname:
                all_names_lower.append(cname.lower())
    return all_ids, list(dict.fromkeys(all_names_lower))


def _append_performers_batch_filter(
    clauses: list[str],
    params: list[Any],
    conn: Any,
    tables: set[str],
    columns: set[str],
    has_overrides: bool,
    performers: Sequence[PerformerRef],
) -> None:
    """Batch-resolve all performer refs in at most 2 SQL queries (eliminates N+1 for large casts)."""
    all_ids, all_names_lower = _resolve_batch_performer_keys(conn, tables, performers)
    if not all_names_lower and not all_ids:
        return

    perf_expr = _effective_value("performers", columns, has_overrides)
    json_match = f"""EXISTS (
        SELECT 1 FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
        ) elem
        WHERE (
            (jsonb_typeof(elem) = 'object' AND elem ->> 'id' = ANY(%s))
            OR (lower(COALESCE(elem ->> 'name', elem #>> '{{}}')) = ANY(%s))
        )
    )"""
    if "video_performers" in tables and all_names_lower:
        fast = "v.id IN (SELECT vp.video_id FROM video_performers vp WHERE lower(vp.performer_name) = ANY(%s))"
        if has_overrides:
            clauses.append(f"(CASE WHEN mo.fields ? 'performers' THEN {json_match} ELSE {fast} END)")
            params.extend([all_ids, all_names_lower, all_names_lower])
        else:
            clauses.append(fast)
            params.append(all_names_lower)
    else:
        clauses.append(json_match)
        params.extend([all_ids, all_names_lower])


def _similar_candidate_items(conn: Any, tables: set[str], columns: set[str], target: VideoItem, target_id: str, favorites: list[str], watched: list[str]) -> dict | None:  # noqa: C901
    disabled = _extract_disabled_channel_ids()
    conditions, params = _build_visibility_conditions(tables, columns, disabled_channel_ids=disabled, table_alias="v", conn=conn)
    overrides = "video_metadata_overrides" in tables
    join = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if overrides else ""
    fields = ["v.id", "v.first_seen", "v.duration"]
    fields.extend(f"{_effective_value(field, columns, overrides)} AS {field}"
                  for field in ("title", "plot", "studio", "categories", "tags", "performers"))
    if "channel_name" in columns:
        fields.append("v.channel_name")
    if "source_text" in columns:
        fields.append("v.source_text")
    if "source_filename" in columns:
        fields.append("v.source_filename")
    if "scene_match_external_id" in columns:
        fields.append("v.scene_match_external_id")

    default_order = "v.first_seen DESC NULLS LAST, v.id ASC"
    pools: list[tuple[list[str], list[Any], str, int]] = []

    if target.performers:
        p_clauses: list[str] = []
        p_params: list[Any] = []
        _append_performers_batch_filter(p_clauses, p_params, conn, tables, columns, overrides, target.performers)
        if p_clauses:
            pools.append((p_clauses, p_params, default_order, 400))

    if target.studio:
        s_clauses: list[str] = []
        s_params: list[Any] = []
        _append_exact_filters(s_clauses, s_params, None, None, target.studio, tables, columns, overrides, conn)
        if s_clauses:
            pools.append((s_clauses, s_params, default_order, 400))

    if target.categories or target.tags:
        ct_clauses: list[str] = []
        ct_params: list[Any] = []
        cats_lower = [c.strip().lower() for c in target.categories if c and c.strip()]
        if cats_lower:
            cat_expr = _effective_value("categories", columns, overrides)
            json_cat = (
                "EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                f"CASE WHEN jsonb_typeof({cat_expr}) = 'array' THEN {cat_expr} ELSE '[]'::jsonb END"
                ") elem WHERE lower(trim(elem)) = ANY(%s))"
            )
            if "video_categories" in tables and _categories_mirror_complete(conn):
                fast_cat = "v.id IN (SELECT vc.video_id FROM video_categories vc WHERE lower(vc.category) = ANY(%s))"
                if overrides:
                    ct_clauses.append(f"(CASE WHEN mo.fields ? 'categories' THEN {json_cat} ELSE {fast_cat} END)")
                    ct_params.extend([cats_lower, cats_lower])
                else:
                    ct_clauses.append(fast_cat)
                    ct_params.append(cats_lower)
            else:
                ct_clauses.append(json_cat)
                ct_params.append(cats_lower)
        tags_lower = [t.strip().lower() for t in target.tags if t and t.strip()]
        if tags_lower:
            tag_expr = _effective_value("tags", columns, overrides)
            ct_clauses.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                f"CASE WHEN jsonb_typeof({tag_expr}) = 'array' THEN {tag_expr} ELSE '[]'::jsonb END"
                ") elem WHERE lower(trim(elem)) = ANY(%s))"
            )
            ct_params.append(tags_lower)
        if ct_clauses:
            pools.append((ct_clauses, ct_params, default_order, 500))

    title_tokens = sorted(tokenize_text(target.title), key=len, reverse=True)
    if len(title_tokens) >= 2 and "title" in columns:
        title_expr = _effective_value("title", columns, overrides)
        t_clauses: list[str] = []
        t_params: list[Any] = []
        for tok in title_tokens[:2]:
            t_clauses.append(f"{title_expr} ILIKE %s ESCAPE '\\'")
            t_params.append(f"%{_escape_like_pattern(tok)}%")
        pools.append((t_clauses, t_params, default_order, 300))

    if target.channel_name and "channel_name" in columns:
        ch_clause = ["lower(btrim(COALESCE(v.channel_name, ''))) = lower(%s)"]
        pools.append((ch_clause, [target.channel_name], default_order, 200))
        pools.append((ch_clause, [target.channel_name], "v.first_seen ASC NULLS LAST, v.id ASC", 100))

    if not pools:
        return None

    rows_by_id: dict[str, Any] = {}
    for pool_clauses, pool_params, order_by, pool_limit in pools:
        pool_rows = _fetch_similar_pool(
            conn, join, conditions, params, fields, pool_clauses, pool_params, order_by, pool_limit,
        )
        for row in pool_rows:
            vid = str(_row_val(row, "id") or "")
            if vid and vid not in rows_by_id:
                rows_by_id[vid] = row

    pref_ids = [vid for vid in dict.fromkeys([target_id, *favorites, *watched]) if vid and vid not in rows_by_id]
    if pref_ids:
        for row in _fetch_similar_pool(
            conn, join, conditions, params, fields, ["v.id = ANY(%s)"], [pref_ids], default_order, len(pref_ids),
        ):
            vid = str(_row_val(row, "id") or "")
            if vid and vid not in rows_by_id:
                rows_by_id[vid] = row

    rows = list(rows_by_id.values())
    names, ids = _performer_lookup_keys(rows)
    performers = _lookup_performers_catalog(conn, tables, names=list(names), raw_ids=list(ids))
    items = {}
    for row in rows:
        item = serialize_client_video(row, performers_catalog_map=performers)
        ext_id = _row_val(row, "scene_match_external_id")
        items[item.id] = (extract_video_features(item, external_id=str(ext_id) if ext_id else None), item.date_added or "")
    return items


def _recommendation_profile(video_ids: list[str], features: dict) -> tuple[set[str], set[str], set[str], set[str]]:
    combined: tuple[set[str], set[str], set[str], set[str]] = (set(), set(), set(), set())
    for vid in video_ids:
        if vid in features:
            entry = features[vid]
            if isinstance(entry, Mapping):
                combined[0].update(entry["performers"])
                combined[1].update(entry["categories"])
                combined[2].update(entry["tags"])
                if entry["studio"]:
                    combined[3].add(entry["studio"])
            else:
                for index in range(3):
                    combined[index].update(entry[index])
                if entry[3]:
                    combined[3].add(entry[3])
    return combined


def _matches_recommendation_profile(item_features: tuple, user_features: tuple) -> bool:
    return any(item_features[i] & user_features[i] for i in range(3)) or bool(item_features[3] and item_features[3] in user_features[3])


def _load_similar_results(conn, tables, columns, user_id, selected_ids, reasons_map: Mapping[str, list[str]] | None = None):
    if not selected_ids:
        return []
    overrides = "video_metadata_overrides" in tables
    join = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if overrides else ""
    rows = conn.execute(f"SELECT {_video_projection_sql(columns, overrides)} FROM videos v{join} WHERE v.id = ANY(%s)", (selected_ids,)).fetchall()
    names, ids = _performer_lookup_keys(rows)
    performers = _lookup_performers_catalog(conn, tables, names=list(names), raw_ids=list(ids))
    states = _lookup_user_states(conn, tables, user_id, selected_ids)
    selected = {}
    for row in rows:
        item = serialize_client_video(row, performers_catalog_map=performers, user_state=states.get(str(_row_val(row, "id") or "")))
        if reasons_map and item.id in reasons_map and reasons_map[item.id]:
            item = replace(item, reasons=list(reasons_map[item.id]))
        selected[item.id] = item
    return [selected[vid] for vid in selected_ids if vid in selected]


def query_similar_videos(conn: Any, video_id: str, *, user_id: str, limit: int = 12) -> list[VideoItem] | None:
    """Rank visible canonical catalog items against the current item and recent preferences."""
    if hasattr(conn, "row_factory") and conn.row_factory is not Record:
        conn.row_factory = Record
    tables, columns = _tables_and_columns(conn)
    target_id = _resolve_video_detail_target(conn, tables, video_id)
    if target_id is None:
        return None
    target_row = _fetch_video_detail_row(conn, tables, columns, target_id, None, None)
    if target_row is None:
        return None
    target = serialize_client_video(target_row, performers_catalog_map=_lookup_video_performers_catalog(conn, tables, target_row))

    favorites = _recent_recommendation_ids(conn, tables, user_id, "client_user_favorites", "created_at")
    watched = _recent_recommendation_ids(conn, tables, user_id, "client_user_watch_progress", "last_watched_at", "AND last_watched_at >= now() - interval '90 days' AND (is_played OR played_percentage >= 80)")
    items = _similar_candidate_items(conn, tables, columns, target, target_id, favorites, watched)
    if items is None:
        return []
    if not items:
        return None
    viewed = set()
    if "client_user_watch_progress" in tables:
        viewed = set(_lookup_progress_map(conn, user_id, list(items), "video_sources" in tables, "video_duplicate_decisions" in tables))
    features = {vid: item[0] for vid, item in items.items()}
    favorite_features = _recommendation_profile(favorites, features)
    watch_features = _recommendation_profile(watched, features)
    hidden = lookup_hidden_ids(conn, tables, user_id, list(items))
    scored = []
    target_feat = features.get(target_id) or extract_video_features(target)
    for vid, (_, date_added) in items.items():
        if vid == target_id or vid in hidden:
            continue
        score, reasons = score_related_candidate(
            target_feat,
            features[vid],
            favorite_profile=favorite_features,
            watch_profile=watch_features,
        )
        if score <= 0:
            continue
        scored.append((vid in viewed, score, date_added, vid, reasons, features[vid]))
    ranked = diversify_and_rank(scored, limit=max(1, min(limit, 24)))
    selected_ids = [vid for vid, _ in ranked]
    reasons_map = dict(ranked)
    return _load_similar_results(conn, tables, columns, user_id, selected_ids, reasons_map=reasons_map)


# ---------------------------------------------------------------------------
# Core Channels Queries: Catalog & Detail
# ---------------------------------------------------------------------------

def _fetch_source_aware_channel_counts(
    conn: Any,
    tables: set[str],
    columns: set[str],
    *,
    disabled_channel_ids: set[str] | None = None,
    config_sources: Sequence[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Return the channel counts, reusing the shared snapshot for one TTL."""
    disabled_set = _extract_disabled_channel_ids(
        configured=config_sources,
        explicit_disabled=disabled_channel_ids,
    )
    key = _catalog_result_cache_key(
        conn, "channel_counts", tuple(sorted(disabled_set))
    )
    cached = _catalog_result_cache_get(key)
    if cached is not None:
        return cached
    counts = _fetch_source_aware_channel_counts_uncached(
        conn,
        tables,
        columns,
        disabled_channel_ids=disabled_channel_ids,
        config_sources=config_sources,
    )
    _catalog_result_cache_put(key, dict(counts))
    return counts


def _fetch_source_aware_channel_counts_uncached(
    conn: Any,
    tables: set[str],
    columns: set[str],
    *,
    disabled_channel_ids: set[str] | None = None,
    config_sources: Sequence[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Calculate deduplicated canonical video counts grouped by canonical channel ID."""
    if hasattr(conn, "row_factory") and conn.row_factory is not Record:
        conn.row_factory = Record

    has_sources = "video_sources" in tables

    disabled_set = _extract_disabled_channel_ids(
        configured=config_sources,
        explicit_disabled=disabled_channel_ids,
    )
    disabled_canons = {canonical_channel_id(d) for d in disabled_set}

    vis_conditions, vis_params = _build_visibility_conditions(
        tables,
        columns,
        disabled_channel_ids=disabled_set if disabled_set else None,
        table_alias="v",
        conn=conn,
    )
    where_vis = (" WHERE " + " AND ".join(vis_conditions)) if vis_conditions else ""

    source_branch = ""
    if has_sources:
        source_branch = """
        UNION
        SELECT
            vs.video_id,
            vs.channel_id
        FROM video_sources vs
        JOIN visible_videos vv ON vv.id = vs.video_id
        WHERE vs.provider = 'telegram'
          AND vs.is_active = 1
          AND vs.channel_id IS NOT NULL
          AND vs.channel_id != ''
        """

    # The statements below always carry parameters (possibly an empty list), so
    # every literal percent has to be doubled for psycopg's placeholder parser.
    like_pattern = "telegram:%%"

    sql = f"""
    WITH visible_videos AS (
        SELECT v.id
        FROM videos v
        {where_vis}
    ),
    primary_channel_memberships AS (
        SELECT
            vv.id AS video_id,
            split_part(split_part(vv.id, ':', 2), ':', 1) AS channel_id
        FROM visible_videos vv
        WHERE vv.id LIKE '{like_pattern}'
    ),
    all_memberships AS (
        SELECT video_id, channel_id FROM primary_channel_memberships
        WHERE channel_id IS NOT NULL AND channel_id != ''
        {source_branch}
    )
    SELECT
        CASE
            WHEN btrim(channel_id) LIKE '-100%%' THEN substr(btrim(channel_id), 5)
            ELSE ltrim(btrim(channel_id), '-')
        END AS canonical_channel_id,
        count(DISTINCT video_id) AS video_count
    FROM all_memberships
    GROUP BY 1
    """

    # The aggregation runs in PostgreSQL: a catalog of this size has tens of
    # thousands of (video, channel) pairs, and streaming them to Python just to
    # count them dominated the request (~295 ms). ``canonical_channel_id`` is a
    # pure string normalisation, so the SQL expression mirrors the Python helper.
    rows = conn.execute(sql, vis_params).fetchall()

    canon_counts: dict[str, int] = {}
    for r in rows:
        canon_cid = str(
            r[0] if isinstance(r, (list, tuple)) else r["canonical_channel_id"]
        ).strip()
        count = int(r[1] if isinstance(r, (list, tuple)) else r["video_count"])
        if not canon_cid:
            continue
        if disabled_canons and canon_cid in disabled_canons:
            continue
        canon_counts[canon_cid] = canon_counts.get(canon_cid, 0) + count

    return canon_counts


def query_catalog_channels(
    conn: Any,
    *,
    config_sources: Sequence[dict[str, Any]] | None = None,
    disabled_channel_ids: set[str] | None = None,
    q: str | None = None,
    sort: str = "title",
    direction: str | None = None,
    offset: int = 0,
    limit: int = 50,
    base_artwork_url: str = "/api/v1/artwork",
) -> PaginatedChannels:
    """Query paginated registered Telegram source channels with active counts."""
    if hasattr(conn, "row_factory") and conn.row_factory is not Record:
        conn.row_factory = Record

    tables, columns = _tables_and_columns(conn)
    configured = _get_configured_channel_metadata(config_sources)

    # Disabled channels from config to prevent leakage via counts
    disabled_from_config = _extract_disabled_channel_ids(
        configured=configured,
        explicit_disabled=disabled_channel_ids,
    )
    disabled_canons = {canonical_channel_id(d) for d in disabled_from_config}

    canon_counts = _fetch_source_aware_channel_counts(
        conn,
        tables,
        columns,
        disabled_channel_ids=disabled_from_config if disabled_from_config else None,
        config_sources=configured,
    )

    channel_items: list[ChannelItem] = []
    seen_canons: set[str] = set()

    # Process configured channels first (deduplicating configured aliases for stable representation)
    for ch in configured:
        ch_id = str(ch.get("id") or "").strip()
        if not ch_id:
            continue
        canon = canonical_channel_id(ch_id)
        if canon in seen_canons:
            continue
        seen_canons.add(canon)

        title = str(ch.get("studio") or ch.get("title") or ch_id)
        is_enabled = bool(ch.get("enabled", True))
        if not is_enabled or canon in disabled_canons or ch_id in disabled_from_config:
            is_enabled = False
            v_count = 0
        else:
            v_count = canon_counts.get(canon, 0)
        icon_url = f"{base_artwork_url}/channel/{quote(ch_id, safe='')}"

        channel_items.append(
            ChannelItem(
                id=ch_id,
                title=title,
                description=None,  # Do not expose unvetted configured descriptions
                video_count=v_count,
                icon_url=icon_url,
                is_enabled=is_enabled,
            )
        )

    # Include any active channels present in DB counts but omitted from config (using canonical totals)
    for canon, v_count in canon_counts.items():
        if canon not in seen_canons and v_count > 0:
            seen_canons.add(canon)
            channel_items.append(
                ChannelItem(
                    id=canon,
                    title=f"Channel {canon}",
                    description=None,
                    video_count=v_count,
                    icon_url=f"{base_artwork_url}/channel/{quote(canon, safe='')}",
                    is_enabled=True,
                )
            )

    needle = (q or "").strip().casefold()
    channel_items = [channel for channel in channel_items if needle in channel.title.casefold()]

    # Sort channels
    channel_items.sort(key=lambda c: (c.title.lower(), c.id))
    if sort == "video_count":
        channel_items.sort(key=lambda c: c.video_count, reverse=direction != "asc")
    elif direction == "desc":
        channel_items.sort(key=lambda c: c.title.lower(), reverse=True)

    total_count = len(channel_items)
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(limit), 200))
    paged_items = channel_items[safe_offset : safe_offset + safe_limit]
    has_more = (safe_offset + len(paged_items)) < total_count

    return PaginatedChannels(
        items=paged_items,
        total_count=total_count,
        offset=safe_offset,
        limit=safe_limit,
        has_more=has_more,
    )


def query_catalog_channel_detail(
    conn: Any,
    channel_id: str,
    *,
    config_sources: Sequence[dict[str, Any]] | None = None,
    disabled_channel_ids: set[str] | None = None,
    base_artwork_url: str = "/api/v1/artwork",
) -> ChannelItem | None:
    """Query details and active video count for a single Telegram source channel."""
    if not channel_id or not str(channel_id).strip():
        return None

    clean_cid = str(channel_id).strip()
    canon_cid = canonical_channel_id(clean_cid)
    aliases = list(channel_aliases(clean_cid))

    tables, columns = _tables_and_columns(conn)
    configured = _get_configured_channel_metadata(config_sources)

    disabled_from_config = _extract_disabled_channel_ids(
        configured=configured,
        explicit_disabled=disabled_channel_ids,
    )
    disabled_canons = {canonical_channel_id(d) for d in disabled_from_config}

    canon_counts = _fetch_source_aware_channel_counts(
        conn,
        tables,
        columns,
        disabled_channel_ids=disabled_from_config if disabled_from_config else None,
        config_sources=configured,
    )

    v_count = canon_counts.get(canon_cid, 0)

    target_conf = None
    for ch in configured:
        cid = str(ch.get("id") or "").strip()
        if cid in aliases or canonical_channel_id(cid) == canon_cid:
            target_conf = ch
            break

    is_disabled_channel = (
        (target_conf is not None and target_conf.get("enabled") is False)
        or canon_cid in disabled_canons
        or clean_cid in disabled_from_config
    )

    if target_conf is None and (v_count == 0 or is_disabled_channel):
        return None

    # Stable ID strictly matches list representation (configured id or canonical id)
    stable_id = str(target_conf.get("id") or canon_cid).strip() if target_conf else canon_cid

    title = str(
        (target_conf.get("studio") or target_conf.get("title") if target_conf else None)
        or f"Channel {canon_cid}"
    )
    is_enabled = False if is_disabled_channel else (bool(target_conf.get("enabled", True)) if target_conf else True)
    if not is_enabled:
        v_count = 0
    icon_url = f"{base_artwork_url}/channel/{quote(stable_id, safe='')}"

    return ChannelItem(
        id=stable_id,
        title=title,
        description=None,  # Do not expose unvetted configured descriptions
        video_count=v_count,
        icon_url=icon_url,
        is_enabled=is_enabled,
    )


# ---------------------------------------------------------------------------
# Taxonomy Queries: Categories, Studios, Tags, Performers
# ---------------------------------------------------------------------------

def _performers_lateral_sql(
    tables: set[str],
    columns: set[str],
    has_overrides: bool,
) -> tuple[str, str, str]:
    """Return the ``FROM videos ... perf`` block that unnests performer names.

    Both the performer total, the performer page and the materialised
    ``performer_stats`` refresh read the catalog through this one block so their
    canonical ids and display names can never drift apart.
    """
    perf_expr = _effective_value("performers", columns, has_overrides)
    join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""

    cat_join = ""
    cat_alias_join = ""
    cat_id_expr = "COALESCE(NULLIF(elem.raw_id, ''), 'name:' || elem.raw_name)"
    cat_name_expr = "COALESCE(NULLIF(elem.raw_name, ''), elem.raw_id)"

    if "performer_catalog" in tables:
        cat_join = """
            LEFT JOIN LATERAL (
                SELECT pc.id AS id, pc.name AS name
                FROM performer_catalog pc
                WHERE (
                    (elem.raw_id IS NOT NULL AND elem.raw_id <> '' AND pc.id = elem.raw_id)
                    OR (
                        (elem.raw_id IS NULL OR elem.raw_id = '')
                        AND elem.raw_name IS NOT NULL AND elem.raw_name <> ''
                        AND lower(pc.name) = lower(elem.raw_name)
                        AND pc.active = true
                    )
                )
                ORDER BY CASE WHEN elem.raw_id IS NOT NULL AND elem.raw_id <> '' AND pc.id = elem.raw_id THEN 0 ELSE 1 END, pc.id ASC
                LIMIT 1
            ) cat ON true
        """
        cat_id_expr = "COALESCE(cat.id, NULLIF(elem.raw_id, ''), 'name:' || elem.raw_name)"
        cat_name_expr = "COALESCE(cat.name, NULLIF(elem.raw_name, ''), elem.raw_id)"

        if "performer_catalog_aliases" in tables:
            cat_alias_join = """
                LEFT JOIN LATERAL (
                    SELECT c.id AS id, c.name AS name
                    FROM performer_catalog_aliases a
                    JOIN performer_catalog c ON c.id = a.performer_id
                    WHERE c.active = true AND a.approved = true
                      AND (
                          (elem.raw_id IS NOT NULL AND elem.raw_id <> '' AND a.performer_id = elem.raw_id)
                          OR (
                              (elem.raw_id IS NULL OR elem.raw_id = '')
                              AND elem.raw_name IS NOT NULL AND elem.raw_name <> ''
                              AND lower(a.alias) = lower(elem.raw_name)
                          )
                      )
                    ORDER BY CASE WHEN elem.raw_id IS NOT NULL AND a.performer_id = elem.raw_id THEN 0 ELSE 1 END, c.id ASC, a.id ASC
                    LIMIT 1
                ) cat_alias ON cat.id IS NULL
            """
            cat_id_expr = "COALESCE(cat.id, cat_alias.id, NULLIF(elem.raw_id, ''), 'name:' || elem.raw_name)"
            cat_name_expr = "COALESCE(cat.name, cat_alias.name, NULLIF(elem.raw_name, ''), elem.raw_id)"

    from_sql = f"""
        videos v{join_overrides},
        LATERAL (
            SELECT
                elem.raw_id,
                elem.raw_name,
                {cat_id_expr} AS canonical_id,
                {cat_name_expr} AS canonical_name
            FROM (
                SELECT
                    elem_json->>'id' AS raw_id,
                    CASE
                        WHEN jsonb_typeof(elem_json) = 'string' THEN trim(elem_json#>>'{{}}')
                        ELSE trim(elem_json->>'name')
                    END AS raw_name
                FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                ) elem_json
            ) elem
            {cat_join}
            {cat_alias_join}
            WHERE elem.raw_name IS NOT NULL AND elem.raw_name <> ''
        ) perf
    """
    return from_sql, cat_id_expr, cat_name_expr


_PERFORMER_STATS_REFRESH_LOCK = threading.Lock()


def _ensure_performer_stats(conn: Any) -> dict[str, Any] | None:
    """Return the fresh stats state, materialising it at most once at a time.

    The first read after a deploy or a configuration change has to rebuild the
    table. Concurrent client requests would each rebuild it, so the check is
    repeated under the lock and the followers simply read the result of the
    leader. A lock per process is enough: a second worker rebuilding once more is
    rare and harmless, a thundering herd on every cold page is not.
    """
    state = performer_stats_state(conn)
    if state is not None and state["config_fingerprint"] == _performer_stats_fingerprint():
        return state
    with _PERFORMER_STATS_REFRESH_LOCK:
        state = performer_stats_state(conn)
        if state is not None and state["config_fingerprint"] == _performer_stats_fingerprint():
            return state
        try:
            refresh_performer_stats(conn)
        except Exception:
            logger.debug("Could not refresh performer_stats", exc_info=True)
            return None
        return performer_stats_state(conn)


def _performers_page_from_stats(
    conn: Any,
    tables: set[str],
    *,
    q: str | None,
    letter: str | None,
    photo_only: bool,
    sort: str,
    direction: str | None,
    offset: int,
    limit: int,
    base_artwork_url: str,
) -> "PaginatedPerformers | None":
    """Serve the list from performer_stats, refreshing it when missing or stale."""
    if PERFORMER_STATS_TABLE not in tables:
        return None
    state = _ensure_performer_stats(conn)
    if state is None:
        return None
    return _query_performers_from_stats(
        conn, tables, q=q, letter=letter, photo_only=photo_only, sort=sort,
        direction=direction, offset=offset, limit=limit,
        base_artwork_url=base_artwork_url,
    )


def _build_performer_legacy_filters(
    conn: Any,
    tables: set[str],
    columns: set[str],
    has_overrides: bool,
    *,
    q: str | None,
    letter: str | None,
) -> tuple[str, str, list[Any]]:
    disabled_set = _extract_disabled_channel_ids()
    conditions, params = _build_visibility_conditions(
        tables, columns, disabled_channel_ids=disabled_set or None, table_alias="v", conn=conn
    )
    from_sql, _cat_id_expr, _cat_name_expr = _performers_lateral_sql(
        tables, columns, has_overrides
    )
    elem_conds: list[str] = []
    elem_params: list[Any] = []

    if q and q.strip():
        elem_conds.append("(perf.canonical_name ILIKE %s ESCAPE '\\' OR perf.raw_name ILIKE %s ESCAPE '\\')")
        pattern = f"%{_escape_like_pattern(q.strip())}%"
        elem_params.extend([pattern, pattern])

    if letter and letter.strip():
        elem_conds.append("perf.canonical_name ILIKE %s ESCAPE '\\'")
        elem_params.append(f"{_escape_like_pattern(letter.strip())}%")

    all_conds = list(conditions) + elem_conds
    where_sql = ("WHERE " + " AND ".join(all_conds)) if all_conds else ""
    all_params = list(params) + elem_params
    return from_sql, where_sql, all_params


def _legacy_performer_refs(
    rows: list[tuple[str, str, int]],
    states: dict[tuple[str, str], tuple[bool, int]],
    artwork_base: str,
) -> list[PerformerRef]:
    result = []
    for performer_id, performer_name, video_count in rows:
        has_photo = states.get((performer_id, performer_name), (False, 0))[0]
        result.append(
            PerformerRef(
                id=performer_id,
                name=performer_name,
                photo_url=(
                    f"{artwork_base}/performer/{quote(performer_id, safe='')}"
                    if has_photo and artwork_base
                    else None
                ),
                video_count=video_count,
            )
        )
    return result


def _unpack_legacy_performer_row(row: Any) -> tuple[str, str, int]:
    performer_id = str(row[0] if isinstance(row, (list, tuple)) else row["id"]).strip()
    performer_name = str(row[1] if isinstance(row, (list, tuple)) else row["name"]).strip()
    video_count = int(row[2] if isinstance(row, (list, tuple)) else row["video_count"])
    return performer_id, performer_name, video_count


def _sort_legacy_performers(
    all_rows: list[tuple[str, str, int]],
    states: dict[tuple[str, str], tuple[bool, int]],
    sort: str,
    direction: str | None,
) -> None:
    if sort == "photo_count":
        all_rows.sort(key=lambda row: (row[1], row[0]))
        all_rows.sort(
            key=lambda row: states.get((row[0], row[1]), (False, 0))[1],
            reverse=(direction != "asc"),
        )
        return
    if sort in ("video_count", "count"):
        all_rows.sort(key=lambda row: (row[1], row[0]))
        all_rows.sort(key=lambda row: row[2], reverse=(direction != "asc"))
        return
    all_rows.sort(key=lambda row: row[0])
    if direction == "desc":
        all_rows.sort(key=lambda row: row[2], reverse=True)
        all_rows.sort(key=lambda row: row[1], reverse=True)
    else:
        all_rows.sort(key=lambda row: row[1])


def _query_performers_legacy_paged(
    conn: Any,
    tables: set[str],
    from_sql: str,
    where_sql: str,
    all_params: list[Any],
    *,
    sort: str,
    direction: str | None,
    offset: int,
    limit: int,
    media_root: Path,
    artwork_base: str,
) -> PaginatedPerformers:
    count_sql = f"""
        SELECT COUNT(DISTINCT perf.canonical_id)
        FROM {from_sql}
        {where_sql}
    """
    total_count = _catalog_total(conn, count_sql, all_params)
    if sort in ("video_count", "count"):
        dir_sql = "ASC" if direction == "asc" else "DESC"
        order_sql = f"video_count {dir_sql}, perf.canonical_name ASC, perf.canonical_id ASC"
    else:
        dir_sql = "DESC" if direction == "desc" else "ASC"
        order_sql = f"perf.canonical_name {dir_sql}, video_count DESC, perf.canonical_id ASC"
    items_sql = f"""
        SELECT
            perf.canonical_id AS id,
            perf.canonical_name AS name,
            COUNT(DISTINCT v.id) AS video_count
        FROM {from_sql}
        {where_sql}
        GROUP BY perf.canonical_id, perf.canonical_name
        ORDER BY {order_sql}
        LIMIT %s OFFSET %s
    """
    rows = conn.execute(items_sql, all_params + [limit, offset]).fetchall()
    page_rows = [_unpack_legacy_performer_row(r) for r in rows]
    states = _performer_photo_states(
        conn, tables, [(pid, name) for pid, name, _ in page_rows], media_root,
    ) if "performer_photos" in tables else {}
    items = _legacy_performer_refs(page_rows, states, artwork_base)
    return PaginatedPerformers(
        items=items,
        total_count=total_count,
        offset=offset,
        limit=limit,
        has_more=(offset + len(items) < total_count),
    )


def _query_performers_legacy_full(
    conn: Any,
    tables: set[str],
    from_sql: str,
    where_sql: str,
    all_params: list[Any],
    *,
    photo_only: bool,
    sort: str,
    direction: str | None,
    offset: int,
    limit: int,
    media_root: Path,
    artwork_base: str,
) -> PaginatedPerformers:
    all_sql = f"""
        SELECT
            perf.canonical_id AS id,
            perf.canonical_name AS name,
            COUNT(DISTINCT v.id) AS video_count
        FROM {from_sql}
        {where_sql}
        GROUP BY perf.canonical_id, perf.canonical_name
    """
    raw_rows = conn.execute(all_sql, all_params).fetchall()
    all_rows: list[tuple[str, str, int]] = []
    seen_profile: set[tuple[str, str]] = set()
    for r in raw_rows:
        performer_id, performer_name, video_count = _unpack_legacy_performer_row(r)
        key = (performer_id, performer_name)
        if key in seen_profile:
            continue
        seen_profile.add(key)
        all_rows.append((performer_id, performer_name, video_count))
    states = _performer_photo_states(
        conn, tables, [(pid, name) for pid, name, _ in all_rows], media_root,
    ) if "performer_photos" in tables else {}
    if photo_only:
        all_rows = [row for row in all_rows if states.get((row[0], row[1]), (False, 0))[0]]
    _sort_legacy_performers(all_rows, states, sort, direction)
    total_count = len(all_rows)
    page_rows = all_rows[offset:offset + limit]
    items = _legacy_performer_refs(page_rows, states, artwork_base)
    return PaginatedPerformers(
        items=items,
        total_count=total_count,
        offset=offset,
        limit=limit,
        has_more=(offset + len(items) < total_count),
    )


def query_catalog_performers(
    conn: Any,
    *,
    q: str | None = None,
    letter: str | None = None,
    photo_only: bool = False,
    sort: str = "name",
    direction: str | None = None,
    offset: int = 0,
    limit: int = 50,
    base_artwork_url: str = "/api/v1/artwork",
) -> PaginatedPerformers:
    """List performers with bounded pagination, optional filters, and movie counts."""
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    tables = _get_existing_tables(conn)
    columns = _get_table_columns(conn, "videos")
    has_overrides = "video_metadata_overrides" in tables

    stats_page = _performers_page_from_stats(
        conn, tables, q=q, letter=letter, photo_only=photo_only, sort=sort,
        direction=direction, offset=offset, limit=limit,
        base_artwork_url=base_artwork_url,
    )
    if stats_page is not None:
        return stats_page

    from_sql, where_sql, all_params = _build_performer_legacy_filters(
        conn, tables, columns, has_overrides, q=q, letter=letter,
    )
    media_root = performer_photo_files.current_media_root()
    artwork_base = base_artwork_url.rstrip("/")

    # Photo filtering and photo_count ordering must happen before pagination.
    if not (photo_only or sort == "photo_count"):
        return _query_performers_legacy_paged(
            conn, tables, from_sql, where_sql, all_params,
            sort=sort, direction=direction, offset=offset, limit=limit,
            media_root=media_root, artwork_base=artwork_base,
        )
    return _query_performers_legacy_full(
        conn, tables, from_sql, where_sql, all_params,
        photo_only=photo_only, sort=sort, direction=direction,
        offset=offset, limit=limit, media_root=media_root, artwork_base=artwork_base,
    )


def _lookup_vetted_performer_by_name(conn: Any, tables: set[str], raw_name: str) -> tuple[str, str] | None:
    """Find an active vetted performer by display name or approved alias. Returns (id, name) or None."""
    if "performer_catalog" in tables:
        row = conn.execute(
            """
                SELECT id, name FROM performer_catalog
                WHERE lower(name) = lower(%s) AND active = true
                ORDER BY CASE WHEN name = %s THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
            (raw_name, raw_name),
        ).fetchone()
        if row:
            return (
                str(row[0] if isinstance(row, (list, tuple)) else row["id"]).strip(),
                str(row[1] if isinstance(row, (list, tuple)) else row["name"]).strip(),
            )
    if "performer_catalog" in tables and "performer_catalog_aliases" in tables:
        arow = conn.execute(
            """
                    SELECT c.id, c.name
                    FROM performer_catalog_aliases a
                    JOIN performer_catalog c ON c.id = a.performer_id
                    WHERE lower(a.alias) = lower(%s)
                      AND a.approved = true AND c.active = true
                    ORDER BY CASE WHEN a.alias = %s THEN 0 ELSE 1 END, c.id ASC, a.id ASC
                    LIMIT 1
                    """,
            (raw_name, raw_name),
        ).fetchone()
        if arow:
            return (
                str(arow[0] if isinstance(arow, (list, tuple)) else arow["id"]).strip(),
                str(arow[1] if isinstance(arow, (list, tuple)) else arow["name"]).strip(),
            )
    return None


def _lookup_vetted_performer_by_id(conn: Any, tables: set[str], lookup_id: str) -> tuple[str, str] | None:
    """Find an active vetted performer by catalog ID or approved alias. Returns (id, name) or None."""
    if "performer_catalog" in tables:
        row = conn.execute(
            """
                SELECT id, name FROM performer_catalog
                WHERE id = %s AND active = true
                ORDER BY id ASC
                LIMIT 1
                """,
            (lookup_id,),
        ).fetchone()
        if row:
            return (
                str(row[0] if isinstance(row, (list, tuple)) else row["id"]).strip(),
                str(row[1] if isinstance(row, (list, tuple)) else row["name"]).strip(),
            )
    if "performer_catalog" in tables and "performer_catalog_aliases" in tables:
        arow = conn.execute(
            """
                    SELECT c.id, c.name
                    FROM performer_catalog_aliases a
                    JOIN performer_catalog c ON c.id = a.performer_id
                    WHERE a.performer_id = %s
                      AND a.approved = true AND c.active = true
                    ORDER BY c.id ASC, a.id ASC
                    LIMIT 1
                    """,
            (lookup_id,),
        ).fetchone()
        if arow:
            return (
                str(arow[0] if isinstance(arow, (list, tuple)) else arow["id"]).strip(),
                str(arow[1] if isinstance(arow, (list, tuple)) else arow["name"]).strip(),
            )
    return None


def _lookup_unresolved_performer_name(conn: Any, join_overrides: str, perf_expr: str, lookup_id: str) -> str | None:
    """Return the display name stored with an unresolved raw performer ID in videos, or None."""
    # Check if this raw ID exists as an unresolved raw ID in videos
    v_row = conn.execute(
        f"""
                SELECT elem ->> 'name'
                FROM videos v{join_overrides},
                LATERAL jsonb_array_elements(
                    CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                ) elem
                WHERE jsonb_typeof(elem) = 'object'
                  AND elem ->> 'id' = %s
                  AND elem ->> 'name' IS NOT NULL
                  AND elem ->> 'name' <> ''
                ORDER BY v.id ASC
                LIMIT 1
                """,
        (lookup_id,),
    ).fetchone()
    if not v_row:
        return None
    return str(v_row[0] if isinstance(v_row, (list, tuple)) else v_row["name"]).strip()


def _resolve_performer_identity(
    conn: Any,
    tables: set[str],
    clean_id: str,
    join_overrides: str,
    perf_expr: str,
) -> tuple[str | None, str | None, bool] | None:
    """Resolve a requested performer ID or name to (canonical_id, canonical_name, is_vetted).

    Returns None when the requested ID is unknown and matches no video, which callers report as 404.
    """
    is_explicit_name = clean_id.startswith("name:")
    if is_explicit_name:
        raw_name = clean_id[5:].strip()
        lookup_id = None
    else:
        lookup_id = clean_id
        raw_name = None

    canonical_id: str | None = None
    canonical_name: str | None = None
    is_vetted = False

    if is_explicit_name and raw_name:
        # Explicit name: lookup by name or alias in vetted catalog
        resolved = _lookup_vetted_performer_by_name(conn, tables, raw_name)
        if resolved:
            canonical_id, canonical_name = resolved
            is_vetted = True

        if not canonical_name:
            canonical_id = f"name:{raw_name}"
            canonical_name = raw_name
    elif lookup_id:
        # ID-only lookup: do NOT match on display name or aliases of different people!
        resolved = _lookup_vetted_performer_by_id(conn, tables, lookup_id)
        if resolved:
            canonical_id, canonical_name = resolved
            is_vetted = True

        if not canonical_name:
            unresolved_name = _lookup_unresolved_performer_name(conn, join_overrides, perf_expr, lookup_id)
            if unresolved_name is None:
                # Unmatched ID not found in catalog and not found in any video: 404
                return None
            canonical_id = lookup_id
            canonical_name = unresolved_name

    return canonical_id, canonical_name, is_vetted


def _lookup_performer_bio(conn: Any, tables: set[str], canonical_name: str):
    """Return (bio, birth, nationality, aliases) from performer_bios, or empty values when no row matches."""
    bio_cols = _get_table_columns(conn, "performer_bios")
    nat_sql = "nationality" if "nationality" in bio_cols else "''"
    b_row = conn.execute(
        f"SELECT bio, birth, aliases, {nat_sql} FROM performer_bios WHERE lower(name) = lower(%s) ORDER BY CASE WHEN name = %s THEN 0 ELSE 1 END, updated_at DESC NULLS LAST, name ASC LIMIT 1",
        (canonical_name, canonical_name),
    ).fetchone()
    if not b_row:
        return None, None, None, []
    bio_val = str(b_row[0] or "").strip()
    birth_val = str(b_row[1] or "").strip()
    nat_val = str(b_row[3] or "").strip()
    aliases = _json_value(b_row[2], [])
    if not isinstance(aliases, list):
        aliases = []
    return bio_val or None, birth_val or None, nat_val or None, aliases


def _merge_catalog_aliases(conn: Any, canonical_name: str, aliases: list[str]) -> list[str]:
    """Append approved performer_aliases rows for a canonical name to the alias list."""
    a_rows = conn.execute(
        "SELECT alias FROM performer_aliases WHERE lower(canonical) = lower(%s)",
        (canonical_name,),
    ).fetchall()
    for ar in a_rows:
        al = str(ar[0] if isinstance(ar, (list, tuple)) else ar["alias"]).strip()
        if al and al not in aliases:
            aliases.append(al)
    return aliases


def _performer_photo_states(
    conn: Any,
    tables: set[str],
    profiles: list[tuple[str, str]],
    media_root: Any = None,
) -> dict[tuple[str, str], tuple[bool, int]]:
    """Return ``(has_photo, distinct_displayable_count)`` for each (id, name) profile."""
    clean_profiles = [
        (str(cid or "").strip(), str(name or "").strip()) for cid, name in profiles
    ]
    if not clean_profiles or "performer_photos" not in tables:
        return dict.fromkeys(clean_profiles, (False, 0))
    root = Path(media_root) if media_root is not None else performer_photo_files.current_media_root()
    ready = performer_photo_files.media_root_ready(root)
    names = [name for _cid, name in clean_profiles]
    index = performer_photo_files.load_photo_index(conn, names, root, verify_files=ready)
    conflicts = performer_photo_files.shared_canonical_conflicts(conn, tables, names)
    name_only = [name for cid, name in clean_profiles if cid.startswith("name:")]
    if name_only:
        conflicts |= performer_photo_files.conflicting_alias_names(conn, tables, name_only)
    states: dict[tuple[str, str], tuple[bool, int]] = {}
    fallback_dir_cache: dict[Path, tuple[str, Any]] = {}
    for profile in clean_profiles:
        _cid, name = profile
        if name.strip().lower() in conflicts:
            states[profile] = (False, 0)
            continue
        resources = performer_photo_files.displayable_resources(index, name)
        if not resources and ready:
            resources = performer_photo_files.fallback_displayable_resources(
                root, name, fallback_dir_cache, resolved_root=True,
            )
        states[profile] = (bool(resources), len(resources))
    return states


def _performer_has_photo(
    conn: Any,
    canonical_name: str,
    *,
    canonical_id: str | None = None,
    media_root: Any = None,
) -> bool:
    """Return True when a displayable local thumbnail is available for the identity."""
    tables = _get_existing_tables(conn)
    effective_id = str(canonical_id or f"name:{canonical_name}").strip()
    clean_name = str(canonical_name or "").strip()
    root = Path(media_root) if media_root is not None else performer_photo_files.current_media_root()
    if not performer_photo_files.media_root_ready(root) and PERFORMER_STATS_TABLE in tables and canonical_id:
        row = conn.execute(
            f"SELECT has_photo FROM {PERFORMER_STATS_TABLE} WHERE canonical_id = %s LIMIT 1",
            (effective_id,),
        ).fetchone()
        if row is not None and not bool(row[0] if isinstance(row, (list, tuple)) else row["has_photo"]):
            return False
    states = _performer_photo_states(conn, tables, [(effective_id, clean_name)], root)
    return states[(effective_id, clean_name)][0]


def _performer_photo_names(conn: Any, names: list[str]) -> set[str]:
    """Return lowercased names with a displayable local photo."""
    tables = _get_existing_tables(conn)
    profiles = [(f"name:{name}", str(name or "").strip()) for name in names if str(name or "").strip()]
    states = _performer_photo_states(conn, tables, profiles, None)
    return {
        str(name).strip().lower()
        for name in names
        if states.get((f"name:{str(name or '').strip()}", str(name or "").strip()), (False, 0))[0]
    }


PERFORMER_STATS_TABLE = "performer_stats"
PERFORMER_STATS_META_TABLE = "performer_stats_meta"


def _performer_stats_fingerprint(media_root: Any = None) -> str:
    """Fingerprint of configuration and media state that can change the list."""
    disabled = sorted(_extract_disabled_channel_ids())
    root = Path(media_root) if media_root is not None else performer_photo_files.current_media_root()
    media_signature = performer_photo_files.media_root_signature(root)
    payload = json.dumps(
        {"disabled_channels": disabled, "stats_schema": 3, "media": media_signature},
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def performer_stats_state(conn: Any) -> dict | None:
    """Return the refresh metadata row, or None when the list has never been filled."""
    try:
        row = conn.execute(
            "SELECT config_fingerprint, refreshed_at, row_count FROM performer_stats_meta "
            "ORDER BY refreshed_at DESC LIMIT 1"
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return {
        "config_fingerprint": str(row[0] or ""),
        "refreshed_at": row[1],
        "row_count": int(row[2] or 0),
    }


def _fetch_performer_stats_aggregates(conn: Any, tables: set[str]) -> list[Any]:
    columns = _get_table_columns(conn, "videos")
    has_overrides = "video_metadata_overrides" in tables
    from_sql, _cat_id_expr, _cat_name_expr = _performers_lateral_sql(tables, columns, has_overrides)
    disabled_set = _extract_disabled_channel_ids()
    conditions, params = _build_visibility_conditions(
        tables, columns, disabled_channel_ids=disabled_set or None, table_alias="v", conn=conn
    )
    where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    rows = conn.execute(
        f"""
        WITH stats AS (
            SELECT
                perf.canonical_id AS canonical_id,
                max(perf.canonical_name) AS canonical_name,
                array_agg(DISTINCT lower(perf.raw_name)) AS search_names,
                count(DISTINCT v.id) AS video_count
            FROM {from_sql}
            {where_sql}
            GROUP BY perf.canonical_id
        )
        SELECT s.canonical_id, s.canonical_name, s.search_names, s.video_count
        FROM stats s
        """,
        params,
    ).fetchall()
    # Read-side backstop: a stale or imported row can still carry a studio or
    # channel label as cast. Keep those labels out of the performer directory
    # even when the source rows have not been repaired yet.
    return [row for row in rows if not is_known_non_performer_label(str(row[1]))]


def _load_performer_conflicts_and_photos(
    conn: Any,
    tables: set[str],
    rows: list[Any],
    root: Path,
) -> tuple[dict[str, list[Any]], bool, set[str]]:
    photo_index: dict[str, list[Any]] = {}
    if "performer_photos" in tables:
        photo_rows = conn.execute(
            "SELECT name, thumb, updated_at FROM performer_photos"
        ).fetchall()
        ready = performer_photo_files.media_root_ready(root)
        photo_index = performer_photo_files.classify_rows(
            photo_rows, root, verify_files=ready,
        )
    else:
        ready = False
    name_counts: dict[str, int] = {}
    for row in rows:
        key = str(row[1] or "").strip().lower()
        name_counts[key] = name_counts.get(key, 0) + 1
    conflicts = {name for name, count in name_counts.items() if count > 1}
    name_only_names = [
        str(row[1] or "").strip() for row in rows if str(row[0] or "").startswith("name:")
    ]
    if name_only_names:
        conflicts |= performer_photo_files.conflicting_alias_names(conn, tables, name_only_names)
    return photo_index, ready, conflicts


def _build_performer_stats_values(
    conn: Any,
    rows: list[Any],
    photo_index: dict[str, list[Any]],
    root: Path,
    ready: bool,
    conflicts: set[str],
) -> list[tuple[Any, ...]]:
    previous_states: dict[str, tuple[bool, int]] = {}
    if not ready:
        # Mounted media is unavailable.  Keep the last verified state for
        # existing profiles (never mass-mark local photos missing nor resurrect
        # previously rejected paths); URL/empty/unsafe entries still stay out.
        previous_states = {
            str(row[0]): (bool(row[1]), int(row[2] or 0))
            for row in conn.execute(
                f"SELECT canonical_id, has_photo, photo_count FROM {PERFORMER_STATS_TABLE}"
            ).fetchall()
        }

    values = []
    fallback_dir_cache: dict[Path, tuple[str, Any]] = {}
    for row in rows:
        canonical_id = str(row[0])
        canonical_name = str(row[1] or "")
        if canonical_name.strip().lower() in conflicts:
            has_photo, photo_count = False, 0
        else:
            resources = performer_photo_files.displayable_resources(photo_index, canonical_name)
            if not resources and ready:
                resources = performer_photo_files.fallback_displayable_resources(
                    root, canonical_name, fallback_dir_cache, resolved_root=True,
                )
            if not ready and canonical_id in previous_states:
                previous_has_photo, previous_count = previous_states[canonical_id]
                if resources and previous_has_photo:
                    has_photo, photo_count = True, max(1, previous_count)
                else:
                    has_photo, photo_count = False, 0
            else:
                has_photo, photo_count = bool(resources), len(resources)
        values.append((
            canonical_id, canonical_name, list(row[2] or []), int(row[3]),
            has_photo, photo_count,
        ))
    return values


def refresh_performer_stats(conn: Any, media_root: Any = None) -> int:
    """Rebuild the materialised performer list and return how many rows it holds.

    Only displayable local artwork counts: external URLs, empty values and
    missing/unreadable/zero-byte files are excluded, duplicate resources are
    folded, and names shared by multiple identities are treated as conflicts.
    """
    tables = _get_existing_tables(conn)
    if PERFORMER_STATS_TABLE not in tables or PERFORMER_STATS_META_TABLE not in tables:
        return 0
    if "videos" not in tables:
        return 0
    root = Path(media_root).resolve() if media_root is not None else performer_photo_files.current_media_root()
    # Capture the media signature before validating files so a concurrent file
    # change triggers another refresh on the next read instead of leaving a
    # stale snapshot with the new fingerprint.
    fingerprint = _performer_stats_fingerprint(root)
    rows = _fetch_performer_stats_aggregates(conn, tables)
    photo_index, ready, conflicts = _load_performer_conflicts_and_photos(conn, tables, rows, root)
    values = _build_performer_stats_values(conn, rows, photo_index, root, ready, conflicts)
    with conn:
        conn.execute(f"DELETE FROM {PERFORMER_STATS_TABLE}")
        if values:
            conn.executemany(
                f"INSERT INTO {PERFORMER_STATS_TABLE} "
                "(canonical_id,canonical_name,search_names,video_count,has_photo,photo_count) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                values,
            )
        conn.execute(f"DELETE FROM {PERFORMER_STATS_META_TABLE}")
        conn.execute(
            f"INSERT INTO {PERFORMER_STATS_META_TABLE} "
            "(config_fingerprint,refreshed_at,row_count) VALUES (%s,now(),%s)",
            (fingerprint, len(rows)),
        )
    return len(rows)


def _query_performers_from_stats(
    conn: Any,
    tables: set[str],
    *,
    q: str | None,
    letter: str | None,
    photo_only: bool,
    sort: str,
    direction: str | None,
    offset: int,
    limit: int,
    base_artwork_url: str,
) -> "PaginatedPerformers":
    """Read one performer page from the materialised list."""
    conditions: list[str] = []
    params: list[Any] = []
    if q and q.strip():
        pattern = f"%{_escape_like_pattern(q.strip())}%"
        conditions.append(
            "(canonical_name ILIKE %s ESCAPE '\\' "
            "OR EXISTS (SELECT 1 FROM unnest(search_names) AS nm WHERE nm LIKE %s ESCAPE '\\'))"
        )
        params.extend([pattern, pattern.lower()])
    if letter and letter.strip():
        conditions.append("canonical_name ILIKE %s ESCAPE '\\'")
        params.append(f"{_escape_like_pattern(letter.strip())}%")
    if photo_only:
        conditions.append("has_photo")
    where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    total_count = int(
        conn.execute(
            f"SELECT count(*) FROM {PERFORMER_STATS_TABLE} {where_sql}", params
        ).fetchone()[0]
    )
    if sort in ("video_count", "count"):
        dir_sql = "ASC" if direction == "asc" else "DESC"
        order_sql = f"video_count {dir_sql}, canonical_name ASC, canonical_id ASC"
    elif sort == "photo_count":
        dir_sql = "ASC" if direction == "asc" else "DESC"
        order_sql = f"photo_count {dir_sql}, canonical_name ASC, canonical_id ASC"
    else:
        dir_sql = "DESC" if direction == "desc" else "ASC"
        order_sql = f"canonical_name {dir_sql}, video_count DESC, canonical_id ASC"
    rows = conn.execute(
        f"SELECT canonical_id, canonical_name, video_count, has_photo, photo_count "
        f"FROM {PERFORMER_STATS_TABLE} "
        f"{where_sql} ORDER BY {order_sql} LIMIT %s OFFSET %s",
        params + [limit, offset],
    ).fetchall()

    if not rows:
        return PaginatedPerformers(
            items=[], total_count=total_count, offset=offset, limit=limit, has_more=False
        )

    artwork_base = base_artwork_url.rstrip("/")
    # ``has_photo`` is a materialised flag about the file; it knows nothing about an identity
    # conflict, and the artwork route refuses a display name two active catalog rows share.
    # Re-asking here keeps the list from advertising an artwork URL that can never load.
    conflicts = performer_photo_files.shared_canonical_conflicts(
        conn, tables, [
            str(row[1] if isinstance(row, (list, tuple)) else row["canonical_name"] or "").strip()
            for row in rows
        ]
    )
    items = []
    for row in rows:
        performer_id = str(row[0] if isinstance(row, (list, tuple)) else row["canonical_id"]).strip()
        performer_name = str(row[1] if isinstance(row, (list, tuple)) else row["canonical_name"]).strip()
        has_photo = bool(row[3] if isinstance(row, (list, tuple)) else row["has_photo"])
        if performer_name.strip().lower() in conflicts:
            has_photo = False
        items.append(
            PerformerRef(
                id=performer_id,
                name=performer_name,
                photo_url=(
                    f"{artwork_base}/performer/{quote(performer_id, safe='')}"
                    if has_photo and artwork_base
                    else None
                ),
                video_count=int(row[2] if isinstance(row, (list, tuple)) else row["video_count"]),
            )
        )
    return PaginatedPerformers(
        items=items,
        total_count=total_count,
        offset=offset,
        limit=limit,
        has_more=(offset + len(items) < total_count),
    )


def _performer_video_match(
    perf_expr: str,
    canonical_id: str | None,
    canonical_name: str | None,
    is_vetted: bool,
    *,
    has_performers_table: bool = False,
    has_overrides: bool = False,
) -> tuple[list[str], list[Any]]:
    """Return the extra WHERE clause and params that select videos featuring this performer."""
    if canonical_id and canonical_id.startswith("name:"):
        json_match = f"""EXISTS (
                SELECT 1 FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                ) elem
                WHERE (
                    (jsonb_typeof(elem) = 'string' AND lower(elem #>> '{{}}') = lower(%s))
                    OR (jsonb_typeof(elem) = 'object' AND (elem ->> 'id' IS NULL OR elem ->> 'id' = '') AND lower(elem ->> 'name') = lower(%s))
                )
            )"""
        if has_performers_table:
            fast = (
                "v.id IN (SELECT vp.video_id FROM video_performers vp "
                "WHERE lower(vp.performer_name) = lower(%s))"
            )
            if has_overrides:
                return [
                    f"(CASE WHEN mo.fields ? 'performers' THEN {json_match} ELSE {fast} END)"
                ], [canonical_name, canonical_name, canonical_name]
            return [fast], [canonical_name]
        return [json_match], [canonical_name, canonical_name]
    if is_vetted and canonical_id:
        json_match = f"""EXISTS (
                SELECT 1 FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                ) elem
                WHERE (
                    (jsonb_typeof(elem) = 'object' AND elem ->> 'id' = %s)
                    OR ((jsonb_typeof(elem) = 'string' OR elem ->> 'id' IS NULL OR elem ->> 'id' = '') AND lower(COALESCE(elem ->> 'name', elem #>> '{{}}')) = lower(%s))
                )
            )"""
        if has_performers_table and canonical_name:
            fast = (
                "v.id IN (SELECT vp.video_id FROM video_performers vp "
                "WHERE lower(vp.performer_name) = lower(%s))"
            )
            if has_overrides:
                return [
                    f"(CASE WHEN mo.fields ? 'performers' THEN {json_match} ELSE {fast} END)"
                ], [canonical_id, canonical_name, canonical_name]
            return [fast], [canonical_name]
        return [json_match], [canonical_id, canonical_name]
    if canonical_id:
        # Unresolved raw ID: ONLY match elem ->> 'id' = %s without mapping to different same-name performer!
        clause = f"""EXISTS (
                SELECT 1 FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof({perf_expr}) = 'array' THEN {perf_expr} ELSE '[]'::jsonb END
                ) elem
                WHERE jsonb_typeof(elem) = 'object' AND elem ->> 'id' = %s
            )"""
        return [clause], [canonical_id]
    return [], []


def _count_performer_videos(conn: Any, join_overrides: str, conditions: list[str], params: list[Any]) -> int:
    """Count distinct visible videos matching the WHERE conditions."""
    where_sql = "WHERE " + " AND ".join(conditions)
    count_row = conn.execute(f"SELECT COUNT(DISTINCT v.id) FROM videos v{join_overrides} {where_sql}", params).fetchone()
    return int(count_row[0] if count_row else 0)


def _performer_in_catalog(conn: Any, tables: set[str], canonical_id: str | None) -> bool:
    """Return True when a vetted, active performer_catalog row exists for a non-name canonical ID."""
    if "performer_catalog" in tables and canonical_id and not canonical_id.startswith("name:"):
        return bool(
            conn.execute(
                "SELECT 1 FROM performer_catalog WHERE id = %s AND active = true LIMIT 1",
                (canonical_id,),
            ).fetchone()
        )
    return False


def query_catalog_performer_detail(
    conn: Any,
    performer_id: str,
    *,
    base_artwork_url: str = "/api/v1/artwork",
) -> PerformerDetail | None:
    """Get metadata, movie count, and biographical details for a performer."""
    clean_id = performer_id.strip()
    if not clean_id:
        return None

    is_explicit_name = clean_id.startswith("name:")

    tables = _get_existing_tables(conn)
    columns = _get_table_columns(conn, "videos")
    has_overrides = "video_metadata_overrides" in tables
    join_overrides = " LEFT JOIN video_metadata_overrides mo ON mo.video_id = v.id" if has_overrides else ""
    perf_expr = _effective_value("performers", columns, has_overrides)

    identity = _resolve_performer_identity(conn, tables, clean_id, join_overrides, perf_expr)
    if identity is None:
        return None
    canonical_id, canonical_name, is_vetted = identity

    # Bio, birth, nationality, aliases
    bio: str | None = None
    birth: str | None = None
    nationality: str | None = None
    aliases: list[str] = []

    # Unresolved raw IDs must NOT map to a different same-name performer's bio/photos
    populate_bio_photo = is_vetted or is_explicit_name

    if populate_bio_photo and "performer_bios" in tables and canonical_name:
        bio, birth, nationality, aliases = _lookup_performer_bio(conn, tables, canonical_name)

    if populate_bio_photo and "performer_aliases" in tables and canonical_name:
        aliases = _merge_catalog_aliases(conn, canonical_name, aliases)

    aliases = sorted(set(aliases))

    # Photos
    has_photo = False
    if populate_bio_photo and "performer_photos" in tables and canonical_name:
        has_photo = _performer_has_photo(conn, canonical_name, canonical_id=canonical_id)

    # Safe same-origin artwork URL when performer has photo
    artwork_base = base_artwork_url.rstrip("/")
    photo_url: str | None = (
        f"{artwork_base}/performer/{quote(canonical_id, safe='')}"
        if has_photo and artwork_base
        else None
    )

    # Count visible videos
    disabled_set = _extract_disabled_channel_ids()
    conditions, params = _build_visibility_conditions(
        tables, columns, disabled_channel_ids=disabled_set or None, table_alias="v", conn=conn
    )
    match_conditions, match_params = _performer_video_match(
        perf_expr,
        canonical_id,
        canonical_name,
        is_vetted,
        has_performers_table="video_performers" in tables,
        has_overrides=has_overrides,
    )
    conditions.extend(match_conditions)
    params.extend(match_params)
    video_count = _count_performer_videos(conn, join_overrides, conditions, params)

    # 404 Guard: if 0 videos and no bio/photo/catalog presence, return None
    if video_count == 0 and bio is None and not has_photo:
        if not _performer_in_catalog(conn, tables, canonical_id):
            return None

    return PerformerDetail(
        id=canonical_id,
        name=canonical_name,
        disambiguation=None,
        photo_url=photo_url,
        video_count=video_count,
        bio=bio,
        nationality=nationality,
        birth=birth,
        aliases=aliases,
    )
