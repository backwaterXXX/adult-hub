import os
import re
import argparse
import hashlib
import time
import json
import random
from common import db
from common import range_probe
from common.performers import is_performer_segment
import fcntl
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional, Set, Tuple, Iterable, Callable

from common.adaptive_throttle import AdaptiveResourceGovernor
from common.telegram_access_guard import TelegramAccessDeferred, assert_telegram_channel_read_allowed
from sync.category_mapping import map_category, map_categories
from sync.sync_shutdown import install_signal_handlers, stop_requested
from sync.db_schema import init_db as _init_db_impl
from sync.http_client import (
    fetch_json_with_retry as _fetch_json_with_retry,
    get_http_client as _get_http_client,
    http_get as _http_get,
    is_retryable_error as _is_retryable_error_impl,
    parse_retry_after as _parse_retry_after,
    retry_after_from_error as _retry_after_from_error_impl,
    SyncStopRequested,
)
from sync.sync_metrics import (
    observe_http_error as _observe_http_error_impl,
    observe_sync_stage as _observe_sync_stage_impl,
)
from sync.performer_enrichment import (
    PerformerEnrichmentServices,
    backfill_performers_from_titles as _backfill_performers_from_titles_impl,
)
from sync.telegram_pipeline import (
    TelegramSyncServices,
    safe_error_detail as _safe_error_detail,
    sync_telegram_channel_pipeline as _sync_telegram_channel_pipeline_impl,
    telegram_passes_tags as _telegram_passes_tags,
    telegram_tag_set as _telegram_tag_set,
    telegram_video_tags as _telegram_video_tags,
)
from sync.telegram_unavailable import reconcile_telegram_channel as _reconcile_telegram_channel_impl
from sync.media_files import (
    resolve_media_path as _resolve_media_path_impl,
    stable_media_basename as _stable_media_basename_impl,
)
from sync.library_cleanup import (
    LibraryCleanupServices,
    cleanup_orphaned_records as _cleanup_orphaned_records_impl,
    cleanup_retention as _cleanup_retention_impl,
    purge_videos as _purge_videos_impl,
)
from sync.data_migrations import (
    DataMigrationServices,
    CATEGORY_MAPPING_VERSION,
    REDUNDANT_PERFORMERS_VERSION,
    migrate_synced_files as _migrate_synced_files_impl,
    migrate_categories as _migrate_categories_impl,
    migrate_redundant_performers as _migrate_redundant_performers_impl,
)
from sync.dead_streams import (
    DeadStreamServices,
    RESOLVER_DEAD_MARKERS,
    deadlisted_ids,
    denylist_ids,
    expire_dead_streams as _expire_dead_streams_impl,
    filter_dead_streams,
    hide_dead_streams as _hide_dead_streams_impl,
    probe_playlist_url as _probe_playlist_url_impl,
    probe_stream_via_resolver as _probe_stream_via_resolver_impl,
    probe_stream_via_resolver_outcome as _probe_stream_via_resolver_outcome_impl,
)
from sync.thumbnails import (
    THUMB_FAIL_TTL_SECONDS,
    ThumbnailServices,
    _thumb_fail_marker,
    _valid_thumbnail_bytes,
    download_image as _download_image_impl,
    thumbnail_urls as _thumbnail_urls_impl,
)
from sync.provider_registry import (
    STREAM_MODE_DEFAULT,
    _STREAM_MODE_PER_PROVIDER,
    _PROVIDER_INFO,
    stream_mode_for_provider as _stream_mode_for_provider_impl,
    get_provider_info as _get_provider_info_impl,
    known_provider_names as _known_provider_names_impl,
    normalize_cleanup_provider as _normalize_cleanup_provider_impl,
    _telegram_channel_of_video as _telegram_channel_of_video_impl,
    _normalized_success_set as _normalized_success_set_impl,
    is_cleanup_allowed as _is_cleanup_allowed_impl,
)
from sync.category_collector import (
    CategoryCollectorServices,
    _CATEGORY_SKIP,
    register_category_skip as _register_category_skip_impl,
    fetch_provider_categories as _fetch_provider_categories_impl,
    fetch_provider_category_videos as _fetch_provider_category_videos_impl,
    collect_provider_categories as _collect_provider_categories_impl,
)
from sync.video_persistence import (
    VideoPersistenceServices,
    _merge_video_fields as _merge_video_fields_impl,
    persist_prepared_video as _persist_prepared_video_impl,
    sync_unique_video as _sync_unique_video_impl,
    flush_collected as _flush_collected_impl,
    republish_pending_videos as _republish_pending_videos_impl,
)
from sync.duplicate_files import (
    _write_catalog_backup, _duplicate_file_matches, _duplicate_move_file,
)
from sync.duplicate_jobs import (
    DuplicateJobServices,
    process_video_duplicate_jobs_locked as _process_video_duplicate_jobs_impl,
)
from common.duration import parse_duration_seconds
from common.performers import (
    ACTION_VERBS,
    MEDIA_EXT_SUFFIX_RE,
    NATIONALITY_PREFIXES,
    PARTICLES,
    TITLE_STOPWORDS,
    is_valid_performer_name,
    normalize_performers,
    prune_redundant_performers,
)
from common.performer_titles import parse_title_performers_with_known_map as _parse_title_performers_with_known_map
from common.logging_setup import configure_logging
from sync.display_titles import (
    clean_display_title,
    get_sync_slug_token_hook,
    register_sync_slug_token_hook,
)
from sync.external_metadata_scan import run_external_metadata_backfill as _run_external_metadata_backfill_impl

