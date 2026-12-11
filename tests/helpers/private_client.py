"""``TestClient`` that presents itself as a private LAN peer.

The legacy client surface (``/admin/api/*`` and ``/admin/play/*``) is guarded by
``resolver.client_api_access``: a public peer must present a paired session while
loopback, LAN and tailnet peers keep working as before. The stock ``TestClient``
reports a made-up peer name, which the policy counts as public, so request-level
tests would all have to spell out an address. This subclass supplies one.
"""

from __future__ import annotations

from fastapi.testclient import TestClient as _TestClient

LAN_PEER = ("127.0.0.1", 50000)


class TestClient(_TestClient):
    def __init__(self, app, *, client=LAN_PEER, **kwargs):
        super().__init__(app, client=client, **kwargs)
