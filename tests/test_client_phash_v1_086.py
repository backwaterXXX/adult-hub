"""0.8.6 contract tests: client pHash routes, legacy aliases and quality v2.

These tests never touch a database and never start a real server: they drive the
route handlers and the middleware function directly with fake connections, so
they run anywhere and cover the parts of the contract an isolated database could
not express (which token is read, which SQL guards a read, which fields a
deferred job exposes).
"""

from __future__ import annotations

import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, Mock, patch

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import resolver.admin_v2_phash as phash_api
import resolver.client_phash as client_phash

VIDEO_ID = "telegram:-100123:42:99"
SESSION = {"session_id": "session-1", "user_id": "usr_" + "a" * 32,
           "username": "viewer", "is_admin": False, "is_active": True}
OTHER_SESSION = {"session_id": "session-2", "user_id": "usr_" + "b" * 32,
                 "username": "other", "is_admin": False, "is_active": True}
ENV = {"PHASH_UPLOAD_ENABLED": "true",
       "PHASH_ACCEPTED_DECODER_PROFILES": "resolver-ffmpeg-stash-v2"}


def _request(path: str, method: str = "GET", *, headers=None) -> Request:
    return Request({
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()],
    })


def _endpoint(router_path: str, *, legacy: bool = False):
    admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
    prefix = "/api/v2/video-phash" if legacy else "/api/v1/video-phash"
    router = (phash_api.build_router(admin) if legacy
              else client_phash.build_client_router(admin))
    return next(route.endpoint for route in router.routes
                if getattr(route, "path", "") == prefix + router_path)


class _Connection:
    """Minimal DB-API stand-in that records statements and answers by keyword."""

    def __init__(self, *, video_row=(1,), provenance=None, thumbnail=None, job_owner=None,
                 job_row=None, hidden_channels=(), fail_channel_read=False):
        self.video_row = video_row
        self.provenance = provenance
        self.thumbnail = thumbnail
        self.job_owner = job_owner
        self.job_row = job_row
        self.hidden_channels = list(hidden_channels)
        self.fail_channel_read = fail_channel_read
        self.statements: list[tuple[str, list]] = []
        self._last = ""
        self.closed = False

    def execute(self, statement, params=()):
        self._last = " ".join(str(statement).split())
        self.statements.append((self._last, list(params or ())))
        return self

    def fetchone(self):
        if "FROM video_phash_provenance" in self._last:
            return self.provenance
        if "FROM video_phash_thumbnails" in self._last:
            return (self.thumbnail,) if self.thumbnail is not None else None
        if "submitted_by_user_id" in self._last:
            return (self.job_owner,) if self.job_owner is not None else None
        if "image_bytes" in self._last:
            return (self.thumbnail,) if self.thumbnail is not None else None
        if "FROM videos v WHERE" in self._last:
            return self.video_row
        return self.job_row

    def fetchall(self):
        if "telegram_channel_access" in self._last:
            if self.fail_channel_read:
                raise RuntimeError("channel access table unreadable in this test")
            return [(channel,) for channel in self.hidden_channels]
        return []

    def commit(self):
        return None

    def close(self):
        self.closed = True


class LegacyAliasScopeTests(unittest.TestCase):
    """The admin prefix exemption must stay exactly as wide as the three operations."""

    CASES = (
        ("/admin/api/v2/video-phash/generate", "POST", True),
        ("/admin/api/v2/video-phash/generate/", "POST", True),
        ("/admin/api/v2/video-phash/generate", "GET", False),
        ("/admin/api/v2/video-phash/jobs/4f6d1b0e", "GET", True),
        ("/admin/api/v2/video-phash/jobs/4f6d1b0e", "HEAD", True),
        ("/admin/api/v2/video-phash/jobs/", "GET", False),
        ("/admin/api/v2/video-phash/jobs/4f6d1b0e/history", "GET", False),
        ("/admin/api/v2/video-phash/thumbnail", "GET", True),
        ("/admin/api/v2/video-phash/thumbnail", "DELETE", False),
        ("/admin/api/v2/video-phash/status", "GET", False),
        ("/admin/api/v2/video-phash/frames", "POST", False),
        ("/admin/api/v2/videos", "GET", False),
        ("/admin/api/v2/video-phash", "GET", False),
        ("/api/v1/video-phash/generate", "POST", False),
    )

    def test_only_the_three_client_operations_are_exempt(self):
        for path, method, expected in self.CASES:
            with self.subTest(path=path, method=method):
                self.assertIs(client_phash.is_legacy_alias_request(path, method), expected)


