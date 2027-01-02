"""N2912-TTFB: cold versus warm first byte, on a clock the test owns.

The wall-clock seams (`tests/test_playback_startp95_phases.py`) can only assert ranges, so a
change of one block in the start path hides in machine noise.  Here `resolver.telegram_stream`
gets a clock this test drives: the module reads time only through `time.monotonic()` and waits
only for the retry backoff, so both can be handed over, and the link becomes a fair-share
server that moves that clock in fixed quanta.  Every number below is then an exact multiple of
the quantum: two runs of one tree agree byte for byte, and a difference between two runs can
only be a behaviour change.  Measured on 0.8.29/0.8.30/0.8.31/0.8.33 the arms are identical
(972 of 973 leaves, the exception being the version string), which is what makes "no
reproducible regression" a statement instead of a hope.

Arms: idle, a seek queue with an empty and a loaded pool, a scrub that jumps back into its own
buffer, a storm of abandoned seeks, a broken first block.  `DATABASE_URL` is empty, nothing
reads media or a volume, nothing prefetches another film, and the only bytes counted are the
ones the backend itself asked for.

    .venv/bin/python -B -m unittest tests.test_playback_ttfb_virtual_clock -v
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import types
import unittest
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault(
    "CONFIG_PATH", str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("PLAYBACK_PRIORITY_ENABLED", "true")
os.environ.setdefault("TELEGRAM_PARALLEL_STREAM_ENABLED", "true")
os.environ.setdefault("PLAYBACK_BUFFER_HYSTERESIS_ENABLED", "false")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The provider package is imported long before the first download on a served backend; without
# this the lazy import on the first resume would land inside the measured retry window.
import resolver.providers.telegram  # warm the lazy import before measurement
import resolver.telegram_proxy  # noqa: F401
from resolver import telegram_stream as ts
from resolver.providers.telegram_retry import BACKOFF_BASE_SECONDS

# Production shape, 8x smaller: 64 KiB blocks on a 16 MiB/s link is a 4 ms block, read-ahead 32
# blocks, cache 256 blocks.  The quantum is 1/8 of a block, so the most a ready task can be
# charged for "not being scheduled" is one quantum.
BLOCK = 64 * 1024
RATE = 16 << 20
BLOCK_SECONDS = BLOCK / RATE
QUANTUM = BLOCK_SECONDS / 8
TOTAL = 4096 * BLOCK
_DATA = bytes(range(256)) * 4096


def _payload(offset: int, length: int) -> bytes:
    rot = (offset * 7 + 3) % 256
    return (_DATA + _DATA)[rot:rot + length]


class VirtualClock:
    """`monotonic()` and every `await sleep()` in the process, driven by one counter.

    Restored on exit: `asyncio.sleep` is process-global, so leaving it patched would hand a
    fake clock to whatever test runs next in the same interpreter.
    """

    def __init__(self) -> None:
        self.t = 1000.0
        self._real_module = ts.time
        self._real_sleep = asyncio.sleep

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, delay=0, *args, **kwargs):
        remaining = float(delay or 0.0)
        while remaining > 0:
            step = min(QUANTUM, remaining)
            self.t += step
            remaining -= step
            await self._real_sleep(0)

    def __enter__(self) -> "VirtualClock":
        ts.time = types.SimpleNamespace(monotonic=self.monotonic)
        asyncio.sleep = self.sleep
        return self

    def __exit__(self, *exc) -> bool:
        ts.time = self._real_module
        asyncio.sleep = self._real_sleep
        return False


class Wire:
    """MTProto stand-in: a fair-share link of `RATE` bytes/s over the connections in flight.

    The clock moves only here.  A read that starts while N connections are already reading
    costs N times as long for the same bytes, which is what a bottleneck link does to a
    connection that arrives late, and it keeps the aggregate at `RATE` instead of letting each
    concurrent reader bill the whole link to itself.
    """

    def __init__(self) -> None:
        self.attempts: list[dict] = []
        self.fail_first: dict[int, int] = {}
        self.bytes_ok = 0
        self.bytes_wasted = 0
        self.inflight = 0

    async def _advance_to(self, target: float) -> None:
        while clock.t < target:
            await asyncio.sleep(min(QUANTUM, target - clock.t))
        await asyncio.sleep(0)

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        rec = {"blk": blk, "len": length, "t_start": clock.monotonic(), "failed": False}
        self.attempts.append(rec)
        self.inflight += 1
        try:
            broken = self.fail_first.get(blk, 0)
            tried = sum(1 for a in self.attempts if a["blk"] == blk)
            finish = rec["t_start"] + length / RATE * self.inflight
            if broken and tried <= broken:
                await self._advance_to(rec["t_start"] + (finish - rec["t_start"]) / 2)
                rec.update(failed=True, t_end=clock.monotonic())
                self.bytes_wasted += length
                raise ConnectionResetError("injected wire reset")
            await self._advance_to(finish)
            rec["t_end"] = clock.monotonic()
            self.bytes_ok += length
            return _payload(offset, length)
        except BaseException:
            rec.update(failed=True)
            rec.setdefault("t_end", clock.monotonic())
            raise
        finally:
            self.inflight -= 1


class Probe(ts.ParallelTelegramStreamManager):
    """The shipped manager plus two stamps: when a demand attached, and why a slot was refused."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.attached: dict[tuple, float] = {}
        self.denials = 0

    def _attach_demand_locked(self, key, job_key, cur_blk, *a, **k):
        job = super()._attach_demand_locked(key, job_key, cur_blk, *a, **k)
        if job is not None:
            self.attached[(f"{key}::{job_key}", cur_blk)] = clock.monotonic()
        return job

    def _can_start_job_locked(self, j) -> bool:
        ok = super()._can_start_job_locked(j)
        if not ok and not j.started and j.priority == 0:
            self.denials += 1
        return ok