try:
    import httpx
except ImportError:
    httpx = None

from sync.sync_helpers import (
    sanitize_filename,
    format_category_name,
    parse_duration_to_seconds,
    parse_title_performers,
    _merge_video_fields,
    parse_retry_after,
    _retry_after_from_error,
    _is_retryable_error,
)
from sync.sync_settings import (
    RESOLVER_PUBLIC_URL,
    RESOLVER_API_URL,
    MEDIA_DIR,
    DB_URL,
    DATA_DIR,
    CONFIG,
    HIDE_DEAD_STREAMS,
    DEAD_STREAM_RESOLVER_TIMEOUT,
    DEAD_STREAM_DENYLIST_DAYS,
    PBC_BACKFILL_PER_RUN,
    TPDB_BACKFILL_PER_RUN,
    SCENE_BACKFILL_PER_RUN,
    CATALOG_AUTOMATION_ENABLED,
    CATALOG_AUTOMATION_INDEPENDENT_ENABLED,
    CATALOG_AUTOMATION_PER_RUN,
    RETENTION_DAYS,
    SYNC_TELEGRAM,
    TELEGRAM_CHANNELS,
    TELEGRAM_MAX_PAGES,
    logger,
)

def stream_mode_for_provider(video_id: str) -> str:
    return _stream_mode_for_provider_impl(video_id, config=CONFIG)

def get_provider_info(provider_key: str) -> Dict[str, str]:
    return _get_provider_info_impl(provider_key)

def known_provider_names() -> Set[str]:
    return _known_provider_names_impl()

def normalize_cleanup_provider(name: str) -> str:
    return _normalize_cleanup_provider_impl(name, config=CONFIG)

def _telegram_channel_of_video(video_id: str) -> Optional[str]:
    return _telegram_channel_of_video_impl(video_id)

def _normalized_success_set(providers_succeeded: Optional[Set[str]]) -> Set[str]:
    return _normalized_success_set_impl(providers_succeeded, config=CONFIG)

def is_cleanup_allowed(video_id: str, provider: Optional[str] = None,
                       providers_succeeded: Optional[Set[str]] = None) -> bool:
    return _is_cleanup_allowed_impl(
        video_id,
        provider=provider,
        providers_succeeded=providers_succeeded,
        config=CONFIG,
    )


