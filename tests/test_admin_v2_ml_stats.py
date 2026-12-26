"""HTTP contract for the Admin v2 ML statistics route.

The route is a read: it must refuse an unauthenticated caller before touching
the database, must reject a bad period instead of guessing, must never offer a
write verb, and must not turn a database failure into a leaked detail.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pg_helper import PgTestCase
from resolver import admin_v2_ml_stats

ROOT = Path(__file__).resolve().parents[1]
URL = "/api/v2/ml/run-stats"
COVERAGE_URL = "/api/v2/ml/catalog-coverage"


def _build_client(db_url: str, *, blocked: bool = False) -> TestClient:
    fake_admin = SimpleNamespace(
        HUB_DB_URL=db_url,
        _admin_blocked=lambda _req: blocked,
        JSONResponse=JSONResponse,
    )
    app = FastAPI()
    app.include_router(admin_v2_ml_stats.build_router(fake_admin))
    return TestClient(app)


class AdminV2MlStatsRouteTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = _build_client(self.db_url)
        self.blocked_client = _build_client(self.db_url, blocked=True)
        self._seed()

    def _seed(self) -> None:
        self.conn.execute(
            "INSERT INTO videos (id, provider, title, source_filename)"
            " VALUES ('telegram:-100:9:1', 'telegram', 'Seeded', 'seeded.mp4')")
        self.conn.execute(
            "INSERT INTO video_phash_jobs (id, video_id, algorithm_version, decoder_profile,"
            " duration_us, submitted_by_user_id, state, job_kind, bytes_read, source_kind)"
            " VALUES ('job-seeded', 'telegram:-100:9:1', 'stash-v1', 'default', 600000000,"
            " 'test', 'done', 'phash', 1048576, 'phash-generation')")
        self.conn.execute(
            "INSERT INTO video_face_analysis_jobs (job_id, video_id, frames_dir, state, attempts,"
            " started_at, finished_at, source_kind)"
            " VALUES ('job-seeded', 'telegram:-100:9:1', '/tmp/frames/seeded', 'done', 1,"
            " CURRENT_TIMESTAMP - interval '5 minutes', CURRENT_TIMESTAMP - interval '4 minutes',"
            " 'phash-generation')")
        self.conn.commit()

    # ------------------------------------------------------------------ access

    def test_blocked_caller_is_refused_before_any_query(self):
        calls: list = []
        original = admin_v2_ml_stats.ml_run_statistics
        admin_v2_ml_stats.ml_run_statistics = lambda *a, **k: calls.append(a)  # type: ignore[assignment]
        try:
            response = self.blocked_client.get(URL)
        finally:
            admin_v2_ml_stats.ml_run_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 403)
        self.assertEqual(calls, [], "a refused read must not query the database")
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "forbidden")

    def test_authenticated_read_returns_aggregates(self):
        body = self.client.get(URL, params={"period": "24h"}).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["films"]["analyzed"], 1)
        self.assertEqual(body["channel"], "all")
        self.assertTrue(body["completeness"]["read_only"])
        self.assertEqual(body["completeness"]["unavailable"], [])

    def test_window_and_channel_are_passed_to_the_aggregate(self):
        seen: dict = {}
        original = admin_v2_ml_stats.ml_run_statistics

        def spy(db_url, **kwargs):
            seen["db_url"] = db_url
            seen.update(kwargs)
            return {"ok": True}

        admin_v2_ml_stats.ml_run_statistics = spy  # type: ignore[assignment]
        try:
            response = self.client.get(
                URL,
                params={"period": "custom", "channel": "queue",
                        "date_from": "2026-12-01T00:00:00+00:00",
                        "date_to": "2026-12-02T00:00:00+00:00"})
        finally:
            admin_v2_ml_stats.ml_run_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen["db_url"], self.db_url)
        self.assertEqual(seen["channel"], "queue")
        self.assertEqual(seen["period"], "custom")
        self.assertEqual(seen["date_from"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(seen["date_to"], "2026-12-02T00:00:00+00:00")

    # ------------------------------------------------------------------ errors

    def test_unknown_channel_is_rejected_without_reading(self):
        response = self.client.get(URL, params={"channel": "telegram"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_channel")

    def test_bad_period_is_a_client_error(self):
        response = self.client.get(URL, params={"period": "week"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_window")
        self.assertIn("period", response.json()["message"])

    def test_reversed_custom_range_is_rejected(self):
        response = self.client.get(URL, params={
            "date_from": "2026-12-20T00:00:00+00:00",
            "date_to": "2026-12-19T00:00:00+00:00"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_window")

    def test_database_failure_never_leaks_the_cause(self):
        original = admin_v2_ml_stats.ml_run_statistics

        def explode(*_args, **_kwargs):
            raise RuntimeError("password@internal-host failed on table videos")

        admin_v2_ml_stats.ml_run_statistics = explode  # type: ignore[assignment]
        try:
            response = self.client.get(URL)
        finally:
            admin_v2_ml_stats.ml_run_statistics = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["error"], "statistics_unavailable")
        self.assertNotIn("videos", body["message"])
        self.assertNotIn("password", json.dumps(body))

    # ------------------------------------------------------------------ surface

    def test_the_panel_has_no_write_route(self):
        routes = {(method, route.path)
                  for route in admin_v2_ml_stats.build_router(SimpleNamespace(
                      HUB_DB_URL=self.db_url, _admin_blocked=lambda _r: False)).routes
                  for method in route.methods}
        self.assertEqual(routes, {("GET", URL), ("GET", COVERAGE_URL)})
        for url in (URL, COVERAGE_URL):
            for verb in ("post", "put", "patch"):
                self.assertEqual(getattr(self.client, verb)(url, json={}).status_code, 405,
                                 f"{verb.upper()} {url} must not be served")
            self.assertEqual(self.client.delete(url).status_code, 405,
                             f"DELETE {url} must not be served")

    def test_route_is_mounted_on_the_admin_module(self):
        source = (ROOT / "resolver" / "admin.py").read_text(encoding="utf-8")
        self.assertIn("from resolver import admin_v2_ml_stats", source)
        self.assertIn("admin_v2_ml_stats.build_router(_self)", source)

    def test_response_carries_no_media_identifier(self):
        body = json.dumps(self.client.get(URL, params={"period": "30d"}).json())
        for token in ("telegram:-100:9:1", "/tmp/frames/", "job-seeded"):
            self.assertNotIn(token, body)


class AdminV2MlCoverageRouteTest(PgTestCase):
    """The catalog-coverage route: the same gate, its own URL, counts only."""

    def setUp(self) -> None:
        super().setUp()
        self.client = _build_client(self.db_url)
        self.blocked_client = _build_client(self.db_url, blocked=True)
        self._seed_film()

    def _seed_film(self) -> None:
        from common.duplicate_evidence import PHASH_GENERATOR
        with self.conn:
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, source_filename, duration, playable,"
                " file_size_bytes) VALUES ('telegram:-100:9:2', 'telegram', 'Seeded twice',"
                " 'seeded-twice.mp4', 600, 1, 55000000)")
            self.conn.execute(
                "INSERT INTO video_fingerprints (video_id, algorithm, fingerprint)"
                " VALUES ('telegram:-100:9:2', 'PHASH', '0123456789abcdef')")
            self.conn.execute(
                "INSERT INTO video_phash_provenance (video_id, fingerprint, generator_version,"
                " decoder_profile, submitted_by_user_id)"
                " VALUES ('telegram:-100:9:2', '0123456789abcdef', %s,"
                " 'resolver-ffmpeg-stash-v2', 'test')", (PHASH_GENERATOR,))

    def _spy(self):
        """Replace the aggregate with a recorder so an unread can be proven unread."""
        calls: list = []
        original = admin_v2_ml_stats.ml_catalog_coverage

        def record(db_url, **kwargs):
            calls.append((db_url, kwargs))
            return {"ok": True, "completeness": {"unavailable": []}}

        admin_v2_ml_stats.ml_catalog_coverage = record  # type: ignore[assignment]
        return calls, original

    # ------------------------------------------------------------------ access

    def test_blocked_caller_is_refused_before_any_query(self):
        calls, original = self._spy()
        try:
            response = self.blocked_client.get(COVERAGE_URL)
        finally:
            admin_v2_ml_stats.ml_catalog_coverage = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 403)
        self.assertEqual(calls, [], "a refused read must not query the database")
        self.assertFalse(response.json()["ok"])
        self.assertEqual(response.json()["error"], "forbidden")

    def test_authenticated_read_returns_aggregates(self):
        body = self.client.get(COVERAGE_URL).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["catalog"]["films_total"], 1)
        self.assertEqual(body["catalog"]["fingerprint_complete"], 1)
        self.assertEqual(body["catalog"]["unique_in_scope"], 1)
        self.assertEqual(body["catalog"]["remaining_unique"], 1)
        self.assertEqual(body["completeness"]["unavailable"], [])
        self.assertTrue(body["completeness"]["read_only"])
        self.assertEqual(body["completeness"]["per_film_queries"], 0)

    def test_parameters_reach_the_aggregate(self):
        calls, original = self._spy()
        try:
            response = self.client.get(
                COVERAGE_URL,
                params={"period": "custom", "channel": "queue",
                        "date_from": "2026-12-01T00:00:00+00:00",
                        "date_to": "2026-12-02T00:00:00+00:00"})
        finally:
            admin_v2_ml_stats.ml_catalog_coverage = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)
        db_url, kwargs = calls[0]
        self.assertEqual(db_url, self.db_url)
        self.assertEqual(kwargs["channel"], "queue")
        self.assertEqual(kwargs["period"], "custom")
        self.assertEqual(kwargs["date_from"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(kwargs["date_to"], "2026-12-02T00:00:00+00:00")

    # ------------------------------------------------------------------ errors

    def test_unknown_channel_is_rejected_without_reading(self):
        calls, original = self._spy()
        try:
            response = self.client.get(COVERAGE_URL, params={"channel": "telegram"})
        finally:
            admin_v2_ml_stats.ml_catalog_coverage = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_channel")
        self.assertEqual(calls, [])

    def test_bad_period_is_a_client_error(self):
        response = self.client.get(COVERAGE_URL, params={"period": "week"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_window")

    def test_database_failure_never_leaks_the_cause(self):
        original = admin_v2_ml_stats.ml_catalog_coverage

        def explode(*_args, **_kwargs):
            raise RuntimeError("password@internal-host failed on video_phash_provenance")

        admin_v2_ml_stats.ml_catalog_coverage = explode  # type: ignore[assignment]
        try:
            response = self.client.get(COVERAGE_URL)
        finally:
            admin_v2_ml_stats.ml_catalog_coverage = original  # type: ignore[assignment]
        self.assertEqual(response.status_code, 503)
        body = response.json()
        self.assertEqual(body["error"], "coverage_unavailable")
        self.assertNotIn("provenance", body["message"])
        self.assertNotIn("password", json.dumps(body))

    def test_response_carries_no_media_identifier(self):
        body = json.dumps(self.client.get(COVERAGE_URL, params={"period": "30d"}).json())
        for token in ("telegram:-100:9:2", "0123456789abcdef", "resolver-ffmpeg-stash-v2"):
            self.assertNotIn(token, body)
