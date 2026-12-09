"""Bounded Telegram message and entity caches used by streaming requests."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
import weakref
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from common.config import get_telegram_metadata_timeout
from resolver.providers.telegram_config import _entity_ref

logger = logging.getLogger(__name__)


_MESSAGE_CACHE: "OrderedDict[str, Tuple[float, Any, int]]" = OrderedDict()
_MESSAGE_CACHE_TTL = 3600.0
_MESSAGE_CACHE_MAX_ENTRIES = 5000
_MESSAGE_CACHE_MAX_BYTES = 16 * 1024 * 1024
_MESSAGE_CACHE_BYTES = 0
_ENTITY_CACHE: Dict[str, Tuple[float, Any]] = {}
_ENTITY_CACHE_TTL = 7200.0


def _message_cache_size_bytes(message: Any) -> int:
    """Estimate the retained message metadata size for the bounded cache."""
    caption = getattr(message, "message", None) or getattr(message, "text", None) or ""
    size = 2048 + (len(caption.encode("utf-8", errors="replace")) if isinstance(caption, str) else 0)
    media = getattr(message, "media", None)
    document = getattr(media, "document", None) if media is not None else None
    if document is None:
        candidate = getattr(message, "document", None)
        if candidate is not None and not callable(candidate):
            document = candidate
    if document is None:
        return size

    size += 4096
    mime_type = getattr(document, "mime_type", None)
    if isinstance(mime_type, str):
        size += len(mime_type.encode("utf-8", errors="replace"))
    attributes = getattr(document, "attributes", None) or ()
    try:
        for attribute in attributes:
            size += 512
            for name in ("file_name", "title", "performer"):
                value = getattr(attribute, name, None)
                if isinstance(value, str):
                    size += len(value.encode("utf-8", errors="replace"))
    except TypeError:
        pass
    return size


_CLIENT_STABLE_IDS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

# A cold client cannot resolve a numeric channel ref until it has seen the account's
# dialogs: Telethon only knows the channel's access hash from the session entity cache.
# Warm that cache once per client (with a cooldown) instead of failing the first stream
# after every resolver restart.
_DIALOG_WARMUP_LIMIT = 100
_DIALOG_WARMUP_COOLDOWN = 300.0
_DIALOG_WARMED: Dict[str, float] = {}

# A channel kept in the archive is absent from the default dialog list, so the warm-up
# must read both folders; that was the remaining cold-start 502 after a restart.
_ENTITY_RETRY_DELAY = 0.5

# The warm-up window only covers the newest dialogs; a channel the account
# joined long ago sits below it and never reaches the entity cache. When a
# numeric ref still fails, scan the whole account (both folders, bounded)
# and stop at the channel's dialog before giving up. One scan per missing
# channel per cooldown keeps a channel the account truly lost cheap.
_DIALOG_DEEP_LIMIT = 800
_DEEP_WARM_COOLDOWN = 900.0
_DEEP_WARMED: Dict[str, float] = {}

_UNKNOWN_ENTITY_MARKER = "Could not find the input entity"


def _is_unknown_entity_error(exc: BaseException) -> bool:
    return _UNKNOWN_ENTITY_MARKER in str(exc or "")


def _channel_numeric_id(channel_ref) -> Optional[int]:
    """PeerChannel id from a numeric channel ref; None for names/usernames."""
    digits = str(channel_ref).strip().lstrip("-")
    if digits.startswith("100"):
        digits = digits[3:]
    try:
        return int(digits)
    except ValueError:
        return None


async def _deep_warm_dialog_entities(client, client_key: str, channel_ref) -> None:
    """Scan past the warm-up window until the channel's dialog lands in the cache."""
    key = f"{client_key}:{channel_ref}"
    last = _DEEP_WARMED.get(key)
    now = time.monotonic()
    if last is not None and now - last < _DEEP_WARM_COOLDOWN:
        return
    _DEEP_WARMED[key] = now
    target = _channel_numeric_id(channel_ref)
    found = False
    for archived in (False, True):
        try:
            async for dialog in client.iter_dialogs(limit=_DIALOG_DEEP_LIMIT, archived=archived):
                entity = getattr(dialog, "entity", None)
                if target is not None and getattr(entity, "id", None) == target:
                    found = True
                    break
        except Exception:
            logger.debug("Telegram deep dialog scan failed for %s (archived=%s)",
                         client_key, archived, exc_info=True)
        if found:
            break


