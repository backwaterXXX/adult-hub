"""The resolver rebuilds its Telegram client when the connection keeps dropping.

Telegram closes an MTProto connection whose keepalive went silent, and a client
that lost that state keeps being closed roughly every ninety seconds. The
watchdog watches the reconnect log lines and throws the pooled clients away, at
most once per cooldown window.
"""

from __future__ import annotations

import asyncio
import logging
import unittest
from unittest import mock

from resolver import telegram_watchdog
from resolver.metrics import resolver_metrics
from resolver.telegram_watchdog import ReconnectLogHandler, ReconnectTracker, WatchdogStats


def _reconnect_record() -> logging.LogRecord:
    return logging.LogRecord(
        name="telethon.network.mtprotosender", level=logging.INFO, pathname=__file__,
        lineno=1, msg="Closing current connection to begin reconnect...", args=(), exc_info=None,
    )


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class ReconnectTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = ManualClock()
        self.tracker = ReconnectTracker(clock=self.clock)

    def test_a_single_drop_is_not_enough(self):
        self.tracker.record()

        self.assertFalse(self.tracker.should_reset())

    def test_two_drops_inside_the_window_reset_the_client(self):
        self.tracker.record()
        self.clock.advance(90)
        self.tracker.record()

        self.assertTrue(self.tracker.should_reset())

    def test_drops_outside_the_window_do_not_count(self):
        self.tracker.record()
        self.clock.advance(ReconnectTracker().window_seconds + 1)
        self.tracker.record()

        self.assertFalse(self.tracker.should_reset())

    def test_a_reset_waits_for_the_whole_cooldown(self):
        self.tracker.record()
        self.tracker.record()
        self.assertTrue(self.tracker.should_reset())
        self.tracker.note_reset()

        for _ in range(39):
            self.clock.advance(30)
            self.tracker.record()
            self.assertFalse(self.tracker.should_reset())

        self.clock.advance(30)
        self.assertTrue(self.tracker.should_reset())

    def test_the_cooldown_is_twenty_minutes(self):
        self.assertEqual(telegram_watchdog.RESET_COOLDOWN_SECONDS, 1200.0)
        self.assertEqual(telegram_watchdog.RECONNECT_THRESHOLD, 2)
        self.assertEqual(telegram_watchdog.RECONNECT_WINDOW_SECONDS, 300.0)

    def test_an_invalid_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            ReconnectTracker(window=0)
        with self.assertRaises(ValueError):
            ReconnectTracker(threshold=0)


class WatchdogStatsTests(unittest.TestCase):
    """The scrape endpoint reports the watchdog, so a silent one is visible."""

    def _stats(self):
        clock = ManualClock()
        return WatchdogStats(clock=clock), clock

    def test_the_counters_start_at_zero(self):
        stats, _clock = self._stats()

        rendered = "\n".join(stats.render())

        self.assertIn("adult_hub_telegram_connection_drops_total 0", rendered)
        self.assertIn("adult_hub_telegram_watchdog_resets_total 0", rendered)
        self.assertIn("adult_hub_telegram_watchdog_last_reset_timestamp_seconds 0.000", rendered)

    def test_the_log_handler_counts_every_drop(self):
        stats, _clock = self._stats()
        handler = ReconnectLogHandler(ReconnectTracker(clock=ManualClock()), stats)

        handler.emit(_reconnect_record())
        handler.emit(_reconnect_record())

        self.assertEqual(stats.snapshot()["drops"], 2)
        self.assertIn("adult_hub_telegram_connection_drops_total 2", "\n".join(stats.render()))

    def test_a_rebuild_records_its_timestamp(self):
        stats, clock = self._stats()
        clock.advance(1234)

        stats.note_reset()

        snapshot = stats.snapshot()
        self.assertEqual(snapshot["resets"], 1)
        self.assertAlmostEqual(snapshot["last_reset"], 1234.0)
        self.assertIn(
            "adult_hub_telegram_watchdog_last_reset_timestamp_seconds 1234.000",
            "\n".join(stats.render()),
        )

    def test_the_handler_counts_only_reconnect_lines(self):
        stats, _clock = self._stats()
        handler = ReconnectLogHandler(ReconnectTracker(clock=ManualClock()), stats)
        record = logging.LogRecord(
            name="telethon.network.mtprotosender", level=logging.INFO, pathname=__file__,
            lineno=1, msg="Connecting to 149.154.167.41:443/TcpFull...", args=(), exc_info=None,
        )

        handler.emit(record)

        self.assertEqual(stats.snapshot()["drops"], 0)


class ReconnectLogHandlerTests(unittest.TestCase):
    def _record(self, message: str) -> logging.LogRecord:
        return logging.LogRecord(
            name="telethon.network.mtprotosender", level=logging.INFO, pathname=__file__,
            lineno=1, msg=message, args=(), exc_info=None,
        )

    def test_only_reconnect_lines_are_counted(self):
        tracker = ReconnectTracker(clock=ManualClock())
        handler = ReconnectLogHandler(tracker)

        handler.emit(self._record("Closing current connection to begin reconnect..."))
        handler.emit(self._record("Connecting to 149.154.167.41:443/TcpFull..."))
        handler.emit(self._record("Disconnecting from 149.154.167.91:443/TcpFull..."))

        self.assertEqual(tracker.recent_drops(), 1)

    def test_a_broken_record_never_breaks_logging(self):
        observer = mock.Mock()
        observer.record.side_effect = RuntimeError("boom")
        handler = ReconnectLogHandler(observer)

        handler.emit(self._record("Closing current connection to begin reconnect..."))

        observer.record.assert_called_once()


