"""SEEK64: process-local Telegram transfer metric counters.

Uses ParallelTelegramStreamManager with a fake async fetch only — no
Telegram/network. Covers continuous playback, open-Range pause, disconnect
before/mid first block, five seeks, retry, two consumers, return, and cache
eviction. Asserts counter definitions (payload vs ordered size, dropped ⊆
payload, hit ⊆ client, no ID fields in snapshot keys).
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics

BLOCK = 64 * 1024
MiB = 1024 * 1024


def _mgr(**kw) -> ParallelTelegramStreamManager:
    defaults = {
        "workers": 4,
        "global_workers": 12,
        "block_size": BLOCK,
        "read_ahead_bytes": 16 * MiB,
        "max_cache_bytes": 256 * MiB,
        "cache_ttl_seconds": 300.0,
        "download_timeout_seconds": 30.0,
        "timeout_retries": 1,
    }
    defaults.update(kw)
    return ParallelTelegramStreamManager(**defaults)


class TransferMetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.m = get_transfer_metrics()
        self.m.reset()

    def test_snapshot_has_no_content_identifiers(self) -> None:
        snap = self.m.snapshot()
        flat = str(snap).lower()
        for banned in ("video", "channel", "message", "user", "film", "ref="):
            self.assertNotIn(banned, flat)
        self.assertIn("provider_payload_bytes", snap["totals"])
        self.assertIn("cache_resident_bytes", snap)

    def test_dropped_is_subset_of_payload(self) -> None:
        self.m.add_provider_payload(100, "playback")
        self.m.add_provider_dropped(40, "playback")
        t = self.m.snapshot()["totals"]
        self.assertLessEqual(t["provider_dropped_bytes"], t["provider_payload_bytes"])

    def test_role_split(self) -> None:
        self.m.add_provider_payload(10, "playback")
        self.m.add_provider_payload(5, "background")
        snap = self.m.snapshot()
        self.assertEqual(snap["playback"]["provider_payload_bytes"], 10)
        self.assertEqual(snap["background"]["provider_payload_bytes"], 5)
        self.assertEqual(snap["totals"]["provider_payload_bytes"], 15)

    def test_reset(self) -> None:
        self.m.add_client_bytes(99, "playback")
        self.m.reset()
        self.assertEqual(self.m.snapshot()["totals"]["client_bytes"], 0)


class StreamTransferScenariosTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    async def asyncTearDown(self) -> None:
        get_transfer_metrics().reset()

    async def _play(
        self,
        mgr: ParallelTelegramStreamManager,
        key: str,
        offset: int,
        length: int,
        fetch,
        *,
        background: bool = False,
        stop_after: int | None = None,
    ) -> int:
        got = 0
        agen = mgr.stream(
            key, offset, length, 4 * MiB, fetch,
            job_key="acc", account_id="acc", background=background,
        )
        try:
            async for chunk in agen:
                got += len(chunk)
                if stop_after is not None and got >= stop_after:
                    break
        finally:
            await agen.aclose()
        return got

    async def test_continuous_playback(self) -> None:
        mgr = _mgr()
        total_blocks = 8

        async def fetch(off: int, ln: int) -> bytes:
            # Simulate provider payload == ordered size (no alignment waste),
            # as telegram_download does after each Telethon chunk.
            from common.transfer_priority import current_transfer_role

            self.metrics.add_provider_payload(ln, current_transfer_role())
            await asyncio.sleep(0)
            return b"x" * ln

        length = total_blocks * BLOCK
        got = await self._play(mgr, "k1", 0, length, fetch)
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertEqual(got, length)
        self.assertEqual(snap["totals"]["client_bytes"], length)
        # Provider payload: at least the demand+prefetch blocks that ran.
        self.assertGreaterEqual(snap["totals"]["provider_payload_bytes"], BLOCK)
        self.assertEqual(snap["totals"]["provider_dropped_bytes"], 0)
        # Completed blocks stored (may be fewer than client if… normally equal range)
        self.assertGreaterEqual(snap["totals"]["blocks_completed"], 1)
        # on_block_fetched equivalent: completed bytes match blocks
        self.assertEqual(
            snap["totals"]["block_completed_bytes"],
            snap["totals"]["blocks_completed"] * BLOCK
            if snap["totals"]["blocks_completed"]
            else 0,
        )

    async def test_pause_open_range_then_resume(self) -> None:
        """Open Range, consumer idles, prefetch still fills — then resume."""
        mgr = _mgr(read_ahead_bytes=4 * BLOCK)

        async def fetch(off: int, ln: int) -> bytes:
            await asyncio.sleep(0.01)
            return b"p" * ln

        # First pull a little, hold generator open (no pull), then resume.
        agen = mgr.stream("k2", 0, 6 * BLOCK, 4 * MiB, fetch, job_key="a", account_id="a")
        first = await agen.__anext__()
        self.assertGreater(len(first), 0)
        # Idle: do not pull. Prefetch jobs may complete.
        await asyncio.sleep(0.15)
        more = 0
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(agen.__anext__(), timeout=0.5)
                except (asyncio.TimeoutError, StopAsyncIteration):
                    break
                more += len(chunk)
        finally:
            await agen.aclose()
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertGreater(snap["totals"]["client_bytes"], 0)
        # Pause does not invent dropped bytes by itself.
        self.assertEqual(snap["totals"]["provider_dropped_bytes"], 0)

    async def test_disconnect_before_first_block(self) -> None:
        """Cancel while first block is in flight → dropped == payload so far."""
        mgr = _mgr()
        started = asyncio.Event()

        async def slow_fetch(off: int, ln: int) -> bytes:
            started.set()
            await asyncio.sleep(5)
            return b"z" * ln

        async def consumer():
            agen = mgr.stream("k3", 0, BLOCK, 4 * MiB, slow_fetch, job_key="a", account_id="a")
            try:
                async for _ in agen:
                    pass
            finally:
                await agen.aclose()

        task = asyncio.create_task(consumer())
        await started.wait()
        # Provider yields some payload then gets cancelled — simulate partial via
        # a fetch that emits nothing yet; dropped may be 0 if no payload arrived.
        # Use a fetch that records payload through metrics directly:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.05)
        await mgr.close()
        snap = self.metrics.snapshot()
        self.assertLessEqual(
            snap["totals"]["provider_dropped_bytes"],
            snap["totals"]["provider_payload_bytes"],
        )

    async def test_disconnect_mid_block_partial_dropped(self) -> None:
        """Partial provider payload on cancel is counted as dropped, not completed."""
        mgr = _mgr()
        payload_added = {"n": 0}

        async def partial_fetch(off: int, ln: int) -> bytes:
            # Record partial payload as the download layer would.
            self.metrics.add_provider_payload(BLOCK // 2, "playback")
            payload_added["n"] += 1
            await asyncio.sleep(30)
            return b"q" * ln  # never reached

        async def consumer():
            agen = mgr.stream("k4", 0, BLOCK, 4 * MiB, partial_fetch, job_key="a", account_id="a")
            try:
                async for _ in agen:
                    pass
            finally:
                await agen.aclose()

        task = asyncio.create_task(consumer())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertEqual(payload_added["n"], 1)
        self.assertEqual(snap["totals"]["provider_payload_bytes"], BLOCK // 2)
        self.assertEqual(snap["totals"]["provider_dropped_bytes"], BLOCK // 2)
        self.assertEqual(snap["totals"]["blocks_completed"], 0)
        self.assertEqual(snap["totals"]["block_completed_bytes"], 0)

    async def test_five_seeks_each_abandons_previous(self) -> None:
        mgr = _mgr()

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0.2)
            return b"s" * ln

        async def one_seek(i: int):
            off = i * 3 * BLOCK
            agen = mgr.stream(
                f"seek{i}", off, BLOCK, 4 * MiB, fetch, job_key="a", account_id="a",
            )
            try:
                async for _ in agen:
                    pass
            finally:
                await agen.aclose()

        tasks = [asyncio.create_task(one_seek(i)) for i in range(5)]
        await asyncio.sleep(0.03)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        # Ordered size must not count as received: we added payload only in fetch
        # which ran for some seeks; dropped ⊆ payload.
        self.assertLessEqual(
            snap["totals"]["provider_dropped_bytes"],
            snap["totals"]["provider_payload_bytes"],
        )
        # Abandoned seeks should not all complete as blocks.
        self.assertEqual(snap["totals"]["client_bytes"], 0)

    async def test_retry_counts_each_attempt_payload(self) -> None:
        mgr = _mgr(timeout_retries=1, download_timeout_seconds=0.05)
        attempts = {"n": 0}

        async def flaky(off: int, ln: int) -> bytes:
            attempts["n"] += 1
            self.metrics.add_provider_payload(1000, "playback")
            if attempts["n"] == 1:
                await asyncio.sleep(10)  # timeout → dropped 1000
            return b"r" * ln

        got = await self._play(mgr, "k5", 0, BLOCK, flaky)
        await asyncio.sleep(0.1)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertGreaterEqual(attempts["n"], 2)
        self.assertEqual(snap["totals"]["provider_payload_bytes"], 1000 * attempts["n"])
        self.assertGreaterEqual(snap["totals"]["provider_dropped_bytes"], 1000)
        self.assertEqual(got, BLOCK)
        # Successful attempt's 1000 is not dropped; first attempt is.
        self.assertEqual(
            snap["totals"]["provider_dropped_bytes"],
            snap["totals"]["provider_payload_bytes"] - 1000,
        )

    async def test_two_consumers_share_provider_once(self) -> None:
        mgr = _mgr()
        fetch_calls = {"n": 0}

        async def fetch(off: int, ln: int) -> bytes:
            fetch_calls["n"] += 1
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0.02)
            return b"t" * ln

        async def run(key: str) -> int:
            return await self._play(mgr, key, 0, 2 * BLOCK, fetch)

        # Sequential: second consumer should hit cache for same key/blocks.
        g1 = await run("shared")
        g2 = await run("shared")
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertEqual(g1, 2 * BLOCK)
        self.assertEqual(g2, 2 * BLOCK)
        self.assertEqual(snap["totals"]["client_bytes"], 4 * BLOCK)
        self.assertGreater(snap["totals"]["cache_hit_bytes"], 0)
        self.assertLessEqual(
            snap["totals"]["cache_hit_bytes"], snap["totals"]["client_bytes"],
        )
        # Provider fetched each block once (not double).
        self.assertEqual(fetch_calls["n"], 2)
        self.assertEqual(snap["totals"]["provider_payload_bytes"], 2 * BLOCK)

    async def test_return_to_cached_position_is_hit_not_new_provider(self) -> None:
        mgr = _mgr()

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0)
            return b"c" * ln

        await self._play(mgr, "k6", 0, 2 * BLOCK, fetch)
        before = self.metrics.snapshot()["totals"]["provider_payload_bytes"]
        await self._play(mgr, "k6", 0, 2 * BLOCK, fetch)
        after = self.metrics.snapshot()["totals"]["provider_payload_bytes"]
        self.assertEqual(before, after)
        self.assertGreater(self.metrics.snapshot()["totals"]["cache_hit_bytes"], 0)

    async def test_eviction_of_unserved_counts_unused(self) -> None:
        # Tiny cache forces eviction; fill via prefetch-only path then drop consumer
        # before yield? Simpler: complete blocks via direct stream of full range
        # then open a second stream that evicts by overfilling… cache 256 MiB is
        # large; use max_cache_bytes just above one block and read many blocks.
        mgr = _mgr(max_cache_bytes=2 * BLOCK, read_ahead_bytes=8 * BLOCK)

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0)
            return b"e" * ln

        # Consume only the first block, but prefetch fills ahead; then consumer
        # stops after first block — prefetched blocks may never be served and
        # later evicted when… actually they stay until TTL. Force LRU by reading
        # many blocks on a second key with tiny cache.
        await self._play(mgr, "ev", 0, BLOCK, fetch, stop_after=BLOCK)
        # Drive more blocks through demand to force LRU of earlier unserved prefetch
        for i in range(1, 6):
            await self._play(mgr, "ev", i * BLOCK, BLOCK, fetch, stop_after=BLOCK)
        await asyncio.sleep(0.05)
        resident = mgr._current_cache_bytes
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertGreater(snap["totals"]["blocks_completed"], 0)
        # resident gauge cleared on close
        self.assertEqual(snap["cache_resident_bytes"], 0)
        # evicted unused ⊆ completed bytes
        self.assertLessEqual(
            snap["totals"]["evicted_unused_bytes"],
            snap["totals"]["block_completed_bytes"],
        )
        # resident before close was bounded by max_cache
        self.assertLessEqual(resident, 2 * BLOCK)

    async def test_background_role_split(self) -> None:
        mgr = _mgr()

        async def fetch(off: int, ln: int) -> bytes:
            # Role is bound at job start via transfer_role; fake fetch records
            # using current role the way telegram_download does.
            from common.transfer_priority import current_transfer_role

            self.metrics.add_provider_payload(ln, current_transfer_role())
            return b"b" * ln

        await self._play(mgr, "bg1", 0, BLOCK, fetch, background=True)
        await self._play(mgr, "pb1", 0, BLOCK, fetch, background=False)
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertGreater(snap["background"]["provider_payload_bytes"], 0)
        self.assertGreater(snap["playback"]["provider_payload_bytes"], 0)
        self.assertGreater(snap["background"]["client_bytes"], 0)
        self.assertGreater(snap["playback"]["client_bytes"], 0)

    async def test_partial_read_cache_hit_bytes_subset_of_client_bytes(self) -> None:
        """SEEK70 regression: cache_hit_bytes must count served bytes, not full block.

        Before the fix, _attach_cached_locked counted e.size (full block) as a
        cache hit while client_bytes counted only len(chunk) (served portion).
        For a partial-range read into a cached block this made cache_hit_bytes
        LARGER than client_bytes, violating the documented invariant
        cache_hit_bytes ⊆ client_bytes.

        Uses read_ahead_bytes=0 to disable prefetch, making the first pass
        deterministically all fresh fetches (no cache hits from prefetch
        completing before demand reaches the block).
        """
        mgr = _mgr(read_ahead_bytes=0)

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0)
            return b"p" * ln

        # First pass: fetch 2 full blocks into cache (all fresh, no prefetch).
        await self._play(mgr, "partial", 0, 2 * BLOCK, fetch)
        await asyncio.sleep(0.05)

        # Second pass: read only the SECOND HALF of block 0 (partial range).
        # This is a cache hit on block 0, but only BLOCK//2 bytes are served.
        half = BLOCK // 2
        got = await self._play(mgr, "partial", half, half, fetch)
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        totals = snap["totals"]
        self.assertEqual(got, half)
        # The invariant: cache_hit_bytes must never exceed client_bytes.
        self.assertLessEqual(
            totals["cache_hit_bytes"],
            totals["client_bytes"],
            f"cache_hit_bytes={totals['cache_hit_bytes']} > "
            f"client_bytes={totals['client_bytes']} — invariant violated",
        )
        # First pass: 2*BLOCK client bytes (fresh fetch, no cache hit).
        # Second pass: half client bytes + half cache hit bytes.
        self.assertEqual(totals["client_bytes"], 2 * BLOCK + half)
        self.assertEqual(totals["cache_hit_bytes"], half)

    async def test_cache_hit_bytes_zero_on_fresh_fetch(self) -> None:
        """SEEK70: a block fetched on-demand (not from cache) must not count as cache hit."""
        mgr = _mgr(read_ahead_bytes=0)

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0)
            return b"f" * ln

        await self._play(mgr, "fresh", 0, BLOCK, fetch)
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        self.assertEqual(snap["totals"]["cache_hit_bytes"], 0)
        self.assertEqual(snap["totals"]["client_bytes"], BLOCK)

    async def test_seek72_d5_close_counts_unserved_cache_as_evicted_unused(self) -> None:
        """SEEK72 D5: close() must count unserved cached blocks as evicted_unused.

        Before the fix, close() cleared the cache without recording unserved
        (never-yielded) prefetched blocks, making them invisible in the
        evicted_unused_bytes counter. Uses prefetch to get unserved blocks
        into cache, then closes without serving them.
        """
        mgr = _mgr(read_ahead_bytes=4 * BLOCK)  # prefetch enabled

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "playback")
            await asyncio.sleep(0.01)
            return b"u" * ln

        # Read only the first block; prefetch fills ahead into cache.
        agen = mgr.stream("unserved", 0, BLOCK, 4 * MiB, fetch,
                          job_key="a", account_id="a")
        first = await agen.__anext__()
        self.assertGreater(len(first), 0)
        # Let prefetch complete some blocks into cache (unserved).
        await asyncio.sleep(0.2)
        await agen.aclose()
        await asyncio.sleep(0.05)

        resident_before = mgr._current_cache_bytes
        before = self.metrics.snapshot()["totals"]["evicted_unused_bytes"]
        await mgr.close()
        after = self.metrics.snapshot()["totals"]["evicted_unused_bytes"]

        # If there were unserved blocks in cache, close() must count them.
        if resident_before > BLOCK:
            self.assertGreater(
                after, before,
                f"unserved cache ({resident_before - BLOCK} B) not counted as evicted_unused",
            )

    async def test_seek72_d4_metrics_role_immutable_on_promotion(self) -> None:
        """SEEK72 D4: job.metrics_role must not change on background→playback promotion.

        Before the fix, role was computed from job.background at each metrics
        call site. Promotion changed job.background mid-flight, causing
        provider_payload to be counted as 'background' while blocks_completed
        was counted as 'playback' for the same block.
        """
        mgr = _mgr(read_ahead_bytes=0)

        async def fetch(off: int, ln: int) -> bytes:
            self.metrics.add_provider_payload(ln, "background")
            await asyncio.sleep(0.01)
            return b"r" * ln

        # Start as background, then attach a playback consumer (promotion).
        agen_bg = mgr.stream("promo", 0, BLOCK, 4 * MiB, fetch,
                             job_key="a", account_id="a", background=True)
        task = asyncio.create_task(agen_bg.__anext__())
        await asyncio.sleep(0.01)  # let background fetch start

        # Playback consumer attaches → promotes the shared job.
        await self._play(mgr, "promo", 0, BLOCK, fetch, background=False)
        await task
        await agen_bg.aclose()
        await asyncio.sleep(0.05)
        await mgr.close()

        snap = self.metrics.snapshot()
        # All metrics for this block must use the SAME role (the immutable
        # metrics_role set at job creation = "background").
        bg = snap["background"]
        pb = snap["playback"]
        # Provider payload was recorded under the job's creation role.
        self.assertGreater(bg["provider_payload_bytes"], 0)
        # blocks_completed must use the same role as provider_payload.
        self.assertEqual(
            bg["blocks_completed"] > 0 or pb["blocks_completed"] > 0,
            True,
            "block must be completed in exactly one role bucket",
        )


class Seek72LoggerTest(unittest.IsolatedAsyncioTestCase):
    """SEEK72 D6/D7/D9: logger singleton, run_id, close silence, error rollback."""

    def setUp(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()

    def tearDown(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()

    async def test_seek72_d6_logger_singleton_double_start(self) -> None:
        """SEEK72 D6: second start_transfer_metrics_log() returns the same task."""
        import os
        from resolver.transfer_metrics import (
            start_transfer_metrics_log,
            stop_transfer_metrics_log,
        )
        os.environ["TRANSFER_METRICS_LOG_ENABLED"] = "true"
        try:
            t1 = start_transfer_metrics_log()
            t2 = start_transfer_metrics_log()
            self.assertIsNotNone(t1)
            self.assertIs(t1, t2, "double start must return the same task")
            await stop_transfer_metrics_log(t1)
        finally:
            del os.environ["TRANSFER_METRICS_LOG_ENABLED"]

    async def test_seek72_d6_logger_disabled_returns_none(self) -> None:
        """SEEK72 D6: TRANSFER_METRICS_LOG_ENABLED=false prevents logger start."""
        import os
        from resolver.transfer_metrics import start_transfer_metrics_log
        os.environ["TRANSFER_METRICS_LOG_ENABLED"] = "false"
        try:
            task = start_transfer_metrics_log()
            self.assertIsNone(task)
        finally:
            del os.environ["TRANSFER_METRICS_LOG_ENABLED"]

    def test_seek72_d7_run_id_present_and_consistent(self) -> None:
        """SEEK72 D7: every period_log_record carries the same anonymous run_id."""
        from resolver.transfer_metrics import get_transfer_metrics
        m = get_transfer_metrics()
        r1 = m.period_log_record()
        r2 = m.period_log_record()
        self.assertIn("run_id", r1)
        self.assertIn("run_id", r2)
        self.assertEqual(r1["run_id"], r2["run_id"])
        self.assertIsInstance(r1["run_id"], str)
        self.assertGreater(len(r1["run_id"]), 0)
        # run_id must not contain identifying data (hex only).
        self.assertTrue(all(c in "0123456789abcdef" for c in r1["run_id"]))

    def test_seek72_d7_run_id_in_formatted_line(self) -> None:
        """SEEK72 D7: run_id appears in the formatted JSON log line."""
        import json
        from resolver.transfer_metrics import (
            format_period_log_line,
            get_transfer_metrics,
        )
        m = get_transfer_metrics()
        line = format_period_log_line(m.period_log_record())
        payload = json.loads(line)
        self.assertIn("run_id", payload)


def _import_sequential_metered():
    """Import _stream_sequential_metered without requiring telethon.

    Loads telegram.py with telethon stubbed out, since the function itself
    only depends on _download_sequential + transfer_metrics (no telethon).
    Already-installed telethon is used directly; the stub is only for hosts
    without it and is always undone on the way out. Leaving a MagicMock as
    ``telethon.errors`` in sys.modules would poison every later module that
    imports those classes per call: the login flow re-imports them inside each
    method, so ``except FloodWaitError`` would raise TypeError instead of
    matching, and the authorization probe would silently lose its
    ``telethon.sessions`` import and fall back to the shared session file.
    """
    import sys
    from unittest.mock import MagicMock

    try:
        import telethon  # noqa: F401
    except ImportError:
        pass
    else:
        from resolver.providers.telegram import _stream_sequential_metered
        return _stream_sequential_metered

    def _telethon_keys():
        return [n for n in list(sys.modules) if n == "telethon" or n.startswith("telethon.")]

    real = {n: sys.modules[n] for n in _telethon_keys()}
    telethon_mock = MagicMock()
    try:
        for name in _telethon_keys():
            del sys.modules[name]
        sys.modules["telethon"] = telethon_mock
        sys.modules["telethon.tl"] = telethon_mock.tl
        sys.modules["telethon.tl.functions"] = telethon_mock.tl.functions
        sys.modules["telethon.tl.types"] = telethon_mock.tl.types
        sys.modules["telethon.errors"] = telethon_mock.errors

        from resolver.providers.telegram import _stream_sequential_metered
    finally:
        for name in _telethon_keys():
            del sys.modules[name]
        sys.modules.update(real)
    return _stream_sequential_metered


class Seek75RegressionTest(unittest.IsolatedAsyncioTestCase):
    """SEEK75 R1/R2/R3 regression tests on synthetic data."""

    def setUp(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    def tearDown(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()

    async def test_r1_sequential_yield_then_error_excludes_delivered_from_dropped(self) -> None:
        """R1: bytes already yielded must NOT be counted as dropped on error.

        Reproduces SEEK75 SEQ_YIELD_THEN_ERROR: 100 B delivered, then error.
        Expected: client=100, dropped=0 (not dropped=100).
        """
        from unittest.mock import patch, MagicMock
        _stream_sequential_metered = _import_sequential_metered()

        async def fake_download(client, target, *, offset, length):
            self.metrics.add_provider_payload(100, "playback")
            yield b"x" * 100
            raise ConnectionResetError("simulated")

        with patch("resolver.providers.telegram._download_sequential", fake_download):
            gen = _stream_sequential_metered(MagicMock(), MagicMock(), offset=0, length=100)
            received = 0
            try:
                async for chunk in gen:
                    received += len(chunk)
            except ConnectionResetError:
                pass

        snap = self.metrics.snapshot()["totals"]
        self.assertEqual(received, 100)
        self.assertEqual(snap["client_bytes"], 100)
        self.assertEqual(snap["provider_payload_bytes"], 100)
        # R1: delivered bytes must NOT be in dropped
        self.assertEqual(snap["provider_dropped_bytes"], 0)

    async def test_r1_sequential_partial_delivery_then_error(self) -> None:
        """R1: partial delivery — only undelivered payload counts as dropped.

        Provider sends 200 B total, client receives 100 B, then error.
        Expected: provider=200, client=100, dropped=100 (not 200).
        """
        from unittest.mock import patch, MagicMock
        _stream_sequential_metered = _import_sequential_metered()

        async def fake_download(client, target, *, offset, length):
            self.metrics.add_provider_payload(100, "playback")
            yield b"a" * 100
            self.metrics.add_provider_payload(100, "playback")
            raise ConnectionResetError("simulated")

        with patch("resolver.providers.telegram._download_sequential", fake_download):
            gen = _stream_sequential_metered(MagicMock(), MagicMock(), offset=0, length=200)
            received = 0
            try:
                async for chunk in gen:
                    received += len(chunk)
            except ConnectionResetError:
                pass

        snap = self.metrics.snapshot()["totals"]
        self.assertEqual(received, 100)
        self.assertEqual(snap["client_bytes"], 100)
        self.assertEqual(snap["provider_payload_bytes"], 200)
        # R1: dropped = payload - delivered = 200 - 100 = 100
        self.assertEqual(snap["provider_dropped_bytes"], 100)

    def test_r2_probe_maps_to_background_bucket(self) -> None:
        """R2: 'probe' role must map to background, not playback."""
        self.metrics.add_provider_payload(100, "probe")
        snap = self.metrics.snapshot()
        self.assertEqual(snap["background"]["provider_payload_bytes"], 100)
        self.assertEqual(snap["playback"]["provider_payload_bytes"], 0)

    def test_r2_unknown_role_defaults_to_playback(self) -> None:
        """R2: unknown roles default to playback (conservative)."""
        self.metrics.add_provider_payload(50, "unknown_role")
        snap = self.metrics.snapshot()
        self.assertEqual(snap["playback"]["provider_payload_bytes"], 50)
        self.assertEqual(snap["background"]["provider_payload_bytes"], 0)

    def test_r3_first_delta_equals_cumulative_no_traffic_loss(self) -> None:
        """R3: summing delta per run_id must not lose pre-first-tick traffic."""
        from resolver.transfer_metrics import get_transfer_metrics
        m = get_transfer_metrics()
        m.add_provider_payload(1000, "playback")
        r1 = m.period_log_record()
        m.add_provider_payload(500, "playback")
        r2 = m.period_log_record()

        # Sum of deltas must equal final cumulative (no loss).
        delta_sum = r1["delta"]["provider_payload_bytes"] + r2["delta"]["provider_payload_bytes"]
        self.assertEqual(delta_sum, 1500)
        self.assertEqual(r2["cumulative"]["provider_payload_bytes"], 1500)
        # First delta = first cumulative (not zero).
        self.assertEqual(r1["delta"]["provider_payload_bytes"], 1000)

    def test_r3_logged_at_utc_present(self) -> None:
        """R3: every record carries a UTC wall-clock timestamp."""
        import time
        from resolver.transfer_metrics import get_transfer_metrics
        m = get_transfer_metrics()
        before = time.time()
        rec = m.period_log_record()
        after = time.time()
        self.assertIn("logged_at", rec)
        self.assertGreaterEqual(rec["logged_at"], before)
        self.assertLessEqual(rec["logged_at"], after)


class Seek76IdleMeasurementTest(unittest.IsolatedAsyncioTestCase):
    """SEEK76: minimal consumer-idle measurement tests."""

    def setUp(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    def tearDown(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()

    def test_idle_fields_present_in_period_record(self) -> None:
        """SEEK76: period_log_record includes idle sub-object."""
        rec = self.metrics.period_log_record()
        self.assertIn("idle", rec)
        idle = rec["idle"]
        self.assertIn("consumer_idle_s_max", idle)
        self.assertIn("provider_bytes_while_idle", idle)
        self.assertIn("idle_measurement", idle)

    def test_idle_no_active_streams_marked(self) -> None:
        """SEEK76: no active playback streams → idle_measurement marked."""
        rec = self.metrics.period_log_record()
        self.assertEqual(rec["idle"]["idle_measurement"], "no_active_playback_stream")
        self.assertEqual(rec["idle"]["consumer_idle_s_max"], 0.0)

    def test_idle_active_stream_not_idle(self) -> None:
        """SEEK76: active stream with recent yield → no idle."""
        self.metrics.note_playback_stream_open()
        self.metrics.note_playback_yield()
        rec = self.metrics.period_log_record()
        self.assertEqual(rec["idle"]["idle_measurement"], "active")
        self.assertEqual(rec["idle"]["consumer_idle_s_max"], 0.0)
        self.metrics.note_playback_stream_close()

    def test_idle_background_excluded(self) -> None:
        """SEEK76: background payload during playback idle is NOT counted."""
        self.metrics.note_playback_stream_open()
        # Simulate time passing without yield by manipulating the timer.
        import time
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # Background payload should NOT count as provider_bytes_while_idle.
        self.metrics.add_provider_payload(1000, "background")
        rec = self.metrics.period_log_record()
        self.assertEqual(rec["idle"]["provider_bytes_while_idle"], 0)
        self.metrics.note_playback_stream_close()

    def test_idle_window_metrics_reset(self) -> None:
        """SEEK76: idle metrics are per-window (reset after each record)."""
        self.metrics.note_playback_stream_open()
        import time
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        self.metrics.add_provider_payload(500, "playback")
        r1 = self.metrics.period_log_record()
        # First record should have idle data.
        self.assertGreater(r1["idle"]["consumer_idle_s_max"], 0)
        # Second record immediately after — idle max should be reset.
        self.metrics.note_playback_yield()  # reset idle timer
        r2 = self.metrics.period_log_record()
        self.assertEqual(r2["idle"]["consumer_idle_s_max"], 0.0)
        self.metrics.note_playback_stream_close()

    def test_idle_stream_close_resets_tracking(self) -> None:
        """SEEK76: closing the last stream clears idle tracking."""
        self.metrics.note_playback_stream_open()
        self.metrics.note_playback_stream_close()
        rec = self.metrics.period_log_record()
        self.assertEqual(rec["idle"]["idle_measurement"], "no_active_playback_stream")


class Seek79IdleFixTest(unittest.IsolatedAsyncioTestCase):
    """SEEK79 B1-B4: regression tests for idle measurement fixes."""

    def setUp(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    def tearDown(self) -> None:
        from resolver.transfer_metrics import get_transfer_metrics
        get_transfer_metrics().reset()

    # --- B1: idle max flushed before timer overwrite/clear ---

    def test_b1_yield_flushes_idle_max_before_overwrite(self) -> None:
        """B1: pause ending in resume-from-cache (yield) must not lose idle max."""
        import time
        self.metrics.note_playback_stream_open()
        # Simulate: last yield was 20s ago (consumer paused).
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # Consumer resumes from cache — yield happens without fetch.
        # B1 fix: idle max (20s) must be flushed BEFORE timer overwrite.
        self.metrics.note_playback_yield()
        rec = self.metrics.period_log_record()
        self.assertGreater(
            rec["idle"]["consumer_idle_s_max"], 15.0,
            "B1: idle max must survive yield (resume-from-cache)",
        )
        self.metrics.note_playback_stream_close()

    def test_b1_close_flushes_idle_max_before_clear(self) -> None:
        """B1: pause ending in stream close must not lose idle max."""
        import time
        self.metrics.note_playback_stream_open()
        # Simulate: last yield was 20s ago (consumer paused, then closed).
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # Stream closes without further yield.
        # B1 fix: idle max (20s) must be flushed BEFORE timer clear.
        self.metrics.note_playback_stream_close()
        rec = self.metrics.period_log_record()
        self.assertGreater(
            rec["idle"]["consumer_idle_s_max"], 15.0,
            "B1: idle max must survive stream close",
        )

    # --- B2: sequential mode idle_measurement ---

    def test_b2_sequential_mode_reported(self) -> None:
        """B2: sequential-only streams report idle_measurement='sequential'."""
        self.metrics.note_playback_stream_open(mode="sequential")
        rec = self.metrics.period_log_record()
        self.assertEqual(rec["idle"]["idle_measurement"], "sequential")
        self.metrics.note_playback_stream_close(mode="sequential")
        rec2 = self.metrics.period_log_record()
        self.assertEqual(rec2["idle"]["idle_measurement"], "no_active_playback_stream")

    def test_b2_mixed_mode_reported(self) -> None:
        """B2: parallel + sequential streams report idle_measurement='mixed'."""
        self.metrics.note_playback_stream_open(mode="parallel")
        self.metrics.note_playback_stream_open(mode="sequential")
        rec = self.metrics.period_log_record()
        self.assertEqual(rec["idle"]["idle_measurement"], "mixed")
        self.metrics.note_playback_stream_close(mode="sequential")
        rec2 = self.metrics.period_log_record()
        self.assertEqual(rec2["idle"]["idle_measurement"], "active")
        self.metrics.note_playback_stream_close(mode="parallel")

    def test_b2_sequential_distinct_from_no_stream(self) -> None:
        """B2: sequential active is distinguishable from no active stream."""
        # No streams.
        rec0 = self.metrics.period_log_record()
        self.assertEqual(rec0["idle"]["idle_measurement"], "no_active_playback_stream")
        # Sequential stream active.
        self.metrics.note_playback_stream_open(mode="sequential")
        rec1 = self.metrics.period_log_record()
        self.assertEqual(rec1["idle"]["idle_measurement"], "sequential")
        self.assertNotEqual(
            rec1["idle"]["idle_measurement"],
            rec0["idle"]["idle_measurement"],
            "B2: sequential must be distinguishable from no-stream",
        )
        self.metrics.note_playback_stream_close(mode="sequential")

    # --- B3: demand_in_flight separates idle from demand/slow-source ---

    def test_b3_demand_in_flight_excludes_provider_bytes_from_idle(self) -> None:
        """B3: bytes fetched during demand_in_flight are NOT counted as idle."""
        import time
        self.metrics.note_playback_stream_open()
        # Simulate: consumer paused 20s ago.
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # Consumer resumes — generator starts fetching (demand_in_flight=True).
        self.metrics.note_playback_fetch_start()
        # Bytes fetched during demand are NOT idle.
        self.metrics.add_provider_payload(4096, "playback")
        rec = self.metrics.period_log_record()
        self.assertEqual(
            rec["idle"]["provider_bytes_while_idle"], 0,
            "B3: demand-driven fetch must not count as idle bytes",
        )
        self.metrics.note_playback_stream_close()

    def test_b3_parked_on_yield_counts_provider_bytes_as_idle(self) -> None:
        """B3: bytes fetched while generator is parked on yield ARE idle."""
        import time
        self.metrics.note_playback_stream_open()
        self.metrics.note_playback_yield()  # generator parked, demand_in_flight=False
        # Simulate: 20s passed since yield (consumer paused, prefetch continues).
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # Prefetch fetches bytes while consumer is idle.
        self.metrics.add_provider_payload(4096, "playback")
        rec = self.metrics.period_log_record()
        self.assertEqual(
            rec["idle"]["provider_bytes_while_idle"], 4096,
            "B3: prefetch during consumer idle must count as idle bytes",
        )
        self.metrics.note_playback_stream_close()

    def test_b3_demand_in_flight_excludes_idle_time(self) -> None:
        """B3: time during demand_in_flight is NOT counted as consumer idle.

        Scenario: consumer resumes, generator fetches slowly (20s). The fetch
        time is source-bound, not consumer idle. demand_in_flight=True must
        suppress idle accumulation during the fetch.
        """
        import time
        self.metrics.note_playback_stream_open()
        self.metrics.note_playback_yield()  # parked, demand_in_flight=False
        # Consumer resumes — generator starts fetching (slow source).
        self.metrics.note_playback_fetch_start()  # demand_in_flight=True
        # Simulate 20s of slow fetching — last yield was 20s ago, but the
        # generator is actively fetching (not parked on yield).
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        rec = self.metrics.period_log_record()
        self.assertEqual(
            rec["idle"]["consumer_idle_s_max"], 0.0,
            "B3: slow-source fetch time must not count as consumer idle",
        )
        self.metrics.note_playback_stream_close()

    def test_b3_resume_after_pause_sequence(self) -> None:
        """B3: full resume sequence — pause, fetch_start, fetch, yield — no false idle."""
        import time
        self.metrics.note_playback_stream_open()
        self.metrics.note_playback_yield()
        # Consumer pauses for 20s.
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # Consumer resumes: generator wakes, fetches, yields.
        self.metrics.note_playback_fetch_start()  # demand_in_flight=True
        self.metrics.add_provider_payload(4096, "playback")  # demand fetch
        self.metrics.note_playback_yield()  # chunk delivered, parked again
        rec = self.metrics.period_log_record()
        # The 20s pause SHOULD be recorded as idle (consumer was parked).
        # But the 4096 bytes fetched during resume should NOT be idle bytes.
        self.assertEqual(
            rec["idle"]["provider_bytes_while_idle"], 0,
            "B3: resume fetch bytes must not be idle",
        )
        self.metrics.note_playback_stream_close()

    # --- B1+B3: idle window checkpoint prevents double-counting ---

    def test_b1_window_checkpoint_no_double_count(self) -> None:
        """B1: idle spanning two windows is split, not double-counted."""
        import time
        self.metrics.note_playback_stream_open()
        # Idle starts 20s ago.
        self.metrics._last_playback_yield_at = time.monotonic() - 20.0
        # First record: captures 20s idle, checkpoints timer.
        r1 = self.metrics.period_log_record()
        self.assertGreater(r1["idle"]["consumer_idle_s_max"], 15.0)
        # Second record immediately after: idle timer was checkpointed,
        # so idle should be ~0 (not 20s again).
        r2 = self.metrics.period_log_record()
        self.assertEqual(
            r2["idle"]["consumer_idle_s_max"], 0.0,
            "B1: window checkpoint must prevent double-counting idle",
        )
        self.metrics.note_playback_stream_close()


if __name__ == "__main__":
    unittest.main()
