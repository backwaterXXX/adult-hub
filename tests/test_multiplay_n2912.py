"""Two independent players of one film: lease scope, TTL and the stop race.

The nightly multiplay check drives one film from two players at once, where one
seeks and the other stops.  Both actions travel through the same cross-process
lease ledger in ``common/telegram_playback_activity.py``, so the ledger is the
place where "one player left" and "the film is still watched" must stay apart.

Every test here drives the real ledger in a temporary directory with a fake
clock; the last one drives the real ``_tg_gen`` teardown with a heartbeat that is
already running in a worker thread, because ``asyncio`` cannot cancel a thread
that has left.  No database, no Telegram, no media, no production cache.
"""

from __future__ import annotations

import asyncio
import inspect as inspect_module
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

from common import telegram_playback_activity as activity
from resolver import telegram_proxy
from resolver.telegram_proxy import TelegramProxyServices

LEASE = 30.0
GRACE = 5.0


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LedgerHarness(unittest.TestCase):
    """The ledger alone, with two handles for one film."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="multiplay-n2912-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "playbacks.json")
        patcher = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": str(int(LEASE)),
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": str(int(GRACE)),
        }, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def entries(self) -> dict[str, float]:
        """Every entry the ledger still holds, expired ones dropped as a read would."""
        return activity._read(Path(self.path), activity._now())


class SeekAndStopScopeTests(LedgerHarness):
    def test_seek_of_one_player_leaves_the_other_lease_alone(self):
        clock = Clock(10_000.0)
        with patch.object(activity, "_now", clock):
            player_a = activity.begin_playback()
            player_b = activity.begin_playback()
            self.assertTrue(activity.has_active_playback())

            # A seeks: the closing Range retires its handle, the new Range opens
            # another one for the same film.
            activity.end_playback(player_a)
            player_a2 = activity.begin_playback()
            entries = self.entries()
            self.assertAlmostEqual(entries[player_a] - clock.now, GRACE,
                                   msg="a seek keeps its grace window, nothing more")
            self.assertAlmostEqual(entries[player_a2] - clock.now, LEASE)
            self.assertAlmostEqual(entries[player_b] - clock.now, LEASE,
                                   msg="a second player must not inherit a seek")

            # B stops twice: idempotent, so the grace never moves forward.
            activity.end_playback(player_b)
            clock.advance(2.0)
            activity.end_playback(player_b)
            self.assertLessEqual(self.entries()[player_b] - clock.now, GRACE - 2.0,
                                 msg="a repeated stop may not re-arm the grace period")
            self.assertAlmostEqual(self.entries()[player_a2] - clock.now, LEASE - 2.0)

            # B is gone once its grace passes, while A keeps watching.
            clock.advance(GRACE + 0.1)
            self.assertNotIn(player_b, self.entries(), "the stopped player leaves the ledger")
            self.assertIn(player_a2, self.entries())
            self.assertTrue(activity.has_active_playback(), "the seeking player owns priority")

            # A stops and the film releases the queue after its own grace.
            activity.end_playback(player_a2)
            clock.advance(GRACE + 0.1)
            self.assertFalse(activity.has_active_playback())

    def test_abandoned_player_expires_on_ttl_without_saying_stop(self):
        clock = Clock(11_000.0)
        with patch.object(activity, "_now", clock):
            player_a = activity.begin_playback()
            activity.begin_playback()
            activity.end_playback(player_a)  # A stops, B was killed with the socket open
            clock.advance(GRACE + 0.1)
            self.assertTrue(activity.has_active_playback(), "B is still inside its TTL")
            clock.advance(LEASE + 0.1)
            self.assertFalse(activity.has_active_playback(),
                             "a dead player must not hold the ledger forever")


class LateHeartbeatTests(LedgerHarness):
    """A heartbeat that lands after its player stopped."""

    def test_heartbeat_of_a_live_player_still_restores_protection(self):
        clock = Clock(12_000.0)
        with patch.object(activity, "_now", clock):
            handle = activity.begin_playback()
            clock.advance(LEASE + 1.0)
            self.assertFalse(activity.has_active_playback(),
                             "an overdue heartbeat lets the lease expire")
            activity.refresh_playback(handle)
            self.assertTrue(activity.has_active_playback(),
                            "the next heartbeat of a live stream restores protection")

    def test_heartbeat_of_a_stopped_player_does_not_restore_protection(self):
        clock = Clock(13_000.0)
        with patch.object(activity, "_now", clock):
            player_a = activity.begin_playback()
            player_b = activity.begin_playback()

            # B stops while its heartbeat thread is already on its way.
            activity.end_playback(player_b)
            stopped_deadline = self.entries()[player_b]
            clock.advance(1.0)
            activity.refresh_playback(player_b)

            entries = self.entries()
            self.assertEqual(entries[player_b], stopped_deadline,
                             "a stopped player must not buy a fresh lease with a late heartbeat")
            self.assertAlmostEqual(entries[player_a] - clock.now, LEASE - 1.0,
                                   msg="the other player keeps its own lease")
            clock.advance(GRACE)
            self.assertNotIn(player_b, self.entries(),
                             "stop means stopped: the queue resumes after the grace window")


class _ParkedIterator:
    """A response body that is mid-stream: the next block never arrives."""

    def __init__(self) -> None:
        self.park = asyncio.Event()
        self.closed = False

    async def __anext__(self) -> bytes:
        await self.park.wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class StopRaceProductTests(unittest.IsolatedAsyncioTestCase):
    """The same ordering through the proxy teardown that produces it."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="multiplay-stop-")
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(Path(self.tmp.name) / "playbacks.json"),
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": str(int(LEASE)),
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": str(int(GRACE)),
            "TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS": "0.05",
        }, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _wait(self, event: threading.Event, timeout: float = 5.0) -> bool:
        await asyncio.get_running_loop().run_in_executor(None, event.wait, timeout)
        return event.is_set()

    async def _entries(self) -> dict[str, float]:
        path = Path(os.environ["TELEGRAM_PLAYBACK_ACTIVITY_PATH"])
        await asyncio.sleep(0)
        return activity._read(path, activity._now())

    async def test_stop_wins_over_a_heartbeat_already_in_flight(self):
        clock = Clock(30_000.0)
        in_flight = threading.Event()
        release = threading.Event()
        refreshed = threading.Event()
        ended = threading.Event()
        real_refresh = activity.refresh_playback
        real_end = activity.end_playback

        def blocking_refresh(handle: str) -> None:
            in_flight.set()
            release.wait(10.0)
            real_refresh(handle)
            refreshed.set()

        def tracked_end(handle: str) -> None:
            real_end(handle)
            ended.set()

        services = TelegramProxyServices(
            get_provider=lambda name: None,
            parse_range_request=lambda *args: None,
            asyncio=asyncio,
            inspect=inspect_module,
        )
        with patch.object(activity, "_now", clock), \
             patch.object(activity, "refresh_playback", blocking_refresh), \
             patch.object(activity, "end_playback", tracked_end):
            player_b = activity.begin_playback()
            player_a = activity.begin_playback()
            body = _ParkedIterator()
            gen = telegram_proxy._tg_gen(services, body, "tg:chan:7:doc:44", player_b, b"first")
            self.assertEqual(b"first", await gen.__anext__())
            self.assertTrue(await self._wait(in_flight), "the heartbeat never started")

            stopping = asyncio.create_task(gen.aclose())
            self.assertTrue(await self._wait(ended), "the stream never released its lease")
            release.set()
            self.assertTrue(await self._wait(refreshed), "the heartbeat never landed")
            await stopping

            entries = await self._entries()
            self.assertIn(player_b, entries, "grace still covers the closing Range")
            self.assertAlmostEqual(entries[player_b] - clock.now, GRACE,
                                   msg="a heartbeat that lands after the stop re-armed its lease")
            self.assertAlmostEqual(entries[player_a] - clock.now, LEASE,
                                   msg="the seeking player must keep its own lease")
            clock.advance(GRACE + 0.1)
            entries = await self._entries()
            self.assertNotIn(player_b, entries,
                             "the stopped player must leave the ledger so background work resumes")
            self.assertIn(player_a, entries)


if __name__ == "__main__":
    unittest.main()
