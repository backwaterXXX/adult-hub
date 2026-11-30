"""Rebuild the Telegram client when the server keeps closing its connection.

Telegram drops a long-lived MTProto connection when the client stops keeping it
alive. Telethon reconnects on its own, but a client that lost its keepalive keeps
being dropped roughly every ninety seconds, and nothing inside the process resets
that state: the session re-reads its key, the same degraded client reconnects, and
the loop continues.

This watchdog watches for that pattern in the Telethon log, and when the drops pile
up it throws the pooled clients away so the next request builds fresh ones from the
session on disk. Resets are rate-limited, so a noisy network cannot turn this into
a reconnect loop of its own.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Callable, Optional

logger = logging.getLogger("adult_hub.telegram_watchdog")

# A connection that is dropped twice within five minutes is not a one-off.
RECONNECT_WINDOW_SECONDS = 300.0
RECONNECT_THRESHOLD = 2
# Rebuilding the client aborts in-flight streams, so at most once per twenty minutes.
RESET_COOLDOWN_SECONDS = 1200.0
CHECK_INTERVAL_SECONDS = 60.0
RECONNECT_LOG_PREFIX = "Closing current connection to begin reconnect"
TELEGRAM_LOGGER_NAME = "telethon.network.mtprotosender"
DISABLE_ENV = "TELEGRAM_CONNECTION_WATCHDOG"


class ReconnectTracker:
    """Count connection drops in a sliding window and decide when to reset."""

    def __init__(
        self,
        *,
        window: float = RECONNECT_WINDOW_SECONDS,
        threshold: int = RECONNECT_THRESHOLD,
        cooldown: float = RESET_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if window <= 0 or cooldown < 0 or threshold < 1:
            raise ValueError("Reconnect tracker needs a positive window and threshold")
        self._window = window
        self._threshold = threshold
        self._cooldown = cooldown
        self._clock = clock
        self._drops: list[float] = []
        self._last_reset: Optional[float] = None

    @property
    def window_seconds(self) -> float:
        """Return the length of the sliding drop window."""
        return self._window

    @property
    def threshold(self) -> int:
        """Return how many drops trigger a reset."""
        return self._threshold

    @property
    def cooldown_seconds(self) -> float:
        """Return the minimum time between two resets."""
        return self._cooldown

    def record(self, moment: Optional[float] = None) -> None:
        """Remember one dropped connection."""
        self._drops.append(self._clock() if moment is None else float(moment))

    def recent_drops(self, moment: Optional[float] = None) -> int:
        """Return how many drops fall inside the window ending now."""
        current = self._clock() if moment is None else float(moment)
        horizon = current - self._window
        self._drops = [drop for drop in self._drops if drop >= horizon]
        return len(self._drops)

    def should_reset(self, moment: Optional[float] = None) -> bool:
        """True when the drops warrant a reset and the cooldown has expired."""
        current = self._clock() if moment is None else float(moment)
        if self.recent_drops(current) < self._threshold:
            return False
        if self._last_reset is None:
            return True
        return current - self._last_reset >= self._cooldown

    def note_reset(self, moment: Optional[float] = None) -> None:
        """Start a fresh window and the cooldown after rebuilding the client."""
        current = self._clock() if moment is None else float(moment)
        self._last_reset = current
        self._drops = []


class ReconnectLogHandler(logging.Handler):
    """Feed one tracker from Telethon's reconnect log lines."""

    def __init__(self, tracker: ReconnectTracker) -> None:
        super().__init__(level=logging.INFO)
        self.tracker = tracker

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.getMessage().startswith(RECONNECT_LOG_PREFIX):
                self.tracker.record()
        except Exception:
            pass


async def _reset_telegram_clients() -> None:
    """Drop every pooled client so the next request rebuilds it from the session."""
    from resolver.providers.telegram_router import reset_telegram_router

    await reset_telegram_router()


async def watch_telegram_connections(
    tracker: ReconnectTracker,
    *,
    reset: Callable[[], object] = _reset_telegram_clients,
    interval: float = CHECK_INTERVAL_SECONDS,
    sleep: Callable[[float], object] = asyncio.sleep,
) -> None:
    """Check the tracker every interval and rebuild the clients when it fires."""
    while True:
        await sleep(interval)
        try:
            if not tracker.should_reset():
                continue
            drops = tracker.recent_drops()
            tracker.note_reset()
            logger.warning(
                "Telegram dropped %s connection(s) in %ss; rebuilding the pooled client",
                drops, int(tracker.window_seconds),
            )
            result = reset()
            if asyncio.iscoroutine(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Telegram connection watchdog could not rebuild the client", exc_info=True)


def watchdog_enabled() -> bool:
    """Return whether the watchdog should run in this process."""
    raw = str(os.getenv(DISABLE_ENV, "")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def start_telegram_watchdog() -> Optional[asyncio.Task]:
    """Install the reconnect counter and start the watchdog task."""
    if not watchdog_enabled():
        logger.info("Telegram connection watchdog is disabled by %s", DISABLE_ENV)
        return None
    tracker = ReconnectTracker()
    handler = ReconnectLogHandler(tracker)
    telethon_logger = logging.getLogger(TELEGRAM_LOGGER_NAME)
    for installed in telethon_logger.handlers:
        if isinstance(installed, ReconnectLogHandler):
            telethon_logger.removeHandler(installed)
    telethon_logger.addHandler(handler)
    logger.info(
        "Telegram connection watchdog armed: %s drop(s) in %ss rebuilds the client, at most once per %ss",
        tracker.threshold, int(tracker.window_seconds), int(tracker.cooldown_seconds),
    )
    task = asyncio.get_running_loop().create_task(
        watch_telegram_connections(tracker), name="telegram-connection-watchdog"
    )
    task.add_done_callback(lambda _task: telethon_logger.removeHandler(handler))
    return task