class AdminTokenMiddlewareTests(unittest.TestCase):
    """CL06: an expired Desktop build must not need the admin secret."""

    @staticmethod
    def _run(path: str, method: str):
        import resolver.app as resolver_app
        from resolver import admin as admin_module

        async def call_next(_request):
            return Response("reached-handler")

        async def run():
            with patch.object(admin_module, "ADMIN_ACCESS_TOKEN", "admin-secret"), \
                    patch.object(admin_module, "_admin_blocked", return_value=False):
                return await resolver_app.require_optional_admin_token(
                    _request(path, method), call_next,
                )

        return asyncio.run(run())

    def test_alias_operations_reach_the_handler_without_an_admin_token(self):
        for path, method in (
            ("/admin/api/v2/video-phash/generate", "POST"),
            ("/admin/api/v2/video-phash/jobs/4f6d1b0e", "GET"),
            ("/admin/api/v2/video-phash/thumbnail", "GET"),
        ):
            with self.subTest(path=path):
                response = self._run(path, method)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.body, b"reached-handler")

    def test_other_admin_operations_still_require_the_admin_token(self):
        for path, method in (
            ("/admin/api/v2/video-phash/status", "GET"),
            ("/admin/api/v2/video-phash/frames", "POST"),
            ("/admin/api/v2/videos", "GET"),
        ):
            with self.subTest(path=path):
                response = self._run(path, method)
                self.assertEqual(response.status_code, 401)


class ClientPhashSurfaceTests(unittest.TestCase):
    def test_the_v1_surface_exists_independently_of_the_desktop_api_flag(self):
        admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
        paths = {route.path for route in client_phash.build_client_router(admin).routes}
        self.assertEqual(paths, {
            "/api/v1/video-phash/generate",
            "/api/v1/video-phash/jobs/{job_id}",
            "/api/v1/video-phash/thumbnail",
        })

    def test_legacy_alias_router_keeps_its_five_admin_paths(self):
        admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
        paths = {route.path for route in phash_api.build_router(admin).routes}
        self.assertEqual(paths, {
            "/api/v2/video-phash/status",
            "/api/v2/video-phash/frames",
            "/api/v2/video-phash/generate",
            "/api/v2/video-phash/jobs/{job_id}",
            "/api/v2/video-phash/thumbnail",
        })

    def test_both_surfaces_share_the_same_handler_implementation(self):
        admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
        legacy = {route.path: route.endpoint for route in phash_api.build_router(admin).routes}
        current = {route.path: route.endpoint
                   for route in client_phash.build_client_router(admin).routes}
        # Same handler code object: one implementation, two route surfaces.
        for path in ("generate", "jobs/{job_id}", "thumbnail"):
            with self.subTest(path=path):
                self.assertIs(legacy["/api/v2/video-phash/" + path].__code__,
                              current["/api/v1/video-phash/" + path].__code__)


