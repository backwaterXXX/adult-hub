"""Playback-first throttling and need-based ordering for the Telegram channel crawl.

The crawl is the background work that runs *ahead* of the durable queue: one sync
pass opens Telegram reads for every enabled channel, and a channel with new media
keeps that pass open long enough to compete with the bytes a viewer is waiting
for. Neither existing gate covers it. ``PLAYBACK_DEFERRED_ACTIONS`` names queue job
actions rather than this loop, and the resource governor defers a group only at
level 3, which an active lease by itself never reaches - so the crawl stayed
playback-blind while everything around it yielded.

The yield therefore lives here, owned by sync, reading the same cross-process
lease ledger the rest of the chain already respects (injected, so this module
imports nothing from the project and stays testable on its own). Two bounds make
it safe in both directions: a channel is parked at most
``SYNC_SCAN_PLAYBACK_PARK_SECONDS`` so a shutdown is still honoured inside the
container grace period, and a pass admits at most one channel while a viewer holds -
once per pass and never more than once per
``SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS`` - so an endless session cannot starve the
catalog forever, and one long pass cannot spend that allowance channel by channel.
Nothing here touches the resolver transport, the lease itself, or any schedule.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Iterable, NamedTuple

DEFERRAL_WARNING = "playback_deferred"
DEFAULT_PARK_SECONDS = 90.0
DEFAULT_MAX_HOLD_SECONDS = 3600.0
DEFAULT_POLL_SECONDS = 0.5
MAX_POLL_SECONDS = 2.0
POLL_BACKOFF = 1.5
# A parked read that never gets to run is the failure mode this whole module
# exists to prevent, so the state read is fail-open and only the *crawl* is gated.
ADVANCES_SQL = ("SELECT channel_id, updated_at FROM telegram_channel_state "
                "WHERE channel_id = ANY(%s)")
_DISABLED = frozenset({"0", "false", "no", "off"})


class YieldSettings(NamedTuple):
    """One snapshot of the yield knobs, so a pass cannot drift mid-crawl."""

    enabled: bool
    park_seconds: float
    max_hold_seconds: float
    poll_seconds: float


def _seconds(name: str, default: float, *, minimum: float, maximum: float) -> float:
    """Env seconds, bounded: a typo must not park a pass for a day or spin it."""
    raw = (os.getenv(name) or "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    if value < minimum or value > maximum:
        return default
    return value


def yield_settings() -> YieldSettings:
    """Read the policy. The master switch is the one the rest of the chain uses."""
    enabled = (os.getenv("PLAYBACK_PRIORITY_ENABLED") or "true").strip().lower() not in _DISABLED
    return YieldSettings(
        enabled=enabled,
        park_seconds=_seconds("SYNC_SCAN_PLAYBACK_PARK_SECONDS", DEFAULT_PARK_SECONDS,
                              minimum=0.0, maximum=600.0),
        max_hold_seconds=_seconds("SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS", DEFAULT_MAX_HOLD_SECONDS,
                                  minimum=60.0, maximum=86400.0),
        poll_seconds=_seconds("PLAYBACK_PRIORITY_POLL_SECONDS", DEFAULT_POLL_SECONDS,
                              minimum=0.01, maximum=MAX_POLL_SECONDS),
    )


def to_epoch(value: Any) -> float | None:
    """Normalize a stored freshness marker (epoch seconds or datetime) to seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    timestamp = getattr(value, "timestamp", None)
    if callable(timestamp):
        try:
            return float(timestamp())
        except (OSError, OverflowError, ValueError):
            return None
    return None