def production(**over) -> Probe:
    kw = {"workers": 3, "global_workers": 6, "block_size": BLOCK,
          "read_ahead_bytes": 32 * BLOCK, "max_cache_bytes": 256 * BLOCK,
          "cache_ttl_seconds": 300, "download_timeout_seconds": 30.0,
          "timeout_retries": 1, "error_retries": 2,
          "block_resume_budget_seconds": 60.0, "demand_wait_deadline_seconds": 120.0}
    kw.update(over)
    return Probe(**kw)


def phases(eff, blk, t_open, t_first, wire, mgr) -> dict:
    """setup | queue | retry | read | deliver, additive to ttfb to within rounding."""
    mine = [a for a in wire.attempts if a["blk"] == blk and a["t_start"] >= t_open]
    landed = [a for a in mine if not a["failed"]]
    t_attach = mgr.attached.get((eff, blk), t_open)
    if not landed:                              # served from cache: no provider call at all
        return {"ttfb": t_first - t_open, "setup": t_attach - t_open, "queue": 0.0,
                "retry": 0.0, "read": 0.0, "deliver": t_first - t_attach, "cancelled": 0.0,
                "attempts": len(mine), "cached": not mine}
    win = landed[0]
    up_to = []
    for a in mine:
        up_to.append(a)
        if a is win:
            break
    retry = 0.0
    for prev, nxt in zip(up_to, up_to[1:]):
        # a read that reports its end after our byte landed is not part of our wait
        if "t_end" not in prev or prev["t_end"] > win["t_start"]:
            continue
        retry += (prev["t_end"] - prev["t_start"]) + (nxt["t_start"] - prev["t_end"])
    return {"ttfb": t_first - t_open, "setup": t_attach - t_open,
            "queue": mine[0]["t_start"] - t_attach,      # to the FIRST try, not the winning one
            "retry": retry,
            "read": win["t_end"] - win["t_start"], "deliver": t_first - win["t_end"],
            "cancelled": 0.0, "attempts": len(mine), "cached": False}


