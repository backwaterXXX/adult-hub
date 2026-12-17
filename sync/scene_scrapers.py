"""Lightweight scene metadata helpers for Adult Hub.

Scene metadata is resolved from conservative text and fingerprint matches
(exact-title lookups, OSHASH and pHash) against public catalogues.
"""
from __future__ import annotations

import json
import inspect
import logging
import os  # Compatibility re-export used by the scene source modules.
import re
import time  # Backfill helpers resolve time through this compatibility module.
from pathlib import Path
from typing import Any, List, Optional, Tuple
from urllib.parse import urlparse  # noqa: F401
from common.http_rate_limit import request_with_host_limit  # Compatibility re-export.

try:
    from sync.scene_scraper_models import ScrapedScene, TelegramOshashResult
except ModuleNotFoundError:
    from sync.scene_scraper_models import ScrapedScene, TelegramOshashResult

try:
    import httpx
except ImportError:
    httpx = None

from common import db  # noqa: F401
from common.external_metadata import record_attempt  # noqa: F401
from sync.sync_metrics import (  # noqa: F401
    bind_active_metrics,
    get_active_metrics,
    get_fansdb_scene_metrics,
    record_fansdb_scene_attempt,
    record_fansdb_scene_retry,
    reset_fansdb_scene_metrics,
)

logger = logging.getLogger("scene_scrapers")

DEFAULT_TIMEOUT = 12.0
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
TELEGRAM_RANGE_BUDGET = 8 * 1024 * 1024
TELEGRAM_PHASH_BYTE_BUDGET = 256 * 1024 * 1024
TELEGRAM_HASH_BLOCK = 64 * 1024
FANSDB_SCENE_SEARCH_ATTEMPTS = 3
FANSDB_SCENE_SEARCH_BACKOFF_SECONDS = 0.25



def _decode_scene_payload(response: Any) -> Optional[dict]:
    try:
        text = getattr(response, "text", None)
        return json.loads(text) if isinstance(text, str) else None
    except Exception:
        logger.debug("Ignored exception in _decode_scene_payload", exc_info=True)
        return None


def fansdb_scene_search_attempts() -> int:
    """Attempts per FansDB scene search; overridable for tuning and tests."""
    try:
        configured = int(os.environ.get("FANSDB_SCENE_SEARCH_ATTEMPTS", FANSDB_SCENE_SEARCH_ATTEMPTS))
    except (TypeError, ValueError):
        return FANSDB_SCENE_SEARCH_ATTEMPTS
    return max(1, min(5, configured))


def post_fansdb_scene_search(
    client: Any,
    query: str,
    variables: dict,
    *,
    headers: dict,
    url: str,
    timeout: float,
) -> Optional[dict]:
    """POST a FansDB scene search, retrying the transient GraphQL errors it returns.

    FansDB answers a share of searches with a server-side database error (the
    paradedb ``window_agg`` failure among them) that clears on a later attempt, so
    one such answer must not end the lookup. The last attempt is returned as-is for
    the caller to validate and record.
    """
    attempts = fansdb_scene_search_attempts()
    payload: Optional[dict] = None
    for attempt in range(attempts):
        response = request_with_host_limit(
            client, "post", url, headers=headers,
            json={"query": query, "variables": variables}, timeout=timeout,
        )
        if callable(getattr(response, "raise_for_status", None)):
            response.raise_for_status()
        payload = response.json() if callable(getattr(response, "json", None)) else _decode_scene_payload(response)
        if not isinstance(payload, dict) or not payload.get("errors"):
            return payload
        if attempt + 1 >= attempts:
            break
        record_fansdb_scene_retry()
        time.sleep(min(2.0, FANSDB_SCENE_SEARCH_BACKOFF_SECONDS * (2 ** attempt)))
    return payload


def _probe_telegram_hash_ranges(head: bytes, tail: bytes, file_size: int, tail_start: int) -> dict:
    """Compatibility facade for probing facts from OSHASH byte ranges."""
    from sync.scene_scraper_oshash import probe_telegram_hash_ranges as implementation
    return implementation(head, tail, file_size, tail_start)


