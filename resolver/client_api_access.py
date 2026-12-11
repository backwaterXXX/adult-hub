"""Access policy for the legacy client endpoints.

``/admin/api/*`` and ``/admin/play/*`` predate the authenticated ``/api/v1``
surface: they answer anyone who can reach them, which is fine on a LAN and wrong
the moment the site faces the internet. The policy keeps today's behaviour for
private clients and lets the operator require a paired session later, so the cut
is a flag change rather than a deployment.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Optional

MODES = ("open", "lan", "token")
DEFAULT_MODE = "lan"

# The bare /api/ and /play/ prefixes only redirect to /admin/..., so they need no
# policy of their own; the paths that actually answer data are the protected ones.
_PROTECTED_PREFIXES = ("/admin/api/", "/admin/play/")
# The v2 admin API has its own access policy and is not part of the client surface.
_EXCLUDED_PREFIXES = ("/admin/api/v2/",)

_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",  # tailnet / carrier-grade NAT
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


def mode() -> str:
    """Current policy; unknown values fall back to the safe default."""
    raw = os.getenv("CLIENT_API_ACCESS", DEFAULT_MODE).strip().lower()
    return raw if raw in MODES else DEFAULT_MODE


def is_protected_path(path: str) -> bool:
    if any(path.startswith(prefix) for prefix in _EXCLUDED_PREFIXES):
        return False
    return any(path.startswith(prefix) for prefix in _PROTECTED_PREFIXES)


def is_private_client(host: Optional[str]) -> bool:
    """True for loopback, LAN and tailnet peers; unknown addresses count as public."""
    text = (host or "").strip()
    if not text:
        return False
    if text.startswith("::ffff:"):
        text = text[len("::ffff:"):]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return any(address in network for network in _PRIVATE_NETWORKS)


def client_ip(request) -> Optional[str]:
    """The address the policy should judge, not necessarily the socket peer.

    Behind the reverse proxy every request arrives from a private address, so
    judging the socket peer would call an internet visitor "LAN" and open the
    panel to them. When the peer is private it is one of our own proxies, and
    the rightmost ``X-Forwarded-For`` entry is the address that proxy saw.
    """
    peer = request.client.host if request.client else None
    if not is_private_client(peer):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    candidate = forwarded.rsplit(",", 1)[-1].strip() if forwarded else ""
    return candidate or peer


def requires_session(path: str, host: Optional[str], *, policy: Optional[str] = None) -> bool:
    """Whether this request must present a paired client session to proceed."""
    current = policy or mode()
    if current == "open" or not is_protected_path(path):
        return False
    if current == "token":
        return True
    return not is_private_client(host)