def _check_resolver_auth(resolver_url: str) -> Optional[bool]:
    base_url = str(resolver_url).rstrip("/")
    try:
        from common.config import get_internal_api_token
        internal_token = get_internal_api_token()
    except Exception:
        internal_token = ""
    headers = {"Accept": "application/json"}
    if internal_token:
        headers["X-Internal-Token"] = internal_token
    try:
        import urllib.request
        req = urllib.request.Request(
            f"{base_url}/admin/internal/telegram/auth/any",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and isinstance(data.get("authorized"), bool):
                    return data["authorized"]
    except Exception:
        pass
    status_urls = [
        f"{base_url}/admin/internal/telegram/auth/status",
        f"{base_url}/admin/api/v2/telegram/auth/status",
    ]
    for status_url in status_urls:
        try:
            import urllib.request
            req = urllib.request.Request(status_url, headers=headers)
            with urllib.request.urlopen(req, timeout=30.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict) and ("authorized" in data or data.get("ok")):
                        return bool(data.get("authorized"))
        except Exception:
            continue
    return None


def _check_local_session_auth() -> bool:
    try:
        session_path = os.getenv("TELEGRAM_SESSION_PATH", "/data/telegram.session")
        if not session_path.endswith(".session"):
            session_path = f"{session_path}.session"
        if not os.path.isfile(session_path) or os.path.getsize(session_path) == 0:
            return False

        api_id_val = os.getenv("TELEGRAM_API_ID")
        api_hash_val = os.getenv("TELEGRAM_API_HASH")
        if not api_id_val or not api_hash_val:
            return False

        try:
            api_id_int = int(str(api_id_val).strip())
        except (ValueError, TypeError):
            return False

        try:
            from resolver.providers.telegram_session import is_session_authorized
        except ImportError:
            # The sync image has no Telegram client library (telethon), so the
            # session check fails closed there.
            return False

        import asyncio
        return bool(asyncio.run(is_session_authorized(session_path, api_id_int, str(api_hash_val).strip())))
    except Exception:
        return False


def is_telegram_authorized() -> bool:
    """Check if Telegram authorization is established via Resolver API or local session check.

    Fails closed: returns True ONLY when authorization is positively confirmed.
    File existence alone is NOT authorization.
    """
    resolver_url = os.getenv("RESOLVER_API_URL")
    if resolver_url:
        authed = _check_resolver_auth(resolver_url)
        if authed is not None:
            return authed
    return _check_local_session_auth()

def resolve_media_path(stored_path: str, media_dir: Path) -> Path:
    return _resolve_media_path_impl(stored_path, media_dir)

def stable_media_basename(video_id: str) -> str:
    return _stable_media_basename_impl(video_id)


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}













_HTTP_CLIENT: Optional[Any] = None

def get_http_client():
    global _HTTP_CLIENT
    _HTTP_CLIENT = _get_http_client(httpx, DEFAULT_HEADERS, _HTTP_CLIENT)
    return _HTTP_CLIENT

def http_get(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 15.0) -> bytes:
    return _http_get(
        url, headers=headers, timeout=timeout,
        get_client=get_http_client, default_headers=DEFAULT_HEADERS,
    )






def _data_migration_services() -> DataMigrationServices:
    return DataMigrationServices(
        logger=logger,
        resolve_media_path=resolve_media_path,
        stable_media_basename=stable_media_basename,
        map_categories=map_categories,
        prune_redundant_performers=prune_redundant_performers,
        resolver_public_urls=tuple(filter(None, (
            RESOLVER_PUBLIC_URL, os.getenv("STREAM_PUBLIC_URL_TELEGRAM"),
        ))),
    )


def migrate_synced_files(conn: db.Connection, media_dir: Path):
    return _migrate_synced_files_impl(conn, media_dir, services=_data_migration_services())


def migrate_categories(conn: db.Connection, media_dir: Path):
    return _migrate_categories_impl(
        conn, media_dir, services=_data_migration_services(),
        category_mapping_version=CATEGORY_MAPPING_VERSION,
    )


def migrate_redundant_performers(conn: db.Connection, media_dir: Path) -> int:
    return _migrate_redundant_performers_impl(
        conn, media_dir, services=_data_migration_services(),
        redundant_performers_version=REDUNDANT_PERFORMERS_VERSION,
    )




def init_db(db_url: str | None = None) -> db.Connection:
    return _init_db_impl(db_url or DB_URL, map_category_fn=map_category)






























_ACTIVE_SYNC_METRICS = None


def _observe_sync_stage(
    name: str, elapsed: float, failed: bool = False, *, deferred: bool = False,
) -> None:
    _observe_sync_stage_impl(_ACTIVE_SYNC_METRICS, name, elapsed, failed, deferred=deferred)


def _observe_http_error(url: str, error: Exception, retrying: bool) -> None:
    _observe_http_error_impl(_ACTIVE_SYNC_METRICS, url, error, retrying)