def crawl_state(conn: Any, channel_ids: Iterable[Any], *,
                logger: Any = None) -> tuple[dict[str, float | None], bool]:
    """Per-channel crawl freshness plus whether the read was answered.

    The second value is what the gate needs: an empty answer from a database that
    replied is a catalog with no history yet, while an empty answer from a failed
    query says nothing about history at all. Conflating them let a transient error buy
    the pass an anti-starvation admission it had not earned, precisely while a viewer
    held the lease.
    """
    ids = [str(channel_id) for channel_id in channel_ids if channel_id]
    if not ids:
        return {}, True
    try:
        rows = conn.execute(ADVANCES_SQL, (ids,)).fetchall()
    except Exception:
        if logger is not None:
            logger.debug("Could not read Telegram crawl freshness", exc_info=True)
        return {}, False
    advances = dict.fromkeys(ids)
    for row in rows or ():
        advances[str(row[0])] = to_epoch(row[1])
    return advances, True


def channel_advances(conn: Any, channel_ids: Iterable[Any], *,
                     logger: Any = None) -> dict[str, float | None]:
    """Epoch of the last crawl per channel; None means no durable record.

    Read-only and fail-open. A bookkeeping query must never stop a sync pass, and
    a missing row is simply a channel that has not been crawled yet.
    """
    return crawl_state(conn, channel_ids, logger=logger)[0]


def newest_advance_age(advances: dict[str, float | None], *,
                       now: float | None = None) -> float | None:
    """Seconds since ANY channel was crawled, or None when history is unknown."""
    stamps = [stamp for stamp in advances.values() if stamp is not None]
    if not stamps:
        return None
    clock = time.time() if now is None else now
    return max(0.0, clock - max(stamps))


def ordered_channels(channels: Iterable[Any], advances: dict[str, float | None], *,
                     key: Callable[[Any], str] | None = None,
                     now: float | None = None) -> list[Any]:
    """Most-overdue channel first; a channel never crawled leads the pass.

    The crawl used to restart at the first entry of the config list every time it
    was cut short, so whatever sat at the tail could lose pass after pass while
    the head channels kept fresh cursors. Ordering by durable per-channel
    freshness turns that systematic starvation into a rotating penalty. Equal
    ages keep the configured order, so a pass with no state behaves exactly as
    before.
    """
    identity = key or (lambda channel: str(getattr(channel, "id", channel)))
    clock = time.time() if now is None else now

    def overdue(channel: Any) -> float:
        stamp = advances.get(identity(channel))
        return float("inf") if stamp is None else max(0.0, clock - stamp)

    # Descending age: the least recently crawled channel goes first.
    return sorted(channels, key=lambda channel: -overdue(channel))


