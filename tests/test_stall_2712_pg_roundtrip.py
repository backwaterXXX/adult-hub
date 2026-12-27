"""Real PostgreSQL write -> read round trip for the stall-2712 event-time attribution.

Closes the one gap `raport-stall-2712.md` left open: the write path
(`usage_stats._event_load_detail` -> `resolver_usage_events.detail`) was only ever
exercised against an in-memory fake connection, so its behaviour on a real
PostgreSQL column -- truncation, timestamps, error reasons, privacy -- was
unproven.  This module drives the production write path (`record_usage_event`) and
the production read path (`read_playback_sessions`) against an isolated, ephemeral
PostgreSQL and FICTIONAL data only (RFC 5737 documentation IPs, fake UA/video ids).

All numbers here are SYNTHETIC fixtures: they prove the code path, not any viewer.
"""

from __future__ import annotations

import os
import re
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from common import adaptive_throttle
from resolver import playback_session_diagnostics as diag
from resolver import usage_stats

FICTIONAL_VIDEO = "telegram:-1002003004005:7777:fictional-only"
FICTIONAL_SESSION = "sess-pg-roundtrip-a"
OTHER_SESSION = "sess-pg-roundtrip-b"
FICTIONAL_DEVICE = "device-fake-1"
FICTIONAL_IP = "203.0.113.77"  # RFC 5737 documentation range
FICTIONAL_UA = "AdultHubFakeClient/9.9.9 fictional-203.0.113.77"
TOKEN_RE = re.compile(r" srv1:lvl=[-0-9null.]+,cpu=[-0-9null.]+,mem=[-0-9null.]+,t=[0-9T:.Z+-]+$")
FULL_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")

IDLE_LOAD = {"level": 0, "cpu_utilization": 0.07, "memory_utilization": 0.21}
BUSY_LOAD = {"level": 3, "cpu_utilization": 0.97, "memory_utilization": 0.93}
BLIND_LOAD = {"level": None, "cpu_utilization": None, "memory_utilization": None}


class _StubGovernor:
    """Stand-in for the adaptive governor whose load can change between write and read."""

    def __init__(self, snapshot):
        self._snapshot = dict(snapshot)
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        return dict(self._snapshot)

    def set(self, snapshot):
        self._snapshot = dict(snapshot)


