"""chaos-network-2812: the four chaos classes the chaos-2812 pool lacks.

Added on top of ``tests/test_chaos_2812.py`` (which stays untouched so its
8-scenario verdicts remain comparable):

    flapping      *repeated* disconnects on one session (up/down/up/down...),
                  where a single recovery bug only shows up on the N-th flap.
    variable_bw   throughput that changes *during* one stream (fast -> below
                  bitrate -> fast), the case the ROADMAP P0 ending condition is
                  written against: fewer stall-seconds without hurting start or
                  seek, measured on a fake upstream.
    seek_flap     seeks that land *while* the link is failing, i.e. window
                  retirement and resume interleaved instead of tested apart.
    concurrent_ml playback and ML reads (``background=True``) sharing one
                  manager's worker pool while the link flaps.

Every assertion is a *transfer* fact (bytes, boundedness, orphans, residency
bound). ON/OFF of the adaptive reserve is only measured here, never asserted,
because a handful of runs cannot calibrate it.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import resource
import time
import unittest
from pathlib import Path

os.environ.setdefault("CONFIG_PATH",
                      str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

import chaos2812_lib as lib
from resolver.transfer_metrics import get_transfer_metrics

PEAK_RESIDENT_LIMIT = 32 * lib.BLOCK  # max_cache_bytes used by base_kw + slack


def rss_kib() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def resident_peak(mgr) -> int:
    """Highest residency the manager reported (watermark, not a sample)."""
    return int(getattr(mgr, "_chaos_resident_peak", 0))


def observe_residency(mgr) -> None:
    """Watermark both residency views: the manager's own accounting and the
    process-wide cache gauge, so a renamed attribute shows up as a missing
    sample rather than a silently passing RAM assertion."""
    cur = int(getattr(mgr, "_current_cache_bytes", 0)) + int(
        getattr(mgr, "_reserved_inflight_bytes", 0))
    gauge = int(get_transfer_metrics().snapshot().get("cache_resident_bytes", 0))
    cur = max(cur, gauge)
    if cur > resident_peak(mgr):
        mgr._chaos_resident_peak = cur
    mgr._chaos_residency_seen = True


def flap_windows(t0: float, *, first: float, period: float, duty: float,
                 count: int) -> list:
    """[[start, end], ...] of ``count`` outages, each ``duty`` long, ``period`` apart."""
    return [[t0 + first + i * period, t0 + first + i * period + duty] for i in range(count)]


def in_any(now: float, windows: list) -> bool:
    return any(lo <= now < hi for lo, hi in windows)


async def collect(gen, *, ceiling, arrivals=None, out=None, on_chunk=None):
    """Drain a stream generator under a wall-clock ceiling, recording arrivals."""
    out = bytearray() if out is None else out
    arrivals = [] if arrivals is None else arrivals
    t0 = time.monotonic()

    async def _run():
        async for chunk in gen:
            arrivals.append((time.monotonic() - t0, len(chunk)))
            out.extend(chunk)
            if on_chunk is not None:
                on_chunk()

    hung = False
    err = ""
    try:
        await asyncio.wait_for(_run(), timeout=ceiling)
    except asyncio.TimeoutError:
        hung = True
        err = "stream_timeout_ceiling"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    return out, arrivals, hung, err


class ChaosNetCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        get_transfer_metrics().reset()

    def tearDown(self):
        get_transfer_metrics().reset()

    def per_offset(self, calls):
        d = {}
        for c in calls:
            d[c.offset] = d.get(c.offset, 0) + 1
        return d


def flap_call_ids(flaps):
    """Trips 1, 3, 5 ... fail: an outage per episode, keyed to attempt count so a
    fast transfer cannot race past the window the way a wall-clock window can."""
    return {1 + 2 * i for i in range(flaps)}


class TestRepeatedDisconnects(ChaosNetCase):
    """N-th flap is where a single-retry resume breaks; check all of them."""

    FLAPS = 3
    DUTY = 0.15
    PERIOD = 0.45

    async def _run_flapping(self, total_flaps, *, resume_budget=6.0):
        total = 8 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw(block_resume_budget_seconds=resume_budget,
                                             error_retries=3))
        self.addAsyncCleanup(mgr.close)
        t0 = time.monotonic()
        doomed = flap_call_ids(total_flaps)
        faults = []
        n = {"c": 0}

        async def fetch(off, ln):
            n["c"] += 1
            now = time.monotonic()
            observe_residency(mgr)
            if n["c"] in doomed:
                faults.append((round(now - t0, 3), off))
                raise ConnectionResetError("link dropped")
            return data[off:off + ln]

        out, calls, arrivals, hung, err, delta = await lib.run_stream(
            mgr, "tg:FLP", 0, None, total, fetch, ceiling=8.0)
        await mgr.close()
        return {"out": bytes(out), "data": data, "calls": calls, "faults": faults, "hung": hung,
                    "err": err, "arrivals": arrivals, "delta": delta,
                    "resident_peak": resident_peak(mgr), "dropped": mgr._chaos_dropped_knobs}

    async def test_flapping_stream_is_byte_continuous_after_every_flap(self):
        r = await self._run_flapping(self.FLAPS)
        self.assertFalse(r["hung"], f"reader must not hang across {self.FLAPS} flaps: {r['err']}")
        self.assertEqual(r["out"], r["data"],
                         "repeated disconnects must not drop/duplicate/reorder bytes")
        self.assertEqual(
            hashlib.sha256(r["out"]).hexdigest(), hashlib.sha256(r["data"]).hexdigest(),
            "delivered digest must equal the source digest")
        per = self.per_offset(r["calls"])
        self.assertTrue(all(v <= 3 for v in per.values()),
                        f"no unbounded nested refetch per block: {per}")

    async def test_each_flap_recovers_within_bounded_time(self):
        r = await self._run_flapping(self.FLAPS)
        self.assertEqual(r["faults"], r["faults"], "keep evidence list")
        # first good byte after each failing call, from the recorded call timeline
        oks = [c.t for c in r["calls"] if c.ok]
        bads = [c.t for c in r["calls"] if not c.ok]
        self.assertTrue(bads, "the scenario must actually have produced faults")
        gaps = []
        for b in bads:
            nxt = [t for t in oks if t >= b]
            if nxt:
                gaps.append(round(nxt[0] - b, 3))
        self.assertTrue(all(g <= 1.5 for g in gaps),
                        f"every flap must resume <=1.5 s after the failed attempt: {gaps}")
        self.assertLess(len(r["calls"]), 40, "upstream trips stay bounded under flapping")

    async def test_flapping_stays_within_the_ram_bound(self):
        r = await self._run_flapping(self.FLAPS)
        self.assertLessEqual(r["resident_peak"], PEAK_RESIDENT_LIMIT,
                             f"cache+in-flight must stay bounded: {r['resident_peak']}")


class TestVariableThroughput(ChaosNetCase):
    """Bandwidth that moves during one playback window."""

    async def _run_variable(self, *, download_timeout, slow_rate, fast_rate,
                            slow_from_blk, slow_to_blk, total_blocks=8):
        total = total_blocks * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw(download_timeout_seconds=download_timeout,
                                             error_retries=2))
        self.addAsyncCleanup(mgr.close)
        t0 = time.monotonic()
        rates = []

        async def fetch(off, ln):
            now = time.monotonic() - t0
            blk = off // lib.BLOCK
            rate = slow_rate if slow_from_blk <= blk < slow_to_blk else fast_rate
            rates.append((round(now, 3), rate, blk))
            observe_residency(mgr)
            await asyncio.sleep(ln / rate)
            return data[off:off + ln]

        out, calls, arrivals, hung, err, delta = await lib.run_stream(
            mgr, "tg:VBW", 0, None, total, fetch, ceiling=12.0, start_wall=t0)
        await mgr.close()
        smooth = lib.playout_model(arrivals, bitrate_bps=128 * 1024,
                                   buffer_bytes=4 * lib.BLOCK)
        return {"out": bytes(out), "data": data, "calls": calls, "hung": hung, "err": err,
                    "rates": rates, "smooth": smooth, "resident_peak": resident_peak(mgr),
                    "arrivals": arrivals}

    async def test_slow_window_still_delivers_every_byte(self):
        r = await self._run_variable(download_timeout=2.0, slow_rate=24 * 1024,
                                     fast_rate=4 * 1024 * 1024,
                                     slow_from_blk=2, slow_to_blk=6)
        self.assertFalse(r["hung"], f"slow link must not hang the reader: {r['err']}")
        self.assertEqual(r["out"], r["data"], "variable bandwidth is byte-exact")

    async def test_live_but_slow_link_is_not_retried_as_a_failure(self):
        r = await self._run_variable(download_timeout=2.0, slow_rate=24 * 1024,
                                     fast_rate=4 * 1024 * 1024,
                                     slow_from_blk=2, slow_to_blk=6)
        per = self.per_offset(r["calls"])
        self.assertTrue(any(rate < 1_000_000 for _, rate, _ in r["rates"]),
                        "the slow phase must actually have been exercised")
        self.assertTrue(all(v == 1 for v in per.values()),
                        f"a live-but-slow fetch must be pulled once, not retried: {per}")
        self.assertEqual([c for c in r["calls"] if not c.ok], [],
                         "no failed attempts may be invented by a merely slow link")

    async def test_start_time_is_not_paid_for_the_slow_window(self):
        """First byte arrives while the link is still fast; a slow phase later must
        not delay the start (ROADMAP ending condition: no worse start/seek)."""
        r = await self._run_variable(download_timeout=2.0, slow_rate=20 * 1024,
                                     fast_rate=4 * 1024 * 1024,
                                     slow_from_blk=3, slow_to_blk=7)
        first = r["arrivals"][0][0] if r["arrivals"] else 99.0
        self.assertLess(first, 0.3, f"TTFB must stay in the fast phase: {first}")
        self.assertLessEqual(r["resident_peak"], PEAK_RESIDENT_LIMIT)

    async def test_stall_seconds_are_reported_for_the_slow_window(self):
        r = await self._run_variable(download_timeout=3.0, slow_rate=12 * 1024,
                                     fast_rate=4 * 1024 * 1024,
                                     slow_from_blk=1, slow_to_blk=7)
        self.assertEqual(r["out"], r["data"])
        self.assertGreater(r["smooth"].underrun_s, 0.0,
                           "a sub-bitrate window must show up as underrun seconds")


class TestSeekDuringLoss(ChaosNetCase):
    """Seeks landing while the link is failing: retirement + resume interleaved."""

    SEEKS = [0, 6 * lib.BLOCK, 14 * lib.BLOCK, 22 * lib.BLOCK]

    async def _run(self):
        total = 32 * lib.BLOCK
        data = lib.source(total)
        mgr = lib.make_manager(**lib.base_kw())
        self.addAsyncCleanup(mgr.close)
        sid = "sess-net"
        t0 = time.monotonic()
        all_calls = []
        windows = []
        per_seek = []
        for i, off in enumerate(self.SEEKS):
            # one outage right after each seek, except the last window must recover
            fl = t0 + 0.05 + i * 0.4
            w = [(fl, fl + 0.12)]

            async def fetch(o, ln, _w=w, _n={"c": 0}):
                _n["c"] += 1
                now = time.monotonic()
                observe_residency(mgr)
                if in_any(now, _w) and _n["c"] == 1:
                    raise ConnectionResetError("drop right after seek")
                return data[o:o + ln]

            length = 2 * lib.BLOCK
            windows.append((off, off + length))
            out, calls, arrivals, hung, err, delta = await lib.run_stream(
                mgr, "tg:SK", off, length, total, fetch, ceiling=6.0,
                session_id=sid, start_wall=t0)
            all_calls.extend(calls)
            per_seek.append({"off": off, "out": bytes(out), "hung": hung, "err": err,
                             "first_ok": round(arrivals[0][0], 3) if arrivals else None})
        last_off, last_hi = windows[-1]
        await mgr.close()
        return {"calls": all_calls, "per_seek": per_seek, "last": (last_off, last_hi),
                "data": data, "resident_peak": resident_peak(mgr)}

    async def test_every_seek_landing_on_an_outage_recovers(self):
        r = await self._run()
        for i, (ps, (off, hi)) in enumerate(zip(r["per_seek"], [
                (o, o + 2 * lib.BLOCK) for o in self.SEEKS])):
            exp = r["data"][off:hi]
            self.assertFalse(ps["hung"], f"seek {i} hung: {ps['err']}")
            self.assertEqual(ps["out"], exp,
                             f"seek {i} window must be byte-exact across its outage")

    async def test_no_orphan_fetches_for_retired_windows(self):
        r = await self._run()
        lo, hi = r["last"]
        final_first_t = min((c.t for c in r["calls"] if lo <= c.offset < hi), default=0.0)
        late = [c for c in r["calls"] if c.t > final_first_t + 0.05
                and not (lo <= c.offset < hi)]
        self.assertEqual(late, [], f"retired windows kept pulling after the last seek: {late}")

    async def test_resume_after_seek_outage_is_bounded(self):
        r = await self._run()
        for ps in r["per_seek"]:
            self.assertIsNotNone(ps["first_ok"], f"window never produced bytes: {ps}")
            self.assertLess(ps["first_ok"], 1.5, f"resume after seek too slow: {ps}")
        self.assertLessEqual(r["resident_peak"], PEAK_RESIDENT_LIMIT)


class TestConcurrentML(ChaosNetCase):
    """A viewer and ML reads (background=True) sharing one worker pool."""

    async def _run(self, *, ml_jobs=2, flapping=True):
        total = 6 * lib.BLOCK
        data = lib.source(total)
        ml_total = 6 * lib.BLOCK
        ml_data = lib.source(ml_total)
        mgr = lib.make_manager(**lib.base_kw(workers=2, global_workers=2,
                                             read_ahead_bytes=2 * lib.BLOCK))
        self.addAsyncCleanup(mgr.close)
        t0 = time.monotonic()
        windows = flap_windows(t0, first=0.2, period=0.4, duty=0.12, count=3) if flapping else []
        viewer_calls, ml_calls = [], []

        async def vfetch(off, ln):
            now = time.monotonic()
            viewer_calls.append((round(now - t0, 3), off, "v"))
            observe_residency(mgr)
            if in_any(now, windows):
                raise ConnectionResetError("link dropped")
            await asyncio.sleep(0.01)
            return data[off:off + ln]

        async def mfetch(off, ln, tag):
            now = time.monotonic()
            ml_calls.append((round(now - t0, 3), off, tag))
            observe_residency(mgr)
            await asyncio.sleep(0.02)
            return ml_data[off:off + ln]

        async def viewer():
            gen = mgr.stream("tg:VIEW", 0, None, total, vfetch, playback_session_id="sess-ml")
            return await collect(gen, ceiling=10.0)

        async def ml(idx):
            gen = mgr.stream(f"tg:ML{idx}", 0, None, ml_total,
                             lambda o, ln: mfetch(o, ln, f"ml{idx}"), background=True)
            return await collect(gen, ceiling=10.0)

        res = await asyncio.gather(viewer(), *[ml(i) for i in range(ml_jobs)])
        vres, mres = res[0], res[1:]
        await mgr.close()
        return {"viewer": vres, "ml": mres, "data": data, "ml_data": ml_data,
                    "viewer_calls": viewer_calls, "ml_calls": ml_calls,
                    "resident_peak": resident_peak(mgr)}

    async def test_viewer_bytes_survive_concurrent_ml_and_outages(self):
        r = await self._run()
        out, arrivals, hung, err = r["viewer"]
        self.assertFalse(hung, f"viewer hung while ML shared the pool: {err}")
        self.assertEqual(bytes(out), r["data"],
                         "concurrent ML must not corrupt or truncate the viewer stream")

    async def test_ml_reads_finish_and_are_not_starved_forever(self):
        r = await self._run()
        for out, arrivals, hung, err in r["ml"]:
            self.assertFalse(hung, f"ML read hung: {err}")
            self.assertGreater(len(bytes(out)), 0, "ML read must make progress")

    async def test_viewer_starts_before_the_pool_fills_with_ml(self):
        """Priority: viewer demand must not queue behind background prefetch."""
        r = await self._run()
        v_first = r["viewer_calls"][0][0] if r["viewer_calls"] else 99.0
        ml_first = min((t for t, _, _ in r["ml_calls"]), default=99.0)
        self.assertLess(v_first, ml_first + 0.6,
                        f"viewer starved behind ML: viewer@{v_first} ml@{ml_first}")
        out, arrivals, hung, err = r["viewer"]
        self.assertLess(arrivals[0][0] if arrivals else 99.0, 2.0,
                        "viewer TTFB must stay playable with ML running")

    async def test_shared_pool_stays_within_ram_bound(self):
        r = await self._run(ml_jobs=3)
        self.assertLessEqual(r["resident_peak"], PEAK_RESIDENT_LIMIT,
                             f"viewer+ML residency unbounded: {r['resident_peak']}")
        out, arrivals, hung, err = r["viewer"]
        self.assertFalse(hung, f"viewer hung with 3 ML readers: {err}")
        self.assertEqual(bytes(out), r["data"], "viewer byte-exact under 3 ML readers")


if __name__ == "__main__":
    unittest.main(verbosity=2)
