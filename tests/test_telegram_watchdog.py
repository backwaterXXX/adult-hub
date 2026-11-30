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
from resolver.telegram_watchdog import ReconnectLogHandler, ReconnectTracker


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
