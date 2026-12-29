"""Narrow SEEK68 checks: period log format and delta aggregation only.

Not part of the default full suite run unless explicitly selected.
Does not start the background logger task.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

os.environ.setdefault(
    "CONFIG_PATH",
    os.path.join(os.path.dirname(__file__), "fixtures", "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver import transfer_metrics as transfer_metrics_module
from resolver.transfer_metrics import (
    format_period_log_line,
    get_transfer_metrics,
    transfer_log_interval_seconds,
)

FIRST_WINDOW_S = 2.5
SECOND_WINDOW_S = 7.0


class _ClockAt:
    """``time`` stand-in for one call: the monotonic clock reads exactly ``now``.

    The metrics singleton stamps ``_started_monotonic`` at import, so the real
    gap from import to the first tick is tens of microseconds on a warm cache
    and ``round(..., 3)`` reports it as ``0.0`` — the contract in
    ``resolver/transfer_metrics.py`` ("Periodic log semantics") says that value
    is only reachable inside a unit test. Waiting for it with a sleep would
    make the assertion depend on host speed, so the test names the instant
    instead. Wall-clock ``time()`` still delegates: ``logged_at`` stays real.
    """

    def __init__(self, now: float) -> None:
        self._now = now

    def monotonic(self) -> float:
        return self._now

    def time(self) -> float:
        return time.time()


class PeriodLogFormatTest(unittest.TestCase):
    def setUp(self) -> None:
        self.m = get_transfer_metrics()
        self.m.reset()

    def tearDown(self) -> None:
        self.m.reset()

    def _tick(self, seconds_after_start: float):
        return mock.patch.object(
            transfer_metrics_module, "time",
            _ClockAt(self.m._started_monotonic + seconds_after_start),
        )

    def test_first_record_delta_equals_cumulative(self) -> None:
        """SEEK75 R3: first delta = cumulative (no pre-first-tick traffic loss).

        Summing delta per run_id must yield the correct total — the first
        window spans process start → first tick, so its delta IS the
        cumulative at that point (no previous baseline to subtract).
        """
        self.m.add_provider_payload(100, "playback")
        with self._tick(FIRST_WINDOW_S):
            rec = self.m.period_log_record()
        self.assertEqual(rec["seq"], 1)
        self.assertGreater(rec["window_s"], 0.0)  # = uptime_s, not 0
        self.assertEqual(rec["window_s"], FIRST_WINDOW_S)  # R3 span, not a floor
        self.assertEqual(rec["uptime_s"], FIRST_WINDOW_S)
        self.assertEqual(rec["delta"]["provider_payload_bytes"], 100)  # = cumulative
        self.assertEqual(rec["cumulative"]["provider_payload_bytes"], 100)
        self.assertIn("logged_at", rec)  # R3: UTC wall-clock timestamp
        self.assertIn("run_id", rec)

    def test_second_record_delta_matches_growth(self) -> None:
        self.m.add_provider_payload(100, "playback")
        with self._tick(FIRST_WINDOW_S):
            self.m.period_log_record()
        self.m.add_provider_payload(40, "playback")
        self.m.add_client_bytes(10, "playback")
        with self._tick(FIRST_WINDOW_S + SECOND_WINDOW_S):
            rec = self.m.period_log_record()
        self.assertEqual(rec["seq"], 2)
        self.assertGreater(rec["window_s"], 0.0)
        self.assertEqual(rec["window_s"], SECOND_WINDOW_S)
        self.assertEqual(rec["delta"]["provider_payload_bytes"], 40)
        self.assertEqual(rec["delta"]["client_bytes"], 10)
        self.assertEqual(rec["cumulative"]["provider_payload_bytes"], 140)

    def test_line_is_single_line_json_without_ids(self) -> None:
        self.m.add_client_bytes(7, "background")
        line = format_period_log_line(self.m.period_log_record())
        self.assertNotIn("\n", line)
        payload = json.loads(line)
        self.assertIn("cumulative", payload)
        self.assertIn("delta", payload)
        flat = line.lower()
        for banned in ("http://", "https://", "token", "user_id", "video_id", "channel"):
            self.assertNotIn(banned, flat)
        self.assertLess(len(line), 4096)

    def test_interval_clamped_to_five_to_fifteen_minutes(self) -> None:
        os.environ["TRANSFER_METRICS_LOG_INTERVAL_SECONDS"] = "10"
        try:
            self.assertEqual(transfer_log_interval_seconds(), 300.0)
        finally:
            del os.environ["TRANSFER_METRICS_LOG_INTERVAL_SECONDS"]
        os.environ["TRANSFER_METRICS_LOG_INTERVAL_SECONDS"] = "99999"
        try:
            self.assertEqual(transfer_log_interval_seconds(), 900.0)
        finally:
            del os.environ["TRANSFER_METRICS_LOG_INTERVAL_SECONDS"]


class Seek79B4RollbackTest(unittest.TestCase):
    """SEEK79 B4: logger error rollback must preserve per-window idle fields."""

    def setUp(self) -> None:
        self.m = get_transfer_metrics()
        self.m.reset()

    def tearDown(self) -> None:
        self.m.reset()

    def test_b4_rollback_restores_idle_fields(self) -> None:
        """B4: simulated logger failure must not lose idle window data.

        Mimics the save/restore pattern in _periodic_log_loop: save baseline,
        call period_log_record() (which resets idle fields), then roll back
        on simulated logger.info() failure. Idle fields must survive.
        """
        # Setup: active stream with idle time and idle bytes.
        self.m.note_playback_stream_open()
        self.m._last_playback_yield_at = time.monotonic() - 20.0
        self.m.add_provider_payload(4096, "playback")

        # Simulate the logger's save-before-record pattern.
        with self.m._lock:
            saved_seq = self.m._log_seq
            saved_at = self.m._last_logged_at
            saved_totals = self.m._last_logged_totals
            saved_idle_max = self.m._consumer_idle_s_max
            saved_idle_bytes = self.m._provider_bytes_while_idle

        # period_log_record() resets idle fields (commits new baseline).
        record = self.m.period_log_record()
        self.assertGreater(record["idle"]["consumer_idle_s_max"], 0)

        # Verify idle fields were reset by the record.
        with self.m._lock:
            self.assertEqual(self.m._consumer_idle_s_max, 0.0)
            self.assertEqual(self.m._provider_bytes_while_idle, 0)

        # Simulate logger.info() failure → rollback.
        with self.m._lock:
            self.m._log_seq = saved_seq
            self.m._last_logged_at = saved_at
            self.m._last_logged_totals = saved_totals
            self.m._consumer_idle_s_max = saved_idle_max
            self.m._provider_bytes_while_idle = saved_idle_bytes

        # B4: idle fields must be restored (not lost).
        with self.m._lock:
            self.assertEqual(
                self.m._provider_bytes_while_idle, 4096,
                "B4: provider_bytes_while_idle must survive rollback",
            )

        # Next record should include the restored idle data.
        rec2 = self.m.period_log_record()
        self.assertEqual(
            rec2["idle"]["provider_bytes_while_idle"], 4096,
            "B4: next record must include restored idle bytes",
        )
        self.m.note_playback_stream_close()


if __name__ == "__main__":
    unittest.main()