class ClientPhashGenerateTests(unittest.TestCase):
    def _generate(self, path="/api/v1/video-phash/generate", *, headers=None, session=SESSION,
                  env=ENV, legacy=False, body=None, video_state=(True, False)):
        endpoint = _endpoint("/generate", legacy=legacy)
        payload = {"video_id": VIDEO_ID, "duration_us": 600_000_000} if body is None else body

        async def run():
            with patch.dict(os.environ, env), \
                    patch.object(phash_api, "_lookup_client_session",
                                 new=Mock(return_value=session)), \
                    patch.object(client_phash, "_video_state", new=Mock(return_value=video_state)), \
                    patch("common.phash_jobs.enqueue", new=Mock(return_value={
                        "outcome": "queued",
                        "job": {"id": "job-1", "state": "queued", "error_code": None},
                    })) as enqueue:
                request = _request(path, "POST", headers=headers)
                return await _with_json(request, payload, endpoint), enqueue

        return asyncio.run(run())

    def test_client_session_reaches_the_shared_generate_handler(self):
        response, enqueue = self._generate(
            headers={"authorization": "Bearer client-access-token"},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(enqueue.call_args.kwargs["video_id"], VIDEO_ID)
        self.assertEqual(enqueue.call_args.kwargs["user_id"], SESSION["user_id"])

    def test_disabled_feature_answers_404_before_any_session_lookup(self):
        lookup = Mock(return_value=SESSION)
        endpoint = _endpoint("/generate")

        async def run():
            with patch.dict(os.environ, {"PHASH_UPLOAD_ENABLED": "false"}), \
                    patch.object(phash_api, "_lookup_client_session", new=lookup):
                return await _with_json(_request("/api/v1/video-phash/generate", "POST"),
                                        {"video_id": VIDEO_ID, "duration_us": 1}, endpoint)

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 404)
        lookup.assert_not_called()

    def test_missing_session_is_unauthorized(self):
        response, enqueue = self._generate(session=None)
        self.assertEqual(response.status_code, 401)
        enqueue.assert_not_called()

    def test_unapproved_server_profile_is_not_accepted(self):
        response, enqueue = self._generate(
            headers={"authorization": "Bearer client-access-token"},
            env={**ENV, "PHASH_ACCEPTED_DECODER_PROFILES": "android-metadata-retriever-v1"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.body, b'{"error":"Server pHash generation is not enabled."}')
        enqueue.assert_not_called()

    def test_invisible_video_is_not_enqueued(self):
        response, enqueue = self._generate(
            headers={"authorization": "Bearer client-access-token"}, video_state=(False, False),
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.body, b'{"error":"Video not found."}')
        enqueue.assert_not_called()

    def test_v1_surface_ignores_the_media_server_header(self):
        response, enqueue = self._generate(headers={"X-Emby-Token": "client-access-token"})
        self.assertEqual(response.status_code, 401)
        enqueue.assert_not_called()

    def test_legacy_alias_accepts_the_media_server_header_as_a_client_token(self):
        lookup = Mock(return_value=SESSION)
        endpoint = _endpoint("/generate", legacy=True)

        async def run():
            with patch.dict(os.environ, ENV), \
                    patch.object(phash_api, "_lookup_client_session", new=lookup), \
                    patch.object(client_phash, "_video_state", new=Mock(return_value=(True, False))), \
                    patch("common.phash_jobs.enqueue", new=Mock(return_value={
                        "outcome": "queued",
                        "job": {"id": "job-1", "state": "queued", "error_code": None},
                    })):
                return await _with_json(
                    _request("/admin/api/v2/video-phash/generate", "POST",
                             headers={"X-Emby-Token": "client-access-token"}),
                    {"video_id": VIDEO_ID, "duration_us": 600_000_000}, endpoint,
                )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 202)
        lookup.assert_called_once_with(ANY, "client-access-token")

    def test_conflicting_auth_headers_are_rejected_on_the_alias(self):
        lookup = Mock(return_value=SESSION)
        endpoint = _endpoint("/generate", legacy=True)

        async def run():
            with patch.dict(os.environ, ENV), \
                    patch.object(phash_api, "_lookup_client_session", new=lookup):
                return await _with_json(
                    _request("/admin/api/v2/video-phash/generate", "POST", headers={
                        "Authorization": "Bearer admin-secret",
                        "X-Emby-Token": "client-access-token",
                    }),
                    {"video_id": VIDEO_ID, "duration_us": 600_000_000}, endpoint,
                )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 400)
        lookup.assert_not_called()


class ClientPhashJobTests(unittest.TestCase):
    JOB = {
        "id": "job-1", "video_id": VIDEO_ID, "state": "queued", "error_code": None,
        "thumbnail_ready": False, "available_at": datetime.now(timezone.utc) - timedelta(minutes=1),
    }

    def _get(self, job, *, headers=None, session=SESSION, job_id="job-1"):
        endpoint = _endpoint("/jobs/{job_id}")
        reader = Mock(return_value=job)

        async def run():
            with patch.dict(os.environ, ENV), \
                    patch.object(phash_api, "_lookup_client_session", new=Mock(return_value=session)), \
                    patch.object(client_phash, "_read_visible_job", new=reader):
                return await endpoint(
                    _request(f"/api/v1/video-phash/jobs/{job_id}",
                             headers=headers or {"authorization": "Bearer client-access-token"}),
                    job_id,
                ), reader

        return asyncio.run(run())

    def test_running_job_keeps_the_existing_dto(self):
        job = {**self.JOB, "deferred": False}
        response, _reader = self._get(job)
        self.assertEqual(response["ok"], True)
        self.assertEqual(response["job"], job)
        self.assertIs(response["job"]["deferred"], False)
        self.assertNotIn("retry_after_seconds", response["job"])

    def test_foreign_or_invisible_job_is_not_disclosed(self):
        response, _reader = self._get(None)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.body, b'{"error":"Task not found."}')

    def test_malformed_job_id_is_not_found_without_a_read(self):
        endpoint = _endpoint("/jobs/{job_id}")
        reader = Mock(return_value=self.JOB)

        async def run():
            with patch.dict(os.environ, ENV), \
                    patch.object(phash_api, "_lookup_client_session", new=Mock(return_value=SESSION)), \
                    patch.object(client_phash, "_read_visible_job", new=reader):
                return await endpoint(
                    _request("/api/v1/video-phash/jobs/bad%20id",
                             headers={"authorization": "Bearer client-access-token"}),
                    "bad id",
                )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 404)
        reader.assert_not_called()