class ScannerPlaybackGate:
    """Per-channel playback yield for the crawl: park, resume, and never starve."""

    def __init__(self, *, playback_active: Callable[[], bool],
                 yield_config: YieldSettings | None = None,
                 clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 stop_requested: Callable[[], bool] | None = None,
                 logger: Any = None,
                 last_advance_age: float | None = None,
                 history_known: bool = True) -> None:
        self.config = yield_settings() if yield_config is None else yield_config
        self._active = playback_active
        self._clock = time.monotonic if clock is None else clock
        self._sleep = time.sleep if sleep is None else sleep
        self._stop = (lambda: False) if stop_requested is None else stop_requested
        self._logger = logger
        # An unanswered state read is not "nothing crawled lately": with no basis to say
        # the catalog is starved, this pass yields instead of spending an admission on a
        # guess. A read that came back empty is a young install, and those must still move.
        self._history_known = bool(history_known)
        # The age is converted into this gate's own clock frame, so park timing
        # stays monotonic while durable state stays in epoch seconds.
        self._last_advance = (None if last_advance_age is None
                              else self._clock() - max(0.0, float(last_advance_age)))
        self.parked_seconds = 0.0
        # Channels the viewer actually kept out of this pass; an allowance admission
        # is not a hold.
        self.held_channels = 0
        self.allowance_used = 0
        self.crawled = 0

    @property
    def stopped(self) -> bool:
        try:
            return bool(self._stop())
        except Exception:
            return False

    def summary(self) -> dict[str, float | int]:
        return {
            "parked_seconds": round(self.parked_seconds, 3),
            "held_channels": self.held_channels,
            "allowance_used": self.allowance_used,
            "crawled": self.crawled,
            "history_known": int(self._history_known),
        }

    def _viewer_active(self) -> bool:
        try:
            return bool(self._active())
        except Exception:
            if self._logger is not None:
                self._logger.debug("Telegram crawl could not read the playback lease", exc_info=True)
            return True

    def _park(self) -> None:
        deadline = self._clock() + self.config.park_seconds
        step = self.config.poll_seconds
        # A budget-proportional step cap keeps the loop finite even when an
        # injected clock advances less than the sleep asks for.
        steps = int(self.config.park_seconds / max(0.001, self.config.poll_seconds)) * 2 + 8
        for _ in range(steps):
            remaining = deadline - self._clock()
            if remaining <= 0 or not self._viewer_active() or self.stopped:
                return
            self._sleep(min(step, remaining))
            step = min(MAX_POLL_SECONDS, step * POLL_BACKOFF)

    def may_crawl(self, channel_id: Any = None) -> bool:
        """Admit the next channel crawl, parking first if a viewer holds the lease."""
        if not self.config.enabled:
            return True
        before = self._clock()
        if self._viewer_active():
            self._park()
        self.parked_seconds += max(0.0, self._clock() - before)
        if not self._viewer_active():
            return True
        if self.stopped:
            self.held_channels += 1
            return False
        if self._starved():
            self.allowance_used += 1
            self._last_advance = self._clock()
            if self._logger is not None:
                self._logger.info(
                    "Telegram crawl admits channel %s after %ss of playback hold; "
                    "the anti-starvation allowance is one channel per %ss.",
                    channel_id, int(self.config.max_hold_seconds),
                    int(self.config.max_hold_seconds))
            return True
        self.held_channels += 1
        return False

    def _starved(self) -> bool:
        """True when nothing has advanced for a whole hold window (or history is unknown)."""
        if not self._history_known:
            # A read that failed says nothing about need; a pass may not convert an
            # outage of the bookkeeping table into traffic on the viewer's account.
            return False
        if self.allowance_used >= 1:
            # One admission is the whole budget of a pass. The hold window may expire
            # again before the last channel is reached, and a crawl that outruns its own
            # window has already cost the viewer enough to hand the rest to the next pass.
            return False
        if self._last_advance is None:
            return True
        return self._clock() - self._last_advance >= self.config.max_hold_seconds

    def note_crawled(self) -> None:
        """Record that this pass really did move a channel's cursor forward."""
        self._last_advance = self._clock()
        self.crawled += 1


def plan_crawl(channels: Iterable[Any], *, conn: Any = None,
               playback_active: Callable[[], bool],
               logger: Any = None,
               stop_requested: Callable[[], bool] | None = None,
               key: Callable[[Any], str] | None = None,
               clock: Callable[[], float] | None = None,
               sleep: Callable[[float], None] | None = None,
               now: float | None = None,
               yield_config: YieldSettings | None = None,
               ) -> tuple[list[Any], ScannerPlaybackGate | None]:
    """Order one crawl by need and build its playback gate.

    The gate is None when the policy is off, so a disabled switch costs the crawl
    exactly what it cost before this module existed.
    """
    channel_list = list(channels)
    config = yield_settings() if yield_config is None else yield_config
    if not config.enabled:
        return channel_list, None
    identity = key or (lambda channel: str(getattr(channel, "id", channel)))
    unread = [identity(channel) for channel in channel_list]
    if conn is None:
        # Nothing to ask: the legacy crawl has no per-channel row to age from, so it
        # behaves like a young install and keeps its single admission per pass.
        advances, history_known = {}, True
    else:
        advances, history_known = crawl_state(conn, unread, logger=logger)
    gate = ScannerPlaybackGate(
        playback_active=playback_active, yield_config=config, logger=logger,
        stop_requested=stop_requested, clock=clock, sleep=sleep,
        last_advance_age=newest_advance_age(advances, now=now),
        history_known=history_known,
    )
    return ordered_channels(channel_list, advances, key=identity, now=now), gate
