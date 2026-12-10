"""StashDB performer + duration matching for Telegram videos without a catalog match."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, List, Optional, Tuple

from sync import scene_scrapers as _core
from sync.scene_scraper_models import PART_MARKER_SQL

logger = logging.getLogger(__name__)

ATTEMPT_SOURCE = "stashdb_performer_duration_v1"
SOURCE = "stashdb:performer_duration_v1"
DURATION_TOLERANCE_SECONDS = 10
PAGE_SIZE = 100
# 10 pages (1000 scenes) covers the filmographies of prolific performers while
# keeping each lookup bounded. Wider windows do not loosen the acceptance: a
# match is still only claimed when the runtime agrees and exactly one scene
# survives, and a filmography that is not exhausted within the bound is left
# unmatched rather than guessed.
MAX_PAGES = 10
STASHDB_ID_PREFIX = "stashdb:"


def _performer_duration_feature_enabled() -> bool:
    return _core._fingerprint_feature_enabled("TELEGRAM_PERFORMER_DURATION_MATCH", default=True)


def _normalize_performer_ids(raw_ids: Any) -> List[str]:
    """StashDB performer ids from the resolution payload, prefix stripped."""
    if isinstance(raw_ids, str):
        try:
            raw_ids = json.loads(raw_ids)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw_ids, list):
        return []
    normalized: List[str] = []
    for item in raw_ids:
        value = str(item or "").strip()
        if not value:
            continue
        if value.lower().startswith(STASHDB_ID_PREFIX):
            value = value[len(STASHDB_ID_PREFIX):].strip()
        if value and value not in normalized:
            normalized.append(value)
    return normalized


def _fetch_performer_duration_rows(conn: Any, attempt_source: str, limit: int):
    """Unmatched Telegram videos with resolved StashDB performer ids and a duration."""
    try:
        return conn.execute(
            f"""SELECT v.id,
                       COALESCE(v.performer_resolution->'performer_ids', '[]'::jsonb),
                       v.duration
                FROM videos v
                LEFT JOIN external_metadata_attempts a
                  ON a.entity_type='video' AND a.entity_key=v.id AND a.source=%s
                WHERE v.provider='telegram'
                  AND v.scene_match_external_id IS NULL
                  AND COALESCE(v.duration,0) > 0
                  AND jsonb_array_length(COALESCE(v.performer_resolution->'performer_ids', '[]'::jsonb)) > 0
                  AND NOT {PART_MARKER_SQL}
                  AND (a.entity_key IS NULL OR a.next_attempt_at<=CURRENT_TIMESTAMP)
                ORDER BY a.last_attempt_at ASC NULLS FIRST, v.first_seen ASC, v.id ASC
                LIMIT %s""",
            (attempt_source, max(1, int(limit))),
        ).fetchall()
    except Exception as exc:
        logger.debug("Performer-duration candidate query unavailable: %s", type(exc).__name__)
        return None


def _fetch_scenes_page(client: Any, token: str, performer_ids: List[str], page: int) -> List[dict]:
    query = """
    query ScenesByPerformers($ids: [ID!], $page: Int, $per_page: Int) {
      queryScenes(input: {
        performers: { value: $ids, modifier: INCLUDES }
        page: $page, per_page: $per_page, sort: DATE, direction: DESC
      }) {
        count
        scenes {
          id title details date release_date duration
          studio { name }
          performers { performer { id name } }
          tags { name }
          images { url }
          urls { url }
        }
      }
    }
    """
    response = _core.request_with_host_limit(
        client,
        "post",
        _core.os.environ.get("STASHDB_API_URL", "https://stashdb.org/graphql"),
        headers={"ApiKey": token, "Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": "AdultHubSync/1.0 (scene-performer-duration)"},
        json={"query": query, "variables": {"ids": performer_ids, "page": page, "per_page": PAGE_SIZE}},
        timeout=_core.DEFAULT_TIMEOUT,
    )
    if callable(getattr(response, "raise_for_status", None)):
        response.raise_for_status()
    payload = response.json() if callable(getattr(response, "json", None)) else {}
    result = (((payload or {}).get("data") or {}).get("queryScenes")
              if isinstance(payload, dict) else None)
    scenes = result.get("scenes") if isinstance(result, dict) else None
    return scenes if isinstance(scenes, list) else []


def _scene_to_candidate(item: dict) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    external_id = str(item.get("id") or "").strip()
    try:
        duration = int(item.get("duration") or 0)
    except (TypeError, ValueError):
        return None
    if not external_id or duration <= 0:
        return None
    appearances = item.get("performers") if isinstance(item.get("performers"), list) else []
    performer_ids: List[str] = []
    performer_names: List[str] = []
    for appearance in appearances:
        performer = appearance.get("performer") if isinstance(appearance, dict) else None
        if not isinstance(performer, dict):
            continue
        performer_id = str(performer.get("id") or "").strip()
        name = str(performer.get("name") or "").strip()
        if performer_id and performer_id not in performer_ids:
            performer_ids.append(performer_id)
        if name:
            performer_names.append(name)
    return {
        "external_id": external_id,
        "duration": duration,
        "performer_ids": performer_ids,
        "performer_names": performer_names,
        "item": item,
    }


def _duration_compatible(candidate: dict, duration: int, tolerance: int) -> bool:
    return abs(int(candidate["duration"]) - int(duration)) <= max(0, int(tolerance))


def _performer_duration_candidates(client: Any, token: str, performer_ids: List[str],
                                   duration: int, tolerance: int) -> List[dict]:
    """Duration-compatible scenes that feature every resolved performer."""
    candidates: List[dict] = []
    seen_ids = set()
    catalog_exhausted = False
    for page in range(1, MAX_PAGES + 1):
        scenes = _fetch_scenes_page(client, token, performer_ids, page)
        for item in scenes:
            candidate = _scene_to_candidate(item)
            if candidate is None or candidate["external_id"] in seen_ids:
                continue
            seen_ids.add(candidate["external_id"])
            if not _duration_compatible(candidate, duration, tolerance):
                continue
            if any(pid not in candidate["performer_ids"] for pid in performer_ids):
                continue
            candidates.append(candidate)
        if len(scenes) < PAGE_SIZE:
            catalog_exhausted = True
            break
    if not catalog_exhausted:
        # A unique result in a truncated filmography is not necessarily
        # unique. Leave it unmatched so the next strategy or a later retry
        # can resolve it without attaching potentially incorrect metadata.
        logger.info(
            "StashDB performer lookup reached %s pages without exhausting the result set",
            MAX_PAGES,
        )
        return []
    return candidates


def _candidate_to_scene(candidate: dict) -> _core.ScrapedScene:
    item = candidate["item"]
    studio = item.get("studio") if isinstance(item.get("studio"), dict) else {}
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    tag_names = [str(tag.get("name") or "").strip()
                 for tag in tags if isinstance(tag, dict) and tag.get("name")]
    images = item.get("images") if isinstance(item.get("images"), list) else []
    poster_url = ""
    for image in images:
        url = str((image or {}).get("url") or "").strip() if isinstance(image, dict) else ""
        if url:
            poster_url = url
            break
    urls = item.get("urls") if isinstance(item.get("urls"), list) else []
    scene_url = str((urls[0] or {}).get("url") or "").strip() if urls and isinstance(urls[0], dict) else ""
    return _core.ScrapedScene(
        title=str(item.get("title") or "").strip(),
        plot=str(item.get("details") or "").strip(),
        date=str(item.get("release_date") or item.get("date") or "")[:10],
        duration=int(item.get("duration") or 0),
        poster_url=poster_url,
        performers=candidate["performer_names"],
        tags=tag_names,
        studio=str(studio.get("name") or "").strip(),
        external_id=candidate["external_id"],
        url=scene_url,
        confidence=1.0,
        source=SOURCE,
    )


def search_stashdb_scene_by_performers_and_duration(
    performer_ids: List[str],
    *,
    duration: int,
    http_client: Optional[Any] = None,
    duration_tolerance: int = DURATION_TOLERANCE_SECONDS,
) -> Optional[_core.ScrapedScene]:
    """One duration-compatible scene featuring every resolved performer, or None.

    StashDB has no duration criterion, so pages of the performer's filmography
    are filtered client-side. A duration match within the tolerance is a strong
    signal, but a tie between distinct scenes means the identifiers are not
    unique enough; the lookup then refuses to pick a winner.
    """
    ids = _normalize_performer_ids(performer_ids)
    try:
        runtime = int(duration or 0)
        tolerance = max(0, int(duration_tolerance))
    except (TypeError, ValueError):
        return None
    token = (_core.os.environ.get("STASHDB_API_KEY", "").strip()
             or _core.os.environ.get("STASH_API_KEY", "").strip())
    client = http_client or _core.httpx
    if not ids or runtime <= 0 or not token or client is None:
        return None
    candidates = _performer_duration_candidates(client, token, ids, runtime, tolerance)
    if len(candidates) != 1:
        return None
    return _candidate_to_scene(candidates[0])


def _process_performer_duration_row(conn: Any, media_dir: Path, video_id: Any,
                                     raw_performer_ids: Any, duration: Any, *,
                                     now: int, http_client: Optional[Any],
                                     attempt_source: str) -> int:
    """Look up one performer+duration match, apply it and record the attempt."""
    updated = 0
    try:
        scene = search_stashdb_scene_by_performers_and_duration(
            raw_performer_ids, duration=int(duration or 0), http_client=http_client,
        )
        if scene is not None:
            with conn:
                updated += int(_core._apply_matched_scene(
                    conn, media_dir, str(video_id), scene,
                    http_client=http_client, now=now,
                ))
            outcome = "found"
            logger.info("Performer-duration matched %s as %r", video_id, scene.title)
        else:
            outcome = "no_match"
        if _core.record_attempt:
            _core.record_attempt(conn, "video", video_id, attempt_source, outcome)
    except Exception as exc:
        if _core.record_attempt:
            try:
                _core.record_attempt(conn, "video", video_id, attempt_source, "error", error=exc)
            except Exception:
                logger.debug("Could not save performer-duration retry state for %s", video_id)
        logger.warning("Performer-duration lookup failed for %s (%s)", video_id, type(exc).__name__)
    return updated


def backfill_performer_duration_matches(
    conn: Any,
    media_dir: Path,
    *,
    limit: int,
    sleep_sec: float = 0.2,
    http_client: Optional[Any] = None,
) -> Tuple[int, int]:
    """Match unmatched videos by their resolved StashDB performers and runtime."""
    if not conn or not media_dir or not _performer_duration_feature_enabled():
        return 0, 0
    rows = _fetch_performer_duration_rows(conn, ATTEMPT_SOURCE, limit)
    if not rows:
        return 0, 0
    checked = 0
    updated = 0
    now = int(_core.time.time())
    for index, (video_id, raw_performer_ids, duration) in enumerate(rows):
        if index and sleep_sec > 0:
            _core.time.sleep(sleep_sec)
        checked += 1
        updated += _process_performer_duration_row(
            conn, media_dir, video_id, raw_performer_ids, duration,
            now=now, http_client=http_client, attempt_source=ATTEMPT_SOURCE,
        )
    return checked, updated
