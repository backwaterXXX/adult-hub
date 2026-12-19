"""Narrow SEEK68 checks: period log format and delta aggregation only.

Not part of the default full suite run unless explicitly selected.
Does not start the background logger task.
"""

from __future__ import annotations

import json
import os
import time
import unittest

os.environ.setdefault(
    "CONFIG_PATH",
    os.path.join(os.path.dirname(__file__), "fixtures", "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.transfer_metrics import (
    format_period_log_line,
    get_transfer_metrics,
    transfer_log_interval_seconds,
)


class PeriodLogFormatTest(unittest.TestCase):
    def setUp(self) -> None:
        self.m = get_transfer_metrics()
        self.m.reset()

    def tearDown(self) -> None:
        self.m.reset()

    def test_first_record_delta_equals_cumulative(self) -> None:
        """SEEK75 R3: first delta = cumulative (no pre-first-tick traffic loss).

        Summing delta per run_id must yield the correct total — the first
        window spans process start → first tick, so its delta IS the
        cumulative at that point (no previous baseline to subtract).
        """
        self.m.add_provider_payload(100, "playback")
        rec = self.m.period_log_record()
        self.assertEqual(rec["seq"], 1)
        self.assertGreater(rec["window_s"], 0.0)  # = uptime_s, not 0
        self.assertEqual(rec["delta"]["provider_payload_bytes"], 100)  # = cumulative
        self.assertEqual(rec["cumulative"]["provider_payload_bytes"], 100)
        self.assertIn("logged_at", rec)  # R3: UTC wall-clock timestamp
        self.assertIn("run_id", rec)

    def test_second_record_delta_matches_growth(self) -> None:
        self.m.add_provider_payload(100, "playback")
        self.m.period_log_record()
        # Ensure a measurable monotonic clock gap between the two records;
        # without this the two calls can land on the same clock tick and
        # window_s would be 0.0 (pre-existing flaky failure on fast machines).
        time.sleep(0.001)
        self.m.add_provider_payload(40, "playback")
        self.m.add_client_bytes(10, "playback")
        rec = self.m.period_log_record()
        self.assertEqual(rec["seq"], 2)
        self.assertGreater(rec["window_s"], 0.0)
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


if __name__ == "__main__":
    unittest.main()
