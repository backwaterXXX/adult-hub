"""Offline (no DB, no network) regression for the stall-2712 read-time coupling.

Prio-2712 follow-up: a historical session's root cause must be anchored on state
captured *during the session*, never on whatever the resolver is doing when the
Admin V2 panel reads it.  These tests are SYNTHETIC (fakes) -- they exercise the
pure classifier and read_playback_sessions against an in-memory conn and a
controlled live snapshot; they prove no behavior on production or real Telegram.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from resolver import playback_session_diagnostics as diag


# --- fakes -------------------------------------------------------------------

def _quality_row(*, session_id="sess-1", device_id="dev-1", user_agent="AdultHub-Desktop/0.2",
                 started=True, first_frame_ms=380, rebuffer_count=0, rebuffer_duration_ms=0,
                 video_id="telegram:-1001:9:d", platform="desktop", duration_ms=1_800_000,
                 error_category="none", epoch=1_700_000_000.0):
    # 22 columns matching the SELECT in read_playback_sessions (indices 0..21).
    return [
        "2024-11-14T22:13:20Z", epoch, session_id, device_id, user_agent,
        started, first_frame_ms, rebuffer_count, rebuffer_duration_ms,
        0, None, 0, 0, 0,
        video_id, platform, duration_ms, 0, error_category, "standard", 4_000_000, "Sample",
    ]


def _usage_row(*, status=206, start_ms=180, session_id="sess-1", device_id="dev-1",
               video_id="telegram:-1001:9:d", detail=None, epoch=1_700_000_000.0):
    # 9 columns matching the usage SELECT (indices 0..8).
    return [epoch, "playback", video_id, status, 524288, start_ms, device_id, session_id, detail]


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Answers the two queries read_playback_sessions issues, by SQL keyword."""

    def __init__(self, quality_rows, usage_rows):
        self._quality = quality_rows
        self._usage = usage_rows

    def execute(self, sql, *args, **kwargs):
        if "resolver_playback_quality_events" in sql:
            return _FakeResult(self._quality)
        if "resolver_usage_events" in sql:
            return _FakeResult(self._usage)
        raise AssertionError("unexpected query")


def _sessions_with_live_snapshot(quality, usage, live):
    """Classify once while the live governor snapshot reports ``live``."""
    with patch.object(diag, "_current_server_snapshot", return_value=live):
        payload = diag.read_playback_sessions(_FakeConn(quality, usage), limit=25, offset=0)
    return payload["sessions"][0]


# --- token round trip --------------------------------------------------------

class LoadTokenTests(unittest.TestCase):
    def test_roundtrip_carries_time_and_only_load_scalars(self):
        tok = diag.build_event_load_token(
            {"level": 2, "cpu_utilization": 0.91, "memory_utilization": 0.66,
             "client_ip": "10.0.0.5", "user_agent": "secret"},
            when="2026-12-27T08:00:00Z",
        )
        parsed = diag.parse_event_load("chosen_variant" + tok)
        self.assertEqual(parsed["level"], 2)
        self.assertEqual(parsed["cpu_utilization"], 0.91)
        self.assertEqual(parsed["memory_utilization"], 0.66)
        self.assertEqual(parsed["recorded_at"], "2026-12-27T08:00:00Z")
        # Privacy: no personal fields leak into the persisted event record.
        self.assertNotIn("10.0.0.5", tok)
        self.assertNotIn("secret", tok)

    def test_no_reliable_data_yields_empty_token(self):
        self.assertEqual(diag.build_event_load_token({"level": None}), "")
        self.assertEqual(diag.build_event_load_token(None), "")
        self.assertIsNone(diag.parse_event_load("deferred_playback_active"))
        self.assertIsNone(diag.parse_event_load(None))


# --- core reproduction: read-time independence -------------------------------