def fetch_json_with_retry(
    url: str, timeout: float = 20.0, max_retries: int = 3, desc: str = "request",
    *, before_attempt: Optional[Callable[[], None]] = None,
) -> Any:
    started = time.monotonic()
    failed = False
    deferred = False
    try:
        return _fetch_json_with_retry(
            url, timeout=timeout, max_retries=max_retries, desc=desc,
            http_get_fn=http_get, logger=logger, sleep_fn=time.sleep,
            is_retryable_fn=_is_retryable_error,
            on_error=lambda error, attempt, retrying, backoff: _observe_http_error(url, error, retrying),
            retry_after_fn=_retry_after_from_error,
            before_attempt=before_attempt,
            should_stop=stop_requested,
            random_fn=random.uniform,
            # Per-fetch retries keep their historical 3 s/30 s policy.  The
            # configurable 30 s/1800 s knobs belong to the runner between passes.
            backoff_base_seconds=3.0,
            backoff_max_seconds=30.0,
        )
    except (SyncStopRequested, TelegramAccessDeferred):
        deferred = True
        raise
    except Exception:
        failed = True
        raise
    finally:
        _observe_sync_stage(
            "http_request", time.monotonic() - started, failed, deferred=deferred,
        )

def fetch_provider_categories(provider: str) -> List[Dict[str, str]]:
    return _fetch_provider_categories_impl(
        provider,
        resolver_api_url=RESOLVER_API_URL,
        fetch_json_fn=fetch_json_with_retry,
    )


def fetch_provider_category_videos(provider: str, category_id: str, page: int) -> List[Dict[str, Any]]:
    return _fetch_provider_category_videos_impl(
        provider,
        category_id,
        page,
        resolver_api_url=RESOLVER_API_URL,
        fetch_json_fn=fetch_json_with_retry,
    )


def register_category_skip(provider: str, category_id: str) -> None:
    """Register a (provider, category) pair to skip in category walks."""
    _register_category_skip_impl(provider, category_id, skips=_CATEGORY_SKIP)


def _category_collector_services() -> CategoryCollectorServices:
    return CategoryCollectorServices(
        fetch_categories=fetch_provider_categories,
        fetch_category_videos=fetch_provider_category_videos,
        get_provider_info=get_provider_info,
        format_category_name=format_category_name,
        map_category=map_category,
        merge_video_fields=_merge_video_fields,
        category_skips=_CATEGORY_SKIP,
        logger=logger,
        sleep_fn=time.sleep,
        category_fetch_delay_seconds=(CONFIG.sync.category_fetch_delay_seconds if CONFIG else 2.5),
    )


def collect_provider_categories(collected: Dict[str, Dict[str, Any]], provider: str, max_pages: int) -> bool:
    """Merge category membership from a provider into the deduplicated catalog."""
    return _collect_provider_categories_impl(
        collected,
        provider,
        max_pages,
        services=_category_collector_services(),
    )

# Politeness delay between upstream listing fetches (upstreams throttle
# bursts with 429). Applies to browse sections and the category loop.

def _thumbnail_services() -> ThumbnailServices:
    return ThumbnailServices(
        http_get=http_get,
        logger=logger,
        time=time,
        fail_ttl_seconds=THUMB_FAIL_TTL_SECONDS,
    )


def thumbnail_urls(raw_url: str) -> Tuple[str, str]:
    return _thumbnail_urls_impl(
        raw_url,
        resolver_public_url=RESOLVER_PUBLIC_URL,
        resolver_api_url=RESOLVER_API_URL,
    )


def download_image(url: str, dest_path: Path):
    return _download_image_impl(url, dest_path, services=_thumbnail_services())


def download_image_if_missing(url: str, dest_path: Path,
                              *, on_published: Optional[Callable[[], None]] = None) -> bool:
    from sync.thumbnails import download_image_if_missing as _download_if_missing
    return _download_if_missing(url, dest_path, services=_thumbnail_services(),
                                on_published=on_published)












def _persist_prepared_video(conn: db.Connection, prepared: Dict[str, Any]):
    """Persist one media-prepared video inside the caller's DB transaction."""
    _persist_prepared_video_impl(conn, prepared, time_fn=time.time)


def _load_sync_alias_map(conn: Optional[db.Connection]) -> Optional[Dict[str, str]]:
    if conn is None:
        return None
    try:
        rows = conn.execute("SELECT alias, canonical FROM performer_aliases").fetchall()
        return {str(a).strip().lower(): str(c).strip() for a, c in rows if a and c}
    except db.Error as exc:
        logger.warning(
            "Could not load performer aliases; continuing without canonicalization (%s).",
            type(exc).__name__,
        )
        return None


