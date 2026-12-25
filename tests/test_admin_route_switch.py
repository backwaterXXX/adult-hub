"""Only Admin v2 remains mounted as an administrator UI/API."""

import asyncio
import base64
import unittest
from unittest.mock import patch

import httpx


import resolver.admin as admin_module
import resolver.app as resolver_app


class AdminRouteTests(unittest.TestCase):
    def request(self, path, method="GET", headers=None):
        async def send():
            transport = httpx.ASGITransport(app=resolver_app.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost",
                                         follow_redirects=False) as client:
                return await client.request(method, path, headers=headers)
        return asyncio.run(send())

    def test_optional_token_guards_panel_and_management_api(self):
        basic = base64.b64encode(b"admin:test-token").decode()
        with patch.object(admin_module, "ADMIN_ACCESS_TOKEN", "test-token"), \
             patch.object(admin_module, "ENABLE_ADMIN", True), \
             patch.object(admin_module, "ADMIN_PUBLIC", False):
            self.assertEqual(self.request("/admin/v2/").headers["location"], "/admin/")
            challenge = self.request("/admin/")
            self.assertEqual(challenge.status_code, 401)
            self.assertIn("Basic", challenge.headers["www-authenticate"])
            self.assertEqual(self.request("/admin/", headers={"Authorization": f"Basic {basic}"}).status_code, 200)
            path = "/admin/api/v2/capabilities"
            self.assertEqual(self.request(path).status_code, 401)
            response = self.request(path, headers={"Authorization": "Bearer test-token"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["token_required"])
            self.assertEqual(self.request("/admin/health/live").status_code, 200)

    def test_usage_summary_stays_behind_the_admin_secret(self):
        """The summary names accounts, addresses and user agents, so it is not public."""
        basic = base64.b64encode(b"admin:test-token").decode()
        connections = []

        class Connection:
            def close(self):
                self.closed = True

        class StubDb:
            def connect(self, _url):
                connection = Connection()
                connections.append(connection)
                return connection

        def summary(_conn, *, days, include_internal):
            return {"days": days, "internal": include_internal, "by_kind": []}

        with patch.object(admin_module, "ADMIN_ACCESS_TOKEN", "test-token"), \
             patch.object(admin_module, "ENABLE_ADMIN", True), \
             patch.object(admin_module, "ADMIN_PUBLIC", False), \
             patch.object(resolver_app, "db", StubDb()), \
             patch.object(resolver_app, "usage_summary", summary):
            unasked = self.request("/admin/usage/summary?days=30&internal=1")
            bearer = self.request("/admin/usage/summary?days=30&internal=1",
                                  headers={"Authorization": "Bearer test-token"})
            password = self.request("/admin/usage/summary?days=30&internal=1",
                                    headers={"Authorization": f"Basic {basic}"})

        self.assertEqual(unasked.status_code, 401, "the summary is not a public read")
        self.assertEqual(len(connections), 2,
                         "the rejected request never reached the database, the two authorized ones did")
        self.assertEqual([response.status_code for response in (bearer, password)], [200, 200])
        self.assertEqual(bearer.json(), {"days": 30, "internal": True, "by_kind": []})
        for response in (unasked, bearer, password):
            self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertTrue(all(connection.closed for connection in connections),
                        "and each read closed its connection again")

    def test_root_and_direct_admin_route_serve_v2(self):
        with patch.object(admin_module, "ADMIN_PUBLIC", False), \
             patch.object(admin_module, "ENABLE_ADMIN", True):
            root = self.request("/admin/")
            direct = self.request("/admin/v2/")

        for response in (root, direct):
            self.assertEqual(response.status_code, 200)
            self.assertIn('id="main-content"', response.text)
            self.assertIn("/admin/assets-v2/admin-v2.css", response.text)
            self.assertNotIn("/admin/assets/admin.css", response.text)

    def test_classic_url_is_removed(self):
        response = self.request("/admin/classic/")
        self.assertEqual(response.status_code, 404)

    def test_retired_classic_url_stays_absent_when_admin_is_disabled(self):
        with patch.object(admin_module, "ADMIN_PUBLIC", False), \
             patch.object(admin_module, "ENABLE_ADMIN", False):
            responses = [self.request(path) for path in ("/admin/", "/admin/v2/")]

        self.assertEqual([response.status_code for response in responses], [403, 403])
        self.assertEqual(self.request("/admin/classic/").status_code, 404)

    def test_legacy_admin_api_routes_are_removed(self):
        with patch.object(admin_module, "ADMIN_PUBLIC", False), \
             patch.object(admin_module, "ENABLE_ADMIN", True):
            paths = ("/admin/api/status", "/admin/api/sources", "/admin/api/jobs",
                     "/admin/api/performers/catalog", "/admin/api/library/unavailable",
                     "/admin/api/playback-diagnostics/status")
            responses = [self.request(path) for path in paths]
            mutation = self.request("/admin/api/cache/clear", method="POST")
        self.assertEqual([response.status_code for response in responses], [404] * len(paths))
        self.assertEqual(mutation.status_code, 404)
        self.assertIsNone(responses[0].headers.get("cache-control"))

    def test_classic_assets_are_no_longer_mounted(self):
        response = self.request("/admin/assets/admin.css")
        self.assertEqual(response.status_code, 404)

    def test_admin_v2_assets_are_never_cached(self):
        response = self.request("/admin/assets-v2/admin-v2-status.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertIn("renderOverviewCards", response.text)
        # The restored Usage module is served with the panel that loads it.
        usage = self.request("/admin/assets-v2/admin-v2-usage.js")
        self.assertEqual(usage.status_code, 200)
        self.assertEqual(usage.headers.get("cache-control"), "no-store")
        self.assertIn("/admin/usage/summary", usage.text)
        self.assertEqual(self.request("/admin/").text.count('data-route="usage"'), 1,
                         "the panel offers Usage as one section")
        # The retired report asset is gone with the screen that loaded it.
        self.assertEqual(self.request("/admin/assets-v2/quality.js").status_code, 404)

    def test_admin_v2_api_responses_are_never_cached(self):
        with patch.object(admin_module, "ADMIN_PUBLIC", False), \
             patch.object(admin_module, "ENABLE_ADMIN", True):
            success = self.request("/admin/api/v2/capabilities")
            missing = self.request("/admin/api/v2/no-such-route")

        self.assertEqual(success.status_code, 200)
        self.assertEqual(missing.status_code, 404)
        for response in (success, missing):
            self.assertEqual(response.headers.get("cache-control"), "no-store")
