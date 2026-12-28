"""Chaos-2812: repeatable resilience tests for Telegram playback (fake upstream).

Runs the real ``ParallelTelegramStreamManager`` against a *local fake upstream*
only -- no Telegram, no host network changes, no database. The same file is
expected to PASS on the ef-ship candidate (retry + cache + live) and FAIL on the
plain v0.8.24 baseline, so each failure doubles as a blocker reproduction.

Scenarios mirror tools/run_chaos2812.py: internet loss (transient/permanent),
mid-block break, silence (recoverable + un-cancellable), bandwidth throttle and
a seek burst. Transfer correctness (bytes/continuity/boundedness) is asserted
here; picture smoothness is a separate offline metric produced by the runner.
"""

from __future__ import annotations

import asyncio
import os
import time
import unittest
from pathlib import Path

os.environ.setdefault("CONFIG_PATH",
                      str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

import chaos2812_lib as lib
from resolver.transfer_metrics import get_transfer_metrics


class ChaosCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        get_transfer_metrics().reset()

    def tearDown(self):
        get_transfer_metrics().reset()


class TestLossAndResume(ChaosCase):
    async def test_transient_loss_recovers_byte_exact(self):
        """Internet loss then return: playback must survive, byte-exact."""
        total = 6 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw())
        t0 = time.monotonic()

        async def fetch(off, ln):
            if (time.monotonic() - t0) < 0.5:
                raise ConnectionResetError("0 bytes read on a total of 8 expected bytes")
            return data[off:off + ln]

        out, calls, *_ = await lib.run_stream(mgr, "tg:cT", 0, None, total, fetch, ceiling=6.0)
        await mgr.close()
        self.assertEqual(bytes(out), data, "a resumed stream must be byte-exact")
        self.assertTrue(any(c.ok for c in calls), "some fetch must succeed after the blip")

    async def test_permanent_loss_terminates_bounded(self):
        """Down forever: must end quickly, not hang, not refetch without limit."""
        total = 6 * lib.BLOCK
        mgr = lib.make_manager(**lib.base_kw(block_resume_budget_seconds=1.5))

        async def fetch(off, ln):
            raise ConnectionResetError("network unreachable")

        out, calls, arrivals, hung, err, delta = await lib.run_stream(
            mgr, "tg:cP", 0, None, total, fetch, ceiling=6.0)
        await mgr.close()
        self.assertFalse(hung, "permanent loss must not hang the reader")
        self.assertLess(len(calls), 15, "upstream requests must be bounded")
        self.assertEqual(bytes(out), b"", "no bytes served while fully down")

    async def test_midblock_break_resumes_from_block_edge(self):
        """Break inside block 2 after partial bytes: refetch whole block, no gap."""
        total = 4 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw())
        n = {"c": 0}

        async def fetch(off, ln):
            n["c"] += 1
            if n["c"] == 3:
                get_transfer_metrics().add_provider_payload(lib.BLOCK // 2, "playback")
                raise ConnectionResetError("closed mid-block")
            return data[off:off + ln]

        out, calls, *_ = await lib.run_stream(mgr, "tg:cM", 0, None, total, fetch, ceiling=6.0)
        await mgr.close()
        self.assertEqual(bytes(out), data, "resumed stream byte-exact (no dup/gap)")
        self.assertTrue(any(c.offset == 2 * lib.BLOCK and c.ok for c in calls),
                        "block 2 must be re-fetched from its own offset")
        per_off = {}
        for c in calls:
            per_off[c.offset] = per_off.get(c.offset, 0) + 1
        self.assertTrue(all(v <= 2 for v in per_off.values()),
                        f"no nested double-retry of a block: {per_off}")

    async def test_silence_recovers_within_stall_ceiling(self):
        """Fetch hangs with no exception; stall-timeout refetches the block."""
        total = 2 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw())
        n = {"c": 0}

        async def fetch(off, ln):
            n["c"] += 1
            if n["c"] == 1:
                await asyncio.sleep(2.0)
            return data[off:off + ln]

        out, calls, arrivals, hung, err, delta = await lib.run_stream(
            mgr, "tg:cS", 0, None, total, fetch, ceiling=6.0)
        await mgr.close()
        self.assertFalse(hung, "a stalled fetch must be cut by the stall-timeout")
        self.assertEqual(bytes(out), data)
        self.assertEqual(err, "", "silence recovery must surface no error")

    async def test_throttle_is_not_mistaken_for_a_stall(self):
        """A live-but-slow fetch makes progress; it must NOT trip the stall
        timeout and double upstream traffic (throttle != silence)."""
        total = 8 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw(download_timeout_seconds=3.0))
        per_byte_s = 0.000030  # block ~0.25 s, well under the 3 s stall ceiling

        async def fetch(off, ln):
            await asyncio.sleep(ln * per_byte_s)
            return data[off:off + ln]

        out, calls, arrivals, hung, err, delta = await lib.run_stream(
            mgr, "tg:cTl", 0, None, total, fetch, ceiling=9.0)
        await mgr.close()
        self.assertEqual(bytes(out), data, "slow link still transfers byte-exact")
        per_off = {}
        for c in calls:
            per_off[c.offset] = per_off.get(c.offset, 0) + 1
        self.assertTrue(all(v == 1 for v in per_off.values()),
                        f"a live slow fetch must be fetched once, not retried: {per_off}")
        self.assertGreater(playout_gap(arrivals), 0.0,
                           "throttle still produces a real inter-arrival gap (smoothness)")


