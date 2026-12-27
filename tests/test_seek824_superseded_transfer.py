"""SEEK-824: transfer after a cancelled/superseded seek window.

Covers the real resolver seek path — a newer window registered for the same
(file, playback session) retires the previous one — and pins the contract the
optimisation depends on:

* an abandoned reader still delivers the blocks it already paid for (its cached
  tail), then ends cleanly instead of re-opening the window it was evicted from;
* no new provider request is ever issued for a block the session left behind;
* independent subscribers (other sessions, other accounts, no-session and
  background streams) keep streaming, and shared in-flight blocks survive a
  subscriber leaving;
* HTTP Range bytes stay exact, including unaligned ranges;
* the RAM budget invariants (pin counts, inflight reservation, job/session
  registries) hold after a seek burst.

Every fake fetch is gated on an explicit event: no network, no media, no timers.
"""

from __future__ import annotations

import asyncio
import unittest

from resolver.telegram_stream import ParallelTelegramStreamManager

BLOCK = 1024
READ_AHEAD_BLOCKS = 4
TOTAL_BLOCKS = 120
TOTAL = BLOCK * TOTAL_BLOCKS
KEY = "tg:chan:1:doc:122880"


def byte_at(position: int) -> int:
    return (position * 13 + 7) % 251


def data(offset: int, length: int) -> bytes:
    """Content as a function of absolute position, so block slicing is exact."""
    return bytes(byte_at(offset + i) for i in range(length))


