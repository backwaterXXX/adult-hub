"""Per-client request budgets and the address the policy judges."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from starlette.requests import Request
from starlette.responses import Response

from resolver import client_api_access, client_rate_limit


def make_request(peer=None, headers=None):
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    if peer:
        scope["client"] = peer
    for name, value in (headers or {}).items():
        scope["headers"].append((name.lower().encode(), value.encode()))
    return Request(scope)


class RequestClassTests(unittest.TestCase):
    def test_streams_and_catalog_calls_spend_a_budget(self):
        self.assertEqual(client_rate_limit.request_class("/play/telegram:1:2/stream"), "play")
        self.assertEqual(client_rate_limit.request_class("/admin/play/telegram:1:2/stream"), "play")
        self.assertEqual(client_rate_limit.request_class("/admin/api/browse"), "api")

    def test_thumbnails_the_panel_and_plain_site_are_not_counted(self):
        self.assertIsNone(client_rate_limit.request_class("/admin/api/thumb?provider=telegram"))
        self.assertIsNone(client_rate_limit.request_class("/admin/api/v2/status"))
        self.assertIsNone(client_rate_limit.request_class("/"))
        self.assertIsNone(client_rate_limit.request_class("/api/v1/videos"))


class BudgetTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("CLIENT_RATE_LIMIT_PLAY_PER_MINUTE", None)
        os.environ.pop("CLIENT_RATE_LIMIT_API_PER_MINUTE", None)

    def test_defaults_allow_scrubbing_but_stop_a_flood(self):
        self.assertEqual(client_rate_limit.budget("play"), 120)
        self.assertEqual(client_rate_limit.budget("api"), 1200)

    def test_environment_overrides_and_zero_disables(self):
        with patch.dict(os.environ, {"CLIENT_RATE_LIMIT_PLAY_PER_MINUTE": "10"}, clear=False):
            self.assertEqual(client_rate_limit.budget("play"), 10)
        with patch.dict(os.environ, {"CLIENT_RATE_LIMIT_PLAY_PER_MINUTE": "0"}, clear=False):
            self.assertEqual(client_rate_limit.budget("play"), 0)

    def test_unreadable_setting_falls_back_to_the_default(self):
        with patch.dict(os.environ, {"CLIENT_RATE_LIMIT_API_PER_MINUTE": "lots"}, clear=False):
            self.assertEqual(client_rate_limit.budget("api"), 1200)


class AddressTests(unittest.TestCase):
    def test_direct_peer_is_the_address(self):
        self.assertEqual(client_api_access.client_ip(make_request(("203.0.113.9", 5000))), "203.0.113.9")

    def test_proxy_peer_reports_the_forwarded_client(self):
        request = make_request(("172.18.0.4", 5000), {"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(client_api_access.client_ip(request), "203.0.113.9")

    def test_rightmost_forwarded_hop_wins_over_a_spoofed_prefix(self):
        request = make_request(("172.18.0.4", 5000), {"X-Forwarded-For": "10.0.0.1, 203.0.113.9"})
        self.assertEqual(client_api_access.client_ip(request), "203.0.113.9")

    def test_public_peer_cannot_claim_another_address(self):
        request = make_request(("203.0.113.9", 5000), {"X-Forwarded-For": "192.168.1.5"})
        self.assertEqual(client_api_access.client_ip(request), "203.0.113.9")

    def test_missing_client_and_headers_degrade_quietly(self):
        self.assertIsNone(client_api_access.client_ip(make_request()))
        self.assertEqual(client_api_access.client_ip(make_request(("10.1.2.3", 1))), "10.1.2.3")


class ExemptionTests(unittest.TestCase):
    def test_household_addresses_are_exempt_from_the_budget(self):
        self.assertTrue(client_rate_limit.is_exempt("192.168.1.20"))
        self.assertTrue(client_rate_limit.is_exempt("100.101.102.103"))
        self.assertFalse(client_rate_limit.is_exempt("203.0.113.9"))


class CountingTests(unittest.TestCase):
    def test_a_call_past_the_budget_is_refused(self):
        calls = []

        def fake_limit(conn, key, max_attempts, window_seconds):
            calls.append((key, max_attempts, window_seconds))
            return len(calls) <= max_attempts

        with patch("resolver.client_rate_limit.check_and_increment_rate_limit", fake_limit):
            self.assertTrue(client_rate_limit.allows(object(), "play", "203.0.113.9", limit=1))
            self.assertFalse(client_rate_limit.allows(object(), "play", "203.0.113.9", limit=1))

        self.assertEqual(calls[0], ("play_ip:203.0.113.9", 1, 60))


if __name__ == "__main__":
    unittest.main()


try:
    from tests.test_resolver_http import FakeDb, ResolverHarness
except ImportError:  # discovery from tests/ puts the modules side by side
    from test_resolver_http import FakeDb, ResolverHarness


class MiddlewareTests(ResolverHarness):
    """The guard as the app runs it, with the database stubbed out."""

    def run_middleware(self, module, path, peer, forwarded=None, allowed=True):
        request = make_request(peer, {"X-Forwarded-For": forwarded} if forwarded else None)
        request.scope["path"] = path
        request.scope["raw_path"] = path.encode()

        seen = []

        def fake_allows(conn, kind, host):
            seen.append((kind, host))
            return allowed

        async def call_next(_request):
            return Response(content=b"played")

        module.db = FakeDb()
        with patch("resolver.client_rate_limit.allows", fake_allows), \
             patch.object(module.asyncio, "to_thread", side_effect=lambda fn, *a: fn(*a)):
            response = self.complete(module.limit_client_requests(request, call_next))
        return response, seen

    def test_a_public_client_is_counted_and_cut_when_the_budget_is_spent(self):
        module = self.load()
        response, seen = self.run_middleware(module, "/play/telegram:1:2/stream", ("203.0.113.9", 5000),
                                            allowed=False)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.headers["Retry-After"], "60")
        self.assertIn(b"rate_limited", response.body)
        self.assertEqual(seen, [("play", "203.0.113.9")])

    def test_a_proxied_public_client_is_judged_by_its_own_address(self):
        module = self.load()
        _, seen = self.run_middleware(module, "/admin/api/browse", ("172.18.0.4", 5000),
                                      forwarded="203.0.113.9")
        self.assertEqual(seen, [("api", "203.0.113.9")])

    def test_household_clients_never_spend_the_budget(self):
        module = self.load()
        for peer in (("192.168.1.20", 5000), ("100.101.102.103", 5000), ("127.0.0.1", 5000)):
            response, seen = self.run_middleware(module, "/admin/play/telegram:1:2/stream", peer)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(seen, [])

    def test_uncounted_paths_and_a_disabled_budget_skip_the_check(self):
        module = self.load()
        _, seen = self.run_middleware(module, "/admin/api/v2/status", ("203.0.113.9", 5000))
        self.assertEqual(seen, [])
        with patch.dict(os.environ, {"CLIENT_RATE_LIMIT_PLAY_PER_MINUTE": "0"}, clear=False):
            _, seen = self.run_middleware(module, "/play/telegram:1:2/stream", ("203.0.113.9", 5000))
        self.assertEqual(seen, [])

    def test_a_broken_limiter_lets_playback_through(self):
        module = self.load()
        request = make_request(("203.0.113.9", 5000))
        request.scope["path"] = "/play/telegram:1:2/stream"

        async def call_next(_request):
            return Response(content=b"played")

        module.db = FakeDb(error=RuntimeError("database is down"))
        with patch.object(module.asyncio, "to_thread", side_effect=lambda fn, *a: fn(*a)):
            response = self.complete(module.limit_client_requests(request, call_next))
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