def playout_gap(arrivals):
    return max((b[0] - a[0] for a, b in zip(arrivals, arrivals[1:])), default=0.0)


class TestCancellation(ChaosCase):
    async def test_stalled_attempt_is_reaped_and_close_is_bounded(self):
        """A stalled, cancel-resistant attempt (bounded here) must be reaped so
        the reader stops and close() finishes; a never-ending un-killable provider
        pins the worker (D2) and can only be shown by an external supervisor --
        see retry-result.md probe_noprogress.py, not a green in-process test."""
        total = 2 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw())
        n = {"c": 0}
        t0 = time.monotonic()

        async def fetch(off, ln):
            n["c"] += 1
            if n["c"] == 1:
                while time.monotonic() - t0 < 1.0:  # un-killable for 1.0 s only
                    try:
                        await asyncio.sleep(0.1)
                    except asyncio.CancelledError:
                        continue
                raise ConnectionResetError("released")
            return data[off:off + ln]

        out, calls, arrivals, hung, err, delta = await lib.run_stream(
            mgr, "tg:cU", 0, None, total, fetch, ceiling=3.0)
        self.assertFalse(hung, "reader must stop once the attempt is cut/detached")
        try:
            await asyncio.wait_for(mgr.close(), timeout=1.5)
            close_hung = False
        except asyncio.TimeoutError:
            close_hung = True
        self.assertFalse(close_hung, "close() must stay bounded")
        self.assertNotIn("bytes", err.lower())  # no corrupt length-mismatch leak

    async def test_no_refetch_for_an_abandoned_block(self):
        """Reader leaves after block 0 while block 1's attempt failed: a retry
        for a block nobody wants is an orphan (D4)."""
        total = 6 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw(workers=1, global_workers=1,
                                             read_ahead_bytes=0, timeout_retries=0))
        calls = []
        t0 = time.monotonic()
        b1 = {"done": False}

        async def fetch(off, ln):
            ct = time.monotonic() - t0
            if off == lib.BLOCK and not b1["done"]:
                b1["done"] = True
                calls.append((ct, off, "fail"))
                raise ConnectionResetError("drop")
            calls.append((ct, off, "ok"))
            get_transfer_metrics().add_provider_payload(ln, "playback")
            return data[off:off + ln]

        got = 0
        break_t = None
        gen = mgr.stream("tg:cAB", 0, None, total, fetch)
        async for chunk in gen:
            got += len(chunk)
            if got >= lib.BLOCK:
                break_t = time.monotonic() - t0
                break
        await gen.aclose()
        await asyncio.sleep(1.0)  # let an orphan retry fire
        post = [c for c in calls if break_t is not None and c[0] > break_t + 0.02]
        await mgr.close()
        self.assertEqual(len(post), 0,
                         f"provider refetched an abandoned block after disconnect: {post}")


class TestSeekBurst(ChaosCase):
    async def test_seek_burst_leaves_no_orphaned_downloads(self):
        """Burst of seeks on one session: superseded windows stop pulling."""
        total = 40 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw())
        sid = "sess-c"
        seeks = [0, 5 * lib.BLOCK, 12 * lib.BLOCK, 20 * lib.BLOCK, 33 * lib.BLOCK]
        t0 = time.monotonic()
        all_calls = []
        for i, off in enumerate(seeks):
            n = {"c": 0}

            async def fetch(o, ln, _n=n, _i=i):
                _n["c"] += 1
                if _n["c"] == 1 and _i < len(seeks) - 1:
                    await asyncio.sleep(0.12)
                return data[o:o + ln]

            out, calls, *_ = await lib.run_stream(mgr, "tg:cB", off, 2 * lib.BLOCK,
                                                  total, fetch, ceiling=6.0,
                                                  session_id=sid, start_wall=t0)
            all_calls.extend(calls)
        final_off = seeks[-1]
        last_t = max((c.t for c in all_calls), default=0.0)
        # requests for offsets outside the final window, after the last seek began
        lo = final_off // lib.BLOCK * lib.BLOCK
        hi = final_off + 2 * lib.BLOCK
        orphans = [c for c in all_calls
                   if c.offset < lo or c.offset >= hi]
        # orphans that started after the final window's first request are the defect
        final_first_t = min((c.t for c in all_calls
                             if lo <= c.offset < hi), default=last_t)
        late_orphans = [c for c in orphans if c.t > final_first_t + 0.05]
        await mgr.close()
        self.assertEqual(len(late_orphans), 0,
                         f"orphaned fetches after seek retirement: {late_orphans}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