class GatedFetch:
    """Fake provider: blocks in ``auto`` complete at once, the rest wait on a gate."""

    def __init__(self, auto=(), hang=()):
        self.requests: list[tuple[int, int]] = []
        self.auto = set(auto)
        self.hang = set(hang)
        self.gates: dict[int, asyncio.Event] = {}
        self.cancelled: list[int] = []
        self.inflight: list[int] = []
        self.max_inflight = 0

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        self.requests.append((offset, length))
        self.inflight.append(blk)
        self.max_inflight = max(self.max_inflight, len(self.inflight))
        gate = self.gates.setdefault(blk, asyncio.Event())
        if blk in self.auto and blk not in self.hang:
            gate.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(blk)
            raise
        finally:
            self.inflight.remove(blk)
        return data(offset, length)

    def release(self, blk: int) -> None:
        self.gates.setdefault(blk, asyncio.Event()).set()

    @property
    def blocks(self) -> list[int]:
        return [offset // BLOCK for offset, _ in self.requests]

    def bytes_total(self) -> int:
        return sum(length for _, length in self.requests)

    def window(self, lo: int, hi: int, since: int = 0) -> list[int]:
        return [blk for blk in self.blocks[since:] if lo <= blk <= hi]


def manager(**overrides) -> ParallelTelegramStreamManager:
    cfg = {
        "workers": 1,
        "global_workers": 2,
        "block_size": BLOCK,
        "read_ahead_bytes": BLOCK * READ_AHEAD_BLOCKS,
        "max_cache_bytes": BLOCK * 60,
        "cache_ttl_seconds": 120,
    }
    cfg.update(overrides)
    return ParallelTelegramStreamManager(**cfg)


async def settle(steps: int = 300) -> None:
    """Let every ready callback run; no wall-clock timers are involved."""
    for _ in range(steps):
        await asyncio.sleep(0)


async def _next(gen):
    return await asyncio.wait_for(gen.__anext__(), timeout=5)


async def pull(gen, out: list, count: int) -> bool:
    """Take up to ``count`` chunks; False when the stream ended earlier."""
    for _ in range(count):
        try:
            out.append(await _next(gen))
        except StopAsyncIteration:
            return False
    return True


async def drain(gen, out: list, limit: int = 2 * TOTAL_BLOCKS) -> None:
    await pull(gen, out, limit)


class SeekCancellationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mgr = manager()

    async def asyncTearDown(self):
        await self.mgr.close()

    # -- reproduction: transfer that outlives the cancelled window -----------

    async def test_superseded_reader_never_re_fetches_the_abandoned_window(self):
        """The window a session left behind must not be re-opened by its old reader."""
        fetch = GatedFetch(auto=range(0, 7))
        out_a: list[bytes] = []
        gen_a = self.mgr.stream(KEY, 0, None, TOTAL, fetch, job_key="acc1",
                               account_id="acc1", playback_session_id="s1")
        assert await pull(gen_a, out_a, 3)          # blocks 0..2, prefetch 3..6 queued
        await settle()
        self.assertEqual(list(range(0, 7)), fetch.blocks)
        requests_at_seek = len(fetch.requests)

        # Viewer seeks far ahead inside the same playback session.
        out_b: list[bytes] = []
        gen_b = self.mgr.stream(KEY, BLOCK * 50, BLOCK * 3, TOTAL, fetch, job_key="acc1",
                               account_id="acc1", playback_session_id="s1")
        fetch.release(50)
        assert await pull(gen_b, out_b, 1)
        await settle()

        # The abandoned response task is still being driven (open keep-alive socket).
        await drain(gen_a, out_a)

        self.assertEqual([], fetch.window(7, 49, since=requests_at_seek))
        self.assertEqual([], [blk for blk in fetch.blocks[requests_at_seek:] if blk > 52])
        self.assertEqual(data(0, BLOCK * 7), b"".join(out_a))
        await gen_a.aclose()
        await gen_b.aclose()

    async def test_abandoned_reader_still_delivers_the_blocks_it_already_paid_for(self):
        """Resident blocks are served for free; only provider work stops."""
        fetch = GatedFetch(auto=range(0, 5))
        out: list[bytes] = []
        gen = self.mgr.stream(KEY, 0, None, TOTAL, fetch, job_key="acc1",
                             account_id="acc1", playback_session_id="s1")
        assert await pull(gen, out, 5)
        for blk in range(5, 9):
            fetch.release(blk)                      # prefetch window becomes resident
            await settle()
        self.assertEqual(5, len(out))
        requests_at_seek = len(fetch.requests)

        other = self.mgr.stream(KEY, BLOCK * 80, BLOCK * 2, TOTAL, fetch, job_key="acc1",
                               account_id="acc1", playback_session_id="s1")
        fetch.release(80)
        assert await pull(other, [], 1)
        await settle()

        tail: list[bytes] = []
        assert await pull(gen, tail, 4)             # prefetched, already resident
        await drain(gen, tail)                      # then it stops on its own
        self.assertEqual(data(0, BLOCK * 9), b"".join(out + tail))
        self.assertEqual([], fetch.window(9, 79, since=requests_at_seek))
        await gen.aclose()
        await other.aclose()

    async def test_rapid_seeks_leave_only_the_live_window_fetching(self):
        """SEEK45-style burst: every superseded window stops, the last one plays."""
        fetch = GatedFetch(auto=list(range(0, 5)) + list(range(30, 35)) + list(range(60, 65)))
        readers = []
        for blk in (0, 30, 60):
            out: list[bytes] = []
            gen = self.mgr.stream(KEY, BLOCK * blk, None, TOTAL, fetch, job_key="acc1",
                                 account_id="acc1", playback_session_id="burst")
            assert await pull(gen, out, 1)
            await settle()
            readers.append((blk, gen, out))

        requests_before_live = len(fetch.requests)
        live_out: list[bytes] = []
        live = self.mgr.stream(KEY, BLOCK * 100, BLOCK * 4, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id="burst")
        for blk in range(100, 104):
            fetch.release(blk)
            assert await pull(live, live_out, 1)
        for start, gen, out in readers:
            await drain(gen, out)
        await settle()

        self.assertEqual([], fetch.window(0, 99, since=requests_before_live))
        self.assertEqual([100, 101, 102, 103], sorted(set(fetch.blocks[requests_before_live:])))
        self.assertEqual(data(BLOCK * 100, BLOCK * 4), b"".join(live_out))
        for start, gen, out in readers:
            self.assertEqual(data(BLOCK * start, BLOCK * 5), b"".join(out))
            self.assertEqual(5, len(out), "abandoned window kept fetching past its tail")
        for _, gen, _ in readers:
            await gen.aclose()
        await live.aclose()

    # -- independent subscribers and shared blocks ---------------------------

    async def test_other_playback_session_is_not_stopped(self):
        """A seek in session s1 must not retire the window of session s2."""
        fetch = GatedFetch(auto=range(0, 80))
        out1: list[bytes] = []
        out2: list[bytes] = []
        gen1 = self.mgr.stream(KEY, 0, BLOCK * 8, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id="s1")
        gen2 = self.mgr.stream(KEY, BLOCK * 10, BLOCK * 8, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id="s2")
        assert await pull(gen1, out1, 1)
        assert await pull(gen2, out2, 1)

        seeker = self.mgr.stream(KEY, BLOCK * 60, BLOCK * 2, TOTAL, fetch, job_key="acc1",
                                account_id="acc1", playback_session_id="s1")
        assert await pull(seeker, [], 1)
        await settle()

        # The unrelated session keeps its complete range; only s1's old reader retires.
        await drain(gen2, out2)
        self.assertEqual(data(BLOCK * 10, BLOCK * 8), b"".join(out2))
        self.assertEqual(8, len(out2))
        await drain(gen1, out1)
        self.assertLess(len(out1), 8, "superseded reader was not retired")
        self.assertEqual(data(0, sum(map(len, out1))), b"".join(out1))
        for gen in (gen1, gen2, seeker):
            await gen.aclose()

    async def test_shared_block_is_not_cancelled_when_the_other_subscriber_leaves(self):
        """Two readers of one job: one leaving must not abort the shared download."""
        self.mgr = manager(workers=2, global_workers=4)
        fetch = GatedFetch(auto=range(1, 40), hang={0})
        out1: list[bytes] = []
        out2: list[bytes] = []
        gen1 = self.mgr.stream(KEY, 0, BLOCK * 4, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id="s1")
        task1 = asyncio.create_task(pull(gen1, out1, 1))
        await settle()
        gen2 = self.mgr.stream(KEY, 0, BLOCK * 4, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id="s2")
        task2 = asyncio.create_task(pull(gen2, out2, 1))
        await settle()
        self.assertEqual([0, 1, 2, 3], fetch.blocks)   # block 0 fetched once, two readers
        job_key = (f"{KEY}::acc1", 0)
        self.assertIn(job_key, self.mgr._jobs)

        # s1 seeks away while the shared block is still downloading.
        seeker = self.mgr.stream(KEY, BLOCK * 40, BLOCK, TOTAL, fetch, job_key="acc1",
                                account_id="acc1", playback_session_id="s1")
        fetch.release(40)
        assert await pull(seeker, [], 1)
        await settle()
        self.assertEqual([], fetch.cancelled, "shared in-flight fetch was aborted")
        self.assertIn(job_key, self.mgr._jobs, "shared job was dropped with one reader left")

        fetch.release(0)
        await asyncio.gather(task1, task2, return_exceptions=True)
        self.assertEqual(data(0, BLOCK), b"".join(out1))
        self.assertEqual(data(0, BLOCK), b"".join(out2))
        for gen in (gen1, gen2, seeker):
            await gen.aclose()

    async def test_stream_without_playback_session_keeps_its_full_range(self):
        """No session id means no declared supersession: behaviour is unchanged."""
        fetch = GatedFetch(auto=range(0, TOTAL_BLOCKS))
        out: list[bytes] = []
        gen = self.mgr.stream(KEY, 0, BLOCK * 12, TOTAL, fetch, job_key="acc1",
                             account_id="acc1")
        await drain(gen, out)
        self.assertEqual(data(0, BLOCK * 12), b"".join(out))
        self.assertEqual(12, len(out))
        await gen.aclose()

    async def test_background_stream_is_not_retired_by_a_viewer_seek(self):
        """Prewarm/background work keeps its window; only viewer sessions supersede."""
        fetch = GatedFetch(auto=range(0, TOTAL_BLOCKS))
        bg_out: list[bytes] = []
        bg = self.mgr.stream(KEY, 0, BLOCK * 10, TOTAL, fetch, job_key="acc1",
                            account_id="acc1", background=True)
        task = asyncio.create_task(drain(bg, bg_out))
        await settle()
        viewer = self.mgr.stream(KEY, BLOCK * 60, BLOCK, TOTAL, fetch, job_key="acc1",
                                account_id="acc1", playback_session_id="s1")
        assert await pull(viewer, [], 1)
        await asyncio.wait_for(task, timeout=5)
        self.assertEqual(data(0, BLOCK * 10), b"".join(bg_out))
        await bg.aclose()
        await viewer.aclose()

    # -- HTTP Range contract -------------------------------------------------

    async def test_unaligned_range_bytes_and_chunk_shape_are_unchanged(self):
        """Partial blocks at both ends must still be sliced exactly."""
        fetch = GatedFetch(auto=range(0, TOTAL_BLOCKS))
        offset, length = 1500, 3500
        out: list[bytes] = []
        gen = self.mgr.stream(KEY, offset, length, TOTAL, fetch, job_key="acc1",
                             account_id="acc1", playback_session_id="s1")
        assert await pull(gen, out, 4)
        self.assertEqual([548, 1024, 1024, 904], [len(c) for c in out])
        self.assertEqual(data(offset, length), b"".join(out))
        await gen.aclose()

    async def test_live_window_serves_its_whole_range_after_a_supersession(self):
        """The viewer that seeked is never truncated by the reader it replaced."""
        fetch = GatedFetch(auto=range(0, TOTAL_BLOCKS))
        stale_out: list[bytes] = []
        stale = self.mgr.stream(KEY, 0, BLOCK * 20, TOTAL, fetch, job_key="acc1",
                               account_id="acc1", playback_session_id="s1")
        assert await pull(stale, stale_out, 2)

        live_out: list[bytes] = []
        live = self.mgr.stream(KEY, BLOCK * 12, BLOCK * 6, TOTAL, fetch, job_key="acc1",
                              account_id="acc1", playback_session_id="s1")
        await drain(live, live_out)
        self.assertEqual(data(BLOCK * 12, BLOCK * 6), b"".join(live_out))
        self.assertEqual(6, len(live_out))
        await stale.aclose()
        await live.aclose()

    # -- invariants ----------------------------------------------------------

    async def test_foreign_consumer_token_stays_inert(self):
        """Tokens that are not ``_Consumer`` (unit-test doubles, bare ``object()``)
        must not trip the supersession check: prefetch scheduling has to work."""
        fetch = GatedFetch(auto=range(0, TOTAL_BLOCKS))
        entry, job, from_cache, owns_pin = await self.mgr._acquire_block(
            KEY, "acc1", 0, TOTAL, fetch, object(), {}, 4, READ_AHEAD_BLOCKS,
        )
        self.assertIsNotNone(entry)
        self.assertFalse(from_cache)
        self.assertTrue(owns_pin, "a demand reader must own the pin its job was granted")
        self.assertEqual(data(0, BLOCK), entry.data)
        await settle()
        self.assertEqual([0, 1, 2, 3, 4], fetch.blocks,
                         "prefetch scheduling was disabled by the guard")

    async def test_budget_and_registry_invariants_survive_a_seek_burst(self):
        fetch = GatedFetch(auto=range(0, TOTAL_BLOCKS))
        gens = []
        for blk in (0, 25, 50, 75):
            out: list[bytes] = []
            gen = self.mgr.stream(KEY, BLOCK * blk, BLOCK * 8, TOTAL, fetch,
                                 job_key="acc1", account_id="acc1",
                                 playback_session_id="s1")
            await pull(gen, out, 2)
            gens.append(gen)
        for gen in gens:
            await gen.aclose()
        await settle()

        self.assertGreaterEqual(
            min((e.pinned_count for e in self.mgr._cache.values()), default=0), 0,
            "a negative pin makes a cache entry unevictable")
        self.assertEqual(0, sum(e.pinned_count for e in self.mgr._cache.values()))
        self.assertEqual(0, self.mgr._reserved_inflight_bytes)
        self.assertLessEqual(self.mgr._current_cache_bytes, self.mgr.max_cache_bytes)
        self.assertEqual({}, dict(self.mgr._session_streams))
        self.assertEqual({}, dict(self.mgr._active_streams_by_key))
        self.assertEqual({}, self.mgr._key_worker_limits)
        self.assertEqual({}, dict(self.mgr._jobs))

    async def test_request_validation_and_close_contracts_are_untouched(self):
        fetch = GatedFetch(auto=range(0, 60))

        async def expect_value_error(gen):
            with self.assertRaises(ValueError):
                await _next(gen)

        await expect_value_error(self.mgr.stream("", 0, 10, TOTAL, fetch))
        await expect_value_error(self.mgr.stream(KEY, -1, 10, TOTAL, fetch))
        await expect_value_error(self.mgr.stream(KEY, 0, -1, TOTAL, fetch))
        await expect_value_error(self.mgr.stream(KEY, 0, 10, -1, fetch))

        await self.mgr.close()
        with self.assertRaises(RuntimeError):
            await _next(self.mgr.stream(KEY, 0, 10, TOTAL, fetch))

    async def test_disconnect_during_fetch_stops_provider_work_for_that_window(self):
        """Reader cancelled while its demand block downloads: nothing further is pulled."""
        fetch = GatedFetch(hang={0})
        out: list[bytes] = []
        gen = self.mgr.stream(KEY, 0, BLOCK * 10, TOTAL, fetch, job_key="acc1",
                             account_id="acc1", playback_session_id="s1")
        task = asyncio.create_task(drain(gen, out))
        await settle()
        self.assertEqual([0], fetch.blocks)

        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gen.aclose()
        await settle()

        self.assertEqual([0], fetch.blocks, "provider work continued after disconnect")
        self.assertEqual([0], fetch.cancelled)
        self.assertEqual(0, self.mgr._reserved_inflight_bytes)
        self.assertEqual({}, dict(self.mgr._session_streams))


if __name__ == "__main__":
    unittest.main()
