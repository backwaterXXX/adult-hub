"""Curated, deduplicated library discovery sections (B3).

Builds home-screen discovery rows using existing catalog queries and seeded
shuffling so metadata-poor videos surface naturally and adjacent rows never
repeat the same video or scene copy.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any

from resolver.client_catalog import (
    VideoItem,
    _resolve_random_seed,
    query_catalog_videos,
)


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


_DISCOVERY_CACHE_TTL_SECONDS = 60.0
_DISCOVERY_CACHE_MAX_ENTRIES = 128
_DISCOVERY_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_DISCOVERY_CACHE_LOCK = threading.Lock()


def clear_discovery_cache() -> None:
    """Clear the bounded discovery-sections cache."""
    with _DISCOVERY_CACHE_LOCK:
        _DISCOVERY_CACHE.clear()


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
    active_seed = _resolve_random_seed(seed, refresh, user_id=user_id)
    db_name = str(getattr(getattr(conn, "info", None), "dbname", "") or "")
    cache_key = (db_name, user_id or "", safe_limit, active_seed, tuple(sorted(disabled_channel_ids or ())))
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
        res = query_catalog_videos(
            conn,
            limit=fetch_limit,
            offset=0,
            user_id=user_id,
            disabled_channel_ids=disabled_channel_ids,
            config_sources=config_sources,
            **query_kwargs,
        )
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

    # 1. Continue watching (only when user has watch history)
    if user_id:
        _fetch(
            section_id="continue_watching",
            title="Kontynuuj oglądanie",
            kind="continue_watching",
            more_params={"sort": "last_watched", "direction": "desc"},
            sort="last_watched",
            direction="desc",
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
    discover_seed = f"{active_seed}:discover"
    _fetch(
        section_id="discover_new",
        title="Odkryj coś nowego",
        kind="discover_new",
        more_params={"sort": "random", "unwatched_only": bool(user_id), "seed": discover_seed},
        sort="random",
        unwatched_only=bool(user_id),
        seed=discover_seed,
    )

    # 4. From your library (deeper seeded shuffle across the full catalog)
    library_seed = f"{active_seed}:library"
    _fetch(
        section_id="from_library",
        title="Z Twojej biblioteki",
        kind="from_library",
        more_params={"sort": "random", "seed": library_seed},
        sort="random",
        seed=library_seed,
    )

    # 5. Return to favorites (only when user has favorites)
    if user_id:
        fav_seed = f"{active_seed}:favorites"
        _fetch(
            section_id="favorites",
            title="Powróć do ulubionych",
            kind="favorites",
            more_params={"is_favorite": True},
            sort="random",
            is_favorite=True,
            seed=fav_seed,
        )

    # 6. Short films (<= 20 min)
    short_seed = f"{active_seed}:short"
    _fetch(
        section_id="short_films",
        title="Krótsze filmy",
        kind="short_films",
        more_params={"max_duration": 1200, "sort": "random", "seed": short_seed},
        sort="random",
        max_duration=1200,
        seed=short_seed,
    )

    # 7. Long films (>= 40 min)
    long_seed = f"{active_seed}:long"
    _fetch(
        section_id="long_films",
        title="Dłuższe filmy",
        kind="long_films",
        more_params={"min_duration": 2400, "sort": "random", "seed": long_seed},
        sort="random",
        min_duration=2400,
        seed=long_seed,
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
