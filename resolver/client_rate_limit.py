"""Per-client request budgets for the playback and legacy client surface.

Starting a stream resolves a fresh Telegram reference, and the account's flood
guards are shared with the sync pipeline, so one busy stranger can starve the
whole deployment. The limiter counts requests per client address in the
authentication rate-limit table, which already survives restarts and is shared
by both resolver instances.

Private peers are exempt on purpose: the household must never be throttled while
watching, and the exposure work keeps them reachable under the ``lan`` policy.
"""

from __future__ import annotations

import os
from typing import Optional

from common.client_auth.rate_limit import check_and_increment_rate_limit

from resolver.client_api_access import is_private_client

WINDOW_SECONDS = 60

# Streams are counted one request per seek, so the play budget has to absorb a
# viewer scrubbing through a film; the API budget only has to stop a flood.
_DEFAULTS = {"play": 120, "api": 1200}
_ENV = {
    "play": "CLIENT_RATE_LIMIT_PLAY_PER_MINUTE",
    "api": "CLIENT_RATE_LIMIT_API_PER_MINUTE",
}

_PLAY_PREFIXES = ("/play/", "/admin/play/")
_API_PREFIXES = ("/admin/api/",)
# Thumbnails are one request per card and answer from an immutable cache, and
# the v2 admin API sits behind the private-network guard already.
_API_EXCLUDED_PREFIXES = ("/admin/api/thumb", "/admin/api/v2/")


def budget(kind: str) -> int:
    """Requests allowed per minute for one client; 0 disables the check."""
    raw = os.getenv(_ENV[kind], "").strip()
    if not raw:
        return _DEFAULTS[kind]
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULTS[kind]
    return max(value, 0)


def request_class(path: str) -> Optional[str]:
    """Which budget a path spends, or None when it is not counted at all."""
    if any(path.startswith(prefix) for prefix in _API_EXCLUDED_PREFIXES):
        return None
    if any(path.startswith(prefix) for prefix in _PLAY_PREFIXES):
        return "play"
    if any(path.startswith(prefix) for prefix in _API_PREFIXES):
        return "api"
    return None


def is_exempt(host: Optional[str]) -> bool:
    return is_private_client(host)


def rate_key(kind: str, host: str) -> str:
    return f"{kind}_ip:{host}"


def allows(conn, kind: str, host: str, limit: Optional[int] = None) -> bool:
    """Count this request and report whether it fits the client's budget."""
    max_attempts = budget(kind) if limit is None else limit
    return check_and_increment_rate_limit(conn, rate_key(kind, host), max_attempts, WINDOW_SECONDS)
