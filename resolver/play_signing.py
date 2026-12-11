"""Signed playback URLs.

A stream URL that stands on its own lets anyone holding the reference play the
file through this server. Signing adds an expiry and an HMAC over the reference
and the playback options, so a URL works only for a client that received it from
an authenticated endpoint and only until it expires. Enforcement is opt-in:
nothing changes until PLAY_REQUIRE_SIGNATURE is enabled.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time
from typing import Optional
from urllib.parse import urlencode

DEFAULT_TTL_SECONDS = 3600
# A signature far in the future is a smell: refuse anything beyond twice the TTL.
MAX_FUTURE_SKEW_SECONDS = 2 * DEFAULT_TTL_SECONDS
CLOCK_SKEW_SECONDS = 60
_SIGNATURE_BYTES = 20


def _secret() -> str:
    return os.getenv("PLAY_SIGNING_SECRET", "").strip()


def _previous_secret() -> str:
    return os.getenv("PLAY_SIGNING_SECRET_PREVIOUS", "").strip()


def signature_required() -> bool:
    """Read the enforcement flag at call time so a reload needs no deploy."""
    return os.getenv("PLAY_REQUIRE_SIGNATURE", "").strip().lower() in {"1", "true", "yes", "on"}


def _canonical(ref: str, exp: int, variant: Optional[str], mode: Optional[str], sid: Optional[str]) -> str:
    return "\x1f".join((str(ref), str(int(exp)), str(variant or ""), str(mode or ""), str(sid or "")))


def _digest(secret: str, canonical: str) -> str:
    raw = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw[:_SIGNATURE_BYTES]).decode("ascii").rstrip("=")


def sign(ref: str, *, ttl_seconds: int = DEFAULT_TTL_SECONDS, variant: Optional[str] = None,
         mode: Optional[str] = None, sid: Optional[str] = None,
         now: Optional[float] = None) -> dict[str, str]:
    """Parameters to append to a stream URL; raises when no secret is configured."""
    secret = _secret()
    if not secret:
        raise RuntimeError("PLAY_SIGNING_SECRET is not configured")
    ttl = max(1, int(ttl_seconds))
    expires = int(now if now is not None else time.time()) + ttl
    canonical = _canonical(ref, expires, variant, mode, sid)
    return {"exp": str(expires), "sig": _digest(secret, canonical)}


def sign_query(ref: str, *, ttl_seconds: int = DEFAULT_TTL_SECONDS, variant: Optional[str] = None,
               mode: Optional[str] = None, sid: Optional[str] = None,
               now: Optional[float] = None) -> str:
    """Signed query string for a stream URL, without the leading '?'."""
    return urlencode(sign(ref, ttl_seconds=ttl_seconds, variant=variant, mode=mode, sid=sid, now=now))


def verify(ref: str, *, exp: object, sig: object, variant: Optional[str] = None,
           mode: Optional[str] = None, sid: Optional[str] = None,
           now: Optional[float] = None) -> bool:
    """True when the signature matches and is still inside its window."""
    secrets = [secret for secret in (_secret(), _previous_secret()) if secret]
    if not secrets:
        return False
    try:
        expires = int(str(exp))
    except (TypeError, ValueError):
        return False
    if not isinstance(sig, str) or not sig:
        return False
    current = time.time() if now is None else float(now)
    if expires + CLOCK_SKEW_SECONDS < current:
        return False
    if expires - current > MAX_FUTURE_SKEW_SECONDS:
        return False
    canonical = _canonical(ref, expires, variant, mode, sid)
    candidate = sig.strip()
    for secret in secrets:
        if hmac.compare_digest(_digest(secret, canonical), candidate):
            return True
    return False


def rejection_reason(ref: str, *, exp: object, sig: object, variant: Optional[str] = None,
                     mode: Optional[str] = None, sid: Optional[str] = None,
                     now: Optional[float] = None) -> Optional[str]:
    """Operator-facing reason for a rejected URL, or None when it is accepted."""
    if verify(ref, exp=exp, sig=sig, variant=variant, mode=mode, sid=sid, now=now):
        return None
    try:
        expires = int(str(exp))
    except (TypeError, ValueError):
        return "Playback link is missing its signature."
    current = time.time() if now is None else float(now)
    if expires + CLOCK_SKEW_SECONDS < current:
        return "Playback link has expired. Reload the item to get a fresh link."
    return "Playback link is not valid."
