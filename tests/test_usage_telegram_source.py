"""TGBRIDGE2812: the TGMON2812 source samples reaching the admin Usage panel.

Offline and deterministic — a stub connection that records statements, a fake clock,
and the measurement API called directly. Nothing here needs PostgreSQL, Telegram or
the network. The four things under test are the four the block is judged by:

* aggregation — windows fold into a since-start rollup exactly once, and the fold
  keeps sums, extrema and an exact time-to-first-data average;
* cost — the panel read adds no SQL, no I/O and no allocation that grows with traffic;
* background vs session — automation and probe traffic never share a number with a
  viewer, and the classes are never added together;
* idleness — a quiet resolver reports "not measured" (nulls, ``no_provider_read``),
  never a zero, and never an alarm, however long the silence lasted.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

import resolver.transfer_metrics as transfer_metrics
from resolver.source_quality import telegram_source_summary
from resolver.transfer_metrics import get_transfer_metrics
from resolver.usage_stats import usage_summary

CHUNK = 4096
CLASS_KEYS = {"window", "since_start"}
# Keys a periodic log line and the panel block must agree on, so an operator can
# correlate what the log said with what the panel shows.
RECORD_KEYS = {
    "reads", "state", "active_s", "first_data_reads", "first_data_ms_avg",
    "first_data_ms_max", "silence_episodes", "silence_s_max", "silence_aborted",
    "provider_bps", "provider_chunk_bps_min", "disconnects", "cancelled", "retries",
    "resumes", "retry_exhausted", "floodwait_s",
}
PANEL_KEYS = RECORD_KEYS | {"sampled", "unmeasured"}
VERDICT_WORDS = (
    "fault", "alert", "alarm", "severity", "critical", "breach", "verdict", "cause",
    "healthy", "degraded",
)


class FakeClock:
    """Stand-in for the ``time`` module inside transfer_metrics."""

    def __init__(self, start: float) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000.0


class StubResult:
    def __init__(self, text: str) -> None:
        self.text = text

    def fetchall(self) -> list:
        return []

    def fetchone(self):
        if self.text.startswith("SELECT COUNT(*), COUNT(*) FILTER (WHERE started)"):
            # resolver_playback_quality_events summary: no retained reports.
            return (0, 0, None, None, 0, 0, 0, None, 0, 0, 0)
        # start_time percentiles: no samples.
        return (None, None, 0)


class StubConn:
    """Answers every released usage query with an empty window, and counts them."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, sql, params=()):
        self.statements.append(" ".join(str(sql).split()))
        return StubResult(self.statements[-1])


def _viewer_samples(metrics, *, reads=1, first_data_s=(), chunks=(), silence=(),
                    role="playback") -> None:
    for _ in range(reads):
        metrics.note_provider_read_start(role)
    for elapsed in first_data_s:
        metrics.note_provider_first_data(role, elapsed)
    for index, (waited, size) in enumerate(chunks):
        metrics.note_provider_chunk(role, waited, size, first=index == 0)
    for gap in silence:
        metrics.note_provider_silence(role, gap)


class BridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()

    def tearDown(self) -> None:
        self.metrics.reset()

    # -- aggregation ----------------------------------------------------------

    def test_windows_fold_into_the_rollup_exactly_once(self) -> None:
        _viewer_samples(self.metrics, reads=3, chunks=[(1.0, CHUNK)])
        first = self.metrics.period_log_record()["source"]["playback"]
        self.assertEqual(first["reads"], 3)
        _viewer_samples(self.metrics, reads=2, chunks=[(1.0, CHUNK)])
        self.metrics.period_log_record()
        state = self.metrics.source_state()
        self.assertEqual(state["window"]["playback"]["reads"], 0)
        self.assertEqual(state["since_start"]["playback"]["reads"], 5)
        self.assertEqual(state["windows_closed"], 2)

    def test_the_average_stays_exact_across_windows(self) -> None:
        # One slow first byte, then nine fast ones: 190 ms, not the 550 ms a
        # mean-of-means would report.
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_first_data("playback", 1.0)
        self.metrics.period_log_record()
        for _ in range(9):
            self.metrics.note_provider_read_start("playback")
            self.metrics.note_provider_first_data("playback", 0.1)
        since_start = self.metrics.source_state()["since_start"]["playback"]
        self.assertEqual(since_start["first_data_reads"], 10)
        self.assertEqual(since_start["first_data_ms_avg"], 190)
        self.assertEqual(since_start["first_data_ms_max"], 1000)

    def test_an_unsampled_window_cannot_outrank_a_real_rate(self) -> None:
        self.metrics.note_provider_chunk("playback", 4.0, CHUNK)  # 1024 B/s
        self.metrics.period_log_record()  # nothing at all in this window
        rolled = self.metrics.source_state()["since_start"]["playback"]
        self.assertEqual(rolled["provider_chunk_bps_min"], 1024)
        self.metrics.note_provider_chunk("playback", 4.0, 512)  # 128 B/s
        self.metrics.period_log_record()
        rolled = self.metrics.source_state()["since_start"]["playback"]
        self.assertEqual(rolled["provider_chunk_bps_min"], 128)
        # Cumulative rate is bytes over the seconds actually awaited, not a mean.
        self.assertEqual(rolled["provider_bps"], round((CHUNK + 512) / 8.0))

    def test_extrema_survive_the_window_boundary(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_silence("playback", 7.5)
        self.metrics.period_log_record()
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_silence("playback", 2.0)
        since_start = self.metrics.source_state()["since_start"]["playback"]
        self.assertEqual(since_start["silence_s_max"], 7.5)
        self.assertEqual(since_start["silence_episodes"], 2)

    def test_a_failed_emission_neither_loses_nor_double_counts(self) -> None:
        _viewer_samples(self.metrics, reads=2, chunks=[(1.0, CHUNK)])
        with self.metrics._lock:
            saved_window = self.metrics._source_checkpoint_locked()
            saved_rollup = self.metrics._source_rollup_checkpoint_locked()
        self.metrics.period_log_record()
        self.assertEqual(
            self.metrics.source_state()["since_start"]["playback"]["reads"], 2)
        with self.metrics._lock:
            self.metrics._source_restore_locked(saved_window)
            self.metrics._source_rollup_restore_locked(saved_rollup)
        state = self.metrics.source_state()
        # The interval is intact: the window is back, the rollup never counted it.
        self.assertEqual(state["window"]["playback"]["reads"], 2)
        self.assertEqual(state["since_start"]["playback"]["reads"], 2)
        self.assertEqual(state["windows_closed"], 0)
        self.metrics.period_log_record()
        state = self.metrics.source_state()
        self.assertEqual(state["since_start"]["playback"]["reads"], 2)
        self.assertEqual(state["window"]["playback"]["reads"], 0)

    def test_reading_the_panel_never_closes_a_window(self) -> None:
        _viewer_samples(self.metrics, reads=1, chunks=[(1.0, CHUNK)])
        first = telegram_source_summary()["classes"]["playback"]["window"]["reads"]
        second = self.metrics.source_state()["window"]["playback"]["reads"]
        self.assertEqual((first, second), (1, 1))
        record = self.metrics.period_log_record()["source"]["playback"]
        self.assertEqual(record["reads"], 1)

    # -- cost -----------------------------------------------------------------

    def test_the_usage_read_adds_no_statement(self) -> None:
        idle = StubConn()
        empty = usage_summary(idle, days=7)
        _viewer_samples(self.metrics, reads=4, first_data_s=[0.4],
                        chunks=[(9.0, CHUNK)], silence=[9.0])
        busy = StubConn()
        loaded = usage_summary(busy, days=7)
        self.assertEqual(len(busy.statements), len(idle.statements))
        self.assertNotIn("telegram_source", json.dumps(idle.statements))
        self.assertEqual(empty["telegram_source"]["sampled"], False)
        self.assertEqual(loaded["telegram_source"]["sampled"], True)
        self.assertEqual(
            loaded["telegram_source"]["classes"]["playback"]["since_start"]["reads"], 4)

    def test_the_bridge_touches_no_database_layer_at_all(self) -> None:
        def _no_connection(*_args, **_kwargs):
            self.fail("the provider block must not reach for a connection")

        with patch("common.db.connect", new=_no_connection):
            payload = telegram_source_summary()
        self.assertTrue(payload["ok"])

    def test_the_payload_is_bounded_by_shape_not_by_traffic(self) -> None:
        for index in range(2000):
            role = ("playback", "probe", "phash", "thumbnail", "oshash")[index % 5]
            self.metrics.note_provider_read_start(role)
            self.metrics.note_provider_chunk(role, 0.2, CHUNK)
            self.metrics.note_provider_event(role, "disconnect")
        payload = telegram_source_summary()
        text = json.dumps(payload)
        self.assertLess(len(text), 6000)
        for node in payload["classes"].values():
            self.assertEqual(set(node), CLASS_KEYS)
            self.assertEqual(set(node["window"]), PANEL_KEYS)
            self.assertEqual(set(node["since_start"]), PANEL_KEYS)

    # -- background vs session ------------------------------------------------

    def test_classes_stay_split_and_are_never_added_together(self) -> None:
        self.metrics.note_provider_read_start("phash")
        self.metrics.note_provider_silence("phash", 30.0)
        self.metrics.note_provider_read_start("probe")
        self.metrics.note_provider_first_data("probe", 0.05)
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_first_data("playback", 0.4)
        payload = telegram_source_summary()["classes"]
        self.assertEqual(sorted(payload), ["background", "playback", "probe"])
        self.assertEqual(payload["playback"]["window"]["silence_episodes"], 0)
        self.assertEqual(payload["playback"]["window"]["silence_s_max"], 0.0)
        self.assertEqual(payload["background"]["window"]["silence_episodes"], 1)
        self.assertEqual(payload["probe"]["window"]["first_data_ms_avg"], 50)
        self.assertEqual(payload["playback"]["window"]["first_data_ms_avg"], 400)
        self.assertTrue(telegram_source_summary()["coverage"]["classes_summed"] is False)
        self.assertNotIn("total", telegram_source_summary())

    def test_the_role_split_matches_the_priority_layer(self) -> None:
        from common import transfer_priority

        self.assertEqual(
            set(transfer_metrics._AUTOMATION_ROLES),
            set(transfer_priority.BACKGROUND_MARKERS),
        )
        self.assertTrue(
            transfer_priority.PROBE_MARKERS.issubset({"probe"}),
            "probe must keep its own class or the mapping has drifted",
        )

    def test_an_unknown_role_stays_with_the_viewer(self) -> None:
        # Conservative default: automation may be under-counted, a viewer never hidden.
        self.metrics.note_provider_read_start("mystery-role")
        classes = telegram_source_summary()["classes"]
        self.assertEqual(classes["playback"]["window"]["reads"], 1)
        self.assertEqual(classes["background"]["window"]["reads"], 0)

    def test_bytes_counters_are_not_restated_in_the_source_block(self) -> None:
        # Provider payload lives in the role counters; the source block derives a
        # rate from it, so the same bytes must not be summable from two places.
        self.metrics.add_provider_payload(CHUNK, "playback")
        self.metrics.note_provider_chunk("playback", 2.0, CHUNK)
        snapshot = self.metrics.snapshot()
        self.assertEqual(snapshot["playback"]["provider_payload_bytes"], CHUNK)
        self.assertNotIn("provider_payload_bytes", snapshot["source"]["playback"])
        self.assertNotIn("payload_bytes", telegram_source_summary()["classes"]
                         ["playback"]["window"])

    # -- idleness -------------------------------------------------------------

    def test_a_quiet_process_reports_no_data_rather_than_zero(self) -> None:
        payload = telegram_source_summary()
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["reason"])
        self.assertFalse(payload["sampled"])
        for node in payload["classes"].values():
            for view in node.values():
                self.assertEqual(view["state"], "no_provider_read")
                self.assertFalse(view["sampled"])
                # A rate or latency nobody sampled is unknown, so it is null: a 0 here
                # would read as "the provider delivered nothing at 0 B/s", a fault.
                for key in ("provider_bps", "provider_chunk_bps_min",
                            "first_data_ms_avg", "first_data_ms_max"):
                    self.assertIsNone(view[key], f"{key} must be null, not 0")
                # Counts and totals may be 0 — that is arithmetic, not evidence, and
                # `unmeasured` names the difference for anything the panel renders.
                self.assertEqual(view["silence_episodes"], 0)
                self.assertEqual(view["unmeasured"], [
                    "provider_bps", "provider_chunk_bps_min", "first_data_ms_avg"])

    def test_hours_of_silence_are_not_a_stall_and_not_an_alarm(self) -> None:
        clock = FakeClock(time.monotonic())
        self.metrics._source_window_started = clock.now
        with patch.object(transfer_metrics, "time", clock):
            clock.now += 3600.0
            payload = telegram_source_summary()
            self.assertEqual(payload["window_age_s"], 3600.0)
            playback = payload["classes"]["playback"]["window"]
            self.assertEqual(playback["silence_episodes"], 0)
            self.assertEqual(playback["reads"], 0)
            self.assertEqual(playback["state"], "no_provider_read")
        flattened = json.dumps(payload).casefold()
        for word in VERDICT_WORDS:
            self.assertNotIn(word, flattened, f"{word} would be a verdict, not a sample")

    def test_a_cancelled_read_is_not_reported_as_a_disconnect(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_cancelled("playback", 12.0)
        window = telegram_source_summary()["classes"]["playback"]["window"]
        self.assertEqual(window["cancelled"], 1)
        self.assertEqual(window["disconnects"], 0)
        self.assertEqual(window["silence_episodes"], 0)

    def test_a_disabled_periodic_log_says_so_instead_of_looking_stale(self) -> None:
        with patch.dict(os.environ, {"TRANSFER_METRICS_LOG_ENABLED": "false"}):
            payload = telegram_source_summary()
        self.assertFalse(payload["periodic_log"]["enabled"])
        self.assertEqual(payload["window_basis"], "since_process_start")
        self.metrics.note_provider_read_start("playback")
        self.metrics.period_log_record()
        self.assertEqual(
            telegram_source_summary()["window_basis"], "since_last_record")

    def test_unreadable_metrics_still_answer_the_panel(self) -> None:
        def _broken():
            raise RuntimeError("metrics gone")

        with patch("resolver.source_quality.get_transfer_metrics", new=_broken):
            payload = telegram_source_summary()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "metrics_unreadable")
        self.assertEqual(payload["classes"], {})
        self.assertFalse(payload["sampled"])

    # -- contract -------------------------------------------------------------

    def test_the_panel_block_and_the_log_line_share_one_vocabulary(self) -> None:
        _viewer_samples(self.metrics, reads=1, first_data_s=[0.3],
                        chunks=[(8.0, CHUNK)])
        logged = self.metrics.period_log_record()["source"]["playback"]
        reported = telegram_source_summary()["classes"]["playback"]["window"]
        self.assertEqual(set(logged) - {"sampled", "unmeasured"}, RECORD_KEYS)
        for key in RECORD_KEYS:
            self.assertIn(key, reported)

    def test_the_block_is_json_safe_and_carries_no_identifier(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_event("playback", "retry", flood_wait_s=30)
        payload = telegram_source_summary()
        text = json.dumps(payload)
        self.assertIn("30", text)
        for key in ("client_ip", "user_agent", "video_id", "device_id",
                    "session_id", "username", "url"):
            self.assertNotIn(key, text)
        tokens = re.findall(r"[0-9a-f]{12,}", text)
        self.assertEqual(tokens, [payload["run_id"]])
        self.assertLessEqual(len(payload["run_id"]), 12)

    def test_the_block_keeps_its_own_scope_and_not_the_requests(self) -> None:
        conn = StubConn()
        payload = usage_summary(conn, days=365)
        source = payload["telegram_source"]
        self.assertEqual(payload["days"], 365)
        self.assertEqual(source["scope"], "process_local")
        self.assertFalse(source["coverage"]["spans_requested_range"])
        self.assertEqual(source["coverage"]["per_session_transfer"], "not_collected")
        self.assertNotIn("days", source)

    def test_the_summary_wiring_and_the_rollback_are_in_place(self) -> None:
        summary_source = inspect.getsource(usage_summary)
        self.assertIn("telegram_source_summary()", summary_source)
        loop = inspect.getsource(transfer_metrics._periodic_log_loop)
        self.assertIn("_source_rollup_checkpoint_locked()", loop)
        self.assertIn("_source_rollup_restore_locked(", loop)
        record = inspect.getsource(transfer_metrics.TransferMetrics.period_log_record)
        self.assertIn("_source_roll_forward_locked(now)", record)


if __name__ == "__main__":
    unittest.main()