def _telegram_oshash(video_id: str, *, http_client: Optional[Any] = None) -> TelegramOshashResult:
    """Calculate Stash-compatible OSHASH from two bounded Telegram byte ranges.

    The resolver proxies Telegram Range requests. We reject servers that do not
    return an exact 206 range, so a missing range implementation cannot turn
    this operation into a full video download. The current algorithm uses at
    most 128 KiB; ffprobe examines a sparse local file containing those same
    ranges, so media metadata adds no source transfer. The larger per-video
    budget remains a hard ceiling for future frame hash fallbacks.
    """
    from sync.scene_scraper_oshash import telegram_oshash as implementation
    return implementation(video_id, http_client=http_client)


def _fingerprint_source_module():
    from sync import scene_scraper_fingerprint_sources as implementation
    return implementation


def _search_tpdb_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[ScrapedScene]:
    return _fingerprint_source_module().search_tpdb_scene_by_oshash(
        fingerprint, http_client=http_client, duration=duration,
        duration_tolerance=duration_tolerance,
    )


def _search_stashdb_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[ScrapedScene]:
    return _fingerprint_source_module().search_stashdb_scene_by_oshash(
        fingerprint, http_client=http_client, duration=duration,
        duration_tolerance=duration_tolerance,
    )


def _search_fansdb_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[ScrapedScene]:
    return _fingerprint_source_module().search_fansdb_scene_by_oshash(
        fingerprint, http_client=http_client, duration=duration,
        duration_tolerance=duration_tolerance,
    )


def _search_stashdb_scene_by_fingerprint(
    fingerprint: str, algorithm: str, *, http_client: Optional[Any] = None,
    max_distance: int = 0, duration: Optional[int] = None,
    duration_tolerance: int = 2, observation: Optional[dict] = None,
) -> Optional[ScrapedScene]:
    return _fingerprint_source_module().search_stashdb_scene_by_fingerprint(
        fingerprint, algorithm, http_client=http_client, max_distance=max_distance,
        duration=duration, duration_tolerance=duration_tolerance,
        observation=observation,
    )


def _search_fansdb_scene_by_fingerprint(
    fingerprint: str, algorithm: str, *, http_client: Optional[Any] = None,
    max_distance: int = 0, duration: Optional[int] = None,
    duration_tolerance: int = 2, observation: Optional[dict] = None,
) -> Optional[ScrapedScene]:
    return _fingerprint_source_module().search_fansdb_scene_by_fingerprint(
        fingerprint, algorithm, http_client=http_client, max_distance=max_distance,
        duration=duration, duration_tolerance=duration_tolerance,
        observation=observation,
    )

def search_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[ScrapedScene]:
    """Try exact, duration-compatible OSHASH lookups in catalog priority order."""
    if not re.fullmatch(r"[0-9a-fA-F]{16}", str(fingerprint or "")):
        return None
    errors = []
    lookups = (
        ("StashDB", _search_stashdb_scene_by_oshash),
        ("FansDB", _search_fansdb_scene_by_oshash),
        ("ThePornDB", _search_tpdb_scene_by_oshash),
    )
    for source_name, lookup in lookups:
        try:
            scene = lookup(
                fingerprint.lower(), http_client=http_client, duration=duration,
                duration_tolerance=duration_tolerance,
            )
        except Exception as exc:
            errors.append(exc)
            logger.warning("%s OSHASH lookup failed (%s)", source_name, type(exc).__name__)
            continue
        if scene is not None:
            return scene
    if errors:
        raise errors[0]
    return None


def search_scene_by_phash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, max_distance: int = 10,
    duration_tolerance: int = 2,
    observation: Optional[dict] = None,
) -> Optional[ScrapedScene]:
    """Compatibility facade for the fingerprint catalogue lookup module."""
    return _fingerprint_source_module().search_scene_by_phash(
        fingerprint, http_client=http_client, duration=duration,
        max_distance=max_distance, duration_tolerance=duration_tolerance,
        observation=observation,
    )

def _scene_match_provenance(scene: ScrapedScene) -> Tuple[str, str, str, float]:
    from sync.scene_scraper_backfill import _scene_match_provenance as implementation
    return implementation(scene)


