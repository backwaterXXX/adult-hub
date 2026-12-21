"""HTTP transport and retry helpers used by the sync process."""

import json
import errno
import time
from typing import Callable, Dict, Optional
import logging
from common.http_rate_limit import parse_retry_after, wait_for_host_slot
from common.telegram_access_guard import TelegramAccessDeferred

logger = logging.getLogger(__name__)


class SyncStopRequested(RuntimeError):
    """Cooperative stop; never retry or account this as a successful fetch."""


def get_http_client(httpx_module, default_headers: Dict[str, str], current_client):
    """Return the cached client, creating it when httpx is available."""
    if httpx_module is None:
        return None
    if current_client is None or getattr(current_client, "is_closed", False):
        current_client = httpx_module.Client(
            headers=default_headers,
            timeout=httpx_module.Timeout(20.0, connect=10.0),
            limits=httpx_module.Limits(
                max_connections=50,
                max_keepalive_connections=20,
                keepalive_expiry=60.0,
            ),
            follow_redirects=True,
        )
    return current_client


def http_get(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
    *,
    get_client: Callable,
    default_headers: Dict[str, str],
) -> bytes:
    client = get_client()
    if client:
        request_headers = dict(default_headers)
        if headers:
            request_headers.update(headers)
        wait_for_host_slot(url)
        response = client.get(url, headers=request_headers, timeout=timeout)
        response.raise_for_status()
        return response.content

    from urllib.request import Request, urlopen

    request = Request(url, headers=headers or default_headers)
    wait_for_host_slot(url)
    with urlopen(request, timeout=timeout) as response:
        return response.read()


# ``parse_retry_after`` lives in common.http_rate_limit so the shared limiter
# and this module parse Retry-After identically; re-exported for importers.


def _retry_after_value(error: Exception):
    current = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        try:
            response = getattr(current, "response", None)
            headers = getattr(response, "headers", None) if response is not None else getattr(current, "headers", None)
            if headers is not None:
                value = headers.get("retry-after")
                if value is None:
                    value = headers.get("Retry-After")
                if value is not None:
                    return value
        except Exception:
            logger.debug("Ignored exception while reading Retry-After", exc_info=True)
        current = current.__cause__ or current.__context__
    return None


def retry_after_from_error(
    error: Exception,
    default: float,
    *,
    parse_retry_after_fn: Callable = parse_retry_after,
) -> float:
    value = _retry_after_value(error)
    if value is None:
        return default
    try:
        # A server-directed FloodWait/Retry-After is a minimum wait, not a
        # hint to be shortened by our ordinary exponential-backoff cap.
        return parse_retry_after_fn(value, default, cap=None)
    except TypeError:
        # Backwards compatibility for small injected test callables.
        return parse_retry_after_fn(value, default)


def is_retryable_error(error: Exception) -> bool:
    if isinstance(error, (SyncStopRequested, TelegramAccessDeferred)):
        return False
    message = str(error)
    if any(token in message for token in (
        "429", "502", "503", "504", "Too Many Requests",
        "Timeout", "ConnectError", "RemoteProtocolError", "ReadError",
    )):
        return True

    # HTTP clients commonly put the useful exception type (ConnectError) in
    # the class name while its message contains only the OS error, e.g.
    # "[Errno 111] Connection refused". Inspect the exception chain so a
    # transient resolver outage is retried instead of failing every source.
    transient_errnos = {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ETIMEDOUT,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.EPIPE,
        errno.EAGAIN,
    }
    current = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in {
            "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout",
            "PoolTimeout", "ReadError", "WriteError", "RemoteProtocolError",
        }:
            return True
        if getattr(current, "errno", None) in transient_errnos:
            return True
        current = current.__cause__ or current.__context__
    return False


def _sleep_with_stop(
    delay: float,
    *,
    sleep_fn: Callable,
    should_stop: Optional[Callable[[], bool]],
    monotonic_fn: Callable[[], float],
) -> None:
    if should_stop is None:
        sleep_fn(delay)
        return
    deadline = monotonic_fn() + delay
    while True:
        if should_stop():
            raise SyncStopRequested("sync stop requested during retry backoff")
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return
        sleep_fn(min(1.0, remaining))


def _compute_retry_backoff(
    error: Exception,
    attempt: int,
    max_retries: int,
    *,
    is_retryable_fn: Callable,
    retry_after_fn: Callable,
    random_fn: Optional[Callable[[float, float], float]],
    backoff_base_seconds: float,
    backoff_max_seconds: float,
) -> tuple[bool, float]:
    retrying = attempt < max_retries and is_retryable_fn(error)
    if not retrying:
        return False, 0.0
    backoff = min(backoff_base_seconds * (2 ** (attempt - 1)), backoff_max_seconds)
    if _retry_after_value(error) is not None:
        return True, retry_after_fn(error, backoff)
    if random_fn is not None:
        jitter = random_fn(-0.20 * backoff, 0.20 * backoff)
        backoff = max(0.0, min(backoff_max_seconds, backoff + jitter))
    return True, backoff


def fetch_json_with_retry(
    url: str,
    timeout: float = 20.0,
    max_retries: int = 3,
    desc: str = "request",
    *,
    http_get_fn: Callable,
    logger,
    sleep_fn: Callable = time.sleep,
    is_retryable_fn: Callable = is_retryable_error,
    on_error: Optional[Callable] = None,
    retry_after_fn: Callable = retry_after_from_error,
    before_attempt: Optional[Callable[[], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    random_fn: Optional[Callable[[float, float], float]] = None,
    backoff_base_seconds: float = 3.0,
    backoff_max_seconds: float = 30.0,
    monotonic_fn: Callable[[], float] = time.monotonic,
):
    """Fetch JSON with bounded exponential backoff and optional full-jitter input.

    Server-directed Retry-After values are not capped or jittered.  ``random_fn``
    is injectable so tests can prove both the delay and every pre-fetch guard.
    """
    last = None
    for attempt in range(1, max_retries + 1):
        try:
            if should_stop is not None and should_stop():
                raise SyncStopRequested("sync stop requested before HTTP attempt")
            if before_attempt is not None:
                before_attempt()
            return json.loads(http_get_fn(url, timeout=timeout).decode("utf-8"))
        except Exception as error:
            if isinstance(error, (SyncStopRequested, TelegramAccessDeferred)):
                # Access/stop boundaries are control flow, not failed HTTP
                # attempts.  In particular, do not call on_error for a guard
                # that prevented the request from being sent at all.
                raise
            last = error
            retrying, backoff = _compute_retry_backoff(
                error, attempt, max_retries,
                is_retryable_fn=is_retryable_fn,
                retry_after_fn=retry_after_fn,
                random_fn=random_fn,
                backoff_base_seconds=backoff_base_seconds,
                backoff_max_seconds=backoff_max_seconds,
            )
            if on_error:
                try:
                    on_error(error, attempt, retrying, backoff)
                except Exception:
                    logger.debug("Could not record HTTP retry telemetry", exc_info=True)
            if retrying:
                logger.warning(
                    "%s: attempt %s/%s failed (%s), retrying in %ss...", desc, attempt, max_retries, error, backoff
                )
                _sleep_with_stop(
                    backoff, sleep_fn=sleep_fn, should_stop=should_stop, monotonic_fn=monotonic_fn,
                )
                continue
            raise
    assert last is not None
    raise last