def _video_persistence_services(conn: Optional[db.Connection] = None) -> VideoPersistenceServices:
    alias_map = _load_sync_alias_map(conn)
    norm_fn = (lambda names: normalize_performers(names, alias_map=alias_map)) if alias_map else normalize_performers

    return VideoPersistenceServices(
        stable_media_basename=stable_media_basename,
        map_categories=map_categories,
        normalize_performers=norm_fn,
        thumbnail_urls=thumbnail_urls,
        download_image=download_image,
        sync_unique_video=sync_unique_video,
        persist_prepared_video=_persist_prepared_video,
        logger=logger,
        time_fn=time.time,
    )


def sync_unique_video(video: Dict[str, Any], genres: Set[str], tags: Set[str],
                      target_dir: Path, conn: db.Connection, commit: bool = True,
                      *, _prepare_only: bool = False, _existing_rows: Optional[dict] = None):
    return _sync_unique_video_impl(
        video=video,
        genres=genres,
        tags=tags,
        target_dir=target_dir,
        conn=conn,
        commit=commit,
        _prepare_only=_prepare_only,
        _existing_rows=_existing_rows,
        services=_video_persistence_services(conn),
    )


def flush_collected(collected: Dict[str, Dict[str, Any]], conn: db.Connection,
                    media_dir: Path, source_name: str = "", *, raise_on_error: bool = False) -> int:
    """Flush collected videos to DB and media_dir, merging previously known genres and tags from DB.
    Clears the dictionary after writing to free memory and prevent re-writing."""
    return _flush_collected_impl(
        collected=collected,
        conn=conn,
        media_dir=media_dir,
        source_name=source_name,
        raise_on_error=raise_on_error,
        hide_dead_streams=HIDE_DEAD_STREAMS,
        services=_video_persistence_services(conn),
    )


def republish_pending_videos(conn: db.Connection, media_dir: Path,
                             limit: int = 50) -> Dict[str, int]:
    """Retry library publication for catalog rows whose sidecars never landed."""
    return _republish_pending_videos_impl(
        conn, media_dir, services=_video_persistence_services(conn), limit=limit,
    )




def cleanup_orphaned_records(media_dir: Path, conn: db.Connection,
                             providers_succeeded: Optional[Set[str]] = None):
    return _cleanup_orphaned_records_impl(
        media_dir, conn, providers_succeeded,
        services=LibraryCleanupServices(
            is_cleanup_allowed=is_cleanup_allowed,
            video_is_disabled=_video_is_disabled,
            resolve_media_path=resolve_media_path,
            logger=logger,
            time=time,
        ),
    )

def cleanup_retention(conn: db.Connection, media_dir: Path, retention_days: int,
                      providers_succeeded: Optional[Set[str]] = None):
    return _cleanup_retention_impl(
        conn, media_dir, retention_days, providers_succeeded,
        services=LibraryCleanupServices(
            is_cleanup_allowed=is_cleanup_allowed,
            video_is_disabled=_video_is_disabled,
            resolve_media_path=resolve_media_path,
            logger=logger,
            time=time,
        ),
    )

def _dead_stream_services() -> DeadStreamServices:
    return DeadStreamServices(
        stream_mode_for_provider=stream_mode_for_provider,
        resolver_api_url=RESOLVER_API_URL,
        logger=logger,
        default_headers=DEFAULT_HEADERS,
        time=time,
        resolver_timeout=DEAD_STREAM_RESOLVER_TIMEOUT,
        denylist_days=DEAD_STREAM_DENYLIST_DAYS,
    )


def probe_playlist_url(playlist_url: str) -> Optional[bool]:
    ua = DEFAULT_HEADERS.get("User-Agent") if "DEFAULT_HEADERS" in globals() else None
    return _probe_playlist_url_impl(playlist_url, user_agent=ua)


def probe_stream_via_resolver(comp_id: str) -> Optional[bool]:
    return _probe_stream_via_resolver_impl(
        comp_id,
        services=_dead_stream_services(),
        probe_playlist_fn=probe_playlist_url,
    )


def probe_stream_via_resolver_outcome(comp_id: str) -> str:
    return _probe_stream_via_resolver_outcome_impl(comp_id, services=_dead_stream_services())


def hide_dead_streams(collected: Dict[str, Dict[str, Any]], conn: db.Connection) -> None:
    return _hide_dead_streams_impl(collected, conn, services=_dead_stream_services())


