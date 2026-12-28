"""BUFPORT-2812: a held reserve must not force a second stream worker (0.8.31 seams).

``buffer-result.md`` counted the damage in a 3 h soak: the plan asked for one worker and two ran
in 30 018 of 42 200 samples, ten reads hung and upstream errors rose 29 % -- all of it in the arm
carrying the pin, none of it in the arm with the fix.  That evidence was collected on ``0.8.26``.
These cases keep the same failure detectable in a couple of seconds on the released tree, so a
repeat soak is not the only thing standing between a regression and production.

Nothing is tuned here: the pool is exactly one window, the worker bound is the plan's own number,
and the read bounds are the manager's own ``download_timeout_seconds`` /
``demand_wait_deadline_seconds``.  The scenarios are the soak's shape -- a deep sample for one film,
another viewer occupying the pool, then an unchanged window under memory pressure and a provider
that stops answering -- driven through the live ``ParallelTelegramStreamManager``, and the cases
assert at three layers: the committed plan, the live admission gate, and abandoned attempts.
The flag is set in this test process only.
"""

from __future__ import annotations

import asyncio
import os
import time
import unittest
from unittest.mock import patch

from resolver.telegram_stream import ParallelTelegramStreamManager

ENV_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"
BLOCK = 8192
WINDOW_BLOCKS = 4
TOTAL = BLOCK * 400
BITRATE_BPS = 10_000_000
# Two admitted attempts only overlap while the provider is still talking; this is the soak's
# "live but slow link", not a race window picked to make an assertion pass.
SLOW_ANSWER_S = 0.02
# Longer than download_timeout_seconds, so a stalled attempt really is detached rather than
# awaited, and short enough that the test does not sit on a dead connection.
SILENT_S = 0.9
READ_CEILING_S = 3.0
KEY = "tg:film:1"
OTHER_KEY = "tg:film:2"
FILL_KEY = "tg:film:3"


def data(offset: int, length: int) -> bytes:
    return bytes(((offset + i) * 7 + 3) % 256 for i in range(length))


class Provider:
    """Fake Telegram: per-block behaviour chosen by the case, concurrency measured."""

    def __init__(self, *, slow=(), silent=(), probe=None):
        self.slow = set(slow)
        self.silent = set(silent)
        self.probe = probe
        self.probe_samples: list[int] = []
        self.blocks: list[int] = []
        self.inflight = 0
        self.peak_inflight = 0
        self.teardown_ignored = 0

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        self.blocks.append(blk)
        self.inflight += 1
        self.peak_inflight = max(self.peak_inflight, self.inflight)
        if self.probe is not None:
            # Read while the attempt is admitted, not after the stream closed and released its
            # per-key bound.
            bound = self.probe()
            if bound is not None:
                self.probe_samples.append(bound)
        try:
            if blk in self.silent:
                # A dead connection: no chunk arrives, and teardown is not honoured for longer
                # than the manager's own wait -- which is what makes it an orphan fetch instead
                # of a retry, and an orphan count a process-wide statement. The poll interval is
                # only how long an ignored teardown lingers, never a threshold being asserted.
                until = time.monotonic() + SILENT_S
                while time.monotonic() < until:
                    try:
                        await asyncio.sleep(0.05)
                    except asyncio.CancelledError:
                        self.teardown_ignored += 1
                raise asyncio.CancelledError
            if blk in self.slow:
                await asyncio.sleep(SLOW_ANSWER_S)
            return data(offset, length)
        finally:
            self.inflight -= 1


def manager(**overrides) -> ParallelTelegramStreamManager:
    cfg = {
        "workers": 2,
        "global_workers": 2,
        "block_size": BLOCK,
        "read_ahead_bytes": BLOCK * WINDOW_BLOCKS,
        # One window is the whole ring: the memory_pressure regime the dwell exists in, and the
        # regime in which an unasked-for second attempt has to be paid for in bytes.
        "max_cache_bytes": BLOCK * WINDOW_BLOCKS,
        "cache_ttl_seconds": 300,
        "download_timeout_seconds": 0.4,
        "timeout_retries": 0,
        "error_retries": 0,
        "block_resume_budget_seconds": 0.4,
        "demand_wait_deadline_seconds": READ_CEILING_S,
    }
    cfg.update(overrides)
    return ParallelTelegramStreamManager(**cfg)


class WorkerPinRegressionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.now = [1000.0]

    async def _read(self, mgr, key, provider, blocks, *, account_id="acct-pin") -> bytes:
        out: list[bytes] = []
        gen = mgr.stream(key, 0, BLOCK * blocks, TOTAL, provider, account_id=account_id)
        try:
            for _ in range(blocks):
                out.append(await gen.__anext__())
        finally:
            await gen.aclose()
        return b"".join(out)

    async def _deep_sample_then_occupied_pool(
        self, mgr, key: str, *, pool_blocks: int, occupant: str
    ):
        """Reproduce the soak's precondition on the live manager.

        A bad stretch of the link earns the whole window and every worker the manager has, while
        the pool still has room for it; another viewer then fills the pool, and the watched film
        keeps its deep reserve until the dwell retires it.  From there every sample asks for the
        same window with a single worker -- which is the situation the pin survived in, and the
        numbers come from the manager's own plan and configuration rather than from constants.
        """
        ring = max(1, mgr.max_cache_bytes // mgr.block_size)
        mgr._reserve._clock = lambda: self.now[0]
        mgr._reserve.retire_dwell_seconds = 600.0
        mgr._key_instability[key] = 1.0
        mgr._key_throughput_bps[key] = float(BITRATE_BPS)
        deep = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=BITRATE_BPS)
        self.assertEqual(
            (deep.read_ahead_blocks, deep.stream_workers), (WINDOW_BLOCKS, mgr.workers),
            "an unstable link is exactly the sample that earns the widest window",
        )
        mgr._key_instability[occupant] = 1.0
        got = await self._read(mgr, occupant, Provider(), pool_blocks, account_id="acct-other")
        self.assertEqual(got, data(0, BLOCK * pool_blocks), "the other viewer keeps exact bytes")
        self.assertEqual(
            mgr._current_cache_bytes, BLOCK * min(pool_blocks, ring),
            "the pool holds what was just fetched",
        )
        mgr._key_instability[key] = 0.0
        mgr._key_throughput_bps[key] = float(BITRATE_BPS)
        pinned = mgr._reserve.peek(key)
        self.assertEqual(
            (pinned.read_ahead_blocks, pinned.stream_workers), (WINDOW_BLOCKS, mgr.workers),
            "the watched film still has its deep reserve",
        )
        return pinned

    async def test_the_committed_worker_count_follows_the_sample_not_the_hold(self) -> None:
        """An unchanged window is not a reason to keep a worker the link just gave up on."""
        mgr = manager()
        pinned = await self._deep_sample_then_occupied_pool(
            mgr, KEY, pool_blocks=WINDOW_BLOCKS, occupant=FILL_KEY
        )
        asked = mgr.compute_stream_buffer_plan(key=KEY, bitrate_bps=BITRATE_BPS)
        self.assertEqual(
            (asked.read_ahead_blocks, asked.stream_workers, asked.reason),
            (pinned.read_ahead_blocks, 1, "memory_pressure"),
            "the dwell's own regime: the window is unchanged and fewer workers are asked for",
        )
        held = mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=BITRATE_BPS)
        self.assertTrue(held.reason.endswith("+held"), "the byte hold is in play here")
        self.assertEqual(held.read_ahead_blocks, pinned.read_ahead_blocks)
        self.assertEqual(
            held.stream_workers, asked.stream_workers,
            "the dwell protects reserved bytes; releasing a worker is not the "
            "under-provisioning that costs a stall",
        )
        await mgr.close()

    async def test_a_real_byte_hold_still_holds_its_window_and_its_workers(self) -> None:
        """The fix must not smuggle in a disabled mechanism: bytes on hold stay on hold."""
        # A pool wider than the window leaves room the plan wants back, so this ask is a byte
        # decision under the dwell rather than a forced memory-pressure retire.
        mgr = manager(max_cache_bytes=BLOCK * 2 * WINDOW_BLOCKS)
        pinned = await self._deep_sample_then_occupied_pool(
            mgr, KEY, pool_blocks=3 * WINDOW_BLOCKS // 2, occupant=FILL_KEY
        )
        self.now[0] += 1.0  # the dwell has not elapsed

        asked = mgr.compute_stream_buffer_plan(key=KEY, bitrate_bps=BITRATE_BPS)
        self.assertNotIn(asked.reason, ("memory_pressure", "ceiling"),
                         "a forced retire is not what this case is about")
        self.assertLess(asked.read_ahead_blocks, pinned.read_ahead_blocks,
                        "the ask is to give bytes back")
        held = mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=BITRATE_BPS)
        self.assertTrue(held.reason.endswith("+held"))
        self.assertEqual(held.read_ahead_blocks, pinned.read_ahead_blocks,
                         "the shallower ask is refused until the dwell confirms it")
        self.assertEqual(held.stream_workers, mgr.workers,
                         "bytes that are genuinely held keep the concurrency that fills them")
        await mgr.close()

    async def test_one_file_never_runs_more_attempts_than_the_plan_asked_for(self) -> None:
        """The pinned worker is not cosmetic: two provider attempts for one film do overlap."""
        mgr = manager()
        await self._deep_sample_then_occupied_pool(
            mgr, KEY, pool_blocks=WINDOW_BLOCKS, occupant=FILL_KEY
        )
        asked = mgr.compute_stream_buffer_plan(key=KEY, bitrate_bps=BITRATE_BPS).stream_workers
        self.assertEqual(asked, 1, "a pool with no room asks for a single worker")

        slow = Provider(slow=range(TOTAL // BLOCK),
                        probe=lambda: mgr._key_worker_limits.get(KEY))
        got = await asyncio.wait_for(self._read(mgr, KEY, slow, 2 * WINDOW_BLOCKS),
                                     timeout=READ_CEILING_S)
        self.assertEqual(got, data(0, BLOCK * 2 * WINDOW_BLOCKS), "the reader keeps exact bytes")
        self.assertTrue(
            slow.probe_samples, "the live admission gate never published a per-key bound"
        )
        self.assertLessEqual(
            max(slow.probe_samples), asked,
            "the live admission gate has to agree with the sample, not with the stale hold",
        )
        self.assertLessEqual(
            slow.peak_inflight, asked,
            "the second concurrent attempt is the over-provisioning that cost the pinned arm "
            "its hung reads",
        )
        await mgr.close()

    async def test_a_silent_file_cannot_strand_the_whole_worker_pool(self) -> None:
        """Hangs: a stalled second attempt is the pool slot that does not come back."""
        mgr = manager()
        await self._deep_sample_then_occupied_pool(
            mgr, KEY, pool_blocks=WINDOW_BLOCKS, occupant=FILL_KEY
        )
        abandoned: list[str] = []
        detach = mgr._detach_fetch

        def spy(job, fetch_task, token):
            abandoned.append(job.key)
            return detach(job, fetch_task, token)

        mgr._detach_fetch = spy
        asked = mgr.compute_stream_buffer_plan(key=KEY, bitrate_bps=BITRATE_BPS).stream_workers
        self.assertEqual(asked, 1, "a pool with no room asks for a single worker")

        silent = Provider(silent=range(1, TOTAL // BLOCK),
                          probe=lambda: mgr._running_jobs_by_key.get(KEY, 0))
        stuck = asyncio.create_task(self._read(mgr, KEY, silent, WINDOW_BLOCKS))
        await asyncio.sleep(0.05)  # the pinned film has its window in flight
        began = time.monotonic()
        other = await asyncio.wait_for(
            self._read(mgr, OTHER_KEY, Provider(), 2, account_id="acct-third"),
            timeout=READ_CEILING_S,
        )
        third_wait = time.monotonic() - began
        await asyncio.gather(stuck, return_exceptions=True)
        # Let the abandoned attempt finish dying before teardown: otherwise the manager's
        # process-wide "provider is not honouring stream teardown" warning fires on the close of
        # an unrelated prefetch instead of describing what this case measured.
        settled = time.monotonic() + SILENT_S + 1.0
        while mgr._orphan_fetches and time.monotonic() < settled:
            await asyncio.sleep(0.05)
        await mgr.close()

        self.assertEqual(other, data(0, BLOCK * 2), "a third viewer was starved by one film")
        self.assertIn(KEY, abandoned, "the stall path was never exercised, so this case proves nothing")
        self.assertTrue(
            silent.probe_samples, "the live admission gate never counted this film's attempts"
        )
        self.assertLessEqual(
            max(silent.probe_samples), asked,
            "two live attempts of one film while the plan sized it at one: the second is what a "
            "stalled provider abandons, and an abandoned attempt is a pool slot nobody gets back",
        )
        self.assertLessEqual(
            third_wait, mgr.download_timeout_seconds,
            "a stalled film made another viewer wait longer than one provider attempt",
        )
        self.assertEqual(
            abandoned.count(OTHER_KEY), 0,
            "the pinned film's stall was paid for with another viewer's prefetch",
        )


if __name__ == "__main__":
    unittest.main()
