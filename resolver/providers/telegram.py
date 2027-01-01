"""Telegram provider: private channels read with a user account via MTProto.

Phase 1: channel = studio/category. Without hashtags (phase 2, not implemented).

Configuration (environment variables; secrets NEVER appear in logs,
URLs or VideoItem):
  TELEGRAM_API_ID        - numeric API ID from https://my.telegram.org (required)
  TELEGRAM_API_HASH      - API hash (required, kept only in memory)
  TELEGRAM_SESSION_PATH  - session file path (default: /data/telegram.session)
  TELEGRAM_CHANNELS      - comma-separated channel identifiers,
                           e.g. "-1001234567890,someusername" (required)
  TELEGRAM_MAX_HISTORY   - number of history pages (50 messages each) to fetch
                           per browse/category call (default: 1)

Session login (session must be authenticated BEFORE using the provider):
  1. Set TELEGRAM_API_ID / TELEGRAM_API_HASH in the environment.
  2. Step 1 (send SMS verification code)::

       python3 -c "
       import asyncio
       from resolver.providers.telegram import login
       print(asyncio.run(login('+48123456789')))"

     Returns "code_sent:<phone>" after sending the code.
  3. Step 2 (confirm with SMS code, optionally 2FA password)::

       python3 -c "
       import asyncio
       from resolver.providers.telegram import login
       print(asyncio.run(login('+48123456789', code='12345')))"

     Returns "authorized" upon successful login. The session file is written
     to TELEGRAM_SESSION_PATH - mount it into docker as a volume to persist restarts.

Proxy contract (resolver/app.py):
  * resolve_stream(provider_video_id) returns marker ``tg://{ref}`` (NEVER
    any direct Telegram HTTP URL - playback goes exclusively through proxy).
  * ``async def download_range(self, ref, offset, length)`` - async generator
    yielding bytes from ``client.iter_download`` (chunk ~1MB; length=None
    means "until end of file").
  * ``async def file_size(self, ref) -> Optional[int]`` - file size
    from metadata or None when unknown.

Ref format (stable, built by extract_file_ref):
  ``{channel_id}:{message_id}:{file_unique_id}``
"""

import asyncio
from contextlib import asynccontextmanager, nullcontext
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, AsyncIterator, Awaitable, Callable, List, Optional, Tuple

from resolver import playback_view
from resolver.providers.base import BaseProvider, CategoryItem, VideoItem
from resolver.providers.telegram_metadata import (
    _ALIAS_MAP_CACHE,  # noqa: F401 - compatibility export
    _KNOWN_PERFORMERS_CACHE,  # noqa: F401 - compatibility export
    load_known_performers, load_alias_map, load_performer_catalog,
    match_known_performers,  # noqa: F401 - compatibility export
)
from resolver.providers.telegram_config import (
    _entity_ref,
    _get_api_hash,
    _get_api_id,
    _get_channels,
    _get_config,
    _get_max_history,
    _get_min_duration,
    _get_session_path,
    is_channel_authorized,
    passes_duration_filter,
)
from resolver.providers.telegram_download import (
    LEGAL_REQUEST_SIZES,  # noqa: F401 - compatibility export
    _check_declared_span,
    _close_global_stream_manager,
    _download_block,
    _download_sequential,
    _get_global_stream_manager,
    _is_parallel_stream_enabled,
    _legal_request_size,  # noqa: F401 - compatibility export
)
from resolver.providers.telegram_thumbnails import (
    _cache_thumb_impl, download_thumb_impl as _download_thumb_impl,
    _download_thumb_uncached_impl,
    _fetch_and_cache_thumb_impl,
)

from resolver.providers.telegram_messages import (
    _caption_of,  # noqa: F401 - compatibility export
    _duration_of,
    _filter_caption_for_title,  # noqa: F401 - compatibility export
    _filename_to_title,  # noqa: F401 - compatibility export
    _nested_unique_id as _nested_unique_id,
    _size_of,
    _text_hits as _text_hits,
    channel_to_category,
    extract_file_ref,  # noqa: F401 - compatibility export
    extract_hashtags,  # noqa: F401 - compatibility export
    message_object_to_dict as _message_to_dict,
    parse_caption_title,  # noqa: F401 - compatibility export
    thumb_api_path,  # noqa: F401 - compatibility export
)
from resolver.providers.telegram_item_mapping import (
    message_to_video_impl as _message_to_video_impl,
    prepare_legacy_catalog as _prepare_legacy_catalog_impl,
)
from resolver.providers.telegram_message_cache import (
    _evict_cached_message,
    _get_cached_message,
    _message_cache_size_bytes,  # noqa: F401 - compatibility export
)
from resolver.providers.telegram_retry import is_retryable, retry_stream
from resolver.providers.telegram_history import (
    channel_title as _channel_title_impl,
    fetch_history as _fetch_history_impl,
    passes_tag_filter,
)
from resolver.providers.telegram_session import (
    interactive_login,  # noqa: F401 - compatibility export
    is_session_authorized,  # noqa: F401 - compatibility export
    login as _login_impl,
    require_client as _require_client_impl,  # noqa: F401 - compatibility export
    validate_api_credentials,  # noqa: F401 - compatibility export
    validate_phone_number,  # noqa: F401 - compatibility export
)
from resolver.providers.telegram_variants import (
    extract_message_variants,
    extract_variant_info,  # noqa: F401 - compatibility export
    find_variant_document,
    should_ignore_alt_documents,
)
from resolver.providers.telegram_errors import TelegramMessageNotFound
from resolver.providers.telegram_filesize import (
    file_size_impl,
    set_cached_file_size,
)

logger = logging.getLogger(__name__)

PROVIDER_NAME = "telegram"
PAGE_SIZE = 50
SEARCH_HISTORY_LIMIT = 200
DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # ~1MB na chunk z iter_download
THUMB_TIMEOUT_SECONDS = 8.0
THUMB_CACHE_TTL_SECONDS = 3600.0
THUMB_FAILURE_TTL_SECONDS = 30.0
THUMB_CACHE_MAX_ENTRIES = 256
THUMB_CACHE_MAX_BYTES = 32 * 1024 * 1024
CATEGORIES_CACHE_TTL_SECONDS = 600.0
CHANNEL_TITLE_CACHE_TTL_SECONDS = 3600.0
CATEGORY_TITLE_TIMEOUT_SECONDS = 8.0
CATEGORIES_FETCH_CONCURRENCY = 4
HISTORY_CACHE_TTL_SECONDS = 90.0
HISTORY_CACHE_MAX_ENTRIES = 64


