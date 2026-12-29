"""Telegram MTProto download sizing and optional parallel stream helpers."""
import asyncio
import inspect
import os
import time
from typing import Optional
import logging

from resolver.providers.telegram_errors import TelegramSourceTruncated

logger = logging.getLogger(__name__)

# Failures that break an in-flight read at the transport level (a dropped link),
# matched by class name so this stays importable without telethon — the same
# convention telegram_retry uses. Anything else (file reference, logic) is not a
# connection drop and is not counted as one.
_LINK_INTERRUPT_TYPE_NAMES = frozenset({"TimedOutError", "InvalidBufferError"})


def _is_link_interrupt(exc: BaseException) -> bool:
    return isinstance(exc, OSError) or type(exc).__name__ in _LINK_INTERRUPT_TYPE_NAMES


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


def _get_download_timeout_seconds() -> float:
    """Return the per-block download deadline in seconds (never below 5)."""
    from common.config import DEFAULT_TELEGRAM_DOWNLOAD_BLOCK_TIMEOUT
    return max(5.0, _float_env(
        "TELEGRAM_DOWNLOAD_BLOCK_TIMEOUT_SECONDS",
        float(DEFAULT_TELEGRAM_DOWNLOAD_BLOCK_TIMEOUT),
    ))


def _get_timeout_retries() -> int:
    """Extra attempts after a block-fetch timeout (0 disables the retry)."""
    return _non_negative_env("TELEGRAM_DOWNLOAD_TIMEOUT_RETRIES", 1)


def _get_resume_config() -> dict:
    """Wall-clock and attempt knobs for resuming a block after a provider failure."""
    from common.config import (
        DEFAULT_TELEGRAM_DOWNLOAD_BLOCK_RESUME_BUDGET,
        DEFAULT_TELEGRAM_DOWNLOAD_ERROR_RETRIES,
        DEFAULT_TELEGRAM_STREAM_BLOCK_WAIT_DEADLINE,
    )
    return {
        "error_retries": _non_negative_env(
            "TELEGRAM_DOWNLOAD_ERROR_RETRIES", DEFAULT_TELEGRAM_DOWNLOAD_ERROR_RETRIES),
        "block_resume_budget_seconds": _float_env(
            "TELEGRAM_DOWNLOAD_BLOCK_RESUME_BUDGET_SECONDS",
            float(DEFAULT_TELEGRAM_DOWNLOAD_BLOCK_RESUME_BUDGET)),
        "demand_wait_deadline_seconds": _float_env(
            "TELEGRAM_STREAM_BLOCK_WAIT_DEADLINE_SECONDS",
            float(DEFAULT_TELEGRAM_STREAM_BLOCK_WAIT_DEADLINE)),
    }