class StallPgRoundTripTests(pg_helper.PgTestCase):
    """Write through the production insert path, classify through the production read path."""

    def _write_event(self, governor, *, status=206, detail=None, session=FICTIONAL_SESSION,
                     kind=usage_stats.KIND_PLAYBACK, start_ms=180, ts_backdate_s=0):
        with patch.object(adaptive_throttle, "get_default_governor", lambda: governor):
            before = datetime.now(timezone.utc)
            usage_stats.record_usage_event(
                kind, FICTIONAL_VIDEO, status, client_ip=FICTIONAL_IP, user_agent=FICTIONAL_UA,
                bytes_sent=1_048_576, detail=detail, device_id=FICTIONAL_DEVICE,
                start_ms=start_ms, playback_session_id=session,
            )
        if ts_backdate_s:
            self.conn.execute(
                "UPDATE resolver_usage_events SET ts = NOW() - (%s || ' seconds')::interval "
                "WHERE playback_session_id = %s",
                (str(int(ts_backdate_s)), session),
            )
            self.conn.commit()
        return before

    def _stored_details(self, session=FICTIONAL_SESSION):
        rows = self.conn.execute(
            "SELECT status, detail, length(coalesce(detail, '')) FROM resolver_usage_events "
            "WHERE playback_session_id = %s ORDER BY id",
            (session,),
        ).fetchall()
        return [{"status": r[0], "detail": r[1], "length": r[2]} for r in rows]

    def _read(self, live_snapshot, **kwargs):
        with patch.object(diag, "_current_server_snapshot", return_value=live_snapshot):
            return diag.read_playback_sessions(self.conn, limit=25, offset=0, **kwargs)

    def _session(self, *, session_id=FICTIONAL_SESSION, rebuffer_count=3, rebuffer_duration_ms=9_000,
                 duration_ms=600_000, first_frame_ms=420, error_category=None):
        usage_stats.record_playback_quality_event(
            self.conn,
            session_id=session_id,
            device_id=FICTIONAL_DEVICE,
            client_ip=FICTIONAL_IP,
            user_agent=FICTIONAL_UA,
            started=True,
            first_frame_ms=first_frame_ms,
            rebuffer_count=rebuffer_count,
            rebuffer_duration_ms=rebuffer_duration_ms,
            seek_resume_count=1,
            seek_resume_avg_ms=900,
            seek_instant_count=0,
            dropped_frames=0,
            retry_count=0,
            video_id=FICTIONAL_VIDEO,
            client_platform="desktop",
            playback_duration_ms=duration_ms,
            post_cancel_bytes=None,
            error_category=error_category,
            buffer_profile="standard",
            bitrate_bps=4_000_000,
        )
        self.conn.commit()

    # --- the claim the offline test could not make: the token really lands in PG ---

    def test_event_load_token_round_trips_through_postgres(self):
        self._write_event(_StubGovernor(IDLE_LOAD))
        stored = self._stored_details()
        self.assertEqual(len(stored), 1)
        detail = stored[0]["detail"] or ""
        self.assertIn(diag._EVENT_LOAD_MARKER, detail)
        self.assertLessEqual(stored[0]["length"], 240)
        parsed = diag.parse_event_load(detail)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["level"], 0)
        self.assertAlmostEqual(parsed["cpu_utilization"], 0.07, places=3)
        self.assertTrue(FULL_TS_RE.match(str(parsed.get("recorded_at", ""))),
                        f"timestamp lost in storage: {parsed!r}")

    def test_idle_event_is_not_reclassified_when_the_server_is_busy_at_read_time(self):
        self._write_event(_StubGovernor(IDLE_LOAD))
        self._session()
        busy = self._read({"level": 3, "cpu_utilization": 0.99, "memory_utilization": 0.98,
                           "stream_advice": {}})
        idle = self._read({"level": 0, "cpu_utilization": 0.02, "memory_utilization": 0.05,
                           "stream_advice": {}})
        self.assertEqual(busy["sessions"][0]["root_cause"], idle["sessions"][0]["root_cause"])
        self.assertNotEqual(busy["sessions"][0]["root_cause"], "server_overload")
        load = busy["sessions"][0]["server_load_at_event"]
        self.assertEqual(load["level"], 0)
        self.assertAlmostEqual(load["cpu_utilization"], 0.07, places=3)

    def test_event_time_overload_survives_an_idle_read(self):
        self._write_event(_StubGovernor(BUSY_LOAD), start_ms=4_200)
        self._session()
        for live in ({"level": 0, "cpu_utilization": 0.01, "memory_utilization": 0.02},
                     {"level": 2, "cpu_utilization": 0.9, "memory_utilization": 0.9}):
            payload = self._read(live)
            session = payload["sessions"][0]
            self.assertEqual(session["root_cause"], "server_overload")
            self.assertEqual(session["server_load_at_event"]["level"], 3)

    def test_recorded_timestamp_is_event_time_and_not_read_time(self):
        written_at = self._write_event(_StubGovernor(BUSY_LOAD), start_ms=5_000)
        self._session()
        session = self._read({"level": 0, "cpu_utilization": 0.01, "memory_utilization": 0.01})["sessions"][0]
        recorded = session["server_load_at_event"]["recorded_at"]
        parsed = datetime.fromisoformat(recorded.replace("Z", "+00:00"))
        skew = abs((parsed - written_at).total_seconds())
        self.assertLess(skew, 120.0, f"event stamp drifted to read time: {recorded} vs {written_at}")

    # --- absence of evidence, older records, other sessions ---

    def test_governor_without_scalars_records_nothing_and_stays_unknown(self):
        self._write_event(_StubGovernor(BLIND_LOAD))
        stored = self._stored_details()
        self.assertNotIn(diag._EVENT_LOAD_MARKER, stored[0]["detail"] or "")
        self._session(first_frame_ms=None)
        session = self._read({"level": 3, "cpu_utilization": 0.99, "memory_utilization": 0.99})["sessions"][0]
        self.assertIsNone(session["server_load_at_event"])
        self.assertNotEqual(session["root_cause"], "server_overload")

    def test_older_rows_without_a_token_are_not_invented_as_overload(self):
        # Legacy write path (pre-fix rows): plain detail, no token, plain success.
        self.conn.execute(
            "INSERT INTO resolver_usage_events (kind, video_id, client_ip, user_agent, status, "
            "bytes_sent, detail, device_id, start_ms, playback_session_id) "
            "VALUES (%s, %s, %s, %s, 206, 1048576, %s, %s, 240, %s)",
            (usage_stats.KIND_PLAYBACK, FICTIONAL_VIDEO, FICTIONAL_IP, FICTIONAL_UA,
             "range_repeat:2", FICTIONAL_DEVICE, FICTIONAL_SESSION),
        )
        self.conn.commit()
        self._session()
        session = self._read({"level": 3, "cpu_utilization": 0.97, "memory_utilization": 0.95})["sessions"][0]
        self.assertIsNone(session["server_load_at_event"])
        self.assertNotEqual(session["root_cause"], "server_overload")

    def test_legacy_hard_statuses_are_still_attributed(self):
        self.conn.execute(
            "INSERT INTO resolver_usage_events (kind, video_id, client_ip, user_agent, status, "
            "bytes_sent, detail, device_id, start_ms, playback_session_id) "
            "VALUES (%s, %s, %s, %s, 425, 0, %s, %s, 0, %s)",
            (usage_stats.KIND_PLAYBACK, FICTIONAL_VIDEO, FICTIONAL_IP, FICTIONAL_UA,
             "deferred_playback_active", FICTIONAL_DEVICE, FICTIONAL_SESSION),
        )
        self.conn.commit()
        self._session(first_frame_ms=None)
        session = self._read({"level": 0, "cpu_utilization": 0.01, "memory_utilization": 0.01})["sessions"][0]
        self.assertEqual(session["root_cause"], "server_overload")
        self.assertIn(425, session["server_statuses"])

    def test_one_sessions_load_token_does_not_leak_into_another_session(self):
        # Session A is idle at event time, session B is saturated; both on one device.
        self._write_event(_StubGovernor(IDLE_LOAD), session=FICTIONAL_SESSION)
        self._write_event(_StubGovernor(BUSY_LOAD), session=OTHER_SESSION, start_ms=9_000)
        self._session(session_id=FICTIONAL_SESSION)
        # Backdate B far enough that a window-based correlation would swallow it, then
        # read A: the classifier must keep A anchored on A's own event-time evidence.
        self.conn.execute(
            "UPDATE resolver_usage_events SET ts = NOW() - interval '6 hours' "
            "WHERE playback_session_id = %s",
            (OTHER_SESSION,),
        )
        self.conn.commit()
        session_a = self._read({"level": 3, "cpu_utilization": 0.99, "memory_utilization": 0.99})["sessions"]
        session_a = next(s for s in session_a if s["session_id"] == FICTIONAL_SESSION)
        self.assertEqual(session_a["server_load_at_event"]["level"], 0)
        self.assertNotEqual(session_a["root_cause"], "server_overload")

    # --- limits, error reasons, privacy ---

    def test_long_existing_detail_does_not_eat_the_token(self):
        long_reason = "stream stalled while re-resolving candidate: " + "retry-window " * 30
        self._write_event(_StubGovernor(IDLE_LOAD), detail=long_reason)
        stored = self._stored_details()[0]
        self.assertLessEqual(stored["length"], 240)
        parsed = diag.parse_event_load(stored["detail"])
        self.assertIsNotNone(parsed, "token truncated away by the detail cap")
        self.assertTrue(FULL_TS_RE.match(str(parsed.get("recorded_at", ""))),
                        f"token kept but timestamp clipped: {stored['detail'][-40:]!r}")
        self.assertEqual(parsed["level"], 0)

    def test_error_rows_keep_their_reason_verbatim(self):
        for status, reason in ((425, "deferred_playback_active"),
                               (502, "upstream_failed"),
                               (499, "client_cancelled")):
            self._write_event(_StubGovernor(BUSY_LOAD), status=status, detail=reason)
        stored = self._stored_details()
        self.assertEqual([r["detail"] for r in stored],
                         ["deferred_playback_active", "upstream_failed", "client_cancelled"])
        # The panel aggregates error reasons straight off this column (usage_stats
        # `errors` query): a mutated reason would fragment the histogram.
        rows = self.conn.execute(
            "SELECT status, COALESCE(NULLIF(detail, ''), 'unknown') AS reason, count(*) "
            "FROM resolver_usage_events WHERE status >= 400 GROUP BY 1, 2 ORDER BY 1"
        ).fetchall()
        self.assertEqual({r[0]: r[1] for r in rows},
                         {425: "deferred_playback_active", 499: "client_cancelled",
                          502: "upstream_failed"})
        for row in rows:
            self.assertNotIn(diag._EVENT_LOAD_MARKER, row[1])

    def test_truncated_token_from_the_old_writer_keeps_load_but_not_a_fake_date(self):
        # Exactly what the pre-fix writer stored: the 240-char column cap sliced the
        # timestamp off.  The load scalars stay usable, the bogus date must not.
        clipped = ("x" * 226) + " srv1:lvl=2,cpu=0.9,mem=0.8,t=2026-12-"
        self.conn.execute(
            "INSERT INTO resolver_usage_events (kind, video_id, status, detail, device_id, "
            "playback_session_id) VALUES (%s, %s, 206, %s, %s, %s)",
            (usage_stats.KIND_PLAYBACK, FICTIONAL_VIDEO, clipped, FICTIONAL_DEVICE,
             FICTIONAL_SESSION),
        )
        self.conn.commit()
        parsed = diag.parse_event_load(self._stored_details()[0]["detail"])
        self.assertEqual(parsed["level"], 2)
        self.assertNotIn("recorded_at", parsed)
        self._session(first_frame_ms=None)
        session = self._read({"level": 0, "cpu_utilization": 0.01, "memory_utilization": 0.01})["sessions"][0]
        self.assertIsNone(session["server_load_at_event"].get("recorded_at"))
        self.assertEqual(session["root_cause"], "server_overload")

    def test_long_detail_keeps_its_head_and_the_whole_token(self):
        long_reason = "stream stalled while re-resolving candidate: " + "retry-window " * 30
        self._write_event(_StubGovernor(BUSY_LOAD), detail=long_reason)
        detail = self._stored_details()[0]["detail"] or ""
        self.assertTrue(detail.startswith("stream stalled while re-resolving candidate:"))
        self.assertTrue(TOKEN_RE.search(detail), f"token incomplete: {detail[-40:]!r}")
        self.assertEqual(diag.parse_event_load(detail)["level"], 3)

    def test_failure_path_does_not_pay_for_a_snapshot(self):
        governor = _StubGovernor(BUSY_LOAD)
        self._write_event(governor, status=503, detail="governor_rejected")
        self._write_event(governor, status=206)
        self.assertEqual(governor.calls, 1, "snapshot() must be taken for successes only")

    def test_token_carries_no_client_identity(self):
        self._write_event(_StubGovernor(BUSY_LOAD), detail="cold_start")
        detail = self._stored_details()[0]["detail"] or ""
        token = detail[detail.rfind(diag._EVENT_LOAD_MARKER):]
        self.assertTrue(TOKEN_RE.match(token), f"unexpected token shape: {token!r}")
        for secret in (FICTIONAL_IP, FICTIONAL_UA, FICTIONAL_VIDEO, FICTIONAL_DEVICE):
            self.assertNotIn(secret, token)
        self.assertLessEqual(len(token), 96)

    def test_panel_summary_totals_follow_the_round_tripped_rows(self):
        self._write_event(_StubGovernor(IDLE_LOAD))
        self._session(rebuffer_count=3, rebuffer_duration_ms=9_000, duration_ms=600_000)
        summary = self._read({"level": 3, "cpu_utilization": 0.99, "memory_utilization": 0.99})["summary"]
        self.assertEqual(summary["sessions"], 1)
        self.assertEqual(summary["rebuffer_count"], 3)
        self.assertEqual(summary["rebuffer_duration_ms"], 9_000)
        # stalls per hour must use the watched-time denominator the client reported
        self.assertEqual(summary["stalls_per_hour"], 18.0)


if __name__ == "__main__":
    unittest.main()