async def _warm_dialog_entities(client, client_key: str, *, force: bool = False) -> None:
    """Fill the client's entity cache once so numeric channel refs resolve.

    Archived channels live in a separate dialog folder, so both are read; a failing
    folder must not stop the other one from warming the cache.
    """
    last = _DIALOG_WARMED.get(client_key)
    now = time.monotonic()
    if not force and last is not None and now - last < _DIALOG_WARMUP_COOLDOWN:
        return
    _DIALOG_WARMED[client_key] = now
    for archived in (False, True):
        try:
            await asyncio.wait_for(
                client.get_dialogs(limit=_DIALOG_WARMUP_LIMIT, archived=archived),
                timeout=get_telegram_metadata_timeout(),
            )
        except Exception:
            logger.debug("Telegram dialog warm-up failed for %s (archived=%s)",
                         client_key, archived, exc_info=True)


async def _resolve_channel_entity(client, channel_ref: str, client_key: str, *, force_warmup: bool = False):
    """Resolve a channel ref, warming the dialog cache when the client is cold."""
    ref = _entity_ref(channel_ref)
    try:
        return await asyncio.wait_for(
            client.get_entity(ref), timeout=get_telegram_metadata_timeout(),
        )
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning("Telegram get_entity timeout for %s", channel_ref)
        # None means "message does not exist" to callers, so a timeout must surface as an error.
        raise TimeoutError("Telegram get_entity timed out") from exc
    except ValueError as exc:
        if not _is_unknown_entity_error(exc):
            raise
        logger.info("Telegram channel %s is not cached yet; warming dialogs once", channel_ref)
        await _warm_dialog_entities(client, client_key, force=force_warmup)
        return await _get_entity_after_warmup(client, ref, channel_ref, client_key)


async def _get_entity_after_warmup(client, ref, channel_ref: str, client_key: str):
    """Retry a warmed ref, scanning the whole account once before giving up."""
    deep_scan_done = False
    for attempt in range(3):
        if attempt:
            # The warmed access hash can land a moment after the dialog call returns.
            await asyncio.sleep(_ENTITY_RETRY_DELAY)
        try:
            return await asyncio.wait_for(
                client.get_entity(ref), timeout=get_telegram_metadata_timeout(),
            )
        except (asyncio.TimeoutError, TimeoutError) as retry_exc:
            logger.warning("Telegram get_entity timeout for %s", channel_ref)
            raise TimeoutError("Telegram get_entity timed out") from retry_exc
        except ValueError as retry_exc:
            if not _is_unknown_entity_error(retry_exc):
                raise
            if attempt == 0:
                logger.info("Telegram channel %s still unknown after the warm-up; retrying",
                            channel_ref)
            elif not deep_scan_done:
                # The newest dialogs did not include this channel; the
                # account may have hundreds more. Scan the whole account
                # before declaring the ref unresolvable.
                deep_scan_done = True
                logger.info("Telegram channel %s is beyond the dialog warm-up window; scanning the account",
                            channel_ref)
                await _deep_warm_dialog_entities(client, client_key, channel_ref)
            else:
                raise
    raise ValueError(f"{_UNKNOWN_ENTITY_MARKER} for {channel_ref}")


