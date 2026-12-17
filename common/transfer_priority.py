"""Playback-first transfer priority helpers shared by resolver and sync.

A viewer request is identified by the trusted server route that accepts it, not
by a client-supplied header or socket address.  Internal indexers mark their
requests with the existing internal transfer marker plus the shared internal
service token when one is configured; the resolver classifies those as
background/probe work and never lets them create a playback lease.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import contextvars
import hmac
import os
import time

from common import telegram_playback_activity
from common.config import get_internal_api_token


BACKGROUND_MARKERS = frozenset({"phash", "background", "thumbnail", "oshash"})
PROBE_MARKERS = frozenset({"probe"})


class PlaybackDeferred(RuntimeError):
    """Background network work yielded to an active viewer (not a failure)."""

    code = "playback_deferred"

    def __init__(self, message: str = "playback deferred"):
        super().__init__(message)


def priority_enabled() -> bool:
    raw = (os.getenv("PLAYBACK_PRIORITY_ENABLED") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def poll_seconds() -> float:
    raw = (os.getenv("PLAYBACK_PRIORITY_POLL_SECONDS") or "0.5").strip()
    try:
        value = float(raw)
    except ValueError:
        return 0.5
    return max(0.01, min(5.0, value))


def worker_poll_seconds() -> float:
    raw = (os.getenv("PLAYBACK_PRIORITY_WORKER_POLL_SECONDS") or "2").strip()
    try:
        value = float(raw)
    except ValueError:
        return 2.0
    return max(0.5, min(30.0, value))


def playback_active() -> bool:
    """True while a playback lease is active; fail closed on a broken ledger."""
    if not priority_enabled():
        return False
    try:
        return telegram_playback_activity.has_active_playback()
    except Exception:
        return True


def _request_headers(request):
    try:
        return request.headers
    except Exception:
        return {}


def _supplied_internal_token(headers) -> str:
    raw = (headers.get("x-internal-token") or "").strip()
    if raw:
        return raw
    authorization = headers.get("authorization") or ""
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "bearer":
        return value.strip()
    return ""


def _internal_token_matches(request) -> bool:
    token = get_internal_api_token()
    if not token:
        # No shared service token is configured (private/pre-upgrade install).
        # The route context and explicit internal marker remain the signal;
        # there is no secret to check, and spoofing the marker can only demote
        # the caller from playback priority, never grant it.
        return True
    headers = _request_headers(request)
    supplied = _supplied_internal_token(headers)
    if supplied and hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
        return True
    # Staged-upgrade compatibility: 0.8.2 sync/resolver workers used httpx and
    # sent the transfer marker before this token was introduced.  Recognize
    # that narrow client shape as background so an old sync cannot create a
    # false viewer lease; a browser/TV client or a spoofed ordinary request is
    # still classified by the trusted playback route.
    user_agent = str(headers.get("user-agent") or "").strip().lower()
    return user_agent.startswith(("python-httpx/", "python-requests/"))


def _transfer_marker(request) -> str:
    raw = (_request_headers(request).get("x-adult-hub-transfer") or "").strip().lower()
    return raw


def request_is_trusted_background(request) -> bool:
    """Whether a request is server-internal background work.

    Used only by the shared legacy stream route.  Trusted playback endpoints
    pass their role explicitly and ignore any marker the client supplies.
    """
    if _transfer_marker(request) not in BACKGROUND_MARKERS:
        return False
    return _internal_token_matches(request)


def request_is_trusted_probe(request) -> bool:
    """Whether a legacy stream request is a non-viewer probe."""
    if (getattr(request, "method", "GET") or "GET").upper() == "HEAD":
        return True
    if _transfer_marker(request) not in PROBE_MARKERS:
        return False
    return _internal_token_matches(request)


def background_request_headers(marker: str = "phash") -> dict[str, str]:
    headers = {"X-Adult-Hub-Transfer": marker}
    token = get_internal_api_token()
    if token:
        headers["X-Internal-Token"] = token
    return headers


def deferred_http_headers() -> dict[str, str]:
    return {
        "Retry-After": str(max(1, int(poll_seconds() + 0.999))),
        "X-Adult-Hub-Deferred": "playback",
    }


def is_deferred_response(status_code: int, headers) -> bool:
    # A plain 425 from another proxy is a real failure, not our deferral.
    return (int(status_code or 0) == 425
            and (headers.get("x-adult-hub-deferred") or "").strip().lower() == "playback")


def wait_for_playback_end(*, stop=None, sleep=time.sleep, max_wait: float | None = None) -> bool:
    """Block a background worker until no viewer remains.

    Returns False only when ``stop`` fired.  Waiting happens outside requests,
    locks and database transactions; callers preserve their progress instead of
    recording a failure or consuming retries.
    """
    started = time.monotonic()
    interval = poll_seconds()
    while playback_active():
        if stop is not None and stop.is_set():
            return False
        if max_wait is not None and time.monotonic() - started >= max_wait:
            raise PlaybackDeferred("playback still active")
        sleep(interval)
        interval = min(2.0, interval * 1.5)
    return True


async def async_wait_for_playback_end(*, stop=None, max_wait: float | None = None) -> bool:
    started = time.monotonic()
    interval = poll_seconds()
    while playback_active():
        if stop is not None and stop.is_set():
            return False
        if max_wait is not None and time.monotonic() - started >= max_wait:
            raise PlaybackDeferred("playback still active")
        await asyncio.sleep(interval)
        interval = min(2.0, interval * 1.5)
    return True


_TRANSFER_ROLE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "adult_hub_transfer_role", default="playback"
)


def current_transfer_role() -> str:
    return _TRANSFER_ROLE.get()


@contextmanager
def transfer_role(role: str):
    token = _TRANSFER_ROLE.set(role)
    try:
        yield
    finally:
        _TRANSFER_ROLE.reset(token)