def _monotonic() -> float:
    return time.monotonic()

_client = None
_client_lock = None


async def reset_telegram_client(account_id: Optional[str] = None) -> None:
    """Reset Telethon client reference safely, scoping to account_id when specified."""
    global _client, _client_lock
    if account_id and account_id != "default":
        try:
            from resolver.providers.telegram_router import get_telegram_router
            await get_telegram_router().reset_account_client(account_id)
        except Exception as exc:
            logger.debug("Error resetting telegram router client for %s: %s", account_id, exc)
        return

    old_client = _client
    _client = None
    _client_lock = None
    if old_client is not None:
        try:
            if hasattr(old_client, "is_connected") and old_client.is_connected():
                await asyncio.wait_for(old_client.disconnect(), timeout=5.0)
            elif hasattr(old_client, "disconnect"):
                res = old_client.disconnect()
                if asyncio.iscoroutine(res):
                    await asyncio.wait_for(res, timeout=5.0)
        except Exception as exc:
            logger.debug("Error disconnecting Telegram client during reset: %s", exc)


# ---------------------------------------------------------------------------
# Configuration (clean env reads; secrets never appear in logs)
# ---------------------------------------------------------------------------



















def _prepare_legacy_catalog(known_performers, aliases):
    return _prepare_legacy_catalog_impl(known_performers, aliases)


def _prepare_external_performer_catalog():
    from common.performer_catalog import prepare_catalog

    catalog = load_performer_catalog()
    external = [row for row in catalog if str(row.get("id") or "").startswith(
        ("stashdb:", "theporndb:", "fansdb:")
    )]
    return prepare_catalog(external)


# Build one shared snapshot off the event loop. The lock coalesces concurrent
# misses, including an empty catalogue, and the TTL bounds staleness.
_PERFORMER_SNAPSHOT_TTL = 300.0
_performer_snapshot = None
_performer_snapshot_at = 0.0
_performer_snapshot_lock = threading.Lock()


def _load_performer_snapshot():
    global _performer_snapshot, _performer_snapshot_at
    with _performer_snapshot_lock:
        now = time.monotonic()
        if _performer_snapshot is not None and now - _performer_snapshot_at < _PERFORMER_SNAPSHOT_TTL:
            return _performer_snapshot
        snapshot = (load_known_performers(), load_alias_map(), _prepare_external_performer_catalog())
        _performer_snapshot = snapshot
        _performer_snapshot_at = time.monotonic()
        return snapshot


def message_to_video(msg: dict, channel_title: str,
                     known_performers=None, aliases=None,
                     prepared_known_map=None, prepared_catalog=None) -> Optional[VideoItem]:
    """Mapuje message_dict z materialem video na VideoItem (None gdy brak video).

    known_performers/aliases: legacy compatibility inputs; automatic cast
    assignment requires an exact identity from the external performer catalogue.
    """
    return _message_to_video_impl(
        msg,
        channel_title,
        known_performers,
        aliases,
        prepared_known_map,
        prepared_catalog,
        load_known_performers_fn=load_known_performers,
        load_alias_map_fn=load_alias_map,
        load_performer_catalog_fn=load_performer_catalog,
        prepare_legacy_catalog_fn=_prepare_legacy_catalog,
    )


# ---------------------------------------------------------------------------
# Warstwa MTProto (Telethon ladowany leniwie WEWNATRZ funkcji)
# ---------------------------------------------------------------------------