class ReadTimeIndependenceTests(unittest.TestCase):
    def test_idle_event_stays_not_overload_when_panel_reads_during_busy(self):
        # A viewer session that buffered while the server was actually idle at the
        # time (fast 206, event-time token says level 0).  Today's classifier must
        # not flip it to server_overload just because an admin opens the panel now.
        idle_tok = diag.build_event_load_token({"level": 0, "cpu_utilization": 0.10,
                                                "memory_utilization": 0.20})
        quality = [_quality_row(rebuffer_count=2, rebuffer_duration_ms=2200)]
        usage = [_usage_row(status=206, start_ms=200, detail="hd" + idle_tok)]
        busy_live = {"level": 3, "cpu_utilization": 0.97, "memory_utilization": 0.95,
                     "stream_advice": None}
        idle_live = {"level": 0, "cpu_utilization": 0.05, "memory_utilization": 0.05,
                     "stream_advice": None}
        busy = _sessions_with_live_snapshot(quality, usage, busy_live)
        idle = _sessions_with_live_snapshot(quality, usage, idle_live)
        # Same recorded event, different read-time server state -> same verdict.
        self.assertEqual(busy["root_cause"], idle["root_cause"])
        self.assertNotEqual(busy["root_cause"], "server_overload")
        # And the event-time load actually persisted is surfaced with a timestamp.
        self.assertEqual(busy["server_load_at_event"]["level"], 0)
        self.assertIsNotNone(busy["server_load_at_event"].get("recorded_at"))

    def test_event_time_overload_is_stable_across_reads(self):
        busy_tok = diag.build_event_load_token({"level": 2, "cpu_utilization": 0.92,
                                                 "memory_utilization": 0.70})
        quality = [_quality_row(rebuffer_count=3, error_category="server")]
        usage = [_usage_row(status=206, start_ms=1800, detail="hd" + busy_tok)]
        causes = {
            _sessions_with_live_snapshot(quality, usage, live)["root_cause"]
            for live in ({"level": 0, "cpu_utilization": 0.1, "memory_utilization": 0.1},
                         {"level": 3, "cpu_utilization": 0.9, "memory_utilization": 0.9})
        }
        self.assertEqual(causes, {"server_overload"})  # recorded overload, read-time independent


# --- backward compatibility with old events (no persisted load) --------------

class OldEventCompatibilityTests(unittest.TestCase):
    def test_stall_without_event_time_server_evidence_is_unknown(self):
        # Old usage events carry no load token and no 425/503 status; a mid-range
        # server TTFB alone must not be blamed on the server -> explicit unknown.
        quality = [_quality_row(rebuffer_count=2, rebuffer_duration_ms=1500, error_category="network")]
        usage = [_usage_row(status=206, start_ms=1400, detail=None)]  # legacy row, no token
        for live in ({"level": 0}, {"level": 3, "cpu_utilization": 0.95}):
            s = _sessions_with_live_snapshot(quality, usage, live)
            self.assertNotEqual(s["root_cause"], "server_overload")
            self.assertIsNone(s["server_load_at_event"])

    def test_legacy_425_503_status_still_attributed(self):
        # The event-time overload statuses were always persisted; that path survives.
        quality = [_quality_row(rebuffer_count=1, started=False)]
        usage = [_usage_row(status=503, start_ms=3000, detail=None)]
        s = _sessions_with_live_snapshot(quality, usage, {"level": 0, "cpu_utilization": 0.05})
        self.assertEqual(s["root_cause"], "server_overload")

    def test_classifier_still_honors_explicit_event_scope(self):
        # Direct callers pass an already event-scoped snapshot (existing suite).
        cause, _ = diag.classify_session_root_cause(
            {"started": True, "first_frame_ms": 380, "rebuffer_count": 3, "retry_count": 0,
             "dropped_frames": 0},
            [{"status": 206, "start_ms": 1800, "bytes_sent": 50000}],
            {"level": 2, "cpu_utilization": 0.92, "memory_utilization": 0.70},
        )
        self.assertEqual(cause, "server_overload")


# --- mutation control: prove the bug existed and the test catches it ---------

class MutationControlTests(unittest.TestCase):
    def test_old_coupling_would_flip_on_read_time_load(self):
        # Reproduce the ORIGINAL formula (live snapshot fed straight into saturation)
        # to show a read-time-only change flips the verdict -- the property the fix
        # removes.  This is a synthetic demonstration, not shipped behavior.
        events = [{"status": 206, "start_ms": 200, "bytes_sent": 524288}]

        def legacy_cause(live):
            statuses = [int(ev.get("status") or 0) for ev in events]
            saturated = (int(live.get("level") or 0) >= 2
                         or (live.get("cpu_utilization") or 0) >= 0.85
                         or any(s in diag._SERVER_OVERLOAD_STATUSES for s in statuses))
            return "server_overload" if saturated else "kept_with_events"

        self.assertNotEqual(legacy_cause({"level": 3, "cpu_utilization": 0.9}),
                            legacy_cause({"level": 0, "cpu_utilization": 0.1}))
        # The shipped classifier, by contrast, ignores read-time load entirely:
        busy = _sessions_with_live_snapshot([_quality_row(rebuffer_count=2)],
                                            [_usage_row(detail=None)],
                                            {"level": 3, "cpu_utilization": 0.97})
        idle = _sessions_with_live_snapshot([_quality_row(rebuffer_count=2)],
                                            [_usage_row(detail=None)],
                                            {"level": 0, "cpu_utilization": 0.05})
        self.assertEqual(busy["root_cause"], idle["root_cause"])


if __name__ == "__main__":
    unittest.main()