def expire_dead_streams(conn: db.Connection, providers_succeeded: Optional[Set[str]] = None) -> int:
    return _expire_dead_streams_impl(
        conn, providers_succeeded=providers_succeeded, services=_dead_stream_services(),
    )



def purge_videos(conn: db.Connection, media_dir: Path, comp_ids: List[str], reason: str,
                 providers_succeeded: Optional[Set[str]] = None, force: bool = False) -> int:
    return _purge_videos_impl(
        conn, media_dir, comp_ids, reason, providers_succeeded, force,
        services=LibraryCleanupServices(
            is_cleanup_allowed=is_cleanup_allowed,
            video_is_disabled=_video_is_disabled,
            resolve_media_path=resolve_media_path,
            logger=logger,
            time=time,
        ),
    )








def safe_process_duplicate_jobs_checkpoint(
    conn: db.Connection,
    media_dir: Path,
    collected: Optional[Dict[str, Any]] = None,
    resource_governor: Any = None,
) -> int:
    """Safe checkpoint for processing duplicate/merge jobs during full sync.

    Safety invariants:
    1. Must NOT run if in-memory collected records exist (len(collected) > 0),
       preventing subsequent flushes from overwriting merged performer names.
    2. Must verify no open uncommitted transaction.
    3. If jobs are processed, any newly added performer aliases are immediately
       available to subsequent pipeline stages via _video_persistence_services.
    """
    if collected:
        # Invariant: Unflushed in-memory video records exist! Cannot run safely now.
        return 0
    try:
        from common.job_queue import WORKER_ACTIONS
        has_jobs = conn.execute(
            "SELECT 1 FROM video_duplicate_jobs WHERE state='queued' "
            "AND action = ANY(%s) LIMIT 1",
            (list(WORKER_ACTIONS),),
        ).fetchone()
        if not has_jobs:
            return 0
        options = {} if resource_governor is None else {"resource_governor": resource_governor}
        completed = process_video_duplicate_jobs(conn, media_dir, **options)
        if completed > 0:
            logger.info("Safe checkpoint processed %d queued decision(s).", completed)
            try:
                trig = Path(os.getenv("SYNC_TRIGGER_FILE", "/data/cache/sync.trigger"))
                if trig.exists():
                    payload = json.loads(trig.read_text()) if trig.stat().st_size else {}
                    if isinstance(payload, dict) and payload.get("action") == "jobs":
                        trig.unlink(missing_ok=True)
            except Exception:
                logger.debug("Ignored exception in safe_process_duplicate_jobs_checkpoint", exc_info=True)
        return completed
    except Exception as e:
        logger.warning("Could not process queued duplicate decisions at checkpoint: %s", e)
        return 0


def run_jobs_only(resource_governor: Any = None) -> int:
    """Process queued duplicate decisions and performer merges without full sync.

    Initializes only the minimal database connection and media directory required
    for video_duplicate_jobs, processes the queue, and exits immediately.
    Guarded by .adult-hub-sync.lock to ensure it does not run concurrently with full sync.
    """
    lock_path = DATA_DIR / ".adult-hub-sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Full sync is active; queue will be processed at next safe sync checkpoint.")
            return 0
        try:
            conn = init_db()
            try:
                options = {} if resource_governor is None else {"resource_governor": resource_governor}
                completed = process_video_duplicate_jobs(
                    conn, MEDIA_DIR, include_long_running=True, **options,
                )
                if completed > 0:
                    logger.info("Jobs worker completed %d queued decision(s).", completed)
                return completed
            finally:
                conn.close()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _jobs_lock_root(conn: db.Connection, media_dir: Path) -> Path:
    return DATA_DIR.resolve()