def _parse_ref(ref: str) -> Tuple[str, int, str]:
    parts = (ref or "").rsplit(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[2]:
        raise ValueError(f"Invalid telegram ref: {ref!r}")
    try:
        message_id = int(parts[1])
    except (TypeError, ValueError):
        raise ValueError(f"Invalid telegram ref: {ref!r}") from None
    return parts[0], message_id, parts[2]


async def _require_client():
    """Singleton klienta Telethon managed by router pool to prevent duplicate sessions."""
    from resolver.providers.telegram_router import get_telegram_router
    return await get_telegram_router().get_client_for_account("default")


_ORIGINAL_REQUIRE_CLIENT = _require_client

# Explicit injectable test seam for testing account router lease behavior
_CLIENT_LEASE_SEAM: Optional[Callable[..., Any]] = None


@asynccontextmanager
async def _acquire_client_lease(
    channel_ref: Optional[str] = None,
    affinity_account: Optional[str] = None,
    *,
    exclude_accounts: Optional[set[str]] = None,
    role: Optional[str] = None,
) -> AsyncIterator[Tuple[str, Any]]:
    """Acquire a client lease via TelegramAccountRouter without duplicate session fallback."""
    if _CLIENT_LEASE_SEAM is not None:
        async with _CLIENT_LEASE_SEAM(channel_ref=channel_ref, affinity_account=affinity_account) as res:
            yield res
        return

    from resolver.providers.telegram_router import get_telegram_router

    router = get_telegram_router()
    lease_kwargs: dict[str, Any] = {"affinity_account": affinity_account}
    if exclude_accounts:
        lease_kwargs["exclude_accounts"] = exclude_accounts
    if role is not None:
        lease_kwargs["role"] = role
    if channel_ref:
        async with router.channel_lease(str(channel_ref), **lease_kwargs) as (aid, client):
            yield (aid, client)
    else:
        async with router.client_lease(**lease_kwargs) as (aid, client):
            yield (aid, client)


_DEFAULT_ACQUIRE_CLIENT_LEASE = _acquire_client_lease


def _is_flood_wait_exception(exc: BaseException) -> bool:
    return (
        "floodwait" in type(exc).__name__.casefold()
        or getattr(exc, "seconds", None) is not None
    )


def _is_failover_eligible_exception(exc: BaseException) -> bool:
    """Return True when a metadata/history error on one account may retry on another."""
    if isinstance(exc, (asyncio.CancelledError, TelegramMessageNotFound, TypeError, AttributeError)):
        return False
    if _is_flood_wait_exception(exc):
        return False
    if isinstance(exc, ValueError):
        msg = str(exc).casefold()
        return "input entity" in msg or "peer" in msg
    return True


async def _run_with_channel_failover(
    channel_ref: str,
    op: Callable[[str, Any], Awaitable[Any]],
    *,
    role: Optional[str] = None,
    max_failovers: int = 1,
) -> Any:
    """Run a metadata/history operation with single bounded failover on shared channels."""
    from common.transfer_priority import transfer_role
    from resolver.providers.telegram_router import get_telegram_router

    router = get_telegram_router()
    excluded: set[str] = set()
    last_exc: Optional[BaseException] = None
    lease_fn = _acquire_client_lease
    supports_exclude = _CLIENT_LEASE_SEAM is None and lease_fn is _DEFAULT_ACQUIRE_CLIENT_LEASE
    attempts = max(1, int(max_failovers) + 1) if supports_exclude else 1

    role_ctx = transfer_role(role) if role is not None else nullcontext()
    with role_ctx:
        for attempt in range(attempts):
            acquired_id: Optional[str] = None
            started_at = _monotonic()
            lease_cm = (
                lease_fn(channel_ref, exclude_accounts=excluded)
                if excluded
                else lease_fn(channel_ref)
            )
            try:
                async with lease_cm as (aid, client):
                    acquired_id = aid
                    result = await op(aid, client)
                    router.record_operation_latency(aid, (_monotonic() - started_at) * 1000.0)
                    return result
            except BaseException as exc:
                if acquired_id is None:
                    if last_exc is not None:
                        raise last_exc from None
                    raise
                if not _is_failover_eligible_exception(exc) or attempt >= attempts - 1:
                    raise
                last_exc = exc
                excluded.add(acquired_id)
                logger.warning(
                    "Telegram channel %s operation failed on account %s (%s); trying alternate eligible account",
                    channel_ref,
                    acquired_id,
                    type(exc).__name__,
                )
    assert last_exc is not None
    raise last_exc


async def _channel_title(client, channel_ref, entity=None) -> str:
    return await _channel_title_impl(
        client,
        channel_ref,
        entity,
        config_fn=_get_config,
        entity_ref_fn=_entity_ref,
    )


async def _fetch_history(client, entity, page: int = 1, max_pages: Optional[int] = None,
                         offset_id: Optional[int] = None, limit: Optional[int] = None) -> list:
    """Fetch channel history with the existing pagination and media filter."""
    return await _fetch_history_impl(
        client,
        entity,
        page=page,
        max_pages=max_pages,
        offset_id=offset_id,
        limit=limit,
        max_history_fn=_get_max_history,
    )


async def login(phone: str, code: Optional[str] = None,
                password: Optional[str] = None) -> str:
    """Two-step userbot session login (SMS/Telegram verification code).

    Step 1: ``await login("+48123456789")`` -> sends code and returns
    ``"code_sent:<phone>"``. Step 2: ``await login("+48123456789",
    code="12345")`` (+ optional ``password`` for 2FA) -> returns
    ``"authorized"``. If already logged in, returns ``"already_authorized"``.
    """
    return await _login_impl(
        phone,
        code,
        password,
        api_id_fn=_get_api_id,
        api_hash_fn=_get_api_hash,
        session_path_fn=_get_session_path,
    )
# ---------------------------------------------------------------------------
# Parallel Telegram streaming configuration and helpers
# ---------------------------------------------------------------------------


def _map_history_messages(messages, category_id, title, kp, am, prepared_catalog,
                          ch_cfg, min_duration):
    """Map one history page to video items away from the event loop.

    Per-message caption parsing and cast resolution are CPU work: a page of 500
    messages held the loop long enough for the watchdog to restart Uvicorn.
    """
    videos = []
    for msg in messages:
        item = message_to_video(
            _message_to_dict(msg, category_id), title,
            known_performers=kp, aliases=am,
            prepared_catalog=prepared_catalog,
        )
        if item and passes_duration_filter(item.duration, min_duration=min_duration) \
                and passes_tag_filter(item, ch_cfg):
            videos.append(item)
    return videos


def _map_search_messages(messages, channel_ref, title, needle, kp, am, prepared_catalog):
    """Filter one channel's history to caption matches away from the event loop."""
    matched = []
    for msg in messages or []:
        data = _message_to_dict(msg, channel_ref)
        if needle not in (data.get("caption") or "").lower():
            continue
        item = message_to_video(
            data, title, known_performers=kp, aliases=am,
            prepared_catalog=prepared_catalog,
        )
        if item is not None and passes_duration_filter(item.duration):
            matched.append(item)
    return matched


class ChannelRestrictedError(Exception):
    """Raised when Telegram marks a channel entity as restricted."""


async def _stream_sequential_metered(client, download_target, *, offset: int, length,
                                     declared_size: Optional[int] = None):
    """SEEK72 D1 + SEEK75 R1 + SEEK79 B2/B3: sequential download with correct
    byte accounting and idle tracking.

    R1 fix: ``dropped`` must exclude bytes already delivered to the client
    via ``yield``. On interruption (error or ``aclose()``), only the
    undelivered portion of the attempt payload is counted as dropped:
    ``dropped = max(0, attempt_payload - delivered)``.  N2912 W1 extends the
    same rule to successful steps: alignment skip and tail trim are delivered
    to no reader and must close the payload ledger.

    SEEK79 B2: registers as a ``"sequential"`` playback stream so
    ``idle_measurement`` distinguishes it from ``"no_active_playback_stream"``.
    SEEK79 B3: calls ``note_playback_fetch_start()`` before each chunk fetch
    and ``note_playback_yield()`` after, so demand-driven bytes are not
    counted as consumer-idle.

    Extracted from ``_download_range_once`` to keep its cyclomatic complexity
    within the lint limit.

    ``declared_size`` is the file size the resolve behind this request produced.
    When the provider stops before the requested window and that window still sits
    inside it, the read fails as a source loss instead of ending the stream short.
    """
    from common.transfer_priority import current_transfer_role
    from resolver.transfer_metrics import (
        begin_provider_attempt,
        end_provider_attempt,
        get_transfer_metrics,
    )

    role = current_transfer_role()
    metrics = get_transfer_metrics()
    metrics.note_playback_stream_open(mode="sequential")
    gen = _download_sequential(
        client, download_target, offset=offset, length=length
    )
    delivered = 0
    try:
        while True:
            # SEEK79 B3: mark demand_in_flight before fetching.
            metrics.note_playback_fetch_start()
            # Scope the provider-attempt ContextVar to one await. The first
            # chunk is peeked in a separate asyncio task (_open_first_chunk)
            # while the body is consumed by another task; a token held across
            # a yield cannot be reset in a different Context.
            token = begin_provider_attempt()
            try:
                chunk = await gen.__anext__()
            except StopAsyncIteration:
                dropped = end_provider_attempt(token)
                if dropped > 0:
                    metrics.add_provider_dropped(dropped, role)
                break
            except BaseException:
                dropped = end_provider_attempt(token)
                if dropped > 0:
                    metrics.add_provider_dropped(dropped, role)
                raise
            else:
                # N2912 W1: an aligned or trimmed step pulls more than it
                # delivers -- the leading skip and the trailing trim reach the
                # process and no reader. They are dropped bytes, not invisible
                # ones, so the payload ledger closes against the provider.
                fetched = end_provider_attempt(token)
                wasted = fetched - len(chunk)
                if wasted > 0:
                    metrics.add_provider_dropped(wasted, role)
            metrics.add_client_bytes(len(chunk), role)
            metrics.note_playback_yield()
            delivered += len(chunk)
            yield chunk
        # The stream ended on its own. If the window it was asked for sits inside
        # the size this document just declared, that end is a lie: a source that
        # vanished mid-range has to fail instead of closing the response short.
        _check_declared_span(offset, length, delivered, declared_size, metrics, role)
    finally:
        # SEEK79 B2: unregister sequential stream.
        metrics.note_playback_stream_close(mode="sequential")
        try:
            await gen.aclose()
        except Exception:
            pass


def _make_metered_fetch(client, download_target):
    """SEEK72 D2: build a fetch function with per-attempt dropped accounting.

    Extracted from ``_download_range_once`` for complexity. Each call gets its own
    provider-attempt holder so payload from a failed attempt is recorded as
    provider_dropped, not lost.
    """
    from common.transfer_priority import current_transfer_role
    from resolver.transfer_metrics import (
        begin_provider_attempt,
        end_provider_attempt,
        get_transfer_metrics,
    )

    async def _fetch(blk_offset: int, blk_length: int) -> bytes:
        token = begin_provider_attempt()
        try:
            result = await _download_block(
                client, download_target, blk_offset, blk_length
            )
        except BaseException:
            dropped = end_provider_attempt(token)
            if dropped > 0:
                get_transfer_metrics().add_provider_dropped(
                    dropped, current_transfer_role()
                )
            raise
        end_provider_attempt(token)  # success: payload not dropped
        return result

    return _fetch


class TelegramProvider(BaseProvider):
    """Provider MTProto: prywatne kanaly jako kategorie (etap 1, bez hashtagow)."""

    name = "telegram"

    def __init__(self):
        self._thumb_cache = OrderedDict()
        self._thumb_cache_bytes = 0
        self._thumb_tasks = {}
        self._thumb_slots = asyncio.Semaphore(4)
        self._categories_cache = None
        self._categories_lock: Optional[asyncio.Lock] = None
        self._channel_title_cache = {}
        self._history_cache = OrderedDict()
        self._history_inflight = {}

    def invalidate_categories_cache(self) -> None:
        """Clear the cached category listing so the next request re-evaluates config."""
        self._categories_cache = None

    def invalidate_caches(self) -> None:
        """Clear all in-memory category, channel-title, and history-batch caches."""
        self._categories_cache = None
        self._channel_title_cache.clear()
        self._history_cache.clear()

    def _get_categories_lock(self) -> asyncio.Lock:
        if self._categories_lock is None:
            self._categories_lock = asyncio.Lock()
        return self._categories_lock

    @staticmethod
    def _channel_config_signature(ch_cfg: Any) -> Tuple[Any, ...]:
        if ch_cfg is None:
            return ()
        return (
            getattr(ch_cfg, "studio", None),
            getattr(ch_cfg, "title", None),
            getattr(ch_cfg, "min_duration_seconds", None),
            tuple(getattr(ch_cfg, "tags_whitelist", ()) or ()),
            tuple(getattr(ch_cfg, "tags_blacklist", ()) or ()),
        )

    def _categories_config_signature(self, channels: List[str], cfg: Any) -> Tuple[Any, ...]:
        channel_sigs = []
        for ch_ref in channels:
            ch_cfg = cfg.get_telegram_channel(ch_ref) if cfg else None
            channel_sigs.append((str(ch_ref), self._channel_config_signature(ch_cfg)))
        return (getattr(cfg, "managed_revision", None) if cfg else None, tuple(channel_sigs))

    def _get_cached_channel_title(self, channel_ref: Any, cfg: Any = None) -> Optional[str]:
        key = str(channel_ref)
        entry = self._channel_title_cache.get(key)
        if entry is None:
            return None
        title, cached_sig, expires_at = entry
        if _monotonic() >= expires_at:
            self._channel_title_cache.pop(key, None)
            return None
        ch_cfg = cfg.get_telegram_channel(channel_ref) if cfg else None
        if cached_sig != self._channel_config_signature(ch_cfg):
            self._channel_title_cache.pop(key, None)
            return None
        return title

    def _set_cached_channel_title(self, channel_ref: Any, title: str, cfg: Any = None) -> None:
        ch_cfg = cfg.get_telegram_channel(channel_ref) if cfg else None
        sig = self._channel_config_signature(ch_cfg)
        self._channel_title_cache[str(channel_ref)] = (
            title,
            sig,
            _monotonic() + CHANNEL_TITLE_CACHE_TTL_SECONDS,
        )

    async def _resolve_channel_title(self, client, channel_ref: Any, entity=None, cfg: Any = None) -> str:
        cached = self._get_cached_channel_title(channel_ref, cfg=cfg)
        if cached is not None:
            return cached
        title = await _channel_title(client, channel_ref, entity)
        self._set_cached_channel_title(channel_ref, title, cfg=cfg)
        return title

    def is_channel_authorized(self, channel_ref: Any) -> bool:
        return is_channel_authorized(channel_ref)

    async def check_configured_channel_access(self, channel_ref: Any) -> None:
        """Check read access with an eligible session using one message metadata item.

        This deliberately performs no history iteration or media fetch. The admin
        route validates the ID against config first, including disabled channels.
        """
        async with _acquire_client_lease(str(channel_ref)) as (_account_id, client):
            entity = await client.get_entity(_entity_ref(channel_ref))
            if getattr(entity, "restricted", False):
                raise ChannelRestrictedError(f"Channel {channel_ref} is restricted on Telegram.")
            await client.get_messages(entity, limit=1)

    async def check_configured_channel_access_report(self, channel_ref: Any) -> dict:
        """Check read access across all enabled Telegram accounts and persist channel state."""
        from resolver.providers.telegram_channel_access import probe_channel_access_across_accounts
        return await probe_channel_access_across_accounts(str(channel_ref))

    async def check_message_metadata(self, channel_ref: str, message_id: int,
                                    unique_id: str) -> str:
        """Check one exact message using metadata only; never fetch media bytes."""
        if not is_channel_authorized(channel_ref):
            raise ValueError(f"Channel not authorized: {channel_ref!r}")

        async def _op(_account_id: str, client: Any) -> str:
            message = await _get_cached_message(
                client, channel_ref, int(message_id), account_id=_account_id
            )
            if message is None:
                return "missing"
            media = getattr(message, "media", None) or getattr(message, "document", None)
            if media is None:
                return "mismatch"
            target_doc = find_variant_document(media, str(unique_id))
            return "available" if target_doc is not None else "mismatch"

        return await _run_with_channel_failover(channel_ref, _op, role="background")

    async def _fetch_category_item(self, sem: asyncio.Semaphore, channel_ref: str, cfg: Any) -> CategoryItem:
        cached_title = self._get_cached_channel_title(channel_ref, cfg=cfg)
        if cached_title is not None:
            return channel_to_category(channel_ref, cached_title)
        async with sem:
            try:
                async def _resolve_with_lease() -> str:
                    return await _run_with_channel_failover(
                        channel_ref,
                        lambda _account_id, client: _channel_title(client, channel_ref),
                    )

                title = await asyncio.wait_for(
                    _resolve_with_lease(),
                    timeout=CATEGORY_TITLE_TIMEOUT_SECONDS,
                )
                self._set_cached_channel_title(channel_ref, title, cfg=cfg)
                return channel_to_category(channel_ref, title)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                exc_type = type(exc).__name__
                logger.warning(
                    "Failed to fetch title for channel %s (%s: %s), using fallback",
                    channel_ref,
                    exc_type,
                    exc,
                )
                ch_cfg = cfg.get_telegram_channel(channel_ref) if cfg else None
                fallback_title = (
                    ch_cfg.title
                    if (ch_cfg and getattr(ch_cfg, "title", None))
                    else (
                        ch_cfg.studio
                        if (ch_cfg and getattr(ch_cfg, "studio", None))
                        else str(channel_ref)
                    )
                )
                return channel_to_category(channel_ref, fallback_title)

    async def get_categories(self) -> List[CategoryItem]:
        channels = _get_channels()
        if not channels:
            self._categories_cache = None
            return []
        cfg = _get_config()
        config_sig = self._categories_config_signature(channels, cfg)

        now = _monotonic()
        cached = self._categories_cache
        if cached is not None and cached[0] == config_sig and now < cached[2]:
            return list(cached[1])

        async with self._get_categories_lock():
            channels = _get_channels()
            if not channels:
                self._categories_cache = None
                return []
            cfg = _get_config()
            config_sig = self._categories_config_signature(channels, cfg)
            now = _monotonic()
            cached = self._categories_cache
            if cached is not None and cached[0] == config_sig and now < cached[2]:
                return list(cached[1])

            authorized_channels = []
            for channel_ref in channels:
                if not is_channel_authorized(channel_ref):
                    logger.debug("Skipping unauthorized channel %s in get_categories", channel_ref)
                    continue
                authorized_channels.append(channel_ref)

            if not authorized_channels:
                categories: List[CategoryItem] = []
            else:
                sem = asyncio.Semaphore(CATEGORIES_FETCH_CONCURRENCY)
                categories = list(
                    await asyncio.gather(
                        *(self._fetch_category_item(sem, ch, cfg) for ch in authorized_channels)
                    )
                )

            self._categories_cache = (
                config_sig,
                list(categories),
                _monotonic() + CATEGORIES_CACHE_TTL_SECONDS,
            )
            return list(categories)

    async def get_browse_videos(self, section: str = "latest",
                                page: int = 1) -> List[VideoItem]:
        channels = _get_channels()
        if not channels:
            raise RuntimeError(
                "Telegram provider is not configured: set TELEGRAM_CHANNELS "
                "env var (comma-separated channel identifiers)."
            )
        return await self.get_category_videos(channels[0], page=page)

    async def get_category_videos(self, category_id: str, page: int = 1,
                                  sort: str = "latest",
                                  min_duration: Optional[int] = None,
                                  offset_id: Optional[int] = None,
                                  limit: Optional[int] = None) -> List[VideoItem]:
        if not is_channel_authorized(category_id):
            raise ValueError(f"Channel not authorized: {category_id!r}")

        async def _op(_account_id: str, client: Any) -> List[VideoItem]:
            entity = await client.get_entity(_entity_ref(category_id))
            title = await _channel_title(client, category_id, entity)
            cfg = _get_config()
            ch_cfg = cfg.get_telegram_channel(category_id) if cfg else None

            effective_min_dur = min_duration
            if effective_min_dur is None and ch_cfg:
                effective_min_dur = ch_cfg.min_duration_seconds
            if effective_min_dur is None:
                effective_min_dur = _get_min_duration()

            messages = await _fetch_history(
                client, entity, page=page, max_pages=1,
                offset_id=offset_id, limit=limit
            )
            kp, am, prepared_catalog = await asyncio.to_thread(_load_performer_snapshot)
            return await asyncio.to_thread(
                _map_history_messages, messages, category_id, title, kp, am,
                prepared_catalog, ch_cfg, effective_min_dur,
            )

        return await _run_with_channel_failover(category_id, _op)

    @staticmethod
    def _copy_history_batch(batch: dict) -> dict:
        return {**batch, "videos": list(batch.get("videos") or [])}

    def _get_cached_history_batch(self, cache_key: Tuple[str, Optional[int], int], config_sig: Tuple[Any, ...]) -> Optional[dict]:
        entry = self._history_cache.get(cache_key)
        if entry is None:
            return None
        cached_sig, batch, expires_at = entry
        if _monotonic() >= expires_at or cached_sig != config_sig:
            self._history_cache.pop(cache_key, None)
            return None
        self._history_cache.move_to_end(cache_key)
        return self._copy_history_batch(batch)

    def _set_cached_history_batch(self, cache_key: Tuple[str, Optional[int], int], config_sig: Tuple[Any, ...], batch: dict) -> None:
        self._history_cache[cache_key] = (
            config_sig,
            self._copy_history_batch(batch),
            _monotonic() + HISTORY_CACHE_TTL_SECONDS,
        )
        self._history_cache.move_to_end(cache_key)
        while len(self._history_cache) > HISTORY_CACHE_MAX_ENTRIES:
            self._history_cache.popitem(last=False)

    async def _fetch_history_batch_uncached(
        self,
        category_id: str,
        *,
        offset_id: Optional[int],
        limit: int,
        cfg: Any,
    ) -> dict:
        from resolver.providers.telegram_message_cache import _client_session_key, _resolve_channel_entity

        async def _op(_account_id: str, client: Any) -> dict:
            entity = await _resolve_channel_entity(
                client, category_id, _client_session_key(client, _account_id), force_warmup=False
            )
            ch_cfg = cfg.get_telegram_channel(category_id) if cfg else None
            title = await self._resolve_channel_title(client, category_id, entity=entity, cfg=cfg)
            messages = await _fetch_history(client, entity, offset_id=offset_id, limit=limit)
            kp, am, prepared_catalog = await asyncio.to_thread(_load_performer_snapshot)
            videos = await asyncio.to_thread(
                _map_history_messages, messages, category_id, title, kp, am,
                prepared_catalog, ch_cfg,
                ch_cfg.min_duration_seconds if ch_cfg else _get_min_duration(),
            )
            videos = [item.__dict__ for item in videos]
            cursor = min((int(msg.id) for msg in messages), default=None)
            head = max((int(msg.id) for msg in messages), default=None)
            return {"videos": videos, "next_offset_id": cursor, "highest_id": head,
                    "message_count": len(messages), "has_more": len(messages) >= limit}

        return await _run_with_channel_failover(category_id, _op, role="background")

    async def get_history_batch(self, category_id: str, *, offset_id: Optional[int] = None,
                                limit: int = 100) -> dict:
        """Return an unfiltered message cursor alongside videos passing channel filters."""
        if not is_channel_authorized(category_id):
            raise ValueError(f"Channel not authorized: {category_id!r}")

        cache_key = (str(category_id), offset_id, int(limit))
        cfg = _get_config()
        ch_cfg = cfg.get_telegram_channel(category_id) if cfg else None
        config_sig = (
            getattr(cfg, "managed_revision", None) if cfg else None,
            self._channel_config_signature(ch_cfg),
            _get_min_duration(),
        )

        cached = self._get_cached_history_batch(cache_key, config_sig)
        if cached is not None:
            return cached

        inflight = self._history_inflight.get(cache_key)
        if inflight is not None:
            result = await asyncio.shield(inflight)
            return self._copy_history_batch(result)

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        self._history_inflight[cache_key] = fut
        try:
            result = await self._fetch_history_batch_uncached(
                category_id, offset_id=offset_id, limit=limit, cfg=cfg
            )
            self._set_cached_history_batch(cache_key, config_sig, result)
            if not fut.done():
                fut.set_result(result)
            return self._copy_history_batch(result)
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            self._history_inflight.pop(cache_key, None)

    async def search(self, query: str, page: int = 1) -> List[VideoItem]:
        needle = (query or "").strip().lower()
        if not needle:
            return []
        channels = _get_channels()
        if not channels:
            raise RuntimeError(
                "Telegram provider is not configured: set TELEGRAM_CHANNELS "
                "env var (comma-separated channel identifiers)."
            )
        matched: List[VideoItem] = []
        known_performers, aliases, prepared_catalog = await asyncio.to_thread(_load_performer_snapshot)
        for channel_ref in channels:
            try:
                async with _acquire_client_lease(channel_ref) as (_account_id, client):
                    try:
                        entity = await client.get_entity(_entity_ref(channel_ref))
                    except Exception:
                        logger.warning("Telegram channel unreachable, skipping")
                        continue
                    title = await _channel_title(client, channel_ref, entity)
                    try:
                        messages = await client.get_messages(
                            entity, limit=SEARCH_HISTORY_LIMIT)
                    except Exception:
                        logger.warning("Telegram history fetch failed, skipping")
                        continue
                    # Caption parsing is the same per-message CPU work that
                    # _map_history_messages keeps off the loop.
                    matched.extend(await asyncio.to_thread(
                        _map_search_messages, messages, channel_ref, title, needle,
                        known_performers, aliases, prepared_catalog,
                    ))
            except Exception:
                logger.warning("Could not acquire client for channel %s in search, skipping", channel_ref)
                continue
        page = max(1, int(page or 1))
        start = (page - 1) * PAGE_SIZE
        return matched[start:start + PAGE_SIZE]

    async def get_video_variants(self, ref: str) -> dict:
        """Return all available video variants/qualities for a Telegram video reference."""
        channel_ref, message_id, unique_id = _parse_ref(ref)
        if not is_channel_authorized(channel_ref):
            raise ValueError(f"Channel not authorized: {channel_ref!r}")

        async def _op(_account_id: str, client: Any) -> dict:
            message = await _get_cached_message(client, channel_ref, int(message_id), account_id=_account_id)
            if message is None:
                raise TelegramMessageNotFound(f"Telegram message not found for ref {ref!r}")
            media = getattr(message, "media", None) or getattr(message, "document", None)
            if media is None:
                raise ValueError(f"Telegram message has no media for ref {ref!r}")
            doc = getattr(media, "document", None) or (media if hasattr(media, "id") else None)
            if doc is None:
                raise ValueError(f"Telegram message has no video document for ref {ref!r}")
            target_doc = find_variant_document(media, str(unique_id))
            if target_doc is None:
                raise ValueError(f"Telegram media id mismatch: expected {unique_id!r}")
            ignore_alts = await should_ignore_alt_documents(client)
            variants_data = extract_message_variants(message, ignore_alt_documents=ignore_alts)
            variants_data["video_id"] = f"telegram:{ref}"
            return variants_data

        return await _run_with_channel_failover(channel_ref, _op)

    async def resolve_stream(self, provider_video_id: str, variant: Optional[str] = None) -> str:
        """Zwraca marker tg:// - odtwarzanie idzie przez proxy resolvera.

        NIGDY nie zwraca http URL Telegrama.
        Gdy podano variant, weryfikuje istnienie wariantu i zwraca ref wskazujacy
        na wlasciwy dokument (oryginal lub alt_document).
        """
        if not provider_video_id:
            raise ValueError("Empty telegram video id")
        channel_ref, message_id, unique_id = _parse_ref(provider_video_id)
        if not is_channel_authorized(channel_ref):
            raise ValueError(f"Channel not authorized: {channel_ref!r}")

        chosen = (variant or "").strip()
        if not chosen or chosen.lower() == "original":
            return f"tg://{provider_video_id}"

        async def _op(_account_id: str, client: Any) -> str:
            message = await _get_cached_message(client, channel_ref, int(message_id), account_id=_account_id)
            if message is None:
                raise TelegramMessageNotFound(f"Telegram message not found for ref {provider_video_id!r}")
            media = getattr(message, "media", None) or getattr(message, "document", None)
            if media is None:
                raise ValueError(f"Telegram message has no media for ref {provider_video_id!r}")

            ignore_alts = await should_ignore_alt_documents(client)
            if ignore_alts:
                raise ValueError(f"Variant '{chosen}' not found (alt_documents disabled)")

            target_doc = find_variant_document(media, chosen)
            if target_doc is None:
                raise ValueError(f"Variant '{chosen}' not found")
            target_id = getattr(target_doc, "id", None)
            if target_id is None:
                raise ValueError(f"Variant '{chosen}' has no document id")

            return f"tg://{channel_ref}:{message_id}:{target_id}"

        return await _run_with_channel_failover(channel_ref, _op)

    async def _resolve_download_account(self, affinity_account: Optional[str], channel_ref: str) -> str:
        if affinity_account:
            return affinity_account
        if _CLIENT_LEASE_SEAM is not None:
            return "default"
        from resolver.providers.telegram_router import get_telegram_router
        router = get_telegram_router()
        return await router.select_eligible_account(channel_ref)

    async def download_range(
        self,
        ref: str,
        offset: int,
        length: Optional[int],
        affinity_account: Optional[str] = None,
    ):
        """Proxy byte stream with bounded retries that never start before delivery.

        The whole range is retried only while zero bytes have been yielded; once
        the client has received bytes, failures propagate so HTTP stays truthful.
        Maintains strict account affinity across attempts without switching accounts.
        """
        channel_ref, message_id, _uid = _parse_ref(ref)
        if not is_channel_authorized(channel_ref):
            raise ValueError(f"Channel not authorized: {channel_ref!r}")

        chosen_account = await self._resolve_download_account(affinity_account, channel_ref)

        first_chunk = True
        t_start = time.monotonic()
        from resolver.providers.telegram_router import get_telegram_router
        router = get_telegram_router()

        def _handle_stream_exc(exc: BaseException) -> bool:
            seconds = getattr(exc, "seconds", None)
            is_flood = "floodwait" in type(exc).__name__.casefold() or seconds is not None
            if not getattr(exc, "_router_handled", False):
                router.handle_request_exception(chosen_account, str(channel_ref), exc)
            return is_flood

        def _on_retry(exc: BaseException, _attempt: int) -> None:
            if type(exc).__name__ in {"FileReferenceExpiredError", "FileReferenceInvalidError"}:
                _evict_cached_message(channel_ref, int(message_id))
            _handle_stream_exc(exc)

        def _retryable(exc: BaseException) -> bool:
            if _handle_stream_exc(exc):
                return False
            return is_retryable(exc)

        async for chunk in retry_stream(
                lambda: self._download_range_once(ref, offset, length, affinity_account=chosen_account),
                on_retry=_on_retry,
                retryable=_retryable):
            if first_chunk:
                first_chunk = False
                ttff_ms = (time.monotonic() - t_start) * 1000.0
                router.record_buffer_init_latency(chosen_account, ttff_ms)
                router.record_channel_success(chosen_account, str(channel_ref))
            router.record_bytes(chosen_account, len(chunk))
            yield chunk

    async def _download_range_once(
        self,
        ref: str,
        offset: int,
        length: Optional[int],
        affinity_account: Optional[str] = None,
    ):
        """Async generator bajtow pliku dla proxy.

        Validates ref/channel/document id BEFORE cache.
        Obtains total from document metadata.
        Falls back to sequential for unknown size or small probes (<=128KiB).
        Uses bounded parallel streaming when TELEGRAM_PARALLEL_STREAM_ENABLED is true.
        Maintains lease and account affinity for the entire duration of the stream.
        """
        channel_ref, message_id, unique_id = _parse_ref(ref)
        if not is_channel_authorized(channel_ref):
            raise ValueError(f"Channel not authorized: {channel_ref!r}")
        async with _acquire_client_lease(channel_ref, affinity_account=affinity_account) as (_account_id, client):
            message = await _get_cached_message(client, channel_ref, int(message_id), account_id=_account_id)
            if message is None:
                raise TelegramMessageNotFound(f"Telegram message not found for ref {ref!r}")
            media = getattr(message, "media", None) or getattr(message, "document", None)
            if media is None:
                raise ValueError(f"Telegram message has no media for ref {ref!r}")
            target_doc = find_variant_document(media, str(unique_id))
            if target_doc is None:
                raise ValueError(f"Telegram media id mismatch: expected {unique_id!r}, not found in original or alt_documents")

            # Obtain total and bitrate hint from document metadata
            msg_dict = None
            total = getattr(target_doc, "size", None)
            if total is None:
                msg_dict = _message_to_dict(message, channel_ref)
                total = _size_of(msg_dict)
            set_cached_file_size(ref, total)
            bitrate_bps = self._estimate_bitrate_bps(
                total, target_doc, message, channel_ref, msg_dict=msg_dict
            )

            doc_orig = getattr(media, "document", None) or (media if hasattr(media, "id") else None)
            download_target = media if (target_doc == doc_orig and media is not None) else target_doc

            # Small probes <= 128KiB stay sequential (no large prefetch)
            is_small_probe = (length is not None and length <= 131072)
            parallel_enabled = _is_parallel_stream_enabled()
            use_parallel = (
                parallel_enabled
                and total is not None
                and total > 0
                and not is_small_probe
            )

            stream = await self._range_stream(
                client, download_target, ref=ref, channel_ref=channel_ref, message_id=message_id,
                target_doc=target_doc, unique_id=unique_id, total=total, account_id=_account_id,
                bitrate_bps=bitrate_bps, offset=offset or 0, length=length,
                use_parallel=use_parallel, blocks=parallel_enabled,
            )
            if stream is None:
                async for chunk in _stream_sequential_metered(
                    client, download_target, offset=offset or 0, length=length,
                    declared_size=total,
                ):
                    yield chunk
                return
            async for chunk in stream:
                yield chunk

    async def _range_stream(
        self,
        client: Any,
        download_target: Any,
        *,
        ref: str,
        channel_ref: str,
        message_id: Any,
        target_doc: Any,
        unique_id: Any,
        total: Optional[int],
        account_id: str,
        bitrate_bps: Optional[int],
        offset: int,
        length: Optional[int],
        use_parallel: bool,
        blocks: Optional[bool] = None,
    ) -> Optional[AsyncIterator[bytes]]:
        """The block-backed stream for one range read, or ``None`` for the sequential path.

        serve38 adds the view decision here: the returned stream is either the byte-ordered
        representation of this file (when this playback session is bound to one) or the stored file
        as 0.8.37 served it. Building the manager costs no provider request — it is a lazy singleton
        whose workers start on demand — so the ordinary parallel path is untouched.
        """
        total_int = int(total) if total is not None else 0
        cache_key = ""
        choice = playback_view.TRANSPORT_OFF
        if total_int > 0:
            target_doc_id = getattr(target_doc, "id", None) or unique_id
            cache_key = f"tg:{channel_ref}:{message_id}:{target_doc_id}:{total_int}"
            # The choice reads the durable binding ledger, which is synchronous disk I/O: a slow or
            # stalled mount would otherwise block every other transfer on this event loop.  Off-loop it
            # costs one thread hop, and `to_thread` carries the contextvars the metrics below attribute
            # transfers by.
            choice = await asyncio.to_thread(
                playback_view.transport_choice,
                ref=ref, file_key=cache_key, total=total_int, offset=offset, length=length,
                blocks=use_parallel if blocks is None else blocks)
        if choice != playback_view.TRANSPORT_VIEW and not use_parallel:
            return None
        manager = _get_global_stream_manager()
        _fetch = _make_metered_fetch(client, download_target)
        from common import transfer_priority

        # SEEK75 R2: metrics role is derived from current_transfer_role()
        # regardless of priority_enabled(). The priority flag controls
        # scheduling only — it must not change metrics attribution.
        # ``probe`` maps to background via TransferMetrics._bucket().
        background = (
            transfer_priority.current_transfer_role() != "playback"
        )
        stream_kwargs = self._build_parallel_stream_kwargs(
            manager, account_id, background, bitrate_bps
        )
        if choice == playback_view.TRANSPORT_VIEW:
            viewed = await playback_view.select_view(
                ref=ref, file_key=cache_key, total=total_int, offset=offset, length=length,
                fetch=_fetch, manager=manager, stream_kwargs=stream_kwargs)
            if viewed is not None:
                return viewed
        return manager.stream(
            key=cache_key,
            offset=offset,
            length=length,
            total=total_int,
            fetch=_fetch,
            **stream_kwargs,
        )

    @staticmethod
    def _build_parallel_stream_kwargs(
        manager: Any,
        account_id: str,
        background: bool,
        bitrate_bps: Optional[int],
    ) -> dict[str, Any]:
        from common import transfer_priority

        kwargs: dict[str, Any] = {
            "job_key": account_id,
            "account_id": account_id,
            "background": background,
        }
        if hasattr(manager, "compute_stream_buffer_plan"):
            if bitrate_bps is not None:
                kwargs["bitrate_bps"] = bitrate_bps
            playback_session_id = transfer_priority.current_playback_session_id()
            if playback_session_id:
                kwargs["playback_session_id"] = playback_session_id
        return kwargs

    @staticmethod
    def _estimate_bitrate_bps(
        total: Optional[int],
        target_doc: Any,
        message: Any,
        channel_ref: str,
        *,
        msg_dict: Optional[dict] = None,
    ) -> Optional[int]:
        if total is None or total <= 0:
            return None
        doc_dur = getattr(target_doc, "duration", None)
        if not doc_dur:
            parsed = msg_dict if msg_dict is not None else _message_to_dict(message, channel_ref)
            doc_dur = _duration_of(parsed)
        if doc_dur and float(doc_dur) > 0:
            return int((float(total) * 8.0) / float(doc_dur))
        return None

    async def close(self):
        """Close provider resources including shared parallel stream manager and router pool."""
        await _close_global_stream_manager()
        try:
            from resolver.providers.telegram_router import reset_telegram_router
            await reset_telegram_router()
        except Exception:
            logger.warning("Could not reset Telegram router during provider close", exc_info=True)

    async def file_size(self, ref: str) -> Optional[int]:
        """Resolve file size from cache, database, or message metadata (None if unknown)."""
        return await file_size_impl(
            self,
            ref,
            acquire_lease_fn=_acquire_client_lease,
            is_channel_authorized_fn=is_channel_authorized,
            get_cached_message_fn=_get_cached_message,
        )

    async def download_thumb(self, ref: str) -> Optional[bytes]:
        return await _download_thumb_impl(self, ref)

    async def _fetch_and_cache_thumb(self, ref: str) -> Optional[bytes]:
        return await _fetch_and_cache_thumb_impl(self, ref)

    def _cache_thumb(self, ref: str, data: Optional[bytes]):
        return _cache_thumb_impl(self, ref, data)

    async def _download_thumb_uncached(self, ref: str) -> Optional[bytes]:
        return await _download_thumb_uncached_impl(self, ref)
