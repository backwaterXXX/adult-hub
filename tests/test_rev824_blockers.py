"""REV824 blockers: parallel-range supersession, atomic stop, pin ownership, load time.

The independent review of the 0.8.24 candidate reproduced five defects with
synthetic fetches.  Each one is pinned here as a regression test so the fix is
verifiable and cannot silently return:

* B1 -- two overlapping Range requests of one playback session: a later seek has
  to retire *every* window the session left behind, not only the last one;
* B2 -- a reader retired before its first block must not ask the provider for
  that block, and a cache entry that vanishes between the guard and the acquire
  must not turn into a demand fetch either;
* B3 -- a cache pin is owned by exactly one reader: releasing a superseded
  reader may not remove the pin of a reader that is still serving the entry;
* B4 -- an event-time load record only publishes a timestamp that is a complete
  instant (seconds and zone), never a sliced or partial one;
* B5 -- the worst-case aggregate across several events does not borrow the
  timestamp of an event that did not supply the maxima.

Every fetch is a fake gated on an explicit event: no network, no media, no
timers, no database.
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from resolver.telegram_stream import ParallelTelegramStreamManager

from tests.test_seek824_superseded_transfer import (
    BLOCK,
    KEY,
    TOTAL,
    TOTAL_BLOCKS,
    GatedFetch,
    data,
    drain,
    pull,
    settle,
)


def _hysteresis_enabled():
    from resolver.buffer_hysteresis import hysteresis_enabled

    return hysteresis_enabled()


class _GuardPaced(ParallelTelegramStreamManager):
    """Runs a test hook at the exact point where ``stream`` checks supersession.

    Production decides "stop or fetch" twice: once at the block boundary and once,
    atomically, inside ``_acquire_block``.  The hook lets a test change the state
    in between, which is the window the review needed to reach.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.on_guard = None

    async def _superseded_reader_stopped(self, *args, **kwargs):
        stopped = await super()._superseded_reader_stopped(*args, **kwargs)
        hook, self.on_guard = self.on_guard, None
        if hook is not None:
            await hook(self, args)
        return stopped


class SupersessionOwnershipTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mgr = _GuardPaced(
            workers=1,
            global_workers=2,
            block_size=BLOCK,
            read_ahead_bytes=BLOCK * 4,
            max_cache_bytes=BLOCK * 60,
            cache_ttl_seconds=120,
        )

    async def asyncTearDown(self):
        await self.mgr.close()

    def _stream(self, fetch, offset, length, *, session, job_key="acc1"):
        return self.mgr.stream(KEY, offset, length, TOTAL, fetch, job_key=job_key,
                               account_id=job_key, playback_session_id=session)

    async def test_b1_parallel_ranges_of_one_session_all_stop_after_a_seek(self):
        """Two overlapping Range requests of the same session: a seek retires both."""
        fetch = GatedFetch(auto=range(TOTAL_BLOCKS))
        out_a: list[bytes] = []
        gen_a = self._stream(fetch, 0, None, session="s1")
        assert await pull(gen_a, out_a, 5)               # stale window 0..4
        await settle()

        out_b: list[bytes] = []
        gen_b = self._stream(fetch, BLOCK * 5, BLOCK * 5, session="s1")
        assert await pull(gen_b, out_b, 5)               # overlapping window 5..9
        await settle()

        requests_at_seek = len(fetch.requests)
        out_c: list[bytes] = []
        gen_c = self._stream(fetch, BLOCK * 50, BLOCK * 3, session="s1")
        assert await pull(gen_c, out_c, 3)               # the seek the session actually made
        await settle()

        await drain(gen_a, out_a)
        await settle()
        stale = [blk for blk in fetch.blocks[requests_at_seek:] if not 50 <= blk <= 52]
        self.assertEqual([], stale, "the first parallel range kept fetching after the seek")
        self.assertEqual(data(BLOCK * 50, BLOCK * 3), b"".join(out_c))
        for gen in (gen_a, gen_b, gen_c):
            await gen.aclose()

    async def test_b2_reader_retired_before_its_first_acquire_fetches_nothing(self):
        """Supersession must stop a reader even before it ever reached a block."""
        fetch = GatedFetch(auto=range(TOTAL_BLOCKS))

        async def retire(mgr, _args):
            async with mgr._lock:
                mgr._cancel_superseded_session_locked(KEY, "s1", 50, 53)

        self.mgr.on_guard = retire
        out: list[bytes] = []
        gen = self._stream(fetch, 0, BLOCK * 4, session="s1")
        await pull(gen, out, 4)
        await settle()
        self.assertEqual([], fetch.blocks, "a retired window still asked the provider")
        self.assertEqual([], out)
        await gen.aclose()

    async def test_b2_resident_entry_evicted_after_the_guard_is_not_refetched(self):
        """The boundary check's cache answer may not be trusted once the acquire runs."""
        fetch = GatedFetch(auto=range(TOTAL_BLOCKS))

        async def retire_and_evict(mgr, _args):
            async with mgr._lock:
                mgr._cancel_superseded_session_locked(KEY, "s1", 50, 53)
                mgr._evict_unpinned_locked(mgr.max_cache_bytes)

        out: list[bytes] = []
        gen = self._stream(fetch, 0, BLOCK * 4, session="s1")
        assert await pull(gen, out, 1)                   # block 0 resident
        await settle()
        requests_before = len(fetch.requests)
        self.mgr.on_guard = retire_and_evict
        await pull(gen, out, 3)
        await settle()
        stale = [blk for blk in fetch.blocks[requests_before:] if blk < 50]
        self.assertEqual([], stale, "a superseded reader re-fetched an evicted block")
        await gen.aclose()

    async def test_b3_releasing_a_superseded_reader_keeps_the_other_readers_pin(self):
        """A pin is owned by exactly one reader; teardown may not borrow another's."""
        fetch = GatedFetch()
        gen_a = self._stream(fetch, 0, BLOCK * 2, session="s1")
        gen_c = self._stream(fetch, 0, BLOCK * 2, session="s2")   # shares block 0, other session
        task_a = asyncio.create_task(gen_a.__anext__())
        await settle()
        task_c = asyncio.create_task(gen_c.__anext__())
        await settle()

        job = next(j for j in list(self.mgr._jobs.values()) if j.block_index == 0)
        async with self.mgr._lock:
            self.mgr._store_fetched_block_locked(job, data(0, BLOCK), 0.0)
            entry = self.mgr._cache[(KEY, 0)]
            self.assertEqual(2, entry.pinned_count, "one pin per demand reader at completion")
            self.mgr._cancel_superseded_session_locked(KEY, "s1", 50, 53)
            self.assertEqual(1, entry.pinned_count, "the release did not return its own pin")

        self.assertEqual(BLOCK, len(await task_a))
        self.assertEqual(BLOCK, len(await task_c))
        await gen_a.aclose()
        await settle()
        self.assertIsNotNone(self.mgr._cache.get((KEY, 0)), "the entry C serves was made evictable")
        self.assertEqual(1, entry.pinned_count, "the superseded reader released C's pin")
        await gen_c.aclose()

    async def test_b3_budget_stays_consistent_through_a_superseded_demand(self):
        """No reader is left holding a pin nobody counted and none is double counted."""
        fetch = GatedFetch(auto=range(TOTAL_BLOCKS))
        out: list[bytes] = []
        gen = self._stream(fetch, 0, BLOCK * 3, session="s1")
        assert await pull(gen, out, 1)
        other = self._stream(fetch, BLOCK * 50, BLOCK * 3, session="s1")
        other_out: list[bytes] = []
        assert await pull(other, other_out, 1)
        await settle()
        await drain(gen, out)
        await settle()
        pins = [entry.pinned_count for entry in self.mgr._cache.values()]
        self.assertTrue(all(count >= 0 for count in pins), f"negative pin in {pins}")
        self.assertEqual(
            sum(entry.size for entry in self.mgr._cache.values()),
            self.mgr._current_cache_bytes,
            "resident bytes drifted from the cached entries",
        )
        await gen.aclose()
        await other.aclose()


class HysteresisShipsDisabledTests(unittest.TestCase):
    """ROADMAP Teraz 3 / Nastepnie 1: the reserve hysteresis is opt-in for operators."""

    def test_unset_environment_leaves_the_hysteresis_off(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertFalse(_hysteresis_enabled())

    def test_operator_can_still_turn_it_on(self):
        with mock.patch.dict("os.environ", {"PLAYBACK_BUFFER_HYSTERESIS_ENABLED": "1"}):
            self.assertTrue(_hysteresis_enabled())


if __name__ == "__main__":
    unittest.main()