def _client_session_key(client: Any, account_id: Optional[str] = None) -> str:
    """Derive a stable account/session-isolated cache prefix."""
    if account_id:
        return f"acc:{account_id}"
    client_acc = getattr(client, "_account_id", None) or getattr(client, "account_id", None)
    if client_acc:
        return f"acc:{client_acc}"
    session = getattr(client, "session", None)
    filename = getattr(session, "filename", None)
    if filename:
        return str(filename)
    stable_id = getattr(client, "_stable_id", None)
    if not stable_id:
        try:
            stable_id = _CLIENT_STABLE_IDS.get(client)
        except TypeError:
            stable_id = None
        if not stable_id:
            stable_id = f"client_{uuid.uuid4().hex[:12]}"
            try:
                _CLIENT_STABLE_IDS[client] = stable_id
            except TypeError:
                pass
            try:
                setattr(client, "_stable_id", stable_id)
            except Exception:
                logger.debug("Could not store stable id on Telegram client", exc_info=True)
    return stable_id or "default_client"


def _evict_cached_message(channel_ref: str, message_id: int) -> None:
    """Drop cached messages whose file reference Telegram has expired."""
    global _MESSAGE_CACHE_BYTES
    suffix = f":{channel_ref}:{message_id}"
    exact = f"{channel_ref}:{message_id}"
    keys_to_pop = [
        k for k in _MESSAGE_CACHE
        if k == exact or k.endswith(suffix)
    ]
    for k in keys_to_pop:
        entry = _MESSAGE_CACHE.pop(k, None)
        if entry:
            _MESSAGE_CACHE_BYTES = max(0, _MESSAGE_CACHE_BYTES - entry[2])


async def _get_cached_message(  # noqa: C901
    client, channel_ref: str, message_id: int, account_id: Optional[str] = None
):
    global _MESSAGE_CACHE_BYTES
    client_key = _client_session_key(client, account_id=account_id)
    cache_key = f"{client_key}:{channel_ref}:{message_id}"
    now = time.time()
    cached = _MESSAGE_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _MESSAGE_CACHE_TTL:
        _MESSAGE_CACHE.move_to_end(cache_key)
        return cached[1]
    if cached:
        _MESSAGE_CACHE.pop(cache_key, None)
        _MESSAGE_CACHE_BYTES = max(0, _MESSAGE_CACHE_BYTES - cached[2])

    ent_key = f"{client_key}:{channel_ref}"
    cached_ent = _ENTITY_CACHE.get(ent_key)
    if cached_ent and (now - cached_ent[0]) < _ENTITY_CACHE_TTL:
        entity = cached_ent[1]
    else:
        entity = await _resolve_channel_entity(client, channel_ref, client_key)
        if entity:
            _ENTITY_CACHE[ent_key] = (now, entity)
            if len(_ENTITY_CACHE) > 500:
                _ENTITY_CACHE.pop(next(iter(_ENTITY_CACHE)), None)

    try:
        message = await asyncio.wait_for(
            client.get_messages(entity, ids=message_id),
            timeout=get_telegram_metadata_timeout(),
        )
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning("Telegram get_messages timeout for %s:%s", channel_ref, message_id)
        raise TimeoutError("Telegram get_messages timed out") from exc

    if message:
        message_size = _message_cache_size_bytes(message)
        if message_size <= _MESSAGE_CACHE_MAX_BYTES:
            previous = _MESSAGE_CACHE.pop(cache_key, None)
            if previous:
                _MESSAGE_CACHE_BYTES = max(0, _MESSAGE_CACHE_BYTES - previous[2])
            _MESSAGE_CACHE[cache_key] = (now, message, message_size)
            _MESSAGE_CACHE_BYTES += message_size
            while (
                len(_MESSAGE_CACHE) > _MESSAGE_CACHE_MAX_ENTRIES
                or _MESSAGE_CACHE_BYTES > _MESSAGE_CACHE_MAX_BYTES
            ):
                _old_key, _old_entry = _MESSAGE_CACHE.popitem(last=False)
                _MESSAGE_CACHE_BYTES = max(0, _MESSAGE_CACHE_BYTES - _old_entry[2])
    return message