def process_video_duplicate_jobs(
    conn: db.Connection,
    media_dir: Path,
    *,
    include_long_running: bool = False,
    resource_governor: Any = None,
) -> int:
    """Serialize queue consumers; an OS lock makes restart recovery safe."""
    lock_root = _jobs_lock_root(conn, media_dir)
    lock_root.mkdir(parents=True, exist_ok=True)
    lock_path = lock_root / ".video_duplicate_jobs.lock"
    with lock_path.open("a") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another sync worker owns the durable job queue")
            return 0
        try:
            options = {} if resource_governor is None else {"resource_governor": resource_governor}
            return _process_video_duplicate_jobs_locked(
                conn, media_dir, include_long_running=include_long_running, **options,
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _run_external_metadata_backfill(conn: db.Connection, media_dir: Path, report_progress) -> dict:
    """Run the same bounded external metadata passes as sync without rescanning sources."""
    return _run_external_metadata_backfill_impl(
        conn,
        media_dir,
        report_progress,
        pbc_limit=PBC_BACKFILL_PER_RUN,
        tpdb_limit=TPDB_BACKFILL_PER_RUN,
        scenes_limit=SCENE_BACKFILL_PER_RUN,
        logger=logger,
    )


def _run_telegram_fingerprint_scan(conn: db.Connection, media_dir: Path, video_ids, report_progress):
    """Run a durable targeted Telegram fingerprint job without scanning channels."""
    from sync.scene_scrapers import backfill_telegram_fingerprints
    return backfill_telegram_fingerprints(
        conn, media_dir, limit=len(video_ids), sleep_sec=0.5, video_ids=video_ids,
        progress_callback=report_progress,
    )


def _duplicate_job_services(resource_governor: Any = None) -> DuplicateJobServices:
    """Build current dependencies so the sync facade stays patchable."""
    return DuplicateJobServices(
        jobs_lock_root=_jobs_lock_root,
        video_is_disabled=_video_is_disabled,
        write_catalog_backup=_write_catalog_backup,
        duplicate_file_matches=_duplicate_file_matches,
        duplicate_move_file=_duplicate_move_file,
        resolve_media_path=resolve_media_path,
        probe_stream=probe_stream_via_resolver,
        logger=logger,
        probe_stream_detailed=probe_stream_via_resolver_outcome,
        thumbnail_urls=thumbnail_urls,
        download_image_if_missing=download_image_if_missing,
        external_metadata_backfill=_run_external_metadata_backfill,
        telegram_fingerprint_scan=_run_telegram_fingerprint_scan,
        resource_governor=resource_governor,
    )


def _process_video_duplicate_jobs_locked(
    conn: db.Connection,
    media_dir: Path,
    *,
    include_long_running: bool = False,
    resource_governor: Any = None,
) -> int:
    return _process_video_duplicate_jobs_impl(
        conn, media_dir, services=_duplicate_job_services(resource_governor),
        include_long_running=include_long_running,
    )


def _performer_enrichment_services():
    return PerformerEnrichmentServices(
        parse_title_performers=parse_title_performers,
        stable_media_basename=stable_media_basename,
        logger=logger,
    )


def run_catalog_automation(conn: db.Connection, limit: int = 200,
                           rule_ids: list[str] | None = None) -> dict:
    """Review the waiting proposal queue, in its own transaction.

    The rules and the history live in ``common.automation``; this wrapper exists so
    the sync pass calls the facade like every other stage, and so the pass tests
    can stub the whole thing without a database. ``rule_ids`` narrows the pass to one
    rule and the stages it owns; left unset the durable scheduler scope answers, so a
    scope an operator stored keeps the scheduled pass narrow across a restart, and only
    an undeclared scope leaves it the full pass.
    """
    from common.automation import scheduled_pass as _scheduled_pass

    with conn:
        return _scheduled_pass(conn, limit=limit, explicit_rule_ids=rule_ids)


def backfill_performers_from_titles(conn: db.Connection, media_dir: Path) -> int:
    return _backfill_performers_from_titles_impl(
        conn, media_dir, services=_performer_enrichment_services()
    )


def _telegram_sync_services(
    conn: Optional[db.Connection] = None, resource_governor: Any = None,
) -> TelegramSyncServices:
    """Build dynamic dependencies so the long-standing sync facade remains patchable."""
    def check_access(channel_id: str) -> None:
        config = CONFIG if CONFIG and CONFIG.get_source("telegram") else None
        assert_telegram_channel_read_allowed(conn, channel_id, config=config)

    return TelegramSyncServices(
        resolver_public_url=RESOLVER_PUBLIC_URL,
        resolver_api_url=RESOLVER_API_URL,
        map_category=map_category,
        merge_video_fields=_merge_video_fields,
        purge_videos=purge_videos,
        fetch_json_with_retry=fetch_json_with_retry,
        flush_collected=flush_collected,
        logger=logger,
        time=time,
        observe_stage=_observe_sync_stage,
        category_fetch_delay_seconds=(CONFIG.sync.category_fetch_delay_seconds if CONFIG else 2.5),
        check_channel_access=(check_access if conn is not None else None),
        stop_requested=(stop_requested if conn is not None else None),
        resource_governor=resource_governor,
    )


def _video_is_disabled(video_id: str, provider: Optional[str] = None) -> bool:
    if not CONFIG:
        return False
    provider = provider or video_id.split(":", 1)[0]
    if provider in CONFIG.get_disabled_provider_names():
        return True
    if provider == "telegram":
        parts = video_id.split(":")
        return len(parts) > 2 and parts[1] in CONFIG.get_disabled_telegram_channel_ids()
    return False


def sync_telegram_channel_pipeline(
    channel_id: str, channel_cfg: Any, conn: db.Connection,
    media_dir: Path, collected: Dict[str, Dict[str, Any]], *, sync_mode: str = "scheduled",
    resource_governor: Any = None,
):
    """Apply channel filters and consume one resumable raw history batch per run."""
    return _sync_telegram_channel_pipeline_impl(
        channel_id, channel_cfg, conn, media_dir, collected,
        services=_telegram_sync_services(conn, resource_governor), sync_mode=sync_mode,
    )


def reconcile_telegram_channel(*args, **kwargs):
    return _reconcile_telegram_channel_impl(*args, **kwargs)


def _video_id_snapshot(conn: db.Connection) -> Dict[str, Set[str]]:
    grouped: Dict[str, Set[str]] = {}
    for video_id, provider in conn.execute("SELECT id, provider FROM videos"):
        grouped.setdefault(str(provider or "unknown"), set()).add(str(video_id))
    return grouped


def _write_sync_history(report: dict) -> None:
    path = Path(os.getenv("SYNC_HISTORY_FILE", "/data/cache/sync_history.json"))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            current = json.loads(path.read_text()) if path.exists() else {"runs": []}
            runs = current.get("runs", []) if isinstance(current, dict) else []
        except (OSError, ValueError, TypeError):
            runs = []
        runs.insert(0, report)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"runs": runs[:100]}))
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("Could not save sync history: %s", e)


