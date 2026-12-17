"""Prewarm the Telegram playback chain so play starts warm.

Clients fire-and-forget a prewarm when a card gains focus: the resolve
round-trip (channel entity, message metadata, file size) and the DC
connection are then warm before the user presses play. With the parallel
stream manager enabled the first byte block is additionally fetched into
its LRU, plus the tail block for files whose moov atom sits at the end
(players open those with an extra tail fetch before the first frame).
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections import OrderedDict
from typing import Any

from common import transfer_priority

logger = logging.getLogger("resolver")

# Sequential streaming keeps no byte cache, so the smallest legal MTProto
# request is enough to force the full resolve chain (entity, message, file
# size, DC connection) at minimal traffic.
PREWARM_PROBE_BYTES = 4096
# Hard bound on a single prewarm read so a misbehaving upstream cannot turn
# a prewarm into an unbounded download.
PREWARM_MAX_READ_BYTES = 4 * 1024 * 1024
# Skip repeat prewarms while the warmed caches still hold (message cache
# TTL is 1 h; the stream LRU TTL is minutes).
PREWARM_RECENT_TTL_SECONDS = 120.0
PREWARM_RECENT_MAX_ENTRIES = 256

_inflight: set[str] = set()
_recent: "OrderedDict[str, float]" = OrderedDict()
_prewarm_tasks: set = set()


def _block_bytes() -> int:
    """Mirror the stream manager block size (env-tuned, default 512 KiB)."""
    try:
        return max(1, int(os.getenv("TELEGRAM_DOWNLOAD_BLOCK_BYTES") or 524288))
    except (TypeError, ValueError):
        return 524288


def _head_bytes() -> int:
    """Head read size: a full block for the LRU when parallel, else a probe."""
    from resolver.providers.telegram_download import _is_parallel_stream_enabled

    if _is_parallel_stream_enabled():
        # Above the small-probe threshold so the read lands in the LRU.
        return max(_block_bytes(), 131073)
    return PREWARM_PROBE_BYTES


async def _wait_for_playback_turn() -> None:
    if transfer_priority.priority_enabled() and transfer_priority.playback_active():
        await transfer_priority.async_wait_for_playback_end()


async def _read_range(
    prov: Any, raw_id: str, offset: int, length: int | None,
    max_bytes: int = PREWARM_MAX_READ_BYTES,
) -> bytes:
    """Bounded read of one range through the provider's download path."""
    # Prewarm is background work: it must not create a viewer lease and it
    # yields while a viewer is active.  This runs in a fire-and-forget task,
    # never inside the client's 202 request.
    await _wait_for_playback_turn()
    with transfer_priority.transfer_role("background"):
        stream = prov.download_range(raw_id, offset, length)
        if inspect.isawaitable(stream):
            stream = await stream
    data = bytearray()
    try:
        async for chunk in stream:
            data.extend(chunk)
            if len(data) >= max_bytes:
                break
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                logger.debug("Ignored exception closing a prewarm stream", exc_info=True)
    return bytes(data)


async def prewarm_stream_chain(prov: Any, raw_id: str) -> dict[str, Any]:
    """Warm the resolve chain (and byte blocks when cached) for one file."""
    from resolver.providers.telegram_download import _is_parallel_stream_enabled

    head = await _read_range(prov, raw_id, 0, _head_bytes())
    result: dict[str, Any] = {"head_bytes": len(head)}

    if not _is_parallel_stream_enabled():
        return result

    await _wait_for_playback_turn()
    file_size = getattr(prov, "file_size", None)
    with transfer_priority.transfer_role("background"):
        total = await file_size(raw_id) if callable(file_size) else None
    if total:
        result["file_size"] = int(total)
    if not total or b"moov" in head:
        return result

    # Non-faststart: warm the tail block players fetch for the moov atom.
    tail = min(int(total), _block_bytes())
    tail_data = await _read_range(prov, raw_id, max(0, int(total) - tail), tail)
    result["tail_bytes"] = len(tail_data)
    return result


def start_prewarm(raw_id: str, video_id: str | None = None) -> str:
    """Schedule a background prewarm and return the dedup state."""
    now = time.monotonic()
    if raw_id in _inflight:
        return "inflight"
    recent_at = _recent.get(raw_id)
    if recent_at is not None and (now - recent_at) < PREWARM_RECENT_TTL_SECONDS:
        return "recent"
    _inflight.add(raw_id)
    task = asyncio.get_running_loop().create_task(_run_prewarm(raw_id, video_id))
    _prewarm_tasks.add(task)
    task.add_done_callback(_prewarm_tasks.discard)
    return "started"


async def _run_prewarm(raw_id: str, video_id: str | None) -> None:
    try:
        from resolver.providers import get_provider

        await prewarm_stream_chain(get_provider("telegram"), raw_id)
    except Exception as exc:
        logger.warning(
            "Prewarm failed for %s%s: %s",
            raw_id, f" ({video_id})" if video_id else "", exc,
        )
    finally:
        _inflight.discard(raw_id)
        # Record even failures so a broken channel is not hammered on every
        # focus event; playback itself stays the source of truth for errors.
        _recent[raw_id] = time.monotonic()
        while len(_recent) > PREWARM_RECENT_MAX_ENTRIES:
            _recent.popitem(last=False)


def reset_prewarm_state() -> None:
    """Clear dedup state (test isolation)."""
    _inflight.clear()
    _recent.clear()