def _non_negative_env(name: str, default: int) -> int:
    """Integer knob where 0 is a meaningful value (0 retries = off)."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def _is_parallel_stream_enabled() -> bool:
    val = (os.getenv("TELEGRAM_PARALLEL_STREAM_ENABLED") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _get_stream_manager_config() -> dict:
    raw_acc_workers = (os.getenv("TELEGRAM_DOWNLOAD_ACCOUNT_WORKERS") or "").strip()
    account_workers: Optional[int] = None
    if raw_acc_workers:
        try:
            val = int(raw_acc_workers)
            if val <= 0:
                logger.warning(
                    "Invalid TELEGRAM_DOWNLOAD_ACCOUNT_WORKERS=%r; must be a positive integer. Normalizing to None.",
                    raw_acc_workers,
                )
                account_workers = None
            else:
                account_workers = val
        except ValueError:
            logger.warning(
                "Invalid TELEGRAM_DOWNLOAD_ACCOUNT_WORKERS=%r; must be an integer. Normalizing to None.",
                raw_acc_workers,
            )
            account_workers = None

    return {
        "workers": _int_env("TELEGRAM_DOWNLOAD_WORKERS", 3),
        "global_workers": _int_env("TELEGRAM_DOWNLOAD_GLOBAL_WORKERS", 6),
        "block_size": _int_env("TELEGRAM_DOWNLOAD_BLOCK_BYTES", 524288),
        "read_ahead_bytes": _int_env("TELEGRAM_READ_AHEAD_BYTES", 33554432),
        "max_cache_bytes": _int_env("TELEGRAM_STREAM_CACHE_BYTES", 134217728),
        "cache_ttl_seconds": _float_env("TELEGRAM_STREAM_CACHE_TTL_SECONDS", 120.0),
        "account_workers": account_workers,
        "download_timeout_seconds": _get_download_timeout_seconds(),
        "timeout_retries": _get_timeout_retries(),
        **_get_resume_config(),
    }


_global_stream_manager = None


def _get_global_stream_manager():
    global _global_stream_manager
    if _global_stream_manager is None:
        from common.adaptive_throttle import get_default_governor
        from resolver.telegram_stream import ParallelTelegramStreamManager
        cfg = _get_stream_manager_config()
        _global_stream_manager = ParallelTelegramStreamManager(
            **cfg, resource_governor=get_default_governor(),
        )
    return _global_stream_manager


LEGAL_REQUEST_SIZES = (4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288)


def _legal_request_size(size: Optional[int]) -> int:
    """Return a legal power-of-two Telegram request size (4096..524288)."""
    if size is None or size >= 524288:
        return 524288
    if size <= 4096:
        return 4096
    return 1 << (size - 1).bit_length()


async def _close_download_iterator(iterator):
    if iterator is None:
        return
    if hasattr(iterator, "close"):
        try:
            res = iterator.close()
            if inspect.isawaitable(res):
                await res
        except Exception:
            logger.debug("Ignored exception in _close_download_iterator", exc_info=True)
    if hasattr(iterator, "aclose"):
        try:
            res = iterator.aclose()
            if inspect.isawaitable(res):
                await res
        except Exception:
            logger.debug("Ignored exception in _close_download_iterator", exc_info=True)


async def _next_chunk(chunks, timeout_seconds: float, metrics, role: str):
    """Await one provider chunk, timed strictly around the await (TGMON2812).

    Returns ``(chunk, waited_s)``. Timing the await alone is what keeps client
    backpressure — the time this generator spends parked on ``yield`` — out of
    the provider silence figures.
    """
    awaited_at = time.monotonic()
    try:
        chunk = await asyncio.wait_for(chunks.__anext__(), timeout=timeout_seconds)
    except StopAsyncIteration:
        raise
    except asyncio.TimeoutError:
        metrics.note_provider_silence(
            role, time.monotonic() - awaited_at, aborted=True
        )
        raise
    except asyncio.CancelledError:
        from resolver.transfer_metrics import provider_attempt_was_stalled

        waited_s = time.monotonic() - awaited_at
        if provider_attempt_was_stalled():
            # The owner gave up because the provider stopped answering: the read is
            # abandoned, but the cause is the link, not the viewer leaving. Booking
            # it here (and nowhere else) keeps one stall as exactly one sample.
            metrics.note_provider_silence(role, waited_s, aborted=True)
        else:
            # The reader went away (seek, disconnect, shutdown): not a fault.
            metrics.note_provider_cancelled(role, waited_s)
        raise
    except BaseException as exc:
        if _is_link_interrupt(exc):
            metrics.note_provider_event(role, "disconnect")
        raise
    return chunk, time.monotonic() - awaited_at


async def _download_sequential(
    client,
    media,
    offset: int,
    length: Optional[int],
    request_size: Optional[int] = None,
):
    """Sequential download via client.iter_download with MTProto boundary safety.

    Enforces Telegram official requirements (https://core.telegram.org/api/files#downloading-files):
      - Request size is a power-of-two divisor of 1MiB (4096..524288).
      - Upstream offset is aligned down to request_size boundary so requests
        never cross 1MiB boundaries and are always multiples of 4096.
      - Leading unaligned bytes are skipped and trailing bytes trimmed.
      - Chunks limit is ceil((prefix_skip + length) / request_size); length=None streams to EOF.
      - Cleanly closes the download iterator on success, error, or cancellation.
    """
    plan = _plan_download(offset, length, request_size)
    if plan is None:
        return
    aligned_offset, prefix_skip, req_size, chunk_limit, length = plan

    iterator = client.iter_download(
        media, offset=aligned_offset, limit=chunk_limit, request_size=req_size
    )

    remaining = length
    skip = prefix_skip
    timeout_seconds = _get_download_timeout_seconds()
    chunks = iterator.__aiter__()
    # TGMON2812 source-quality sampling. The role is read once per read rather
    # than per chunk: it is set by the task driving this generator, and a read
    # never changes owner. Timings wrap the provider await only, so time the
    # consumer spends parked on ``yield`` (client backpressure) is never
    # reported as provider silence.
    from common.transfer_priority import current_transfer_role
    from resolver.transfer_metrics import get_transfer_metrics

    metrics = get_transfer_metrics()
    role = current_transfer_role()
    read_opened = time.monotonic()
    first_chunk = True
    try:
        metrics.note_provider_read_start(role)
        # Telethon's DirectDownloadIter implements both async iteration and
        # async context management, but __aexit__ calls close() directly. If
        # _init() fails before setting _sender, that close raises
        # AttributeError and masks the original Telegram/network error. The
        # finally block below already performs best-effort cleanup, so iterate
        # directly and keep cleanup failures from replacing the real outcome.
        while True:
            # The deadline is a stall detector, not a total budget: a long
            # playback stream stays valid as long as chunks keep arriving, while
            # a hung connection fails in the configured time.
            try:
                chunk, waited_s = await _next_chunk(
                    chunks, timeout_seconds, metrics, role
                )
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError as exc:
                logger.warning(
                    "Telegram download stalled for %.1fs; aborting the stream", timeout_seconds)
                raise asyncio.TimeoutError(
                    f"Telegram download produced no data for {timeout_seconds}s") from exc
            if not chunk:
                break
            data = bytes(chunk)
            if not data:
                continue
            # Actual payload observed from the provider (not ordered length).
            metrics.add_provider_payload(len(data), role)
            metrics.note_provider_chunk(role, waited_s, len(data), first=first_chunk)
            if first_chunk:
                first_chunk = False
                metrics.note_provider_first_data(
                    role, time.monotonic() - read_opened
                )
            out, skip, remaining, stop = _consume_chunk(data, skip, remaining)
            if out:
                yield out
            if stop:
                break
    finally:
        await _close_download_iterator(iterator)


def _check_declared_span(offset, length, delivered, declared_size, metrics, role) -> None:
    """Make a provider stop inside the declared file a fault, not a clean end."""
    fault = _truncation_fault(offset, length, delivered, declared_size)
    if fault is None:
        return
    metrics.note_provider_event(role, "disconnect")
    logger.warning("Telegram source stopped mid-range: %s", fault)
    raise TelegramSourceTruncated(fault)


def _truncation_fault(offset: int, length: Optional[int], delivered: int,
                      declared_size: Optional[int]) -> Optional[str]:
    """Message when the stream ended short inside the declared size, else None.

    A window that reaches past the declared end stops short legitimately: the tail
    is all the file has. Only a stop before ``declared_size`` contradicts the
    metadata the response was justified by, and passing that off as a finished
    stream is what hides a source that vanished mid-range.
    """
    if declared_size is None or length is None or delivered >= length:
        return None
    declared = int(declared_size)
    start = max(0, int(offset))
    if start + length > declared:
        return None
    missing = length - delivered
    return (f"requested {length} bytes from offset {start}: source ended at "
            f"{start + delivered} with {missing} bytes missing inside a declared size of {declared}")


def _plan_download(offset: int, length: Optional[int], request_size: Optional[int]):
    """Return (aligned_offset, prefix_skip, req_size, chunk_limit, length), or None for an empty range."""
    offset = max(0, int(offset or 0))
    if length is not None:
        length = int(length)
        if length <= 0:
            return None

    if request_size is not None:
        req_size = _legal_request_size(request_size)
    elif length is not None and length < 524288:
        req_size = _legal_request_size(length)
    else:
        req_size = 524288

    aligned_offset = (offset // req_size) * req_size
    prefix_skip = offset - aligned_offset

    if length is not None:
        total_needed = prefix_skip + length
        chunk_limit = max(1, (total_needed + req_size - 1) // req_size)
    else:
        chunk_limit = None
    return aligned_offset, prefix_skip, req_size, chunk_limit, length


def _consume_chunk(data: bytes, skip: int, remaining: Optional[int]) -> tuple[bytes, int, Optional[int], bool]:
    """Apply the leading skip and the length limit to one non-empty chunk.

    Returns (bytes to yield, skip left, remaining left, stop). ``stop`` means
    the requested range is complete and the download should end.
    """
    if skip > 0:
        if len(data) <= skip:
            return b"", skip - len(data), remaining, False
        data = data[skip:]
        skip = 0
    if remaining is not None:
        if remaining <= 0:
            return b"", skip, remaining, True
        if len(data) > remaining:
            data = data[:remaining]
        remaining -= len(data)
    stop = remaining is not None and remaining <= 0
    return data, skip, remaining, stop


async def _download_block(client, media, block_offset: int, block_length: int) -> bytes:
    """Fetch an aligned or custom block using _download_sequential and properly close iterator.

    Errors propagate unchanged so callers keep their original type: retry logic
    classifies Telegram failures by exception class, and a blanket rewrap would
    hide e.g. FileReferenceExpiredError behind a generic timeout.
    """
    if block_length <= 0:
        return b""
    chunks = []
    async for chunk in _download_sequential(
        client, media, offset=block_offset, length=block_length
    ):
        chunks.append(chunk)
    return b"".join(chunks)


async def _close_global_stream_manager():
    global _global_stream_manager
    if _global_stream_manager is not None:
        await _global_stream_manager.close()
        _global_stream_manager = None
