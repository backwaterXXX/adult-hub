"""HTTP contract for the Admin v2 cover statistics route.

The route is one read with no arguments: it must refuse a blocked caller before
touching the snapshot or the database, must never offer a write verb, must not
accept a parameter that would turn it into a lookup, and must not turn a failure
into a leaked path or driver message.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from resolver import admin_v2_cover_stats
from tools.build_cover_snapshot import SnapshotError

ROOT = Path(__file__).resolve().parents[1]
URL = "/api/v2/ml/cover-stats"


def _build_client(db_url: str | None, *, blocked: bool = False) -> TestClient:
    fake_admin = SimpleNamespace(
        HUB_DB_URL=db_url,
        _admin_blocked=lambda _req: blocked,
        JSONResponse=JSONResponse,
    )
    app = FastAPI()
    app.include_router(admin_v2_cover_stats.build_router(fake_admin))
    return TestClient(app)


class CoverStatsRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = _build_client(None)
        self.blocked_client = _build_client(None, blocked=True)

    def test_blocked_caller_is_refused_before_anything_is_read(self):
        calls: list = []
        original = admin_v2_cover_stats.cover_statistics

        def spy(*args, **kwargs):
            calls.append(args)
            return {"ok": True}

        admin_v2_cover_stats.cover_statistics = spy  # type: ignore[assignment]
        try:
            response = self.blocked_client.get(URL)
        finally:
            admin_v2_cover_stats.cover_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 403)
        self.assertEqual(calls, [], "a refused read must not touch the snapshot or the catalog")
        self.assertEqual(response.json()["error"], "forbidden")
        self.assertFalse(response.json()["ok"])

    def test_a_read_answers_with_the_aggregate_payload(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertIn(body["snapshot"]["state"],
                      ("fresh", "stale", "missing", "incompatible", "unreadable"))
        self.assertFalse(body["catalog"]["available"], "no database is configured here")
        self.assertTrue(body["completeness"]["read_only"])

    def test_a_failure_never_quotes_the_cause(self):
        original = admin_v2_cover_stats.cover_statistics

        def explode(*_args, **_kwargs):
            raise SnapshotError("/home/operator/.local/state/private/snapshot.json unreadable")

        admin_v2_cover_stats.cover_statistics = explode  # type: ignore[assignment]
        try:
            with self.assertLogs("resolver.admin_v2_cover_stats", level="WARNING"):
                response = self.client.get(URL)
        finally:
            admin_v2_cover_stats.cover_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["error"], "cover_statistics_unavailable")
        self.assertNotIn("operator", json.dumps(body))
        self.assertNotIn("snapshot.json", json.dumps(body))
        self.assertIn("Nothing was started or changed", body["message"])

    def test_an_unexpected_crash_is_still_a_bare_unavailable(self):
        original = admin_v2_cover_stats.cover_statistics

        def explode(*_args, **_kwargs):
            raise RuntimeError("connection to postgres://user:secret@internal failed")

        admin_v2_cover_stats.cover_statistics = explode  # type: ignore[assignment]
        try:
            with self.assertLogs("resolver.admin_v2_cover_stats", level="WARNING"):
                response = self.client.get(URL)
        finally:
            admin_v2_cover_stats.cover_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret", json.dumps(response.json()))

    def test_the_route_accepts_no_parameter(self):
        seen: dict = {}
        original = admin_v2_cover_stats.cover_statistics

        def spy(db_url, **kwargs):
            seen["db_url"] = db_url
            seen["kwargs"] = kwargs
            return {"ok": True, "snapshot": {"state": "missing", "snapshot": None},
                    "catalog": {"available": False}, "completeness": {"catalog_unavailable": []}}

        admin_v2_cover_stats.cover_statistics = spy  # type: ignore[assignment]
        try:
            response = self.client.get(URL, params={
                "video_id": "telegram:-100:9:1", "performer_id": "stashdb:abc",
                "path": "/media/covers/x.jpg", "period": "7d", "search": "someone"})
        finally:
            admin_v2_cover_stats.cover_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(seen["db_url"], "the route passes only the configured catalog URL")
        self.assertEqual(seen["kwargs"], {}, "the panel cannot ask for a period or a subject")
        body = json.dumps(response.json())
        for token in ("telegram:", "stashdb:", "/media/", "someone"):
            self.assertNotIn(token, body)

    def test_the_panel_has_no_write_route(self):
        routes = {(method, route.path)
                  for route in admin_v2_cover_stats.build_router(SimpleNamespace(
                      HUB_DB_URL=None, _admin_blocked=lambda _r: False)).routes
                  for method in route.methods}
        self.assertEqual(routes, {("GET", URL)})
        for verb in ("post", "put", "patch", "delete"):
            self.assertEqual(getattr(self.client, verb)(URL).status_code, 405)

    def test_the_route_is_mounted_on_the_admin_module(self):
        source = (ROOT / "resolver" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("from resolver import admin_v2_cover_stats", source)
        self.assertIn("admin_v2_cover_stats.build_router(_self)", source)

    def test_a_real_snapshot_is_served_as_aggregates_only(self):
        # End to end through the reader: the file the operator built is reduced to
        # counts, and neither its location nor any identifier reaches the response.
        directory = Path(tempfile.mkdtemp(prefix="adulthub-cover-route-"))
        self.addCleanup(lambda: shutil.rmtree(directory, ignore_errors=True))
        secret_name = "cover-ml-panel-unittest"
        snapshot_dir = directory / secret_name
        snapshot_dir.mkdir()
        (snapshot_dir / "snapshot.json").write_text(json.dumps({
            "schema": "adult-hub.cover-ml-snapshot/1", "scan": "sface-covers-2512",
            "built_at": "2026-12-25T11:00:00+00:00",
            "coverage": {"cohort_films": 4, "cohort_unique_images": 3, "films_scanned": 12},
            "outcomes": {"levels": {"auto": 0, "candidate": 2}, "candidate_films": 2,
                         "candidate_unique_images": 1,
                         "video_id": "telegram:-100:9:1", "cover_path": "/media/x.jpg"},
            "confirmations": {"images_with_support_at_least_two": 0},
        }), encoding="utf-8")
        with patch.dict("os.environ", {
                "COVER_ML_SNAPSHOT_PATH": str(snapshot_dir / "snapshot.json")}):
            payload = self.client.get(URL).json()
        body = json.dumps(payload)
        self.assertEqual(payload["snapshot"]["state"], "fresh")
        self.assertEqual(payload["snapshot"]["snapshot"]["coverage"]["cohort_films"], 4)
        for token in (secret_name, "telegram:", "/media/", "video_id", "cover_path"):
            self.assertNotIn(token, body)

    def test_the_page_and_the_module_are_wired(self):
        template = (ROOT / "resolver" / "templates" / "admin_v2.html").read_text(encoding="utf-8")
        self.assertIn('src="/admin/assets-v2/cover-statistics.js"', template)
        self.assertIn('id="coverStatsView"', template)
        core = (ROOT / "resolver" / "static" / "admin-v2" / "admin-v2-core.js").read_text(
            encoding="utf-8")
        self.assertIn("window.AdminV2.loadCoverStats?.()", core)


if __name__ == "__main__":
    unittest.main()