class _StopLoop(Exception):
    """Sentinel that ends the watchdog loop inside a test."""


class TelegramWatchdogLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_loop_rebuilds_the_client_once_per_cooldown(self):
        clock = ManualClock()
        tracker = ReconnectTracker(clock=clock)
        resets = []

        async def fake_reset():
            resets.append(clock.now)

        async def fake_sleep(seconds):
            clock.advance(seconds)
            if clock.now % 90 == 0:
                tracker.record()
            if len(resets) >= 2:
                raise _StopLoop

        with self.assertRaises(_StopLoop):
            await telegram_watchdog.watch_telegram_connections(
                tracker, reset=fake_reset, interval=30, sleep=fake_sleep,
            )

        self.assertEqual(len(resets), 2)
        self.assertGreaterEqual(resets[1] - resets[0], telegram_watchdog.RESET_COOLDOWN_SECONDS)

    async def test_completed_rebuilds_are_counted_but_failed_ones_are_not(self):
        clock = ManualClock()
        tracker = ReconnectTracker(clock=clock)
        stats = WatchdogStats(clock=clock)
        results = [None, RuntimeError("telegram is angry")]

        async def reset():
            outcome = results.pop(0)
            if outcome is not None:
                raise outcome

        async def fake_sleep(seconds):
            clock.advance(seconds)
            tracker.record()
            tracker.record()
            if not results:
                raise _StopLoop

        with self.assertLogs("adult_hub.telegram_watchdog", level="WARNING"):
            with self.assertRaises(_StopLoop):
                await telegram_watchdog.watch_telegram_connections(
                    tracker, reset=reset, interval=60, sleep=fake_sleep, stats=stats,
                )

        self.assertEqual(stats.snapshot()["resets"], 1)

    async def test_a_failing_reset_is_logged_and_survived(self):
        clock = ManualClock()
        tracker = ReconnectTracker(clock=clock)
        tracker.record()
        tracker.record()
        calls = []

        async def broken_reset():
            calls.append(clock.now)
            raise RuntimeError("telegram is angry")

        async def fake_sleep(seconds):
            clock.advance(seconds)
            tracker.record()
            tracker.record()
            if len(calls) >= 2:
                raise _StopLoop

        with self.assertLogs("adult_hub.telegram_watchdog", level="WARNING"):
            with self.assertRaises(_StopLoop):
                await telegram_watchdog.watch_telegram_connections(
                    tracker, reset=broken_reset, interval=60, sleep=fake_sleep,
                )

        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1] - calls[0], telegram_watchdog.RESET_COOLDOWN_SECONDS)


class StartWatchdogTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        telethon_logger = logging.getLogger(telegram_watchdog.TELEGRAM_LOGGER_NAME)
        for handler in list(telethon_logger.handlers):
            if isinstance(handler, ReconnectLogHandler):
                telethon_logger.removeHandler(handler)
        resolver_metrics.unregister_collector(telegram_watchdog.METRICS_COLLECTOR_NAME)

    async def test_the_watchdog_can_be_disabled(self):
        with mock.patch.dict("os.environ", {telegram_watchdog.DISABLE_ENV: "0"}):
            self.assertIsNone(telegram_watchdog.start_telegram_watchdog())

    async def test_the_watchdog_installs_one_counter_and_a_task(self):
        with mock.patch.dict("os.environ", {telegram_watchdog.DISABLE_ENV: "1"}):
            first = telegram_watchdog.start_telegram_watchdog()
            second = telegram_watchdog.start_telegram_watchdog()

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        telethon_logger = logging.getLogger(telegram_watchdog.TELEGRAM_LOGGER_NAME)
        installed = [h for h in telethon_logger.handlers if isinstance(h, ReconnectLogHandler)]
        self.assertEqual(len(installed), 1)

        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


class WatchdogMetricsRegistrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        resolver_metrics.unregister_collector(telegram_watchdog.METRICS_COLLECTOR_NAME)
        super().setUp()

    def tearDown(self) -> None:
        resolver_metrics.unregister_collector(telegram_watchdog.METRICS_COLLECTOR_NAME)
        super().tearDown()

    async def test_starting_the_watchdog_publishes_its_counters(self):
        with mock.patch.dict("os.environ", {telegram_watchdog.DISABLE_ENV: "1"}):
            task = telegram_watchdog.start_telegram_watchdog()
        try:
            rendered = resolver_metrics.render()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.assertIn("adult_hub_telegram_connection_drops_total", rendered)
        self.assertIn("adult_hub_telegram_watchdog_resets_total", rendered)

    async def test_a_disabled_watchdog_publishes_nothing(self):
        with mock.patch.dict("os.environ", {telegram_watchdog.DISABLE_ENV: "0"}):
            self.assertIsNone(telegram_watchdog.start_telegram_watchdog())

        self.assertNotIn("adult_hub_telegram_watchdog_resets_total", resolver_metrics.render())


class LifespanWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_missing_watchdog_does_not_break_startup(self):
        from resolver import app as resolver_app

        with mock.patch("resolver.telegram_watchdog.start_telegram_watchdog",
                        side_effect=RuntimeError("no loop")):
            self.assertIsNone(resolver_app._start_connection_watchdog())

    async def test_stopping_without_a_watchdog_is_a_no_op(self):
        from resolver import app as resolver_app

        await resolver_app._stop_connection_watchdog(None)


if __name__ == "__main__":
    unittest.main()