def run_sync(source_filter: Optional[str] = None, sync_mode: str = "scheduled",
             *, skip_telegram_channels: bool = False, resource_governor: Any = None):
    """Serialize sync runs so duplicate jobs and catalog writes have one owner."""
    lock_path = DATA_DIR / ".adult-hub-sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if resource_governor is None:
                return _run_sync_locked(source_filter, sync_mode, skip_telegram_channels)
            return _run_sync_locked(
                source_filter, sync_mode, skip_telegram_channels,
                resource_governor=resource_governor,
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _run_sync_locked(source_filter: Optional[str] = None, sync_mode: str = "scheduled",
                     skip_telegram_channels: bool = False, resource_governor: Any = None):
    """Run one sync pass (compatibility facade)."""
    from sync.sync_orchestration import _run_sync_locked as implementation
    options = {} if resource_governor is None else {"resource_governor": resource_governor}
    return implementation(source_filter, sync_mode, skip_telegram_channels, **options)


if __name__ == "__main__":
    # Started by ``sync/runner.py`` as its own process: the fingerprints and the
    # visual frames it fetches are sync's bytes, whatever module they call from.
    range_probe.declare_process_role("sync")
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", help="Sync one configured provider or Telegram channel")
    parser.add_argument("--sync-mode", choices=("scheduled", "new", "backfill"), default="scheduled",
                        help="Run the normal combined pass, latest materials only, or one history batch")
    parser.add_argument("--skip-telegram-channels", action="store_true",
                        help="Run the full maintenance/enrichment pass without fetching Telegram channel history")
    parser.add_argument("--jobs-only", action="store_true", help="Process queued duplicate decisions / performer merges and exit immediately")
    args = parser.parse_args()
    if args.jobs_only:
        run_jobs_only(AdaptiveResourceGovernor(logger=logger))
        raise SystemExit(0)
    # A deploy stops the container, and Docker's SIGTERM used to kill this
    # process mid-channel. Record the request instead so the pass can finish the
    # channel it is on, flush the collected batch and write its history. The
    # jobs-only worker is left with the default disposition: it has no
    # checkpoint to reach, and durable jobs are recovered by their leases.
    install_signal_handlers()
    raise SystemExit(0 if run_sync(
        args.source, args.sync_mode,
        skip_telegram_channels=args.skip_telegram_channels,
        resource_governor=AdaptiveResourceGovernor(logger=logger),
    ) else 1)
