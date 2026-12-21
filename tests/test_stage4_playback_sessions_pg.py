"""PostgreSQL integration tests for Stage 4 playback session correlation and Admin V2 API."""

from __future__ import annotations

import asyncio
import os
import unittest

from starlette.requests import Request

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from resolver import admin_v2_playback_sessions
from resolver.usage_stats import _insert_event, record_playback_quality_event


class _FakeAdmin:
    HUB_DB_URL = pg_helper.TEST_URL

    @staticmethod
    def _admin_blocked(_request) -> bool:
        return False

    @staticmethod
    def JSONResponse(content, status_code: int = 200):
        from fastapi.responses import JSONResponse
        return JSONResponse(content=content, status_code=status_code)


class Stage4PlaybackSessionsPostgresTests(pg_helper.PgTestCase):
    def test_correlated_sessions_across_web_desktop_and_android_tv(self) -> None:
        # Insert 2 videos for title enrichment
        for vid, title in (
            ("telegram:-1001:10:d1", "Web Sample"),
            ("telegram:-1001:11:d2", "Android TV Sample"),
        ):
            self.conn.execute(
                "INSERT INTO videos (id, provider, title, duration, tags) VALUES (%s, 'telegram', %s, 1800, '[]')",
                (vid, title),
            )
        self.conn.commit()

        # 1. Android TV session with source delay (504 + slow start_ms on server)
        record_playback_quality_event(
            self.conn,
            session_id="aaaa1111bbbb2222cccc3333dddd4444",
            device_id="tv-living-room",
            client_ip="100.64.0.10",
            user_agent="AdultHubTV/0.1.124 ExoPlayer",
            started=True,
            first_frame_ms=2900,
            rebuffer_count=2,
            rebuffer_duration_ms=4500,
            seek_resume_count=1,
            seek_resume_avg_ms=1100,
            seek_instant_count=0,
            dropped_frames=1,
            retry_count=1,
            video_id="telegram:-1001:11:d2",
            client_platform="android_tv",
            playback_duration_ms=1_800_000,
            post_cancel_bytes=131_072,
            error_category="network",
            buffer_profile="large",
            bitrate_bps=8_000_000,
        )
        # 2. Web session healthy with clean server delivery
        record_playback_quality_event(
            self.conn,
            session_id="eeee5555ffff66667777888899990000",
            device_id="web-browser",
            client_ip="192.168.1.50",
            user_agent="Mozilla/5.0",
            started=True,
            first_frame_ms=320,
            rebuffer_count=0,
            rebuffer_duration_ms=0,
            seek_resume_count=1,
            seek_resume_avg_ms=190,
            seek_instant_count=2,
            dropped_frames=0,
            retry_count=0,
            video_id="telegram:-1001:10:d1",
            client_platform="web",
            playback_duration_ms=3_600_000,
            post_cancel_bytes=0,
            error_category="none",
            buffer_profile="fast_start",
            bitrate_bps=3_000_000,
        )
        # 3. Desktop session decoding failure
        record_playback_quality_event(
            self.conn,
            session_id="11112222333344445555666677778888",
            device_id="desktop-linux",
            client_ip="127.0.0.1",
            user_agent="AdultHub-Desktop/0.2.101",
            started=False,
            first_frame_ms=None,
            rebuffer_count=0,
            rebuffer_duration_ms=0,
            seek_resume_count=0,
            seek_resume_avg_ms=None,
            seek_instant_count=0,
            dropped_frames=45,
            retry_count=0,
            video_id="telegram:-1001:10:d1",
            client_platform="desktop",
            playback_duration_ms=0,
            post_cancel_bytes=0,
            error_category="decoder",
            buffer_profile="standard",
            bitrate_bps=6_000_000,
        )
        self.conn.commit()

        # Matching server events linked via playback_session_id
        _insert_event(
            "playback",
            "telegram:-1001:11:d2",
            504,
            device_id="tv-living-room",
            bytes_sent=0,
            start_ms=4200,
            playback_session_id="aaaa1111bbbb2222cccc3333dddd4444",
        )
        _insert_event(
            "playback",
            "telegram:-1001:10:d1",
            206,
            device_id="web-browser",
            bytes_sent=524288,
            start_ms=140,
            playback_session_id="eeee5555ffff66667777888899990000",
        )

        router = admin_v2_playback_sessions.build_router(_FakeAdmin())
        endpoint = next(r.endpoint for r in router.routes if r.path == "/api/v2/playback/sessions")
        req = Request({"type": "http", "method": "GET", "headers": [], "client": ("127.0.0.1", 12345)})

        payload = asyncio.run(endpoint(req, limit=25, offset=0))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 3)
        summary = payload["summary"]
        self.assertEqual(summary["sessions"], 3)
        self.assertEqual(summary["post_cancel_bytes"], 131_072)
        self.assertIsNotNone(summary["stalls_per_hour"])
        self.assertEqual(summary["cause_counts"]["source_delay"], 1)
        self.assertEqual(summary["cause_counts"]["healthy"], 1)
        self.assertEqual(summary["cause_counts"]["decoding_issue"], 1)

        by_id = {s["session_id"]: s for s in payload["sessions"]}
        tv = by_id["aaaa1111bbbb2222cccc3333dddd4444"]
        self.assertEqual(tv["root_cause"], "source_delay")
        self.assertEqual(tv["client_platform"], "android_tv")
        self.assertEqual(tv["stalls_per_hour"], 4.0)
        self.assertEqual(tv["server_ttfb_max_ms"], 4200)
        self.assertNotIn("100.64.0.10", str(payload))
        self.assertNotIn("192.168.1.50", str(payload))

        filtered_tv = asyncio.run(endpoint(req, limit=25, offset=0, client_platform="android_tv", root_cause="source_delay"))
        self.assertEqual(filtered_tv["total"], 1)


if __name__ == "__main__":
    unittest.main()
