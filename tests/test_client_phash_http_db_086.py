"""CL16: the client pHash surface on a real PostgreSQL schema, over HTTP.

Two synthetic accounts, synthetic videos, no Telegram traffic. Every request runs
through the real route handlers, the real client-session verification, the real
admin-token middleware and real SQL, so the guarantees tested here are the ones
production executes.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

import resolver.admin_v2_phash as phash_api
import resolver.client_phash as client_phash
import resolver.desktop_api as desktop_api
from common import db
from common.client_auth.crypto import generate_token, hash_token
from resolver import admin as admin_module
from tests.pg_helper import PgTestCase

PHASH_ENV = {
    "PHASH_UPLOAD_ENABLED": "true",
    "PHASH_ACCEPTED_DECODER_PROFILES": "resolver-ffmpeg-stash-v2",
}

VISIBLE_VIDEO = "telegram:-100123:11:111"
HIDDEN_CHANNEL_VIDEO = "telegram:-100456:22:222"
PER_USER_HIDDEN_VIDEO = "telegram:-100123:33:333"
LOSER_VIDEO = "telegram:-100123:44:444"
KEEPER_VIDEO = "telegram:-100123:55:555"
THUMBNAIL_BYTES = b"\xff\xd8\xff\xe0synthetic-sprite"


class ClientPhashHttpTests(PgTestCase):
    """pHash jobs, thumbnails and quality reports against a real database."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The middleware under test is the production one, so this suite proves the
        # admin-prefix exemption exactly as it is deployed.
        from resolver import app as resolver_app

        # staticmethod: a plain class attribute would bind to the test instance and
        # arrive at Starlette as a three-argument callable.
        cls._middleware = staticmethod(resolver_app.require_optional_admin_token)

    def setUp(self):
        super().setUp()
        self._patches = [
            patch.dict(os.environ, PHASH_ENV),
            patch.object(admin_module, "HUB_DB_URL", self.db_url),
            patch.object(admin_module, "ADMIN_ACCESS_TOKEN", "admin-secret"),
            patch.object(admin_module, "_admin_blocked", return_value=False),
        ]
        for started in self._patches:
            started.start()

        self.app = FastAPI()
        self.app.state.db_url = self.db_url
        self.app.include_router(client_phash.build_client_router(admin_module))
        self.app.include_router(phash_api.build_router(admin_module), prefix="/admin")
        self.app.include_router(desktop_api.router)
        self.app.middleware("http")(self._middleware)

        self.conn = db.connect(self.db_url)
        self._seed()

    def tearDown(self):
        self.conn.close()
        for started in reversed(self._patches):
            started.stop()
        super().tearDown()

    # ------------------------------------------------------------------ fixtures

    def _seed(self):
        self.token_a = generate_token("ah_tok_")
        self.token_b = generate_token("ah_tok_")
        for user_id, username, token in (
            ("usr_cl16_a", "account_a", self.token_a),
            ("usr_cl16_b", "account_b", self.token_b),
        ):
            self.conn.execute(
                "INSERT INTO client_users (id, username, password_hash) VALUES (%s, %s, %s)",
                (user_id, username, "x"),
            )
            self.conn.execute(
                "INSERT INTO client_sessions (id, user_id, device_id, access_token_hash, "
                "refresh_token_hash, access_expires_at, refresh_expires_at) "
                "VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 day', NOW() + INTERVAL '30 days')",
                (f"sess_{user_id}", user_id, f"tv-{user_id}", hash_token(token),
                 hash_token(token + "-refresh")),
            )

        for video_id in (VISIBLE_VIDEO, HIDDEN_CHANNEL_VIDEO, PER_USER_HIDDEN_VIDEO,
                         LOSER_VIDEO, KEEPER_VIDEO):
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, playable) "
                "VALUES (%s, 'telegram', %s, 900, 1)",
                (video_id, f"Synthetic {video_id}"),
            )

        # The whole channel of HIDDEN_CHANNEL_VIDEO is unavailable, and the video has
        # no alternative source, so it must disappear from every client read.
        self.conn.execute(
            "INSERT INTO telegram_channel_access (channel_id, status) VALUES ('456', 'hidden')",
        )
        self.conn.execute(
            "INSERT INTO video_sources (video_id, source_id, provider, channel_id, "
            "is_active, created_at, priority) "
            "VALUES (%s, %s, 'telegram', '-100456', 1, NOW(), 1)",
            (HIDDEN_CHANNEL_VIDEO, HIDDEN_CHANNEL_VIDEO),
        )

        # PER_USER_HIDDEN_VIDEO is hidden for account A only.
        self.conn.execute(
            "INSERT INTO client_user_hidden_videos (user_id, video_id) VALUES (%s, %s)",
            ("usr_cl16_a", PER_USER_HIDDEN_VIDEO),
        )

        # LOSER_VIDEO lost a duplicate decision against KEEPER_VIDEO.
        self.conn.execute(
            "INSERT INTO video_duplicate_decisions (loser_id, keeper_id, operation_id, state, "
            "created_at) VALUES (%s, %s, 'op-cl16', 'active', NOW())",
            (LOSER_VIDEO, KEEPER_VIDEO),
        )

        self.conn.execute(
            "INSERT INTO video_phash_thumbnails (video_id, image_bytes) VALUES (%s, %s)",
            (VISIBLE_VIDEO, THUMBNAIL_BYTES),
        )
        self.conn.commit()

    # ------------------------------------------------------------------- helpers

    def _call(self, method: str, path: str, *, token: str | None = None,
              headers: dict | None = None, json: dict | None = None):
        request_headers = dict(headers or {})
        if token:
            request_headers["Authorization"] = f"Bearer {token}"

        async def run():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.request(method, path, headers=request_headers, json=json)

        return asyncio.run(run())

    @staticmethod
    def _error_text(response) -> str:
        """The alias keeps the v2 envelope, the v1 surface keeps its plain body."""
        payload = response.json()
        error = payload.get("error")
        return error["message"] if isinstance(error, dict) else error

    def _generate(self, video_id: str, *, token: str | None = None, headers: dict | None = None,
                  path: str = "/api/v1/video-phash/generate"):
        return self._call("POST", path, token=token, headers=headers,
                          json={"video_id": video_id, "duration_us": 900_000_000})

    def _job_ids(self, video_id: str, kind: str = "phash") -> list[str]:
        """Rows of one kind: the server stores a pHash job and a sprite job."""
        rows = self.conn.execute(
            "SELECT id FROM video_phash_jobs WHERE video_id=%s AND job_kind=%s",
            (video_id, kind),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def _all_job_rows(self, video_id: str) -> list[tuple]:
        return self.conn.execute(
            "SELECT id, job_kind, state FROM video_phash_jobs WHERE video_id=%s ORDER BY job_kind",
            (video_id,),
        ).fetchall()

    # ------------------------------------------------------- generate: visibility

    def test_visible_video_is_queued_for_the_client_session(self):
        response = self._generate(VISIBLE_VIDEO, token=self.token_a)
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["state"], "queued")
        self.assertFalse(body["already_computed"])
        self.assertEqual(body["job_id"], self._job_ids(VISIBLE_VIDEO)[0])
        self.assertEqual(len(self._all_job_rows(VISIBLE_VIDEO)), 2,
                         "one pHash job and one sprite job")
        submitted = self.conn.execute(
            "SELECT submitted_by_user_id FROM video_phash_jobs "
            "WHERE video_id=%s AND job_kind='phash'",
            (VISIBLE_VIDEO,),
        ).fetchone()[0]
        self.assertEqual(submitted, "usr_cl16_a")

    def test_hidden_channel_video_is_refused_without_creating_a_job(self):
        response = self._generate(HIDDEN_CHANNEL_VIDEO, token=self.token_a)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "Video not found."})
        self.assertEqual(self._all_job_rows(HIDDEN_CHANNEL_VIDEO), [])

    def test_per_user_hidden_video_is_refused_only_for_that_account(self):
        refused = self._generate(PER_USER_HIDDEN_VIDEO, token=self.token_a)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(self._all_job_rows(PER_USER_HIDDEN_VIDEO), [])

        accepted = self._generate(PER_USER_HIDDEN_VIDEO, token=self.token_b)
        self.assertEqual(accepted.status_code, 202)
        self.assertEqual(len(self._job_ids(PER_USER_HIDDEN_VIDEO)), 1)
        self.assertEqual(len(self._all_job_rows(PER_USER_HIDDEN_VIDEO)), 2,
                         "one pHash job and one sprite job")

    def test_duplicate_loser_is_never_queued_but_its_keeper_is(self):
        refused = self._generate(LOSER_VIDEO, token=self.token_a)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(self._all_job_rows(LOSER_VIDEO), [])

        accepted = self._generate(KEEPER_VIDEO, token=self.token_a)
        self.assertEqual(accepted.status_code, 202)

    def test_missing_session_and_unknown_video_are_rejected(self):
        anonymous = self._generate(VISIBLE_VIDEO)
        self.assertEqual(anonymous.status_code, 401)
        self.assertEqual(self._all_job_rows(VISIBLE_VIDEO), [])

        unknown = self._generate("telegram:-100123:99:999", token=self.token_a)
        self.assertEqual(unknown.status_code, 404)

    # ------------------------------------------------------------ job read path

    def test_second_account_observes_the_same_server_owned_job(self):
        first = self._generate(VISIBLE_VIDEO, token=self.token_a)
        self.assertEqual(first.status_code, 202)
        job_id = first.json()["job_id"]

        second = self._generate(VISIBLE_VIDEO, token=self.token_b)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(second.json()["job_id"], job_id, "dedup must not fork a second job")
        self.assertEqual(len(self._job_ids(VISIBLE_VIDEO)), 1)

        for token in (self.token_a, self.token_b):
            payload = self._call("GET", f"/api/v1/video-phash/jobs/{job_id}", token=token).json()
            self.assertTrue(payload["ok"])
            job = payload["job"]
            self.assertEqual(job["video_id"], VISIBLE_VIDEO)
            self.assertIs(job["deferred"], False)
            self.assertNotIn("submitted_by_user_id", job)
            self.assertNotIn("lease_token", job)
            self.assertNotIn("usr_cl16_a", str(payload))

    def test_job_disappears_when_its_video_leaves_the_account_library(self):
        job_id = self._generate(VISIBLE_VIDEO, token=self.token_a).json()["job_id"]
        self.conn.execute(
            "INSERT INTO client_user_hidden_videos (user_id, video_id) VALUES (%s, %s)",
            ("usr_cl16_a", VISIBLE_VIDEO),
        )
        self.conn.commit()

        hidden = self._call("GET", f"/api/v1/video-phash/jobs/{job_id}", token=self.token_a)
        self.assertEqual(hidden.status_code, 404)
        self.assertEqual(hidden.json(), {"error": "Task not found."})

        still_visible = self._call("GET", f"/api/v1/video-phash/jobs/{job_id}", token=self.token_b)
        self.assertEqual(still_visible.status_code, 200)

    def test_foreign_and_unknown_job_ids_are_not_disclosed(self):
        job_id = self._generate(HIDDEN_CHANNEL_VIDEO, token=self.token_a)
        self.assertEqual(job_id.status_code, 404)

        missing = self._call("GET", "/api/v1/video-phash/jobs/00000000-0000-0000-0000-000000000000",
                             token=self.token_a)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"error": "Task not found."})

    def test_deferred_job_reports_retry_seconds_from_the_database(self):
        job_id = self._generate(VISIBLE_VIDEO, token=self.token_a).json()["job_id"]
        self.conn.execute(
            "UPDATE video_phash_jobs SET available_at = NOW() + INTERVAL '42 minutes', "
            "error_code='daily_transfer_budget_exhausted' WHERE id=%s",
            (job_id,),
        )
        self.conn.commit()

        job = self._call("GET", f"/api/v1/video-phash/jobs/{job_id}", token=self.token_a).json()["job"]
        self.assertIs(job["deferred"], True)
        self.assertGreaterEqual(job["retry_after_seconds"], 2510)
        self.assertLessEqual(job["retry_after_seconds"], 2530)
        self.assertEqual(job["state"], "queued")

    # ---------------------------------------------------------------- thumbnails

    def test_thumbnail_is_served_only_to_accounts_that_see_the_video(self):
        served = self._call("GET", f"/api/v1/video-phash/thumbnail?video_id={VISIBLE_VIDEO}",
                            token=self.token_a)
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.headers["content-type"], "image/jpeg")
        self.assertEqual(served.content, THUMBNAIL_BYTES)

        missing = self._call("GET", f"/api/v1/video-phash/thumbnail?video_id={KEEPER_VIDEO}",
                             token=self.token_a)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"error": "Thumbnail not found."})

        refused = self._call("GET",
                             f"/api/v1/video-phash/thumbnail?video_id={HIDDEN_CHANNEL_VIDEO}",
                             token=self.token_a)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(refused.json(), {"error": "Video not found."})

        anonymous = self._call("GET", f"/api/v1/video-phash/thumbnail?video_id={VISIBLE_VIDEO}")
        self.assertEqual(anonymous.status_code, 401)

    # ------------------------------------------------------- legacy alias surface

    def test_old_alias_accepts_the_media_header_for_a_client_session(self):
        """Regression for the reproduced 401: the alias must not need an admin token."""
        response = self._generate(VISIBLE_VIDEO, headers={"X-Emby-Token": self.token_a},
                                  path="/admin/api/v2/video-phash/generate")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(self._job_ids(VISIBLE_VIDEO)), 1)

    def test_old_alias_accepts_a_bearer_client_session(self):
        response = self._generate(VISIBLE_VIDEO, token=self.token_a,
                                  path="/admin/api/v2/video-phash/generate")
        self.assertEqual(response.status_code, 202)

    def test_conflicting_auth_headers_are_rejected_without_queueing(self):
        response = self._generate(
            VISIBLE_VIDEO,
            headers={"Authorization": "Bearer admin-secret", "X-Emby-Token": self.token_a},
            path="/admin/api/v2/video-phash/generate",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._error_text(response), "Conflicting authentication headers.")
        self.assertEqual(self._all_job_rows(VISIBLE_VIDEO), [])

    def test_admin_token_still_guards_the_rest_of_the_admin_api(self):
        for method, path in (("GET", "/admin/api/v2/video-phash/status"),
                             ("POST", "/admin/api/v2/video-phash/frames")):
            with self.subTest(path=path):
                response = self._call(method, path, token=self.token_a)
                self.assertEqual(response.status_code, 401)

    def test_job_and_thumbnail_work_through_the_alias(self):
        job_id = self._generate(VISIBLE_VIDEO, headers={"X-Emby-Token": self.token_a},
                                path="/admin/api/v2/video-phash/generate").json()["job_id"]
        job = self._call("GET", f"/admin/api/v2/video-phash/jobs/{job_id}",
                         headers={"X-Emby-Token": self.token_a})
        self.assertEqual(job.status_code, 200)
        self.assertEqual(job.json()["job"]["id"], job_id)

        thumb = self._call("GET", f"/admin/api/v2/video-phash/thumbnail?video_id={VISIBLE_VIDEO}",
                           headers={"X-Emby-Token": self.token_a})
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb.content, THUMBNAIL_BYTES)

    def test_disabled_feature_hides_all_three_operations(self):
        with patch.dict(os.environ, {"PHASH_UPLOAD_ENABLED": "false"}):
            for method, path in (
                ("POST", "/api/v1/video-phash/generate"),
                ("GET", "/api/v1/video-phash/jobs/abc"),
                ("GET", f"/api/v1/video-phash/thumbnail?video_id={VISIBLE_VIDEO}"),
            ):
                with self.subTest(path=path):
                    response = self._call(method, path, token=self.token_a)
                    self.assertEqual(response.status_code, 404)
            self.assertEqual(self._all_job_rows(VISIBLE_VIDEO), [])