class DeferralFieldTests(unittest.TestCase):
    NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def test_budget_deferral_reports_positive_seconds(self):
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": self.NOW + timedelta(minutes=42)}, self.NOW,
        )
        self.assertEqual(fields, {"deferred": True, "retry_after_seconds": 2520})

    def test_partial_second_is_rounded_up(self):
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": self.NOW + timedelta(milliseconds=1500)}, self.NOW,
        )
        self.assertEqual(fields["retry_after_seconds"], 2)

    def test_elapsed_deferral_is_not_deferred(self):
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": self.NOW - timedelta(seconds=1)}, self.NOW,
        )
        self.assertEqual(fields, {"deferred": False})

    def test_running_and_finished_jobs_are_never_deferred(self):
        for state in ("processing", "done", "failed", "cancelled"):
            with self.subTest(state=state):
                fields = client_phash._deferral_fields(
                    {"state": state, "available_at": self.NOW + timedelta(hours=1)}, self.NOW,
                )
                self.assertEqual(fields, {"deferred": False})

    def test_unreadable_timestamp_does_not_invent_data(self):
        for value in (None, "not-a-timestamp", 12345):
            with self.subTest(value=value):
                fields = client_phash._deferral_fields(
                    {"state": "queued", "available_at": value}, self.NOW,
                )
                self.assertEqual(fields, {"deferred": False})

    def test_epoch_seconds_from_the_database_layer_are_understood(self):
        """The hub db wrapper hands timestamptz back as Unix epoch seconds."""
        now_epoch = int(self.NOW.timestamp())
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": now_epoch + 2520}, self.NOW,
        )
        self.assertEqual(fields, {"deferred": True, "retry_after_seconds": 2520})

    def test_epoch_milliseconds_are_not_mistaken_for_seconds(self):
        now_ms = int(self.NOW.timestamp() * 1000)
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": now_ms + 60_000}, self.NOW,
        )
        self.assertEqual(fields, {"deferred": True, "retry_after_seconds": 60})

    def test_boolean_timestamp_is_not_a_timestamp(self):
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": True}, self.NOW,
        )
        self.assertEqual(fields, {"deferred": False})

    def test_iso_timestamp_strings_are_understood(self):
        fields = client_phash._deferral_fields(
            {"state": "queued", "available_at": "2026-01-01T12:30:00Z"}, self.NOW,
        )
        self.assertEqual(fields, {"deferred": True, "retry_after_seconds": 1800})


class ClientPhashThumbnailTests(unittest.TestCase):
    def _get(self, image, *, video_id=VIDEO_ID):
        endpoint = _endpoint("/thumbnail")
        reader = Mock(return_value=image)

        async def run():
            with patch.dict(os.environ, ENV), \
                    patch.object(phash_api, "_lookup_client_session", new=Mock(return_value=SESSION)), \
                    patch.object(client_phash, "_thumbnail_for", new=reader):
                return await endpoint(
                    _request("/api/v1/video-phash/thumbnail?video_id=" + video_id,
                             headers={"authorization": "Bearer client-access-token"}),
                    video_id,
                ), reader

        return asyncio.run(run())

    def test_existing_sprite_is_returned_as_jpeg(self):
        response, _reader = self._get(b"\xff\xd8sprite")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "image/jpeg")
        self.assertEqual(response.headers["cache-control"], "private, max-age=86400")

    def test_absent_or_invisible_sprite_is_not_found(self):
        response, _reader = self._get(None)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.body, b'{"error":"Thumbnail not found."}')

    def test_foreign_video_id_is_rejected_before_the_thumbnail_lookup(self):
        endpoint = _endpoint("/thumbnail")
        reader = Mock(return_value=b"")
        video_id = "https://example.invalid/private"

        async def run():
            with patch.dict(os.environ, ENV), \
                    patch.object(phash_api, "_lookup_client_session", new=Mock(return_value=SESSION)), \
                    patch.object(client_phash, "_thumbnail_for", new=reader):
                return await endpoint(
                    _request("/api/v1/video-phash/thumbnail",
                             headers={"authorization": "Bearer client-access-token"}),
                    video_id,
                )

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 404)
        reader.assert_not_called()


