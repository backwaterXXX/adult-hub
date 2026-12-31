"""P0: the playback cache must age out on idle time, not on provider fetch time.

``CONFIGURATION.md`` and ``advanced-configuration.md`` describe
``TELEGRAM_STREAM_CACHE_TTL_SECONDS`` as the "cache lifetime for idle playback
stream chunks". 0.8.37 recorded that deadline only where a block came off the
provider (``_store_fetched_block_locked``); a repeat read moved the entry to the
hot end of the LRU and pinned it, but left ``expires_at`` pointing at the fetch.
So a viewer rewinding more than the TTL after the first fetch -- 300 s in
production, 120 s in the release compose -- paid the provider again for bytes the
resolver still held, and ``transfer_metrics`` booked the trip as
``block_completed_bytes`` instead of ``cache_hit_bytes``.

Contract under test:
    a repeat playback read moves the deadline to ``last read + ttl``;
    a block nobody read again still falls exactly at ``fetch + ttl``, so held RAM
      never grows and ``evicted_unused_bytes`` keeps its meaning;
    background/prewarm reads and a reader whose session moved on hold nothing;
    ``_current_cache_bytes + _reserved_inflight_bytes <= max_cache_bytes`` always.

Fake async fetch and a ``time.monotonic`` patched on the resolver module only --
no Telegram, no network, no database, no wall-clock sleeps.
"""

from __future__ import annotations

import asyncio
import os
import types
import unittest
from pathlib import Path

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver import telegram_stream as ts
from resolver.telegram_stream import ParallelTelegramStreamManager, _CacheEntry
from resolver.transfer_metrics import get_transfer_metrics

BLOCK = 64 * 1024            # production TELEGRAM_DOWNLOAD_BLOCK_BYTES, 8x smaller
MiB = 1024 * 1024
TTL = 300.0                  # production TELEGRAM_STREAM_CACHE_TTL_SECONDS
FILE = 32 * BLOCK            # 2 MiB stand-in for a high-bitrate film
KEY = "tg:ch:1:doc:1"


