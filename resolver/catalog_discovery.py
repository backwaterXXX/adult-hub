"""Curated, deduplicated library discovery sections (B3, B9, B10).

Builds home-screen discovery rows using existing catalog queries and seeded
shuffling so metadata-poor videos surface naturally, adjacent rows never
repeat the same video or scene copy, and per-section failures degrade cleanly.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from typing import Any

from resolver.client_catalog import (
    VideoItem,
    _extract_disabled_channel_ids,
    _resolve_random_seed,
    query_catalog_videos,
)

logger = logging.getLogger("adult_hub.catalog_discovery")

_DISCOVERY_CACHE_TTL_SECONDS = 60.0
_DISCOVERY_CACHE_MAX_ENTRIES = 128
_DISCOVERY_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_DISCOVERY_CACHE_LOCK = threading.Lock()


def clear_discovery_cache() -> None:
    """Clear the entire bounded discovery-sections cache."""
    with _DISCOVERY_CACHE_LOCK:
        _DISCOVERY_CACHE.clear()


def invalidate_discovery_cache(user_id: str | None = None) -> None:
    """Invalidate cached discovery sections for a specific user (or all users if None)."""
    if user_id is None:
        clear_discovery_cache()
        return
    clean_uid = str(user_id)
    with _DISCOVERY_CACHE_LOCK:
        stale = [key for key in _DISCOVERY_CACHE if len(key) > 1 and key[1] == clean_uid]
        for key in stale:
            _DISCOVERY_CACHE.pop(key, None)


def _section_seed(base_seed: str, suffix: str) -> str:
    """Derive a section seed strictly <= 64 chars so follow-up /videos?seed=... always validates."""
    candidate = f"{base_seed}:{suffix}"
    if len(candidate) <= 64:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:12]
    head_len = max(1, 64 - len(suffix) - len(digest) - 2)
    return f"{base_seed[:head_len]}:{digest}:{suffix}"


def _scene_dedup_key(item: VideoItem) -> str:
    norm_title = re.sub(r"[^a-z0-9\u00C0-\u024F]+", " ", (item.title or "").casefold()).strip()
    if not norm_title:
        return item.id
    studio = (item.studio or "").strip().casefold()
    return f"{studio}|{norm_title}"


def _take_unique(
    items: list[VideoItem],
    seen_ids: set[str],
    seen_scenes: set[str],
    limit: int,
) -> list[VideoItem]:
    selected: list[VideoItem] = []
    for item in items:
        if item.id in seen_ids:
            continue
        scene_key = _scene_dedup_key(item)
        if scene_key in seen_scenes:
            continue
        seen_ids.add(item.id)
        seen_scenes.add(scene_key)
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected


def query_discovery_sections(
    conn: Any,
    *,
    user_id: str | None = None,
    limit_per_section: int = 12,
    seed: str | None = None,
    refresh: bool = False,
    disabled_channel_ids: set[str] | None = None,
    config_sources: Any = None,
) -> dict[str, Any]:
    """Build curated discovery sections without repeating items across rows."""
    safe_limit = max(4, min(int(limit_per_section), 24))
    active_seed = _resolve_random_seed(seed, refresh, user_id=user_id)[:64]
    db_name = str(getattr(getattr(conn, "info", None), "dbname", "") or "")
    effective_disabled = _extract_disabled_channel_ids(
        configured=config_sources,
        explicit_disabled=disabled_channel_ids,
    )
    cache_key = (db_name, user_id or "", safe_limit, active_seed, tuple(sorted(effective_disabled)))
    if not refresh:
        now = time.monotonic()
        with _DISCOVERY_CACHE_LOCK:
            cached = _DISCOVERY_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _DISCOVERY_CACHE_TTL_SECONDS:
                return cached[1]

    seen_ids: set[str] = set()
    seen_scenes: set[str] = set()
    sections: list[dict[str, Any]] = []

    def _fetch(
        *,
        section_id: str,
        title: str,
        kind: str,
        more_params: dict[str, Any],
        **query_kwargs: Any,
    ) -> None:
        fetch_limit = min(80, safe_limit + min(48, len(seen_ids) + 4))
        req_offset = int(query_kwargs.pop("offset", 0) or 0)
        try:
            res = query_catalog_videos(
                conn,
                limit=fetch_limit,
                offset=req_offset,
                user_id=user_id,
                disabled_channel_ids=disabled_channel_ids,
                config_sources=config_sources,
                include_total=False,
                **query_kwargs,
            )
        except Exception:
            logger.warning("Discovery section %s failed; degrading gracefully", section_id, exc_info=True)
            return
        picked = _take_unique(res.items, seen_ids, seen_scenes, safe_limit)
        if not picked:
            return
        sections.append({
            "id": section_id,
            "title": title,
            "kind": kind,
            "items": [item.to_dict() for item in picked],
            "more_params": more_params,
        })

    # 1. Continue watching: real in-progress items only (excludes finished & barely-opened)
    if user_id:
        _fetch(
            section_id="continue_watching",
            title="Kontynuuj oglądanie",
            kind="continue_watching",
            more_params={"sort": "last_watched", "direction": "desc"},
            sort="last_watched",
            direction="desc",
            in_progress_only=True,
        )

    # 2. Recently added
    _fetch(
        section_id="recently_added",
        title="Ostatnio dodane",
        kind="recently_added",
        more_params={"sort": "latest", "direction": "desc"},
        sort="latest",
        direction="desc",
    )

    # 3. Discover something new (unwatched seeded shuffle; works without history)
    discover_seed = _section_seed(active_seed, "discover")
    _fetch(
        section_id="discover_new",
        title="Odkryj coś nowego",
        kind="discover_new",
        more_params={"sort": "random", "unwatched_only": bool(user_id), "seed": discover_seed},
        sort="random",
        unwatched_only=bool(user_id),
        seed=discover_seed,
    )

    # 4. From your library (surfaces older / less-seen catalog entries without extra full-table md5 sort)
    library_offset = int(hashlib.sha256(f"{active_seed}:lib".encode("utf-8")).hexdigest()[:8], 16) % 200
    _fetch(
        section_id="from_library",
        title="Z Twojej biblioteki",
        kind="from_library",
        more_params={"sort": "latest", "direction": "asc"},
        sort="latest",
        direction="asc",
        offset=library_offset,
    )

    # 5. Return to favorites (only when user has favorites)
    if user_id:
        _fetch(
            section_id="favorites",
            title="Powróć do ulubionych",
            kind="favorites",
            more_params={"is_favorite": True},
            sort="latest",
            direction="desc",
            is_favorite=True,
        )

    # 6. Short films (<= 20 min, using duration index)
    short_offset = int(hashlib.sha256(f"{active_seed}:short".encode("utf-8")).hexdigest()[:8], 16) % 100
    _fetch(
        section_id="short_films",
        title="Krótsze filmy",
        kind="short_films",
        more_params={"max_duration": 1200, "sort": "latest", "direction": "desc"},
        sort="latest",
        direction="desc",
        max_duration=1200,
        offset=short_offset,
    )

    # 7. Long films (>= 40 min, using duration index)
    long_offset = int(hashlib.sha256(f"{active_seed}:long".encode("utf-8")).hexdigest()[:8], 16) % 100
    _fetch(
        section_id="long_films",
        title="Dłuższe filmy",
        kind="long_films",
        more_params={"min_duration": 2400, "sort": "latest", "direction": "desc"},
        sort="latest",
        direction="desc",
        min_duration=2400,
        offset=long_offset,
    )

    payload = {
        "seed": active_seed,
        "sections": sections,
    }
    now = time.monotonic()
    with _DISCOVERY_CACHE_LOCK:
        if len(_DISCOVERY_CACHE) >= _DISCOVERY_CACHE_MAX_ENTRIES:
            oldest_key = min(_DISCOVERY_CACHE, key=lambda k: _DISCOVERY_CACHE[k][0])
            _DISCOVERY_CACHE.pop(oldest_key, None)
        _DISCOVERY_CACHE[cache_key] = (now, payload)
    return payload