class VisibilityGuardTests(unittest.TestCase):
    """Every read applies the catalog visibility contract for the caller's account."""

    def test_lookup_requires_telegram_provider_and_the_hidden_video_guard(self):
        connection = _Connection()
        with patch.object(client_phash, "_get_existing_tables",
                          return_value={"videos", "client_user_hidden_videos"}), \
                patch.object(client_phash, "_get_table_columns", return_value={"id"}):
            self.assertTrue(client_phash._lookup_visible(connection, "usr_a", VIDEO_ID))

        sql, params = connection.statements[-1]
        self.assertIn("FROM videos v WHERE v.id=%s AND v.provider='telegram'", sql)
        self.assertIn("client_user_hidden_videos", sql)
        self.assertIn("NOT IN", sql)
        self.assertEqual(params[0], VIDEO_ID)
        self.assertIn("usr_a", params)

    def test_catalog_visibility_conditions_are_reused_not_reimplemented(self):
        connection = _Connection(fail_channel_read=True)
        tables = {"videos", "video_duplicate_decisions", "video_sources", "dead_streams",
                  "telegram_channel_access", "client_user_hidden_videos"}
        with patch.object(client_phash, "_get_existing_tables", return_value=tables), \
                patch.object(client_phash, "_get_table_columns",
                             return_value={"id", "provider", "playable", "duration"}):
            client_phash._lookup_visible(connection, "usr_a", VIDEO_ID)

        sql, _params = connection.statements[-1]
        self.assertIn("video_duplicate_decisions", sql)
        self.assertIn("telegram_channel_access", sql)
        self.assertIn("dead_streams", sql)

    def test_missing_video_row_is_invisible(self):
        connection = _Connection(video_row=None)
        with patch.object(client_phash, "_get_existing_tables",
                          return_value={"videos", "client_user_hidden_videos"}), \
                patch.object(client_phash, "_get_table_columns", return_value={"id"}):
            self.assertFalse(client_phash._lookup_visible(connection, "usr_a", VIDEO_ID))

    def test_job_of_another_account_is_readable_when_its_video_is_visible(self):
        """pHash jobs are de-duplicated per video and belong to the server."""
        admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
        connection = _Connection(video_row=(1,), job_owner=OTHER_SESSION["user_id"])
        with patch.object(client_phash, "_get_existing_tables",
                          return_value={"videos", "client_user_hidden_videos"}), \
                patch.object(client_phash, "_get_table_columns", return_value={"id"}), \
                patch("common.phash_jobs.read_job",
                      new=Mock(return_value={"id": "job-1", "video_id": VIDEO_ID,
                                             "state": "queued",
                                             "available_at": datetime.now(timezone.utc)})), \
                patch.object(client_phash.db, "connect", return_value=connection):
            job = client_phash._read_visible_job(admin, SESSION["user_id"], "job-1")
        self.assertIsNotNone(job)
        self.assertNotIn("submitted_by_user_id", job)
        self.assertIs(job["deferred"], False)

    def test_own_job_disappears_when_its_video_is_no_longer_visible(self):
        admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
        connection = _Connection(video_row=None, job_owner=SESSION["user_id"])
        with patch("common.phash_jobs.read_job",
                   new=Mock(return_value={"id": "job-1", "video_id": VIDEO_ID, "state": "queued",
                                          "available_at": datetime.now(timezone.utc)})), \
                patch.object(client_phash, "_get_existing_tables",
                             return_value={"videos", "client_user_hidden_videos"}), \
                patch.object(client_phash, "_get_table_columns", return_value={"id"}), \
                patch.object(client_phash.db, "connect", return_value=connection):
            self.assertIsNone(
                client_phash._read_visible_job(admin, SESSION["user_id"], "job-1"),
            )

    def test_thumbnail_lookup_skips_storage_for_invisible_videos(self):
        admin = type("Admin", (), {"HUB_DB_URL": None, "JSONResponse": JSONResponse})()
        connection = _Connection(video_row=None)
        with patch.object(client_phash, "_get_existing_tables",
                          return_value={"videos", "client_user_hidden_videos"}), \
                patch.object(client_phash, "_get_table_columns", return_value={"id"}), \
                patch.object(client_phash.db, "connect", return_value=connection), \
                patch.object(phash_api, "_read_thumbnail") as read_thumbnail:
            with self.assertRaises(client_phash.VideoNotVisible):
                client_phash._thumbnail_for(admin, "usr_a", VIDEO_ID)
        read_thumbnail.assert_not_called()


async def _with_json(request: Request, payload: dict, endpoint):
    """Attach a JSON body to a raw Request the way FastAPI's ``request.json()`` does."""
    import json

    request._body = json.dumps(payload).encode()
    return await endpoint(request)


if __name__ == "__main__":
    unittest.main()
