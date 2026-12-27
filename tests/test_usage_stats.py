"""Persisted usage events: playback, prewarms, and internal scan traffic.

The in-memory attempt panel resets with the process, so usage statistics have
to live in the database -- including the bytes a streaming body actually
served and the client IP of the device behind the request.
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from pg_helper import PgTestCase

from common import db as common_db
from resolver import usage_stats
from resolver.usage_stats import (
    KIND_PLAYBACK,
    KIND_PREWARM,
    KIND_SCAN,
    client_from_request,
    record_stream_usage,
    record_usage_event,
    usage_summary,
)

_real_connect = common_db.connect


class UsageEventTests(PgTestCase):
    def setUp(self):
        super().setUp()
        # The production recorder resolves the URL from deployment config; in
        # tests every connection goes to the explicit test database instead.
        self._connect = mock.patch.object(
            usage_stats.db, "connect",
            side_effect=lambda url=None: _real_connect(url or self.db_url),
        )
        self._connect.start()
        self.addCleanup(self._connect.stop)
    def test_events_are_persisted_with_client_and_bytes(self):
        record_usage_event(KIND_PLAYBACK, "telegram:1:2", 206,
                           client_ip="192.168.1.50", user_agent="Desktop/1.0",
                           bytes_sent=1024, detail=None)
        record_usage_event(KIND_SCAN, "telegram:1:2", 200, bytes_sent=4096)
        record_usage_event(KIND_PLAYBACK, "telegram:1:3", 404)

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual([row[0] for row in rows].count(KIND_PLAYBACK), 2)
        playback = rows[0]
        self.assertEqual(playback[1], "192.168.1.50")
        self.assertEqual(playback[2], 206)
        self.assertEqual(playback[3], 1024)

    def test_events_never_raise_when_the_table_is_missing(self):
        with mock.patch.object(usage_stats.db, "connect", side_effect=RuntimeError("no db")):
            record_usage_event(KIND_PLAYBACK, "telegram:1:2", 200)
        # No exception: playback must not break over statistics.

    def test_old_events_are_pruned_periodically(self):
        with mock.patch.object(usage_stats, "_PRUNE_EVERY_EVENTS", 1), \
                mock.patch.object(usage_stats, "USAGE_EVENT_RETENTION_DAYS", 30):
            record_usage_event(KIND_SCAN, "telegram:1:2", 200)
            conn = self._conn()
            conn.execute("UPDATE resolver_usage_events SET ts = NOW() - INTERVAL '60 days'")
            conn.commit()
            record_usage_event(KIND_SCAN, "telegram:1:3", 200)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][4], "telegram:1:3")

    def test_rollup_preserves_daily_totals_and_is_repeatable(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO resolver_usage_events (ts, kind, video_id, client_ip, user_agent, status, bytes_sent) "
            "VALUES (NOW() - INTERVAL '30 days', 'playback', 'video-1', '192.0.2.1', 'Player', 404, 123)"
        )
        conn.commit()
        with mock.patch.object(usage_stats, "_PRUNE_EVERY_EVENTS", 1):
            record_usage_event(KIND_SCAN, "scan-1", 200)
            record_usage_event(KIND_SCAN, "scan-2", 200)
        summary = usage_summary(conn, days=90)
        playback = next(row for row in summary["by_kind"] if row["kind"] == KIND_PLAYBACK)
        self.assertEqual((playback["requests"], playback["bytes"]), (1, 123))
        self.assertEqual(summary["by_client"][0]["user_agent"], "Player")
        self.assertEqual(summary["by_video"][0]["video_id"], "video-1")
        self.assertEqual(summary["errors"], [
            {"status": 404, "kind": "playback", "reason": "unknown", "requests": 1},
        ])
        self.assertEqual(summary["by_channel"], [
            {"channel": "unknown", "requests": 1, "bytes": 123},
        ])
        self.assertEqual(summary["start_time"], {"p50": None, "p95": None, "samples": 0})
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM resolver_usage_daily").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM resolver_usage_events WHERE video_id = %s", ("video-1",)).fetchone()[0], 0)

    def test_summary_aggregates_by_day_kind_and_client(self):
        record_usage_event(KIND_PLAYBACK, "telegram:1:2", 206, client_ip="192.168.1.50", bytes_sent=1000)
        record_usage_event(KIND_PLAYBACK, "telegram:1:2", 206, client_ip="192.168.1.50", bytes_sent=3000)
        record_usage_event(KIND_PLAYBACK, "telegram:1:2", 206, client_ip="100.64.0.1", bytes_sent=500)
        record_usage_event(KIND_SCAN, "telegram:1:3", 200, bytes_sent=9000)
        record_usage_event(KIND_SCAN, "telegram:1:3", 200, bytes_sent=9000)

        summary = usage_summary(self._conn(), days=7)

        kinds = {row["kind"]: row for row in summary["by_kind"]}
        self.assertEqual(kinds[KIND_PLAYBACK]["requests"], 3)
        self.assertEqual(kinds[KIND_PLAYBACK]["bytes"], 4500)
        self.assertEqual(kinds[KIND_SCAN]["requests"], 2)
        self.assertEqual(kinds[KIND_SCAN]["bytes"], 18000)
        # The per-client table covers every kind, ordered by total bytes.
        clients = {row["client_ip"]: row for row in summary["by_client"]}
        self.assertEqual(
            [row["client_ip"] for row in summary["by_client"]],
            ["192.168.1.50", "100.64.0.1"],
        )
        self.assertEqual(clients["192.168.1.50"]["bytes"], 4000)
        self.assertEqual(clients["192.168.1.50"]["kinds"][KIND_PLAYBACK],
                         {"requests": 2, "bytes": 4000})
        self.assertEqual(clients["100.64.0.1"]["kinds"][KIND_PLAYBACK],
                         {"requests": 1, "bytes": 500})
        self.assertIn("last_seen", clients["192.168.1.50"])
        self.assertTrue(clients["192.168.1.50"]["last_seen"])
        self.assertEqual(summary["days"], 7)

    def test_client_device_id_survives_ip_and_app_changes(self):
        record_usage_event(KIND_PLAYBACK, "video-1", 200, client_ip="192.0.2.1",
                           user_agent="TV · Player 1", device_id="device-1", bytes_sent=100)
        record_usage_event(KIND_PLAYBACK, "video-1", 206, client_ip="192.0.2.2",
                           user_agent="TV · Player 2", device_id="device-1", bytes_sent=200)
        record_usage_event(KIND_PREWARM, "video-1", 202, client_ip="192.0.2.2",
                           user_agent="TV · Player 2", device_id="device-1", bytes_sent=0)
        clients = usage_summary(self._conn(), days=7)["by_client"]
        self.assertEqual(len(clients), 1)
        self.assertEqual(clients[0]["device_id"], "device-1")
        self.assertEqual(clients[0]["requests"], 3)
        self.assertEqual(clients[0]["kinds"][KIND_PLAYBACK]["bytes"], 300)
        self.assertEqual(set(clients[0]["kinds"]), {KIND_PLAYBACK, KIND_PREWARM})

    def test_default_device_is_not_shared_between_client_ips(self):
        record_usage_event(KIND_PLAYBACK, "video-1", 206, client_ip="192.0.2.1",
                           user_agent="Desktop", device_id="default-device", bytes_sent=100)
        record_usage_event(KIND_PREWARM, "video-1", 202, client_ip="192.0.2.1",
                           device_id="default-device")
        record_usage_event(KIND_PLAYBACK, "video-1", 206, client_ip="192.0.2.2",
                           user_agent="Web player", device_id="default-device", bytes_sent=200)
        clients = usage_summary(self._conn(), days=7)["by_client"]
        self.assertEqual(len(clients), 2)
        desktop = next(row for row in clients if row["client_ip"] == "192.0.2.1")
        self.assertEqual(desktop["requests"], 2)
        self.assertEqual(desktop["user_agent"], "Desktop")
        self.assertIsNone(desktop["device_id"])

    def test_summary_exposes_hourly_video_and_error_breakdowns(self):
        record_usage_event(KIND_PLAYBACK, "telegram:1:9", 200, client_ip="192.168.2.105", bytes_sent=700)
        record_usage_event(KIND_PLAYBACK, "telegram:1:9", 200, client_ip="192.168.2.105", bytes_sent=300)
        record_usage_event(KIND_PLAYBACK, "telegram:1:9", 404, client_ip="192.168.2.105")
        record_usage_event(KIND_PREWARM, "telegram:1:9", 202, client_ip="192.168.2.105")

        summary = usage_summary(self._conn(), days=7)

        by_hour = {row["kind"]: row for row in summary["by_hour"]}
        # The 404 counts into playback; the prewarm makes its own row.
        self.assertEqual(by_hour[KIND_PLAYBACK]["requests"], 3)
        self.assertEqual(by_hour[KIND_PLAYBACK]["bytes"], 1000)
        self.assertEqual(by_hour[KIND_PREWARM]["requests"], 1)
        self.assertIn("T", by_hour[KIND_PLAYBACK]["hour"])
        self.assertEqual(len(summary["hour_of_day"]), 2)
        self.assertTrue(all(0 <= row["hour"] <= 23 for row in summary["hour_of_day"]))
        self.assertEqual({row["kind"] for row in summary["hour_of_day"]},
                         {KIND_PLAYBACK, KIND_PREWARM})
        self.assertEqual(summary["by_video"][0]["video_id"], "telegram:1:9")
        self.assertEqual(summary["by_video"][0]["requests"], 3)
        self.assertEqual(summary["by_video"][0]["bytes"], 1000)
        self.assertEqual(summary["by_video"][0]["title"], "")
        self.assertTrue(summary["by_video"][0]["last_seen"])
        self.assertEqual(summary["errors"], [
            {"status": 404, "kind": "playback", "reason": "unknown", "requests": 1},
        ])
        self.assertEqual(summary["by_channel"], [
            {"channel": "unknown", "requests": 3, "bytes": 1000},
        ])
        self.assertEqual(summary["start_time"], {"p50": None, "p95": None, "samples": 0})

    def test_summary_exposes_channel_traffic_and_start_time(self):
        conn = self._conn()
        conn.execute(
            "INSERT INTO videos (id, title, channel_name) VALUES (%s, %s, %s)",
            ("telegram:7:1", "Scene title", "D - PREMIUM"),
        )
        conn.commit()
        record_usage_event(KIND_PLAYBACK, "telegram:7:1", 200, bytes_sent=500, start_ms=100)
        record_usage_event(KIND_PLAYBACK, "telegram:7:1", 200, bytes_sent=500, start_ms=300)
        record_usage_event(KIND_PLAYBACK, "telegram:7:1", 404, start_ms=9999)
        record_usage_event(KIND_PREWARM, "telegram:7:1", 202, start_ms=9999)

        summary = usage_summary(self._conn(), days=7)

        self.assertEqual(summary["by_channel"], [
            {"channel": "D - PREMIUM", "requests": 3, "bytes": 1000},
        ])
        self.assertEqual(summary["start_time"]["p50"], 200)
        self.assertEqual(summary["start_time"]["p95"], 290)
        self.assertEqual(summary["start_time"]["samples"], 2)
        self.assertEqual(summary["by_video"][0]["title"], "Scene title")

    def _conn(self):
        conn = usage_stats.db.connect(self.db_url)
        self.addCleanup(conn.close)
        return conn

    def _rows(self):
        return self._conn().execute(
            "SELECT kind, client_ip, status, bytes_sent, video_id FROM resolver_usage_events ORDER BY id"
        ).fetchall()


class ClientIdentityTests(unittest.TestCase):
    def test_usernames_require_an_unambiguous_session_or_device(self):
        import hashlib

        session_id = "session-1"
        session_key = "session:" + hashlib.sha256(session_id.encode()).hexdigest()
        rows = [
            {"device_id": session_key},
            {"device_id": "shared-device"},
            {"device_id": "unmatched"},
        ]
        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = [
            (session_id, "default-device", "alice"),
            ("session-2", "shared-device", "alice"),
            ("session-3", "shared-device", "bob"),
        ]
        usage_stats._add_client_usernames(conn, rows)
        self.assertEqual(rows[0]["username"], "alice")
        self.assertNotIn("username", rows[1])
        self.assertNotIn("username", rows[2])


class StreamUsageTests(unittest.TestCase):
    """The response wrapper counts the bytes a streaming body actually serves."""

    @staticmethod
    def _request(headers=None, host="192.168.1.50"):
        return SimpleNamespace(
            headers=headers or {},
            client=SimpleNamespace(host=host),
        )

    def test_a_request_without_a_headers_scope_still_records(self):
        from starlette.requests import Request

        request = Request({"type": "http", "method": "GET"})
        response = SimpleNamespace(status_code=200, body=b"body", body_iterator=None)

        with mock.patch.object(usage_stats, "record_usage_event") as record:
            record_stream_usage(request, response, kind=KIND_PLAYBACK,
                                video_id="telegram:1:2", status=200)

        record.assert_called_once_with(
            KIND_PLAYBACK, "telegram:1:2", 200,
            client_ip=None, user_agent=None, bytes_sent=4, detail=None, device_id=None,
            start_ms=None,
        )

    def test_xff_wins_over_direct_peer_and_ua_is_kept(self):
        request = self._request(
            {"x-forwarded-for": "192.168.2.105, 10.0.0.1", "user-agent": "AndroidTV/0.1.116"},
            host="172.29.0.4",
        )
        ip, user_agent = client_from_request(request)
        self.assertEqual(ip, "192.168.2.105")
        self.assertEqual(user_agent, "AndroidTV/0.1.116")

    def test_plain_response_is_recorded_with_its_body_length(self):
        response = SimpleNamespace(status_code=404, body=b"nope", body_iterator=None)
        with mock.patch.object(usage_stats, "record_usage_event") as record:
            record_stream_usage(self._request(), response, kind=KIND_PLAYBACK, video_id="telegram:1:2")
        record.assert_called_once_with(KIND_PLAYBACK, "telegram:1:2", 404,
                                      client_ip="192.168.1.50", user_agent=None,
                                      bytes_sent=4, detail=None, device_id=None, start_ms=None)

    def test_streaming_response_counts_yielded_bytes(self):
        async def body():
            yield b"abc"
            yield b"de"
        response = SimpleNamespace(status_code=206, body_iterator=body())

        with mock.patch.object(usage_stats, "record_usage_event") as record:
            record_stream_usage(self._request(), response, kind=KIND_PLAYBACK,
                                video_id="telegram:1:2", detail="alt_1")
            async def consume():
                served = bytearray()
                async for chunk in response.body_iterator:
                    served += chunk
                return bytes(served)
            drained = asyncio.run(consume())

        self.assertEqual(drained, b"abcde")
        # A streamed response is annotated with its event-time load record before the
        # body runs, so the caller's detail is asserted as a prefix rather than verbatim.
        record.assert_called_once()
        args, kwargs = record.call_args
        self.assertEqual((KIND_PLAYBACK, "telegram:1:2", 206), args)
        self.assertEqual("192.168.1.50", kwargs["client_ip"])
        self.assertIsNone(kwargs["user_agent"])
        self.assertEqual(5, kwargs["bytes_sent"])
        self.assertTrue(kwargs["detail"].startswith("alt_1"), kwargs["detail"])
        self.assertIsNone(kwargs["device_id"])
        self.assertIsNone(kwargs["start_ms"])

    def test_streaming_start_time_is_measured_at_the_first_chunk(self):
        async def body():
            yield b"abc"
            yield b"de"
        response = SimpleNamespace(status_code=206, body_iterator=body())
        request = self._request()
        request.state = SimpleNamespace(usage_start=__import__("time").monotonic() - 0.25)

        with mock.patch.object(usage_stats, "record_usage_event") as record:
            record_stream_usage(request, response, kind=KIND_PLAYBACK, video_id="telegram:1:2")
            async def consume():
                async for _chunk in response.body_iterator:
                    pass
            asyncio.run(consume())

        start_ms = record.call_args.kwargs["start_ms"]
        self.assertIsNotNone(start_ms)
        self.assertGreaterEqual(start_ms, 150)
        self.assertLess(start_ms, 5000)

    def test_client_disconnect_still_records_the_bytes_served(self):
        async def body():
            yield b"abc"
            yield b"de"
            raise asyncio.CancelledError()
        response = SimpleNamespace(status_code=206, body_iterator=body())

        with mock.patch.object(usage_stats, "record_usage_event") as record:
            record_stream_usage(self._request(), response, kind=KIND_SCAN, video_id="telegram:1:2")
            async def consume():
                try:
                    async for _chunk in response.body_iterator:
                        pass
                except asyncio.CancelledError:
                    pass
            asyncio.run(consume())

        record.assert_called_once()
        self.assertEqual(record.call_args.kwargs["bytes_sent"], 5)


if __name__ == "__main__":
    unittest.main()
