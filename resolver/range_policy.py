"""Pure transport-layer policy for the Telegram Range proxy.

Only the decisions that must be provable without a provider, a socket, FastAPI or the layout package
live here: whether a client's ``If-Range`` still covers the representation this request will carry, and
the cache/validator headers every successful playback response must advertise.  Keeping them free of
framework and registry imports lets the contract be exercised hermetically, offline, and lets the HTTP
handler read exactly this code it runs in production.

Nothing here parses MP4, opens a stream, or touches the resolver registry.  The handler owns those;
this module only answers protocol questions.
"""
from __future__ import annotations

from typing import Optional

#: Every playback response is a candidate for a per-session byte order under one URL (serve38/tail38
#: pick identity or a view by session and file identity), so it must never be stored by a shared cache
#: nor handed to a different session.  ``private, no-store`` states that outright.
PLAYBACK_CACHE_CONTROL = "private, no-store"
#: The request headers that select the representation.  ``X-Playback-Session-Id`` decides identity vs
#: view; ``Accept-Encoding`` is listed because it is the other selector a cache keys content on.
#: ``Vary`` is defence in depth behind ``no-store``: a proxy that ignores the latter still cannot reuse
#: one session's representation for another.
PLAYBACK_VARY = "Accept-Encoding, X-Playback-Session-Id"


def if_range_unsatisfied(if_range: Optional[str], bound_etag: Optional[str]) -> bool:
    """Whether a requested Range must fall back to a whole-representation 200 instead of a 206.

    A client sends ``If-Range`` only for a Range against a representation it cached under a validator it
    was given.  A partial 206 is honest only while that validator still names the bytes we are about to
    send.  A 200 of the whole current representation (RFC 9110 §14.22) is required, and a spliced 206 or
    any 4xx is not, in these cases:

    * no ``If-Range`` at all, or the wildcard ``*`` — the client asserts nothing, so the range stands;
      this is a cold read or the very first probe and returns ``False``;
    * a validator we can compare, and it matches ``bound_etag`` — same representation, range stands;
    * a validator we can compare, and it differs — the cache holds another representation;
    * a validator we cannot compare because ``bound_etag`` is ``None`` — the binding was lost to a
      process restart or an LRU/TTL eviction, so the state is unknown and the byte order can no longer
      be guaranteed to match; we must not answer a 206 the client will splice onto stale bytes.

    The last case is why ``bound_etag is None`` is treated as unsatisfied rather than skipped: skipping
    would serve a bare 206, which is the exact contradiction this guards against.
    """
    raw = (if_range or "").strip()
    if not raw or raw == "*":
        return False
    if bound_etag is None:
        return True
    return raw != bound_etag


def playback_response_headers(*, cache_invisible: bool, etag: Optional[str]) -> dict:
    """The cache/validator headers a successful response carries, or ``{}`` to change nothing.

    ``cache_invisible`` is set by the caller only for an active playback read with the feature on, where
    one URL can serve either stored or view bytes per session.  Any other case (a background scan, a
    pHash read, a probe, or the feature off) returns an empty dict so the response stays byte-for-byte
    the one 0.8.37 produced.  ``etag`` is advertised only when a representation was actually bound.
    """
    headers: dict = {}
    if not cache_invisible:
        return headers
    headers["Cache-Control"] = PLAYBACK_CACHE_CONTROL
    headers["Vary"] = PLAYBACK_VARY
    if etag:
        headers["ETag"] = etag
    return headers
