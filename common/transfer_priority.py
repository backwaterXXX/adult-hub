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
import ipaddress
import os
import time

from common import telegram_playback_activity
from common.config import get_internal_api_token


BACKGROUND_MARKERS = frozenset({"phash", "background", "thumbnail", "oshash"})
PROBE_MARKERS = frozenset({"probe"})
# Durable background job actions that read Telegram media and must yield while
# a viewer is active.  Local maintenance/backup actions are deliberately absent.
PLAYBACK_DEFERRED_ACTIONS = frozenset({
    "artwork_generate",
    "phash_generation",
    "scene_backfill",
    "telegram_fingerprint_scan",
})


class PlaybackDeferred(RuntimeError):
    """Background network work yielded to an active viewer (not a failure)."""

    code = "playback_deferred"

    def __init__(self, message: str = "playback deferred"):
        super().__init__(message)


class SourceUnavailableDeferred(RuntimeError):
    """Background work skipped because the source is withdrawn, disabled or cooling down."""

    code = "source_unavailable"

    def __init__(self, message: str = "source unavailable"):
        super().__init__(message)


class DiskFloorDeferred(RuntimeError):
    """Automatic work held by the disk floor: neither a failure nor a finished run.

    Not a ``PlaybackDeferred``: no viewer is involved, and the wait ends when the
    filesystem has room again, so the two causes must not share one log line.
    """

    code = "disk_floor"

    def __init__(self, message: str = "disk floor holds"):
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


def action_deferred(action: str) -> bool:
    """Whether a durable background action should yield to an active viewer."""
    return (action in PLAYBACK_DEFERRED_ACTIONS and priority_enabled()
            and playback_active())


def playback_lease_active() -> bool:
    """Read the shared lease without applying the legacy binary-policy switch."""
    try:
        return telegram_playback_activity.has_active_playback()
    except Exception:
        return True


def playback_active() -> bool:
    """True while a playback lease is active; fail closed on a broken ledger."""
    if not priority_enabled():
        return False
    return playback_lease_active()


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


def _request_client_host(request) -> str:
    client = getattr(request, "client", None)
    return str(getattr(client, "host", "") or "").strip()


def request_is_internal(request) -> bool:
    """Whether a request comes from a private/container/loopback peer.

    Address alone is never proof of a viewer role; it is only one part of the
    narrow backwards-compatibility rule for pre-token sync workers.
    """
    host = _request_client_host(request)
    if host in {"testclient", "localhost"}:
        return True
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return bool(address.is_private or address.is_loopback or address.is_link_local)


def _internal_token_matches(request, marker: str) -> bool:
    headers = _request_headers(request)
    token = get_internal_api_token()
    if token:
        supplied = _supplied_internal_token(headers)
        if supplied and hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
            return True
        # Staged-upgrade compatibility: 0.8.2 sync/resolver workers used httpx
        # from the private compose network and sent the transfer marker before
        # this token existed.  Never trust a public client or a browser/TV user
        # agent that merely copies the header.
        user_agent = str(headers.get("user-agent") or "").strip().lower()
        return request_is_internal(request) and user_agent.startswith(
            ("python-httpx/", "python-requests/"))
    # No shared token is configured (private/pre-upgrade install): require a
    # server-side combination instead of trusting a header alone.  The caller
    # must be on the internal network and either identify as the internal
    # HTTP client (httpx) or be an explicitly marked non-viewer probe.
    if not request_is_internal(request):
        return False
    if marker in PROBE_MARKERS:
        return True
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
    marker = _transfer_marker(request)
    if marker and marker not in BACKGROUND_MARKERS:
        return False
    # An empty marker is the narrow staged-upgrade case: an old sync worker
    # using httpx from the private network (OSHASH).  A public client, or an
    # internal browser/TV client, still falls through to playback.
    return _internal_token_matches(request, marker)


def request_has_explicit_background_marker(request) -> bool:
    """Whether the caller sent an explicit internal background transfer marker."""
    marker = _transfer_marker(request)
    if marker not in BACKGROUND_MARKERS:
        return False
    return _internal_token_matches(request, marker)


def request_is_trusted_probe(request) -> bool:
    """Whether a legacy stream request is a non-viewer probe."""
    if (getattr(request, "method", "GET") or "GET").upper() == "HEAD":
        return True
    marker = _transfer_marker(request)
    if marker not in PROBE_MARKERS:
        return False
    return _internal_token_matches(request, marker)


def background_request_headers(marker: str = "phash") -> dict[str, str]:
    headers = {"X-Adult-Hub-Transfer": marker}
    token = get_internal_api_token()
    if token:
        headers["X-Internal-Token"] = token
    return headers


def deferred_http_headers(reason: str = "playback") -> dict[str, str]:
    normalized = reason.strip().lower()
    if normalized not in {"playback", "source_unavailable"}:
        raise ValueError("Unsupported deferral reason")
    return {
        "Retry-After": str(max(1, int(poll_seconds() + 0.999))),
        "X-Adult-Hub-Deferred": normalized,
    }


def deferred_reason(status_code: int, headers) -> str | None:
    """Return the deferral reason for a resolver 425 response, or None."""
    if int(status_code or 0) != 425 or not headers:
        return None
    raw = headers.get("x-adult-hub-deferred")
    if raw is None:
        for key, value in headers.items():
            if str(key).lower() == "x-adult-hub-deferred":
                raw = value
                break
    reason = (raw or "").strip().lower()
    if reason in {"playback", "source_unavailable"}:
        return reason
    return None


def is_deferred_response(status_code: int, headers) -> bool:
    # Only active-playback deferrals should trigger PlaybackDeferred retry/yield.
    return deferred_reason(status_code, headers) == "playback"


class PlaybackYieldGate:
    """Stop hook for a bounded background batch: pauses when a viewer appears.

    ``yielded`` separates a viewer pause (requeue, no retry spent) from a shutdown
    stop and from a batch that simply finished.
    """

    def __init__(self, action: str, *, base=None) -> None:
        self.action = action
        self._base = base
        self.yielded = False

    def __call__(self) -> bool:
        if self._base is not None and self._base():
            return True
        if action_deferred(self.action):
            self.yielded = True
            return True
        return False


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
_PLAYBACK_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "adult_hub_playback_session_id", default=None
)
# view71: the trusted paired-device identifier a playback request was authenticated with.  It is set
# server-side from the verified client session, never from a client header, user agent or socket
# address, so the MP4 view cohort gate can scope itself to a device the operator actually paired.
_PLAYBACK_DEVICE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "adult_hub_playback_device_id", default=None
)


def current_transfer_role() -> str:
    return _TRANSFER_ROLE.get()


def current_playback_session_id() -> str | None:
    return _PLAYBACK_SESSION_ID.get()


def current_playback_device_id() -> str | None:
    return _PLAYBACK_DEVICE_ID.get()


@contextmanager
def transfer_role(role: str):
    token = _TRANSFER_ROLE.set(role)
    try:
        yield
    finally:
        _TRANSFER_ROLE.reset(token)


@contextmanager
def playback_session_id_context(session_id: str | None):
    token = _PLAYBACK_SESSION_ID.set(session_id)
    try:
        yield
    finally:
        _PLAYBACK_SESSION_ID.reset(token)


@contextmanager
def playback_device_id_context(device_id: str | None):
    token = _PLAYBACK_DEVICE_ID.set(device_id)
    try:
        yield
    finally:
        _PLAYBACK_DEVICE_ID.reset(token)
