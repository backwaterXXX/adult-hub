"""The resolver address an extraction process uses, resolved per container.

An extraction child runs wherever it was spawned. ``adult-resolver`` serves its admin
surface on loopback, ``adult-sync`` has nothing listening there and reaches the
resolver only through its stack address - so one hardcoded loopback URL made every
sync-side film fail (19x ``generation_failed`` without a reason in the v0.8.20 night
batch, ``docs/local/raport-night-release-0820.md`` section 4.9).

The address is configuration now, in this order: the value the caller passed,
``PHASH_RESOLVER_URL`` (extraction only), ``RESOLVER_API_URL`` (the stack address sync
already runs against), then the loopback default that keeps working inside the
resolver. A report never carries the address itself - only ``shape()`` - so a host
name, a port or a token cannot leak into a batch summary.
"""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Mapping, Optional
from urllib.parse import urlsplit

from common import extraction_causes

ENDPOINT_ENV = "PHASH_RESOLVER_URL"
API_ENDPOINT_ENV = "RESOLVER_API_URL"
LOCAL_DEFAULT = "http://127.0.0.1:8090"
ADMIN_PATH = "/admin"
HEALTH_PATH = "/health/ready"

REACHABLE = "reachable"
LOOPBACK = "loopback"
NETWORK = "network"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# A host is a plain name, an IPv4 address, or an IPv6 literal in brackets. The literal is
# checked here because urlsplit silently drops whatever trails the closing bracket, so
# "http://[::1]x/admin" reads as "[::1]" and would otherwise be used as configured.
_AUTHORITY_RE = re.compile(
    r"^(?P<host>\[[0-9A-Fa-f:.]+\]|[a-z0-9](?:[a-z0-9.\-_]*[a-z0-9])?)"
    r"(?::(?P<port>\d*))?$"
)


class EndpointError(ValueError):
    """A configured resolver address cannot be used.

    Carries a reason token, never the offending value: the message of this error ends
    up in batch reports and queue rows, and an address is not safe to print there.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def admin_base(explicit: Optional[str] = None, *,
               environ: Optional[Mapping[str, str]] = None) -> str:
    """The resolver admin base (``.../admin``) for the process that asks."""
    env: Mapping[str, str] = os.environ if environ is None else environ
    for value in (explicit, env.get(ENDPOINT_ENV), env.get(API_ENDPOINT_ENV)):
        text = str(value or "").strip()
        if text:
            return _normalized(text)
    return _normalized(LOCAL_DEFAULT)


def _normalized(raw: str) -> str:
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        # ``urlsplit`` refuses a bracket that never closes ("http://[::1/admin") and
        # ``port`` refuses a port that is not a number. Either way the address is bad
        # configuration, so it becomes a token here: a raw ValueError escaping this
        # function is a CLI traceback, and the child would blame the film.
        raise EndpointError("resolver_url_invalid") from None
    if parts.scheme not in ("http", "https"):
        raise EndpointError("resolver_url_invalid")
    host = _host_literal(parts.netloc)
    if host is None:
        raise EndpointError("resolver_url_invalid")
    if port is not None and not 1 <= port <= 65535:
        # Port 0 means "no port" to a socket, so it must not silently turn into one.
        raise EndpointError("resolver_url_invalid")
    if parts.username or parts.password or parts.query or parts.fragment:
        # Credentials never travel inside a base URL: they would reach a report.
        raise EndpointError("resolver_url_unsupported")
    path = parts.path.rstrip("/")
    if path and path != ADMIN_PATH:
        raise EndpointError("resolver_url_unsupported")
    return f"{parts.scheme}://{host}{f':{port}' if port is not None else ''}{ADMIN_PATH}"


def _host_literal(netloc: str) -> Optional[str]:
    """The host a netloc names, normalized, or ``None`` when it names no host at all."""
    match = _AUTHORITY_RE.match(netloc.rpartition("@")[2].lower())
    if match is None:
        return None
    host = match.group("host")
    if not host.startswith("["):
        return host
    try:
        # An IPv6 literal has to parse: urlsplit accepts any characters inside brackets.
        address = ipaddress.ip_address(host[1:-1])
    except ValueError:
        return None
    return f"[{address}]" if address.version == 6 else None


def shape(base: Optional[str]) -> str:
    """How the address is reached, which is the only part a report may show."""
    try:
        host = (urlsplit(str(base or "")).hostname or "").lower()
    except ValueError:
        return NETWORK
    if host in _LOOPBACK_HOSTS:
        return LOOPBACK
    try:
        # ``startswith("127.")`` called 127.0.0.1.evil a loopback address; a host that
        # merely begins with the digits of one is reached over the network like any other.
        return LOOPBACK if ipaddress.ip_address(host).is_loopback else NETWORK
    except ValueError:
        return NETWORK


def probe(base: Optional[str], *, timeout_seconds: float = 3.0) -> str:
    """Ask the resolver's own readiness route whether this address answers.

    Returns ``REACHABLE`` or a cause token from ``common.extraction_causes``. Reads a
    health route only: no film is looked up, nothing is written, no bytes are billed.
    """
    url = f"{str(base or '').rstrip('/')}{HEALTH_PATH}"
    try:
        import httpx
    except ImportError:  # an image without the client cannot reach anything either
        return "dependency_missing"
    try:
        response = httpx.get(url, timeout=timeout_seconds, follow_redirects=False)
    except Exception as exc:  # transport failure, and the cause is the useful part
        return extraction_causes.from_exception(exc)
    status = int(getattr(response, "status_code", 0) or 0)
    if 200 <= status < 300:
        return REACHABLE
    # A 3xx is not an answer this route can use: the range stream wants 206 and the
    # client never follows a redirect (sync/video_fingerprints.py), so a redirecting
    # address has to be named here instead of spending a film on it later.
    return extraction_causes.from_status(status)