class VirtualClock:
    """``time.monotonic()`` inside ``resolver.telegram_stream`` and nothing else.

    The module reads no other clock, so the deadline arithmetic is exact while the
    test never sleeps. The patch is module-local and restored on exit, so no other
    test, the event loop or any host clock sees a fake time.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start
        self._real = ts.time

    def monotonic(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += float(seconds)

    def __enter__(self) -> "VirtualClock":
        ts.time = types.SimpleNamespace(monotonic=self.monotonic)
        return self

    def __exit__(self, *exc) -> bool:
        ts.time = self._real
        return False


def _mgr(**kw) -> ParallelTelegramStreamManager:
    defaults = {
        "workers": 2,
        "global_workers": 4,
        "block_size": BLOCK,
        "read_ahead_bytes": 0,          # prefetch off: each fetch is this reader's demand
        "max_cache_bytes": 8 * MiB,
        "cache_ttl_seconds": TTL,
        "download_timeout_seconds": 30.0,
        "timeout_retries": 0,
    }
    defaults.update(kw)
    return ParallelTelegramStreamManager(**defaults)


async def _settle(steps: int = 12) -> None:
    """Let every ready callback run; no wall-clock timers are involved."""
    for _ in range(steps):
        await asyncio.sleep(0)


class RewindHoldTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self.requests: list[tuple[int, int]] = []

    async def asyncTearDown(self) -> None:
        self.metrics.reset()

    def _fetch(self):
        async def fetch(offset: int, length: int) -> bytes:
            self.requests.append((offset, length))
            self.metrics.add_provider_payload(length, "playback")
            await asyncio.sleep(0)
            return bytes([((offset // BLOCK) + 1) % 256]) * length
        return fetch

    def _blocks(self) -> list[int]:
        return [offset // BLOCK for offset, _ in self.requests]

    def _totals(self) -> dict:
        return self.metrics.snapshot()["totals"]

    def _assert_budget_held(self, mgr) -> None:
        self.assertLessEqual(
            mgr._current_cache_bytes + mgr._reserved_inflight_bytes,
            mgr.max_cache_bytes,
        )

    async def _read(self, mgr, offset: int, length: int, **kw) -> bytes:
        out = bytearray()
        agen = mgr.stream(KEY, offset, length, FILE, self._fetch(),
                          job_key="acc", account_id="acc", **kw)
        try:
            async for chunk in agen:
                out += chunk
        finally:
            await agen.aclose()
        return bytes(out)

    async def test_replay_near_the_deadline_keeps_the_block_resident(self) -> None:
        """(a) Fetched at t0, read again at t0+295: 0.8.37 had dropped it by t0+305."""
        with VirtualClock() as clock:
            mgr = _mgr()
            try:
                fetched_at = clock.t
                await self._read(mgr, 0, BLOCK)
                self.assertEqual(mgr._cache[(KEY, 0)].expires_at, fetched_at + TTL)

                clock.advance(TTL - 5)
                before = self._totals()
                got = await self._read(mgr, 0, BLOCK)

                self.assertEqual(len(got), BLOCK)
                self.assertEqual(self._totals()["provider_payload_bytes"],
                                 before["provider_payload_bytes"])
                self.assertEqual(mgr._cache[(KEY, 0)].expires_at, clock.t + TTL)

                clock.advance(10)                    # past fetch + TTL
                mgr._evict_unpinned_locked(0)
                self.assertIn((KEY, 0), mgr._cache)  # the hold: still resident
                self._assert_budget_held(mgr)
            finally:
                await mgr.close()

    async def test_block_nobody_read_again_falls_exactly_at_its_fetch_ttl(self) -> None:
        """(b) No hit means no extension: held RAM does not creep upward."""
        with VirtualClock() as clock:
            mgr = _mgr()
            try:
                fetched_at = clock.t
                await self._read(mgr, 0, BLOCK)      # delivered once, never re-read
                self.assertEqual(mgr._cache[(KEY, 0)].expires_at, fetched_at + TTL)

                unused = _CacheEntry(data=b"\1" * BLOCK, expires_at=clock.t + TTL)
                mgr._cache[(KEY, 7)] = unused
                mgr._current_cache_bytes += BLOCK

                clock.advance(TTL)                   # exactly at the recorded deadline
                before = self._totals()
                mgr._evict_unpinned_locked(0)

                self.assertNotIn((KEY, 0), mgr._cache)
                self.assertNotIn((KEY, 7), mgr._cache)
                self.assertEqual(
                    self._totals()["evicted_unused_bytes"] - before["evicted_unused_bytes"],
                    BLOCK,
                )
                self.assertEqual(mgr._current_cache_bytes, 0)
                self._assert_budget_held(mgr)
            finally:
                await mgr.close()

    async def test_rewind_after_the_fetch_ttl_costs_zero_provider_bytes(self) -> None:
        """(c) The rewind itself: no second trip, no fresh block accounting."""
        blocks = 6
        with VirtualClock() as clock:
            mgr = _mgr()
            try:
                await self._read(mgr, 0, blocks * BLOCK)
                self.assertEqual(self._blocks(), list(range(blocks)))

                clock.advance(100)                   # rewind #1, still inside the TTL
                await self._read(mgr, 0, blocks * BLOCK)
                self.assertEqual(self._blocks(), list(range(blocks)))

                clock.advance(250)                   # 350 s past the fetch, 150 s past the hold
                before = self._totals()
                got = await self._read(mgr, 0, blocks * BLOCK)

                self.assertEqual(len(got), blocks * BLOCK)
                self.assertEqual(self._blocks(), list(range(blocks)),
                                 "a rewind re-purchased resident blocks")
                t = self._totals()
                self.assertEqual(t["block_completed_bytes"]
                                 - before["block_completed_bytes"], 0)
                self.assertEqual(t["cache_hit_bytes"]
                                 - before["cache_hit_bytes"], blocks * BLOCK)
                self.assertEqual(t["provider_payload_bytes"]
                                 - before["provider_payload_bytes"], 0)
                self._assert_budget_held(mgr)
            finally:
                await mgr.close()

    async def test_background_read_records_no_new_deadline(self) -> None:
        """Prewarm/scan reuse stays cheap for RAM: the fetch anchor keeps owning it."""
        with VirtualClock() as clock:
            mgr = _mgr()
            try:
                fetched_at = clock.t
                await self._read(mgr, 0, BLOCK)
                clock.advance(100)
                before = self._totals()

                got = await self._read(mgr, 0, BLOCK, background=True)

                self.assertEqual(len(got), BLOCK)
                self.assertEqual(self._totals()["provider_payload_bytes"],
                                 before["provider_payload_bytes"])
                self.assertEqual(mgr._cache[(KEY, 0)].expires_at, fetched_at + TTL)

                clock.advance(TTL + 1 - (clock.t - fetched_at))   # one second past t0 + TTL
                mgr._evict_unpinned_locked(0)
                self.assertNotIn((KEY, 0), mgr._cache)
                self._assert_budget_held(mgr)
            finally:
                await mgr.close()

    async def test_superseded_reader_does_not_hold_the_window_it_left(self) -> None:
        """(e) A reader whose session seeked away serves what is resident, holds nothing."""
        with VirtualClock() as clock:
            mgr = _mgr(read_ahead_bytes=4 * BLOCK)
            try:
                fetched_at = clock.t
                gen_a = mgr.stream(KEY, 0, None, FILE, self._fetch(), job_key="acc",
                                   account_id="acc", playback_session_id="s1")
                first = await asyncio.wait_for(gen_a.__anext__(), timeout=5)
                self.assertEqual(len(first), BLOCK)
                await _settle()                      # read-ahead blocks 1..4 land
                resident = sorted(blk for key, blk in mgr._cache if key == KEY)
                self.assertGreater(len(resident), 1)

                clock.advance(100)
                requests_at_seek = len(self.requests)
                gen_b = mgr.stream(KEY, 20 * BLOCK, BLOCK, FILE, self._fetch(),
                                   job_key="acc", account_id="acc",
                                   playback_session_id="s1")   # viewer seeks ahead
                await asyncio.wait_for(gen_b.__anext__(), timeout=5)
                await _settle()

                drained = []
                while len(drained) < len(resident) + 2:
                    try:
                        drained.append(await asyncio.wait_for(gen_a.__anext__(), timeout=5))
                    except (StopAsyncIteration, asyncio.TimeoutError):
                        break
                    await _settle()
                self.assertTrue(drained, "the abandoned reader stopped mid-window")
                for blk in resident:
                    if (KEY, blk) in mgr._cache:
                        self.assertEqual(mgr._cache[(KEY, blk)].expires_at, fetched_at + TTL,
                                         f"abandoned block {blk} was held open")

                abandoned = [blk for blk in self._blocks()[requests_at_seek:]
                             if 5 <= blk <= 19]
                self.assertEqual([], abandoned, "a superseded reader re-opened its old window")

                clock.advance(TTL)                   # t0 + TTL + 100: all of it is idle now
                mgr._evict_unpinned_locked(0)
                for blk in resident:
                    self.assertNotIn((KEY, blk), mgr._cache)
                self._assert_budget_held(mgr)
                await gen_a.aclose()
                await gen_b.aclose()
            finally:
                await mgr.close()


if __name__ == "__main__":
    unittest.main()
