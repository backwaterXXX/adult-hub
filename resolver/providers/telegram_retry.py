"""Bounded retries for Telegram downloads that have not sent any bytes yet.

Retrying mid-stream would corrupt an HTTP response whose earlier bytes already
reached the client, so every helper here re-runs only work that completes
before delivery: whole range requests (nothing yielded yet) or single download
blocks (bytes not forwarded yet).
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Awaitable, Callable, Optional

logger = logging.getLogger("telegram.retry")

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 4.0
MAX_FLOOD_WAIT_SECONDS = 15.0
MAX_TOTAL_WAIT_SECONDS = 20.0
MAX_TOTAL_RETRY_DEADLINE_SECONDS = 300.0  # 5 minutes max for entire retry cycle

# Matched against exception class names so this module imports without telethon.
_RETRYABLE_TYPE_NAMES = frozenset({
    "FloodWaitError",
    "FileReferenceExpiredError",
    "FileReferenceInvalidError",
    "TimedOutError",
    "InvalidBufferError",
    "ServerError",
    "BadGatewayError",
    "ServiceUnavailableError",
    "InternalServerError",
    "ConnectionResetError",
    "BrokenPipeError",
    # The source stopped mid-range inside a size it just declared. Re-asking can
    # work (link-level), unlike a stale reference, so this stays retryable.
    "TelegramSourceTruncated",
})


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, asyncio.TimeoutError)):
        return True
    if type(exc).__name__ in _RETRYABLE_TYPE_NAMES:
        return True
    if "floodwait" in type(exc).__name__.casefold() or flood_wait_seconds(exc) is not None:
        return True
    return False


def flood_wait_seconds(exc: BaseException) -> Optional[float]:
    seconds = getattr(exc, "seconds", None)
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    return float(seconds)


# A stale file reference is only fixed by resolving the message again, which the
# layer owning the message cache can do; asking Telegram for the same bytes
# cannot make the reference valid.
_BLOCK_UNSAFE_TYPE_NAMES = frozenset({
    "FileReferenceExpiredError",
    "FileReferenceInvalidError",
})


def is_retryable_block(exc: BaseException) -> bool:
    """Whether re-fetching one whole block can still succeed.

    Stricter than ``is_retryable``: failures that need fresher upstream state are
    surfaced to the caller that can refresh it, so the stream manager does not
    spend its block resume budget on an error it cannot repair.
    """
    if type(exc).__name__ in _BLOCK_UNSAFE_TYPE_NAMES:
        return False
    return is_retryable(exc)


def retry_delay(
    exc: BaseException,
    attempt: int,
    *,
    random_fn: Optional[Callable[[float, float], float]] = None,
) -> float:
    flood = flood_wait_seconds(exc)
    if flood is not None:
        # Telegram's full wait is never shortened or jittered.
        return flood
    backoff = min(BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), MAX_BACKOFF_SECONDS)
    if random_fn is None:
        return backoff
    jitter = random_fn(-0.20 * backoff, 0.20 * backoff)
    return max(0.0, min(MAX_BACKOFF_SECONDS, backoff + jitter))


def _gives_up(exc: BaseException, delay: float) -> bool:
    flood = flood_wait_seconds(exc)
    return flood is not None and flood > MAX_FLOOD_WAIT_SECONDS


def _note_source_event(name: str, flood_wait_s: Optional[float] = None) -> None:
    """Book one retry-cycle event against the caller's transfer role.

    Retries decided here are counted here, and the stream manager's own block
    resume budget is counted where it resumes, so a window shows both layers
    without one being attributed to the other. A dropped link is not a retry:
    that sample belongs to the read that broke.
    """
    from common.transfer_priority import current_transfer_role
    from resolver.transfer_metrics import get_transfer_metrics

    get_transfer_metrics().note_provider_event(
        current_transfer_role(), name, flood_wait_s
    )


def _retry_action(
    exc: BaseException,
    attempt: int,
    is_allowed: Callable[[BaseException], bool],
    *,
    yielded: bool,
    total_wait: float,
    delay: float,
    elapsed: float,
) -> str:
    """Classify a failed attempt as "retry", "exhausted", "deadline" or "raise".

    "exhausted" means work this loop could still have re-run was dropped because
    the bounded budget ran out; a loss after bytes reached the client and an
    error that was never retryable are neither.
    """
    if yielded or not is_allowed(exc):
        return "raise"
    if attempt >= MAX_ATTEMPTS:
        return "exhausted"
    if _gives_up(exc, delay) or total_wait + delay > MAX_TOTAL_WAIT_SECONDS:
        return "exhausted"
    if elapsed + delay > MAX_TOTAL_RETRY_DEADLINE_SECONDS:
        return "deadline"
    return "retry"


async def retry_stream(factory: Callable[[], "object"], *,
                       on_retry: Optional[Callable[[BaseException, int], None]] = None,
                       retryable: Optional[Callable[[BaseException], bool]] = None,
                       random_fn: Optional[Callable[[float, float], float]] = random.uniform):
    """Yield chunks from factory(); rerun from scratch only while nothing was yielded."""
    yielded = False
    total_wait = 0.0
    start_time = time.monotonic()
    is_allowed = retryable or is_retryable
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            async for chunk in factory():
                yielded = True
                yield chunk
            if attempt > 1:
                _note_source_event("resume")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delay = retry_delay(exc, attempt, random_fn=random_fn)
            action = _retry_action(
                exc, attempt, is_allowed, yielded=yielded,
                total_wait=total_wait, delay=delay,
                elapsed=time.monotonic() - start_time,
            )
            if action != "retry":
                if action in ("exhausted", "deadline"):
                    # Out of attempts or out of the whole retry window: both are
                    # budget exhaustion, unlike a loss the loop could not retry.
                    _note_source_event("retry_exhausted", flood_wait_seconds(exc))
                if action == "deadline":
                    logger.warning(
                        "Telegram download retry deadline reached after %.1fs; giving up on %s: %s",
                        time.monotonic() - start_time, type(exc).__name__, exc)
                raise
            logger.warning(
                "Telegram download attempt %d failed (%s: %s); retrying in %.1fs",
                attempt, type(exc).__name__, exc, delay)
            _note_source_event("retry", flood_wait_seconds(exc))
            if on_retry is not None:
                on_retry(exc, attempt)
            total_wait += delay
            await asyncio.sleep(delay)


async def retry_call(func: Callable[[], Awaitable], *,
                     on_retry: Optional[Callable[[BaseException, int], None]] = None,
                     retryable: Optional[Callable[[BaseException], bool]] = None,
                     random_fn: Optional[Callable[[float, float], float]] = random.uniform):
    """Await func() with bounded retries for glitchy Telegram failures."""
    total_wait = 0.0
    start_time = time.monotonic()
    is_allowed = retryable or is_retryable
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = await func()
            if attempt > 1:
                _note_source_event("resume")
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delay = retry_delay(exc, attempt, random_fn=random_fn)
            action = _retry_action(
                exc, attempt, is_allowed, yielded=False,
                total_wait=total_wait, delay=delay,
                elapsed=time.monotonic() - start_time,
            )
            if action != "retry":
                if action in ("exhausted", "deadline"):
                    # Out of attempts or out of the whole retry window: both are
                    # budget exhaustion, unlike a loss the loop could not retry.
                    _note_source_event("retry_exhausted", flood_wait_seconds(exc))
                if action == "deadline":
                    logger.warning(
                        "Telegram fetch retry deadline reached after %.1fs; giving up on %s: %s",
                        time.monotonic() - start_time, type(exc).__name__, exc)
                raise
            logger.warning(
                "Telegram fetch attempt %d failed (%s: %s); retrying in %.1fs",
                attempt, type(exc).__name__, exc, delay)
            _note_source_event("retry", flood_wait_seconds(exc))
            if on_retry is not None:
                on_retry(exc, attempt)
            total_wait += delay
            await asyncio.sleep(delay)