def _cached_video_fingerprint(conn: Any, video_id: str, algorithm: str) -> Optional[str]:
    from sync.scene_scraper_backfill import _cached_video_fingerprint as implementation
    return implementation(conn, video_id, algorithm)


def _store_video_fingerprint(conn: Any, video_id: str, algorithm: str, fingerprint: str, *, media_probe: Optional[dict]=None) -> None:
    from sync.scene_scraper_backfill import _store_video_fingerprint as implementation
    return implementation(conn, video_id, algorithm, fingerprint, media_probe=media_probe)


def backfill_scenes(conn: Any, media_dir: Path, limit: int=50, sleep_sec: float=0.5, http_client: Optional[Any]=None, stop_requested: Optional[Any]=None) -> Tuple[int, int]:
    from sync.scene_scraper_backfill import backfill_scenes as implementation
    return implementation(conn, media_dir, limit, sleep_sec, http_client, stop_requested=stop_requested)


def _apply_matched_scene(conn: Any, media_dir: Path, video_id: str, matched: ScrapedScene,
                         http_client: Optional[Any] = None, now: Optional[int] = None) -> bool:
    """Persist a scene match without replacing non-empty catalog metadata."""
    from sync.scene_scraper_backfill import _apply_matched_scene as implementation
    return implementation(conn, media_dir, video_id, matched, http_client, now)


def _telegram_fingerprint_batch_limit() -> int:
    from sync.scene_scraper_backfill import _telegram_fingerprint_batch_limit as implementation
    return implementation()


def _telegram_oshash_batch_limit() -> int:
    from sync.scene_scraper_backfill import _telegram_oshash_batch_limit as implementation
    return implementation()


def backfill_missing_telegram_oshashes(conn: Any, limit: int=200, sleep_sec: float=0.1, http_client: Optional[Any]=None) -> Tuple[int, int]:
    from sync.scene_scraper_backfill import backfill_missing_telegram_oshashes as implementation
    return implementation(conn, limit, sleep_sec, http_client)


def _fingerprint_feature_enabled(name: str, legacy_name: str = "", *, default: bool = False) -> bool:
    from sync.scene_scraper_backfill import _fingerprint_feature_enabled as implementation
    return implementation(name, legacy_name, default=default)


def backfill_telegram_fingerprints(conn: Any, media_dir: Path, limit: int=200, sleep_sec: float=0.5, http_client: Optional[Any]=None, video_ids: Optional[List[str]]=None, channel_id: Optional[str]=None, progress_callback: Optional[Any]=None) -> Tuple[int, int]:
    from sync.scene_scraper_backfill import backfill_telegram_fingerprints as implementation
    kwargs = {
        "limit": limit,
        "sleep_sec": sleep_sec,
        "http_client": http_client,
        "video_ids": video_ids,
        "channel_id": channel_id,
    }
    if "progress_callback" in inspect.signature(implementation).parameters:
        kwargs["progress_callback"] = progress_callback
    return implementation(conn, media_dir, **kwargs)


def generate_telegram_phashes(conn: Any, limit: int = 20, sleep_sec: float = 0.5,
                              video_ids: Optional[List[str]] = None,
                              progress_callback: Optional[Any] = None,
                              *, run_id: Optional[str] = None,
                              face_stats: Optional[dict] = None) -> Tuple[int, int]:
    from sync.scene_scraper_backfill import generate_telegram_phashes as implementation
    params = inspect.signature(implementation).parameters
    kwargs: dict[str, Any] = {
        "limit": limit,
        "sleep_sec": sleep_sec,
        "video_ids": video_ids,
    }
    if "progress_callback" in params:
        kwargs["progress_callback"] = progress_callback
    if "run_id" in params:
        kwargs["run_id"] = run_id
    if "face_stats" in params:
        kwargs["face_stats"] = face_stats
    return implementation(conn, **kwargs)


def _update_media_files(media_dir: Path, video_id: str, matched: ScrapedScene, performers: List[str], http_client: Optional[Any]=None, conn: Optional[Any]=None, strict: bool=False) -> None:
    from sync.scene_scraper_backfill import _update_media_files as implementation
    return implementation(media_dir, video_id, matched, performers, http_client, conn, strict)