async def first_byte(mgr, wire, key, offset, sid, job_key="acct-test", bitrate=None):
    eff = f"{key}::{job_key}"
    blk = offset // BLOCK
    gen = mgr.stream(key, offset, BLOCK, TOTAL, wire, job_key=job_key, account_id="acct-test",
                     bitrate_bps=bitrate, playback_session_id=sid)
    it = gen.__aiter__()
    t_open = clock.monotonic()
    stopped = None
    try:
        await it.__anext__()
    except BaseException as exc:
        stopped = type(exc).__name__
    finally:
        t_first = clock.monotonic()
    # a reader that never got a byte: the wait is a cancellation, not a delivery
    row = ({"ttfb": t_first - t_open, "setup": 0.0, "queue": 0.0, "retry": 0.0, "read": 0.0,
            "deliver": 0.0, "cancelled": t_first - t_open, "attempts": 0, "cached": False}
           if stopped else phases(eff, blk, t_open, t_first, wire, mgr))
    row["stopped"] = stopped
    with contextlib.suppress(BaseException):
        await gen.aclose()
    return row


async def watch(mgr, wire, key, start_blk, chunks, sid, bitrate=2_000_000):
    """A player drinking at its bitrate, so its read-ahead window slides instead of piling up."""
    gen = mgr.stream(key, start_blk * BLOCK, None, TOTAL, wire, job_key="acct-test",
                     account_id="acct-test", bitrate_bps=bitrate, playback_session_id=sid)
    n = 0
    try:
        async for _ in gen:
            n += 1
            await asyncio.sleep(BLOCK * 8 / bitrate)
            if n >= chunks:
                break
    except BaseException:
        pass
    finally:
        with contextlib.suppress(BaseException):
            await gen.aclose()
    return n


async def abandon(mgr, wire, key, blk, sid, chunks, bitrate=2_000_000):
    """A reader that walks away: mid-window (chunks>0) or before its first byte."""
    gen = mgr.stream(key, blk * BLOCK, None, TOTAL, wire, job_key="acct-test",
                     account_id="acct-test", bitrate_bps=bitrate, playback_session_id=sid)
    it = gen.__aiter__()
    n = 0
    with contextlib.suppress(BaseException):
        while n < chunks:
            await it.__anext__()
            n += 1
    with contextlib.suppress(BaseException):
        await gen.aclose()
    return n


clock = VirtualClock()


class TTFBClockCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        global clock
        clock = VirtualClock().__enter__()
        self.addCleanup(lambda: clock.__exit__(None, None, None))

    async def _drain(self, *tasks):
        await asyncio.gather(*tasks, return_exceptions=True)

    def assert_additive(self, rows):
        for r in rows:
            total = sum(r[k] for k in ("setup", "queue", "retry", "read", "deliver",
                                        "cancelled"))
            self.assertAlmostEqual(r["ttfb"], total, places=9,
                                   msg=f"phases do not close: {r}")

    # ---- cold versus warm, no load -----------------------------------------------------------

    async def test_cold_play_is_exactly_one_block_of_link(self):
        with self.subTest("idle"):
            mgr, wire = production(), Wire()
            rows = [await first_byte(mgr, wire, f"tg:t:i{i}", 0, f"s-i{i}") for i in range(5)]
            self.assert_additive(rows)
            for r in rows:
                self.assertAlmostEqual(r["ttfb"], BLOCK_SECONDS, places=9)
                self.assertEqual((r["setup"], r["queue"], r["retry"], r["deliver"]),
                                 (0.0, 0.0, 0.0, 0.0))
                self.assertEqual(r["attempts"], 1)
            self.assertEqual(wire.bytes_ok, 5 * BLOCK)
            warm = [await first_byte(mgr, wire, f"tg:t:i{i}", 0, f"s-w{i}") for i in range(5)]
            self.assertEqual([round(r["ttfb"], 9) for r in warm], [0.0] * 5)
            self.assertTrue(all(r["cached"] for r in warm))
            self.assertEqual(wire.bytes_ok, 5 * BLOCK)      # a warm replay moves no bytes
            self.assertEqual(mgr.denials, 0)
            await mgr.close()

    # ---- the seek queue ----------------------------------------------------------------------

    async def test_seek_queue_serializes_at_the_plan_cap_and_wastes_nothing(self):
        for pumps in (0, 4):
            with self.subTest(pumps=pumps):
                mgr, wire = production(), Wire()
                busy = [asyncio.create_task(watch(mgr, wire, f"tg:t:bg{b}", 0, 12, f"s-bg{b}"))
                        for b in range(pumps)]
                if pumps:
                    await asyncio.sleep(3.0)
                key = "tg:t:scrub"
                await first_byte(mgr, wire, key, 0, "s-lead", bitrate=2_000_000)
                plan = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=2_000_000,
                                                        background=False)
                self.assertEqual(plan.stream_workers, 1)
                d0, b0 = mgr.denials, wire.bytes_ok + wire.bytes_wasted
                rows = [r for r in await asyncio.gather(*[
                    asyncio.create_task(first_byte(mgr, wire, key, (3000 + i) * BLOCK, "s-scrub",
                                                   bitrate=2_000_000))
                    for i in range(6)]) if isinstance(r, dict)]
                self.assert_additive(rows)
                # a drag on the bar arrives faster than a block lands, so stale windows die
                self.assertGreaterEqual(sum(1 for r in rows if r["stopped"]), 1)
                self.assertLessEqual(max(r["ttfb"] for r in rows), 8 * BLOCK_SECONDS)
                self.assertLessEqual(max(r["queue"] for r in rows), 5 * BLOCK_SECONDS)
                # A jump below the bar is cold ground, so the plan answers with the whole
                # pool (`stream_workers == workers`, `link_unproven`) instead of the single
                # worker this same key earns above, and six superseding demands never queue
                # behind one slot.  The cap still binds a proven region; what the widened
                # window must not break is the byte budget, asserted right below.
                # The "still binds a proven region" clause is measured by
                # test_the_plan_cap_still_bounds_a_proven_region_and_a_far_query_of_it, and its cold arm
                # shows the widen needs the jump itself: a query about far ground, with no seek on
                # this key, is answered with one worker rather than the pool.
                self.assertEqual(mgr.denials - d0, 0)
                # nothing was fetched that no reader kept: cancelled windows cost 0 bytes
                self.assertLessEqual((wire.bytes_ok + wire.bytes_wasted) - b0,
                                     8 * BLOCK)
                self.assertEqual(wire.bytes_wasted, 0)
                for t in busy:
                    t.cancel()
                await self._drain(*busy)
                await mgr.close()

    async def test_the_plan_cap_still_bounds_a_proven_region_and_a_far_query_of_it(self):
        """buf65 P0-1: the widened cold window must not have retired the cap itself.

        The seek queue above stopped asserting that ``_key_worker_limits`` refuses anything, on the
        grounds -- stated in a comment and never measured -- that the cap still binds a proven region.
        This is that measurement, so the claim is either true or a failing test.  Six readers of one
        film, each asking for a block the lead read proved the link for: the film earned
        ``stream_workers == 1``, so five of them have to wait for a slot, one of them has to show
        queue time, and none of them may lose bytes on the wire.

        The other half is the correction the first run of this test produced.  It was written to pin
        the widen PR #57 describes -- a demand below the cushion is cold ground, so the plan answers
        with the whole pool -- as a second arm of the same measurement.  That is true of a *jump*,
        which is what the seek queue above exercises, and it is not true of a query: no demand of
        this key ever left the region the lead read proved, so no position claim exists for the ladder
        to refuse, and a query about block 3000 is answered with the same single worker block 5 earns.
        The whole pool for unproven ground needs the seek, so it is pinned with that precondition in
        ``tests/test_buf61_post_seek_reserve.py``, over real stream bytes.  What this fixture can say
        about a key that never jumped is the cap holding at a distance and the depth never buying
        shallower than the occupied place, and that is what the cold arm asserts.
        """
        for pumps in (0, 4):
            with self.subTest(pumps=pumps):
                mgr, wire = production(), Wire()
                busy = [asyncio.create_task(watch(mgr, wire, f"tg:t:cap{b}", 0, 12, f"s-cap{b}"))
                        for b in range(pumps)]
                if pumps:
                    await asyncio.sleep(3.0)
                key = "tg:t:proven-cap"
                await first_byte(mgr, wire, key, 0, "s-lead", bitrate=2_000_000)
                proven = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=2_000_000,
                                                          background=False, position_block=0)
                self.assertEqual(proven.stream_workers, 1, "the lead read earned the shallow pool")
                d0, b0 = mgr.denials, wire.bytes_ok + wire.bytes_wasted
                rows = await asyncio.gather(*[
                    first_byte(mgr, wire, key, (4 + i) * BLOCK, f"s-in{i}", bitrate=2_000_000)
                    for i in range(6)])
                self.assert_additive(rows)
                self.assertGreaterEqual(mgr.denials - d0, 1,
                                        "one worker per proven film: five demands were refused a slot")
                self.assertGreater(max(r["queue"] for r in rows), 0.0,
                                   "and the refusal is visible as waiting, not as a lost byte")
                self.assertEqual([r["stopped"] for r in rows], [None] * 6,
                                 "the cap queues a proven demand, it does not starve it")
                self.assertEqual(wire.bytes_wasted, 0)
                self.assertLessEqual((wire.bytes_ok + wire.bytes_wasted) - b0, 8 * BLOCK)
                # The far query is answered exactly like the occupied one, and pinning that is the
                # point: the widen PR #57 sells needs a position claim to refuse, and a key that never
                # jumped has none. Both numbers were measured, not read off the policy -- on one arm
                # of this fixture the far query answers (1 worker, fast_stable_link, 12.0 s), and once
                # a real demand has jumped the same key, ``epoch == 1`` and the pool answers
                # (mgr.workers, link_unproven, 20.0 s). The widen is pinned over stream bytes that
                # landed after a seek in the post-seek suite's live class; here what a query alone must
                # never do is spend slots no seek earned.
                warm = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=2_000_000,
                                                        background=False, position_block=5)
                cold = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=2_000_000,
                                                        background=False, position_block=3000)
                self.assertEqual(cold.stream_workers, 1,
                                 "no seek means no claim to refuse, so block 3000 of a film read at "
                                 "block 4 still gets the one worker the proven region earns")
                self.assertNotEqual(cold.reason, "link_unproven",
                                    "unproven ground is a statement about a position a seek left "
                                    "behind, not about a block number nobody asked to play")
                self.assertGreaterEqual(cold.buffer_seconds, warm.buffer_seconds,
                                        "a place the reader never occupied may hold the reserve "
                                        "deeper, never lighter than the occupied one earns")
                for t in busy:
                    t.cancel()
                await self._drain(*busy)
                await mgr.close()

    async def test_jump_back_into_the_buffered_window_is_free_even_behind_viewers(self):
        for pumps in (0, 4):
            with self.subTest(pumps=pumps):
                mgr, wire = production(), Wire()
                busy = [asyncio.create_task(watch(mgr, wire, f"tg:t:b{b}", 0, 12, f"s-b{b}"))
                        for b in range(pumps)]
                if pumps:
                    await asyncio.sleep(3.0)
                key = "tg:t:back"
                await first_byte(mgr, wire, key, 0, "s-back", bitrate=2_000_000)
                await watch(mgr, wire, key, 0, 6, "s-back")
                b0 = wire.bytes_ok + wire.bytes_wasted
                rows = [await first_byte(mgr, wire, key, blk * BLOCK, "s-back",
                                         bitrate=2_000_000) for blk in (2, 4, 1, 3, 5)]
                self.assert_additive(rows)
                self.assertEqual([round(r["ttfb"], 9) for r in rows], [0.0] * len(rows))
                self.assertTrue(all(r["cached"] for r in rows))
                self.assertEqual(wire.bytes_ok + wire.bytes_wasted, b0)
                self.assertEqual(mgr.denials, 0)
                for t in busy:
                    t.cancel()
                await self._drain(*busy)
                await mgr.close()

    # ---- a loaded worker pool ----------------------------------------------------------------

    async def test_cold_start_behind_live_viewers_pays_only_the_link_share(self):
        mgr, wire = production(), Wire()
        busy = [asyncio.create_task(watch(mgr, wire, f"tg:t:v{i}", 0, 20, f"s-v{i}"))
                for i in range(4)]
        await asyncio.sleep(3.0)                       # windows filled, viewers drinking
        rows = [await first_byte(mgr, wire, f"tg:t:n{i}", 0, f"s-n{i}") for i in range(4)]
        self.assert_additive(rows)
        self.assertEqual(mgr.denials, 0)               # the pool never refused a viewer
        self.assertLessEqual(max(r["ttfb"] for r in rows), 6 * BLOCK_SECONDS)
        self.assertLessEqual(max(r["queue"] for r in rows), BLOCK_SECONDS)
        # `deliver` here is the clock the four live reads still owe before this coroutine is
        # scheduled again, not the manager holding a landed byte: it stays under one block per
        # viewer in flight, never near the 32-block read-ahead window.
        self.assertLessEqual(max(r["deliver"] for r in rows), 4 * BLOCK_SECONDS)
        warm = [await first_byte(mgr, wire, f"tg:t:n{i}", 0, f"s-n{i}") for i in range(4)]
        self.assertEqual([round(r["ttfb"], 9) for r in warm], [0.0] * 4)
        for t in busy:
            t.cancel()
        await self._drain(*busy)
        await mgr.close()

    async def test_a_storm_of_abandoned_seeks_leaves_the_pool_empty(self):
        mgr, wire = production(), Wire()
        for r in range(3):
            await self._drain(*(
                asyncio.create_task(abandon(mgr, wire, f"tg:t:s{r}", 800 + i, f"s-{r}-{i}", k))
                for i in range(4) for k in (0, 1)))
            await self._drain(
                asyncio.create_task(abandon(mgr, wire, "tg:t:d", 1000 + r, "s-same", 1)),
                asyncio.create_task(abandon(mgr, wire, "tg:t:d", 1400 + r, "s-same", 0)))
        # the next viewer is what the storm must not slow down
        cold = await first_byte(mgr, wire, "tg:t:next", 2000 * BLOCK, "s-next")
        self.assertAlmostEqual(cold["ttfb"], BLOCK_SECONDS, places=9)
        self.assertEqual((cold["setup"], cold["queue"], cold["deliver"]), (0.0, 0.0, 0.0))
        warm = await first_byte(mgr, wire, "tg:t:next", 2000 * BLOCK, "s-next-w")
        self.assertEqual(round(warm["ttfb"], 9), 0.0)
        # a read abandoned mid-block may still be in flight when the reader is gone; it has to
        # drain on its own, and it must not park a worker, a job or a reservation behind it.
        await asyncio.sleep(1.0)
        self.assertEqual((mgr._active_workers, len(mgr._jobs), mgr._reserved_inflight_bytes,
                          len(mgr._running_jobs_by_key), len(mgr._worker_tasks)),
                         (0, 0, 0, 0, 0))
        await mgr.close()

    # ---- the one path that does own the tail --------------------------------------------------

    async def test_broken_first_block_costs_partial_read_plus_backoff_plus_full_reread(self):
        for breaks in (1, 2):
            with self.subTest(breaks=breaks):
                mgr, wire = production(), Wire()
                wire.fail_first[0] = breaks
                row = await first_byte(mgr, wire, "tg:t:x", 0, "s-x")
                self.assert_additive([row])
                ramp = sum(BACKOFF_BASE_SECONDS * (2 ** i) for i in range(breaks))
                self.assertAlmostEqual(row["retry"],
                                       breaks * (BLOCK_SECONDS / 2) + ramp, places=9)
                self.assertAlmostEqual(row["read"], BLOCK_SECONDS, places=9)
                self.assertEqual(row["attempts"], breaks + 1)
                self.assertEqual(wire.bytes_ok, BLOCK)
                self.assertEqual(wire.bytes_wasted, breaks * BLOCK)
                self.assertAlmostEqual(row["ttfb"], BLOCK_SECONDS * (1 + breaks / 2) + ramp,
                                       places=9)
                await mgr.close()


if __name__ == "__main__":
    unittest.main()