class PlaybackQualityStorageTests(PgTestCase):
    """CL18: what the database actually stores for v1, v2 and a real zero."""

    def setUp(self):
        super().setUp()
        self._patches = [
            patch.object(admin_module, "HUB_DB_URL", self.db_url),
        ]
        for started in self._patches:
            started.start()

        self.app = FastAPI()
        self.app.state.db_url = self.db_url
        self.app.include_router(desktop_api.router)

        self.conn = db.connect(self.db_url)
        self.token = generate_token("ah_tok_")
        self.conn.execute(
            "INSERT INTO client_users (id, username, password_hash) VALUES (%s, %s, %s)",
            ("usr_cl18", "quality", "x"),
        )
        self.conn.execute(
            "INSERT INTO client_sessions (id, user_id, device_id, access_token_hash, "
            "refresh_token_hash, access_expires_at, refresh_expires_at) "
            "VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 day', NOW() + INTERVAL '30 days')",
            ("sess_cl18", "usr_cl18", "tv-cl18", hash_token(self.token),
             hash_token(self.token + "-refresh")),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        for started in reversed(self._patches):
            started.stop()
        super().tearDown()

    def _post(self, payload: dict):
        async def run():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.post(
                    "/api/v1/usage/playback-quality",
                    headers={"Authorization": f"Bearer {self.token}"},
                    json=payload,
                )

        return asyncio.run(run())

    def _row(self, session_id: str):
        return self.conn.execute(
            "SELECT first_frame_ms, seek_resume_avg_ms, rebuffer_count, rebuffer_duration_ms, "
            "seek_resume_count, seek_instant_count, dropped_frames, retry_count, started "
            "FROM resolver_playback_quality_events WHERE session_id=%s",
            (session_id,),
        ).fetchone()

    def test_v1_keeps_its_legacy_zero_semantics(self):
        payload = {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0001", "started": True,
                   "first_frame_ms": 0, "rebuffer_count": 0, "rebuffer_duration_ms": 0,
                   "seek_resume_count": 0, "seek_resume_avg_ms": 0, "seek_instant_count": 0,
                   "dropped_frames": 0, "retry_count": 0}
        self.assertEqual(self._post(payload).status_code, 200)
        row = self._row(payload["session_id"])
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], 0)
        self.assertEqual(row[2], 0)

    def test_v1_turns_an_absent_latency_into_null_and_an_absent_counter_into_zero(self):
        payload = {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0002", "started": True}
        self.assertEqual(self._post(payload).status_code, 200)
        row = self._row(payload["session_id"])
        self.assertIsNone(row[0])
        self.assertIsNone(row[1])
        self.assertEqual(row[2], 0)
        self.assertIs(row[8], True)

    def test_v2_stores_a_measured_zero_and_a_missing_latency_distinctly(self):
        payload = {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0003", "started": True,
                   "metrics_version": 2, "first_frame_ms": 0, "rebuffer_count": 2,
                   "rebuffer_duration_ms": 850, "seek_resume_count": 1,
                   "seek_instant_count": 0, "dropped_frames": 0, "retry_count": 0}
        self.assertEqual(self._post(payload).status_code, 200)
        row = self._row(payload["session_id"])
        self.assertEqual(row[0], 0, "a measured zero must stay zero")
        self.assertIsNone(row[1], "an unreported average must stay NULL")
        self.assertEqual(row[2], 2)
        self.assertEqual(row[5], 0)

    def test_v2_refuses_an_unmeasured_counter_and_writes_nothing(self):
        payload = {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0004", "started": True,
                   "metrics_version": 2, "rebuffer_count": 1, "rebuffer_duration_ms": 10,
                   "seek_resume_count": 0, "seek_instant_count": 0, "dropped_frames": 0}
        response = self._post(payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("retry_count", response.json()["error"])
        self.assertIsNone(self._row(payload["session_id"]))

    def test_duplicate_reports_stay_idempotent(self):
        payload = {"session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0005", "started": True,
                   "metrics_version": 2, "rebuffer_count": 3, "rebuffer_duration_ms": 30,
                   "seek_resume_count": 0, "seek_instant_count": 0, "dropped_frames": 0,
                   "retry_count": 0}
        self.assertEqual(self._post(payload).status_code, 200)
        self.assertEqual(self._post(payload).status_code, 200)
        rows = self.conn.execute(
            "SELECT COUNT(*) FROM resolver_playback_quality_events WHERE session_id=%s",
            (payload["session_id"],),
        ).fetchone()[0]
        self.assertEqual(rows, 1)


if __name__ == "__main__":
    unittest.main()
