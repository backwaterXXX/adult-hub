"""Tests for bounded parallel Telegram streaming (v1).

Covers ``resolver/telegram_stream.py::ParallelTelegramStreamManager`` using a
fake async fetch callable only -- no Telegram/network access.

Contract under test (implemented in ``resolver/telegram_stream.py``):
    ParallelTelegramStreamManager(
        workers=3, global_workers=6, block_size=524288,
        read_ahead_bytes=33554432, max_cache_bytes=134217728,
        cache_ttl_seconds=120)
    async generator stream(key, offset, length, total, fetch)
        fetch: async callable(offset:int, length:int) -> bytes
    async close()

Also covers narrow resolver/app.py Telegram HEAD/range truthfulness:
suffix Range bytes=-N, 416 Content-Range bytes */total, HEAD parity
without consuming the download iterator.
"""

import asyncio
import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path

# PostgreSQL-only: resolver cache/diagnostics read DATABASE_URL (no SQLite
# files). Point it at the test database BEFORE importing the resolver app
# (its cache/diagnostics singletons resolve the URL at import).
from pg_helper import TEST_URL

if TEST_URL:
    os.environ["DATABASE_URL"] = TEST_URL
else:
    os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))


try:
    from resolver.telegram_stream import ParallelTelegramStreamManager  # type: ignore
    STREAM_AVAILABLE = True
    _STREAM_IMPORT_ERROR = None
except Exception as exc:  # module may not exist yet in some checkouts
    ParallelTelegramStreamManager = None
    STREAM_AVAILABLE = False
    _STREAM_IMPORT_ERROR = exc

try:
    import resolver.app as resolver_app
    RESOLVER_AVAILABLE = True
    _RESOLVER_IMPORT_ERROR = None
except Exception as exc:
    resolver_app = None
    RESOLVER_AVAILABLE = False
    _RESOLVER_IMPORT_ERROR = exc


def _retained_future_bytes(mgr, job_cls) -> int:
    """Bytes held by completed job futures whose blocks are no longer cached."""
    import gc as _gc
    _gc.collect()
    cached_ids = {id(e.data) for e in mgr._cache.values()}
    fut_only = 0
    for obj in _gc.get_objects():
        if isinstance(obj, job_cls):
            f = obj.future
            if f.done() and not f.cancelled():
                try:
                    if f.exception() is None:
                        d = f.result()
                        if d is not None and id(d) not in cached_ids:
                            fut_only += len(d)
                except Exception:
                    pass
    return fut_only


def _require_stream(testcase):
    if not STREAM_AVAILABLE:
        testcase.skipTest(
            f"telegram_stream not available yet: {_STREAM_IMPORT_ERROR}")


def _require_resolver(testcase):
    if not RESOLVER_AVAILABLE:
        testcase.skipTest(
            f"resolver app not available: {_RESOLVER_IMPORT_ERROR}")


def make_source(total_bytes, delay_per_block=None, failures=None):
    """Deterministic fake Telegram file: byte i == i % 256."""
    data = bytes(i % 256 for i in range(total_bytes))
    calls = []
    in_flight = {"n": 0, "max": 0}
    lock = None  # created lazily inside loop

    async def fetch(offset, length):
        nonlocal lock
        if lock is None:
            lock = asyncio.Lock()
        async with lock:
            in_flight["n"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["n"])
        try:
            calls.append((offset, length))
            if failures and (offset, length) in failures:
                raise IOError("injected fetch failure")
            delay = 0
            if delay_per_block:
                delay = delay_per_block(offset, length)
            if delay:
                await asyncio.sleep(delay)
            if offset >= len(data):
                return b""
            end = len(data) if length is None else min(len(data), offset + length)
            return data[offset:end]
        finally:
            async with lock:
                in_flight["n"] -= 1

    return data, fetch, calls, in_flight


async def collect(stream_agen):
    out = bytearray()
    async for chunk in stream_agen:
        out += chunk
    return bytes(out)


class TestStreamManagerContract(unittest.IsolatedAsyncioTestCase):
    async def test_constructor_defaults(self):
        _require_stream(self)
        sig = inspect.signature(ParallelTelegramStreamManager.__init__)
        params = sig.parameters
        expected = {
            "workers": 3,
            "global_workers": 6,
            "block_size": 524288,
            "read_ahead_bytes": 33554432,
            "max_cache_bytes": 134217728,
            "cache_ttl_seconds": 120,
        }
        for name, default in expected.items():
            self.assertIn(name, params, f"missing ctor kwarg {name}")
            self.assertEqual(params[name].default, default,
                             f"ctor default for {name}")
        mgr = ParallelTelegramStreamManager()
        await mgr.close()
        mgr2 = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=1024,
            read_ahead_bytes=4096, max_cache_bytes=1 << 20,
            cache_ttl_seconds=60)
        await mgr2.close()

    async def test_stream_method_signature(self):
        _require_stream(self)
        self.assertTrue(hasattr(ParallelTelegramStreamManager, "stream"))
        self.assertTrue(hasattr(ParallelTelegramStreamManager, "close"))
        sig = inspect.signature(ParallelTelegramStreamManager.stream)
        for name in ("key", "offset", "length", "total", "fetch"):
            self.assertIn(name, sig.parameters, f"stream() missing {name}")
        self.assertTrue(inspect.isasyncgenfunction(
            ParallelTelegramStreamManager.stream) or inspect.iscoroutinefunction(
            ParallelTelegramStreamManager.stream),
            "stream must be async generator function or async function "
            "returning an async iterator")


class TestParallelStreamBehavior(unittest.IsolatedAsyncioTestCase):
    async def _mgr(self, **kw):
        _require_stream(self)
        kw.setdefault("workers", 3)
        kw.setdefault("global_workers", 6)
        kw.setdefault("block_size", 65536)
        kw.setdefault("read_ahead_bytes", 256 * 1024)
        kw.setdefault("max_cache_bytes", 8 * 1024 * 1024)
        kw.setdefault("cache_ttl_seconds", 120)
        return ParallelTelegramStreamManager(**kw)

    async def test_exact_bytes_arbitrary_ranges(self):
        mgr = await self._mgr()
        try:
            total = 300_000
            data, fetch, _, _ = make_source(total)
            for offset, length in [(0, None), (0, 10), (1, 1),
                                   (65535, 2), (65536, 65536),
                                   (100, 200_000), (total - 100, 100),
                                   (total - 1, 1), (12345, 99999)]:
                expected = data[offset:offset + length] if length is not None else data[offset:]
                got = await collect(mgr.stream("k1", offset, length, total, fetch))
                self.assertEqual(got, expected,
                                 f"mismatch at offset={offset} length={length}")
        finally:
            await mgr.close()

    async def test_reordered_completion_still_ordered(self):
        mgr = await self._mgr(block_size=16384, read_ahead_bytes=128 * 1024)
        try:
            total = 128 * 1024
            data, _, _, _ = make_source(total)

            def delay(offset, length):
                # even blocks slow, odd blocks fast -> completions reorder
                return 0.05 if (offset // 16384) % 2 == 0 else 0.0

            _, fetch, _, _ = make_source(total, delay_per_block=delay)
            got = await collect(mgr.stream("reorder", 0, None, total, fetch))
            self.assertEqual(got, data)
        finally:
            await mgr.close()

    async def test_missing_next_block_wait(self):
        mgr = await self._mgr(block_size=8192, read_ahead_bytes=64 * 1024)
        try:
            total = 32 * 1024
            data, _, _, _ = make_source(total)
            gated = asyncio.Event()

            async def fetch(offset, length):
                if offset == 0:
                    await asyncio.wait_for(gated.wait(), timeout=5.0)
                await asyncio.sleep(0)
                end = min(len(data), offset + length)
                return data[offset:end]

            async def releaser():
                await asyncio.sleep(0.1)
                gated.set()

            task = asyncio.create_task(collect(mgr.stream("wait", 0, None, total, fetch)))
            rel = asyncio.create_task(releaser())
            got = await asyncio.wait_for(task, timeout=10.0)
            await rel
            self.assertEqual(got, data)
        finally:
            await mgr.close()

    async def test_truncated_source_fails_explicitly(self):
        # Declared total exceeding the fetchable bytes is a contract
        # violation: the manager requires exact block lengths, so the
        # stream must FAIL explicitly rather than emit a truncated body
        # that would disagree with the advertised Content-Length.
        mgr = await self._mgr(block_size=8192)
        try:
            total = 20_000  # declared total larger than real file
            real = 10_000
            _, fetch, _, _ = make_source(real)
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(
                    collect(mgr.stream("trunc", 0, None, total, fetch)),
                    timeout=10.0)
        finally:
            await mgr.close()

    async def test_eof_boundary_exact(self):
        # Ranges ending exactly at EOF stream fully; ranges starting at or
        # past EOF yield empty without hanging.
        mgr = await self._mgr(block_size=8192)
        try:
            total = 20_000
            data, fetch, _, _ = make_source(total)
            got = await asyncio.wait_for(
                collect(mgr.stream("eof", 0, None, total, fetch)), timeout=10.0)
            self.assertEqual(got, data)
            got2 = await asyncio.wait_for(
                collect(mgr.stream("eof", total, 100, total, fetch)),
                timeout=10.0)
            self.assertEqual(got2, b"")
            got3 = await asyncio.wait_for(
                collect(mgr.stream("eof", total + 100, 100, total + 1000, fetch)),
                timeout=10.0)
            self.assertEqual(got3, b"")
        finally:
            await mgr.close()

    async def test_overlapping_readers_deduplicate(self):
        mgr = await self._mgr(block_size=16384, read_ahead_bytes=64 * 1024)
        try:
            total = 128 * 1024
            data, fetch, calls, _ = make_source(total)
            a = asyncio.create_task(collect(mgr.stream("same", 0, None, total, fetch)))
            b = asyncio.create_task(collect(mgr.stream("same", 0, None, total, fetch)))
            ra, rb = await asyncio.wait_for(asyncio.gather(a, b), timeout=15.0)
            self.assertEqual(ra, data)
            self.assertEqual(rb, data)
            # naive would fetch every block twice; dedup must do strictly less
            naive = (total + 16384 - 1) // 16384 * 2
            self.assertLess(len(calls), naive,
                            f"no dedup: {len(calls)} fetches vs naive {naive}")
        finally:
            await mgr.close()

    async def test_cancel_one_sharing_block_preserves_another(self):
        # Both readers await the SAME shared block future; cancelling one
        # must not break the other (shared futures must be shielded and
        # cleanup must not cancel work a live consumer still needs).
        mgr = await self._mgr(workers=1, block_size=8192,
                              read_ahead_bytes=0)
        try:
            total = 8192  # single block: both readers share one future
            data, _, _, _ = make_source(total)
            gate = asyncio.Event()
            fetch_started = asyncio.Event()

            async def fetch(offset, length):
                fetch_started.set()
                await asyncio.wait_for(gate.wait(), timeout=10.0)
                end = min(len(data), offset + length)
                return data[offset:end]

            a = asyncio.create_task(
                collect(mgr.stream("shared", 0, None, total, fetch)))
            b = asyncio.create_task(
                collect(mgr.stream("shared", 0, None, total, fetch)))
            # Wait until the shared fetch is in flight, then give the
            # second reader a chance to attach to the same future.
            await asyncio.wait_for(fetch_started.wait(), timeout=10.0)
            await asyncio.sleep(0.1)
            a.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await a
            gate.set()
            rb = await asyncio.wait_for(b, timeout=10.0)
            self.assertEqual(rb, data)
        finally:
            await mgr.close()

    async def test_tight_budget_single_block_cache_no_deadlock(self):
        # max_cache_bytes == block_size: the previous block must be
        # released before the next block's memory is reserved, otherwise
        # the stream deadlocks holding a pinned block while waiting.
        for read_ahead in (0, 4096):
            mgr = await self._mgr(workers=1, block_size=4096,
                                  read_ahead_bytes=read_ahead,
                                  max_cache_bytes=4096)
            try:
                total = 4 * 4096
                data, fetch, _, _ = make_source(total)
                try:
                    got = await asyncio.wait_for(
                        collect(mgr.stream("tight", 0, None, total, fetch)),
                        timeout=15.0)
                except asyncio.TimeoutError:
                    self.fail("deadlock under max_cache_bytes == block_size "
                              f"(read_ahead={read_ahead})")
                self.assertEqual(got, data)
            finally:
                await mgr.close()

    async def test_close_cleans_pending_tasks(self):
        _require_stream(self)
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=8192,
            read_ahead_bytes=32 * 1024, max_cache_bytes=1 << 20,
            cache_ttl_seconds=120)
        total = 256 * 1024
        _, fetch, _, _ = make_source(
            total, delay_per_block=lambda o, ln: 0.2)
        before = set(asyncio.all_tasks())
        readers = [asyncio.create_task(collect(
            mgr.stream(f"k{i}", 0, None, total, fetch))) for i in range(3)]
        await asyncio.sleep(0.05)
        await asyncio.wait_for(mgr.close(), timeout=10.0)
        for r in readers:
            if not r.done():
                r.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        await asyncio.sleep(0)
        leaked = [t for t in asyncio.all_tasks()
                  if t not in before and not t.done()]
        self.assertEqual(leaked, [], f"leaked tasks after close: {leaked}")

    async def test_bounded_fetch_window_and_cache(self):
        mgr = await self._mgr(workers=2, block_size=8192,
                              read_ahead_bytes=2 * 8192)
        try:
            total = 256 * 1024
            data, fetch, calls, in_flight = make_source(total)
            got = await asyncio.wait_for(
                collect(mgr.stream("bounded", 0, None, total, fetch)), timeout=20.0)
            self.assertEqual(got, data)
            # window bound: concurrency must stay small (workers + slack)
            self.assertLessEqual(in_flight["max"], 4,
                                 f"fetch window unbounded: {in_flight['max']}")
            # cache bound: total fetched bytes must not wildly exceed file
            fetched = sum(ln for _, ln in calls if ln)
            self.assertLessEqual(fetched, total + 4 * 8192,
                                 f"over-fetch {fetched} for total {total}")
        finally:
            await mgr.close()

    async def test_global_worker_limit(self):
        mgr = await self._mgr(workers=4, global_workers=2, block_size=8192,
                              read_ahead_bytes=64 * 1024)
        try:
            total = 64 * 1024
            data, fetch, _, in_flight = make_source(
                total, delay_per_block=lambda o, ln: 0.03)
            tasks = [asyncio.create_task(collect(
                mgr.stream(f"g{i}", 0, None, total, fetch))) for i in range(4)]
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=20.0)
            # Fairness: every key completes with exact bytes (no starvation
            # or cross-key corruption under the global cap).
            for got in results:
                self.assertEqual(got, data)
            self.assertLessEqual(in_flight["max"], 3,
                                 f"global limit exceeded: {in_flight['max']}")
        finally:
            await mgr.close()

    async def test_early_exit_releases_inflight(self):
        # Abandoning a stream must release jobs, memory reservations and
        # pins so the manager stays reusable and bounded.
        mgr = await self._mgr(workers=2, block_size=8192,
                              read_ahead_bytes=64 * 1024,
                              max_cache_bytes=256 * 1024)
        try:
            total = 256 * 1024
            data, fetch, _, _ = make_source(
                total, delay_per_block=lambda o, ln: 0.01)
            gen = mgr.stream("exit", 0, None, total, fetch)
            got = 0
            async for chunk in gen:
                got += len(chunk)
                if got >= 3 * 8192:
                    break
            await gen.aclose()
            await asyncio.sleep(0.05)
            self.assertEqual(dict(mgr._jobs), {})
            self.assertEqual(mgr._reserved_inflight_bytes, 0)
            # Manager remains usable for a fresh full stream afterwards.
            data2, fetch2, _, _ = make_source(total)
            rest = await asyncio.wait_for(
                collect(mgr.stream("exit2", 0, None, total, fetch2)),
                timeout=15.0)
            self.assertEqual(rest, data2)
        finally:
            await mgr.close()

    async def test_actual_memory_stays_within_bound(self):
        # Actual live payload bytes (cache + in-flight reservations +
        # completed-job futures, including blocks already LRU-evicted but
        # still retained by futures) must not exceed the configured budget.
        # The reader's own yielded output is a separate bounded working
        # buffer and is not counted here (this test retains no output).
        # No process-RSS bound is claimed.
        try:
            from resolver.telegram_stream import _Job  # internal; skip if refactored
        except ImportError:
            self.skipTest("telegram_stream internals refactored")
        mgr = await self._mgr(workers=3, block_size=8192,
                              read_ahead_bytes=16 * 8192,
                              max_cache_bytes=4 * 8192)
        try:
            total = 60 * 8192
            data, _, _, _ = make_source(total)
            # Slow the reader so prefetch runs ahead and evictions happen.

            async def slow_fetch(o, ln):
                await asyncio.sleep(0.002)
                return data[o:o + ln]

            gen = mgr.stream("membound", 0, None, total, slow_fetch)
            got = 0
            async for chunk in gen:
                got += len(chunk)
                await asyncio.sleep(0.005)
                if got >= 20 * 8192:
                    break
            fut_only = _retained_future_bytes(mgr, _Job)
            actual = mgr._current_cache_bytes + mgr._reserved_inflight_bytes + fut_only
            self.assertLessEqual(
                actual, mgr.max_cache_bytes,
                f"actual live {actual} exceeds budget {mgr.max_cache_bytes} "
                f"(cache={mgr._current_cache_bytes} "
                f"reserved={mgr._reserved_inflight_bytes} "
                f"evicted-but-retained={fut_only})")
            await gen.aclose()
        finally:
            await mgr.close()

    async def test_memory_bound_several_slow_streams_fast_fetch(self):
        # Memory pressure: several slow readers share one manager while
        # fetch completes instantly; accounted + retained payload bytes must
        # stay within the configured budget throughout, and every reader
        # still receives exact bytes.
        try:
            from resolver.telegram_stream import _Job  # internal; skip if refactored
        except ImportError:
            self.skipTest("telegram_stream internals refactored")
        mgr = await self._mgr(workers=3, global_workers=6, block_size=8192,
                              read_ahead_bytes=8 * 8192,
                              max_cache_bytes=8 * 8192)
        try:
            total = 40 * 8192
            data, _, _, _ = make_source(total)

            async def fast_fetch(o, ln):
                return data[o:o + ln]

            async def slow_reader(key, bound):
                got = 0
                async for chunk in mgr.stream(key, 0, None, total, fast_fetch):
                    got += len(chunk)
                    self.assertLessEqual(got, bound)
                    await asyncio.sleep(0.01)
                return got

            readers = [asyncio.create_task(slow_reader(f"slow{i}", total))
                       for i in range(3)]
            await asyncio.sleep(0.15)  # let pressure build mid-stream
            fut_only = _retained_future_bytes(mgr, _Job)
            actual = mgr._current_cache_bytes + mgr._reserved_inflight_bytes + fut_only
            self.assertLessEqual(
                actual, mgr.max_cache_bytes,
                f"actual live {actual} exceeds budget {mgr.max_cache_bytes} "
                f"(cache={mgr._current_cache_bytes} "
                f"reserved={mgr._reserved_inflight_bytes} "
                f"evicted-but-retained={fut_only})")
            results = await asyncio.wait_for(asyncio.gather(*readers), timeout=30.0)
            for got in results:
                self.assertEqual(got, total)
        finally:
            await mgr.close()

    async def test_demand_priority_no_starvation(self):
        mgr = await self._mgr(workers=2, block_size=8192,
                              read_ahead_bytes=64 * 1024)
        try:
            total = 128 * 1024
            data, fetch, _, _ = make_source(
                total, delay_per_block=lambda o, ln: 0.02)
            first = asyncio.create_task(
                collect(mgr.stream("seek", 0, None, total, fetch)))
            await asyncio.sleep(0.02)
            # a seek to the tail must still complete promptly (demand
            # priority over stale read-ahead), and the first reader too
            tail = await asyncio.wait_for(
                collect(mgr.stream("seek", total - 8192, 8192, total, fetch)),
                timeout=15.0)
            self.assertEqual(tail, data[total - 8192:])
            head = await asyncio.wait_for(first, timeout=15.0)
            self.assertEqual(head, data)
        finally:
            await mgr.close()


class TestBlockTimeoutRetry(unittest.IsolatedAsyncioTestCase):
    """Timed-out block fetches get one immediate retry before failing.

    A timeout usually means the Telegram DC connection went stale and is
    reconnecting in the background; the retry lands on the fresh connection
    instead of failing playback (users otherwise recover via manual refresh).
    """

    async def _mgr(self, **kw):
        _require_stream(self)
        kw.setdefault("workers", 1)
        kw.setdefault("global_workers", 1)
        kw.setdefault("block_size", 8192)
        kw.setdefault("read_ahead_bytes", 0)
        kw.setdefault("max_cache_bytes", 8 * 1024 * 1024)
        kw.setdefault("cache_ttl_seconds", 120)
        kw.setdefault("download_timeout_seconds", 0.2)
        kw.setdefault("timeout_retries", 1)
        return ParallelTelegramStreamManager(**kw)

    @staticmethod
    def _stalling_source(total, stalls=1):
        """Fake file whose first ``stalls`` fetch calls hang until cancelled."""
        data = bytes(i % 256 for i in range(total))
        calls = {"n": 0}

        async def fetch(offset, length):
            calls["n"] += 1
            if calls["n"] <= stalls:
                await asyncio.sleep(30.0)
            end = min(len(data), offset + length)
            return data[offset:end]

        return data, fetch, calls

    async def test_timeout_retry_recovers_stalled_block(self):
        mgr = await self._mgr()
        try:
            total = 8192  # single block
            data, fetch, calls = self._stalling_source(total)
            got = await asyncio.wait_for(
                collect(mgr.stream("stall", 0, None, total, fetch)), timeout=15.0)
            self.assertEqual(got, data)
            self.assertEqual(calls["n"], 2, "stalled fetch must be retried once")
        finally:
            await mgr.close()

    async def test_timeout_retries_exhausted_fails_stream(self):
        mgr = await self._mgr()
        try:
            total = 8192
            data, fetch, calls = self._stalling_source(total, stalls=99)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    collect(mgr.stream("dead", 0, None, total, fetch)), timeout=15.0)
            self.assertEqual(calls["n"], 2, "default retries is one extra attempt")
        finally:
            await mgr.close()

    async def test_timeout_retries_zero_single_attempt(self):
        mgr = await self._mgr(timeout_retries=0)
        try:
            total = 8192
            data, fetch, calls = self._stalling_source(total, stalls=99)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    collect(mgr.stream("fast", 0, None, total, fetch)), timeout=15.0)
            self.assertEqual(calls["n"], 1, "timeout_retries=0 disables the retry")
        finally:
            await mgr.close()


class TestResolverShutdown(unittest.IsolatedAsyncioTestCase):
    """App shutdown closes provider resources without creating a manager."""

    async def test_shutdown_awaits_provider_close(self):
        _require_resolver(self)
        from unittest.mock import patch
        closed = []

        class FakeProvider:
            async def close(self):
                closed.append(True)

        prov = FakeProvider()
        with patch.object(resolver_app, "get_provider", return_value=prov), \
             patch.object(resolver_app, "aclose_shared_client"), \
             patch.object(resolver_app.cache, "close"):
            # aclose_shared_client is auto-patched with AsyncMock.
            await resolver_app._on_shutdown()
        self.assertEqual(closed, [True])

    async def test_shutdown_does_not_create_manager(self):
        _require_resolver(self)
        from unittest.mock import patch
        accessed = []

        class FakeProvider:
            def __getattribute__(self, name):
                if name.startswith("__") or name == "close":
                    return object.__getattribute__(self, name)
                accessed.append(name)
                raise AttributeError(name)

            async def close(self):
                return None

        with patch.object(resolver_app, "get_provider",
                          return_value=FakeProvider()), \
             patch.object(resolver_app, "aclose_shared_client"), \
             patch.object(resolver_app.cache, "close"):
            await resolver_app._on_shutdown()
        # Only provider.close() may be touched: no stream_manager (or any
        # other attribute) access that could lazily create a manager.
        self.assertEqual(accessed, [])

    async def test_shutdown_tolerates_missing_or_failing_close(self):
        _require_resolver(self)
        from unittest.mock import patch

        class NoCloseProvider:
            pass

        class FailingProvider:
            async def close(self):
                raise RuntimeError("boom")

        for prov in (NoCloseProvider(), FailingProvider()):
            with patch.object(resolver_app, "get_provider",
                              return_value=prov), \
                 patch.object(resolver_app, "aclose_shared_client"), \
                 patch.object(resolver_app.cache, "close"):
                await resolver_app._on_shutdown()  # must never raise


class TestDeployedImportLayout(unittest.TestCase):
    """Deployment layout: common/, resolver/ and sync/ sit side by side in the app root.

    Runs a subprocess whose working directory and PYTHONPATH hold only symlinks to
    those three packages, as the images copy them, so the repository root (which
    holds the checkout's own files) is not importable. The provider must still
    build and close the parallel stream manager with no Telegram access.
    """

    def test_global_stream_manager_in_deployed_layout(self):
        import subprocess
        repo_dir = str(Path(__file__).parent.parent)
        with tempfile.TemporaryDirectory(prefix="deploy_layout_") as tmp:
            for package in ("common", "resolver", "sync"):
                os.symlink(os.path.join(repo_dir, package), os.path.join(tmp, package))
            env = dict(os.environ)
            env["PYTHONPATH"] = tmp
            for var in ("CONFIG_PATH", "DATABASE_URL"):
                env.pop(var, None)
            script = (
                "import asyncio, sys\n"
                "assert not any('adult-hub' in p and 'resolver' not in p and '.venv' not in p "
                "for p in sys.path), sys.path\n"
                "from resolver.providers.telegram import _get_global_stream_manager\n"
                "m = _get_global_stream_manager()\n"
                "assert type(m).__name__ == 'ParallelTelegramStreamManager', type(m)\n"
                "asyncio.run(m.close())\n"
                "print('DEPLOYED_LAYOUT_OK')\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=tmp, env=env, capture_output=True, text=True,
                timeout=30)
        self.assertEqual(
            proc.returncode, 0,
            f"deployed-layout import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("DEPLOYED_LAYOUT_OK", proc.stdout)



class TestCrossAccountBlockDeduplication(unittest.IsolatedAsyncioTestCase):
    async def test_two_account_jobs_one_canonical_block(self):
        """Finding 1: Two account-specific fetch jobs completing the same canonical block

        must preserve existing canonical bytes, avoid double-counting cache bytes,
        maintain pins, and deliver identical bytes to both readers.
        """
        _require_stream(self)
        mgr = ParallelTelegramStreamManager(
            workers=2,
            global_workers=4,
            block_size=1024,
            read_ahead_bytes=0,
            max_cache_bytes=1048576,
        )

        acc1_barrier = asyncio.Event()
        acc2_barrier = asyncio.Event()

        canonical_payload = b"X" * 1024
        acc2_payload = b"Y" * 1024  # Alternative payload for testing preservation

        async def fetch_acc1(offset: int, length: int) -> bytes:
            await acc1_barrier.wait()
            return canonical_payload

        async def fetch_acc2(offset: int, length: int) -> bytes:
            await acc2_barrier.wait()
            return acc2_payload

        canonical_key = "tg:test_chan:10:doc1:1024"

        # Start two concurrent reader streams for the same canonical block under different accounts
        async def reader1():
            chunks = []
            async for c in mgr.stream(
                key=canonical_key,
                offset=0,
                length=1024,
                total=1024,
                fetch=fetch_acc1,
                job_key="acc_1",
            ):
                chunks.append(c)
            return b"".join(chunks)

        async def reader2():
            chunks = []
            async for c in mgr.stream(
                key=canonical_key,
                offset=0,
                length=1024,
                total=1024,
                fetch=fetch_acc2,
                job_key="acc_2",
            ):
                chunks.append(c)
            return b"".join(chunks)

        t1 = asyncio.create_task(reader1())
        t2 = asyncio.create_task(reader2())

        # Allow workers to spawn and wait on barrier
        await asyncio.sleep(0.02)

        # Release acc1 first so its canonical payload is cached
        acc1_barrier.set()
        await asyncio.sleep(0.02)

        # Release acc2 second: its completion must detect the existing canonical block
        acc2_barrier.set()

        res1, res2 = await asyncio.gather(t1, t2)

        # Both readers MUST receive identical canonical bytes
        self.assertEqual(res1, canonical_payload)
        self.assertEqual(res2, canonical_payload)

        # Exact cache byte count (1024 bytes once, no double counting)
        self.assertEqual(mgr._current_cache_bytes, 1024)

        # Exact one payload entry in the cache
        self.assertEqual(len(mgr._cache), 1)
        self.assertIn((canonical_key, 0), mgr._cache)
        self.assertEqual(mgr._cache[(canonical_key, 0)].data, canonical_payload)

        await mgr.close()



class TestCacheIdleHoldContract(unittest.IsolatedAsyncioTestCase):
    """The playback TTL ages from the last reader, not from the provider trip.

    ``resolver/telegram_stream.py``: a repeat playback read must move
    ``expires_at``, while a background/prewarm reuse and a reader whose session
    seeked away must not -- otherwise the documented "cache lifetime for idle
    playback stream chunks" costs the provider for bytes already resident.
    """

    async def _mgr(self):
        _require_stream(self)
        return ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=1024,
            read_ahead_bytes=0, max_cache_bytes=1 << 20,
            cache_ttl_seconds=120)

    async def test_playback_hit_moves_the_deadline(self):
        from resolver.telegram_stream import _CacheEntry
        mgr = await self._mgr()
        try:
            entry = _CacheEntry(data=b"x" * 1024, expires_at=220.0)   # anchor 100 + ttl
            mgr._cache[("k", 0)] = entry

            self.assertIs(mgr._attach_cached_locked("k", ("k", 0), 0, 150.0), entry)
            self.assertEqual(entry.expires_at, 270.0)                 # 150 + ttl
            self.assertEqual(entry.pinned_count, 1)

            self.assertIs(mgr._attach_cached_locked("k", ("k", 0), 0, 200.0), entry)
            self.assertEqual(entry.expires_at, 320.0)                 # 200 + ttl
            self.assertEqual(entry.pinned_count, 2)
        finally:
            await mgr.close()

    async def test_non_viewer_reads_keep_the_fetch_anchor(self):
        from resolver.telegram_stream import _CacheEntry
        mgr = await self._mgr()
        try:
            entry = _CacheEntry(data=b"y" * 1024, expires_at=220.0)
            mgr._cache[("k", 1)] = entry

            # A deadline that has passed is a miss, not a revival.
            self.assertIsNone(mgr._attach_cached_locked("k", ("k", 1), 1, 220.0))
            self.assertEqual(entry.pinned_count, 0)

            self.assertIs(mgr._attach_cached_locked(
                "k", ("k", 1), 1, 200.0, background=True), entry)
            self.assertEqual(entry.expires_at, 220.0)

            self.assertIs(mgr._attach_cached_locked(
                "k", ("k", 1), 1, 200.0, superseded=True), entry)
            self.assertEqual(entry.expires_at, 220.0)
        finally:
            await mgr.close()


class TestRetireDeadAttemptAndSharedRaces(unittest.IsolatedAsyncioTestCase):
    """Deterministic regressions for dead-attempt retirement and shared-fetch races."""

    async def _mgr(self, **kw):
        _require_stream(self)
        kw.setdefault("workers", 2)
        kw.setdefault("global_workers", 2)
        kw.setdefault("block_size", 1024)
        kw.setdefault("read_ahead_bytes", 0)
        kw.setdefault("max_cache_bytes", 16 * 1024)
        kw.setdefault("cache_ttl_seconds", 120)
        return ParallelTelegramStreamManager(**kw)

    async def test_retire_dead_attempt_locked_clears_all_aliases_and_preserves_peer(self):
        from resolver.telegram_stream import _Consumer, _Job

        mgr = await self._mgr()
        try:
            async def noop(offset, length):
                return b"x" * length

            tok_a = _Consumer("s1")
            tok_b = _Consumer("s2")
            job = _Job(
                "k::acc", 0, 0, 1024, noop, priority=0, cache_key="k", account_id="acc",
            )
            other = _Job(
                "k::acc", 1, 1024, 1024, noop, priority=1, cache_key="k", account_id="acc",
            )
            job.consumers.update((tok_a, tok_b))
            job.demand_consumers.update((tok_a, tok_b))
            mgr._jobs[("k::acc", 0)] = job
            mgr._fetches_by_block[("acc", "k", 0)] = job
            registered = {
                ("k::acc", 0): job,
                ("k::alias", 0): job,
                ("k::acc", 1): other,
            }

            async with mgr._lock:
                mgr._retire_dead_attempt_locked(job, tok_a, registered)

            self.assertNotIn(("k::acc", 0), registered)
            self.assertNotIn(("k::alias", 0), registered)
            self.assertIs(registered[("k::acc", 1)], other)
            self.assertNotIn(tok_a, job.consumers)
            self.assertNotIn(tok_a, job.demand_consumers)
            self.assertIn(tok_b, job.consumers)
            self.assertFalse(job.abandoned)
            self.assertIs(mgr._jobs[("k::acc", 0)], job)

            async with mgr._lock:
                mgr._retire_dead_attempt_locked(job, tok_b, registered)

            self.assertEqual(job.consumers, set())
            self.assertEqual(job.demand_consumers, set())
            self.assertTrue(job.abandoned)
            self.assertTrue(job.future.cancelled())
            self.assertNotIn(("k::acc", 0), mgr._jobs)
            self.assertNotIn(("acc", "k", 0), mgr._fetches_by_block)
        finally:
            await mgr.close()

    async def test_retire_dead_attempt_locked_preserves_seek_cancel_reason(self):
        from resolver.telegram_stream import _Consumer, _Job

        mgr = await self._mgr()
        try:
            async def noop(offset, length):
                return b"x" * length

            tok = _Consumer("s1")
            job = _Job(
                "k::acc", 0, 0, 1024, noop, priority=0, cache_key="k", account_id="acc",
            )
            job.consumers.add(tok)
            job.cancel_reason = "seek"
            registered = {("k::acc", 0): job}

            async with mgr._lock:
                mgr._retire_dead_attempt_locked(job, tok, registered)

            self.assertEqual(job.cancel_reason, "seek")
            self.assertTrue(job.abandoned)
            self.assertTrue(job.future.cancelled())
        finally:
            await mgr.close()

    async def test_shared_fetch_supersession_cancel_last_and_rejoin(self):
        mgr = await self._mgr(workers=2, global_workers=2, block_size=1024, read_ahead_bytes=0)
        try:
            blk0 = b"A" * 1024
            blk2 = b"B" * 1024
            fetch1_started = asyncio.Event()
            fetch1_gate = asyncio.Event()
            fetch1_cancelled = asyncio.Event()
            calls_blk0 = 0

            async def fetch(offset, length):
                nonlocal calls_blk0
                if offset == 0:
                    calls_blk0 += 1
                    if calls_blk0 == 1:
                        fetch1_started.set()
                        try:
                            await fetch1_gate.wait()
                        except asyncio.CancelledError:
                            fetch1_cancelled.set()
                            raise
                    return blk0
                return blk2

            reader_a = asyncio.create_task(collect(mgr.stream(
                "k", 0, 1024, 3072, fetch,
                job_key="acc", account_id="acc", playback_session_id="s1",
            )))
            await asyncio.wait_for(fetch1_started.wait(), timeout=5.0)
            job1 = mgr._jobs[("k::acc", 0)]
            tok_a = next(iter(job1.consumers))

            reader_b = asyncio.create_task(collect(mgr.stream(
                "k", 0, 1024, 3072, fetch,
                job_key="acc", account_id="acc", playback_session_id="s2",
            )))
            for _ in range(50):
                if len(job1.consumers) == 2:
                    break
                await asyncio.sleep(0)
            self.assertEqual(len(job1.consumers), 2)

            # Supersede s1 by seeking to block 2 (beyond old_end + 1): job1 stays alive for s2.
            reader_a2 = asyncio.create_task(collect(mgr.stream(
                "k", 2048, 1024, 3072, fetch,
                job_key="acc", account_id="acc", playback_session_id="s1",
            )))
            got_a2 = await asyncio.wait_for(reader_a2, timeout=5.0)
            self.assertEqual(got_a2, blk2)
            self.assertTrue(tok_a.superseded)
            self.assertNotIn(tok_a, job1.consumers)
            self.assertEqual(len(job1.consumers), 1)
            self.assertFalse(job1.abandoned)
            self.assertFalse(job1.cancel_ordered)

            # Cancel the last live consumer (s2): job1 must cancel cleanly.
            reader_b.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(reader_b, timeout=5.0)
            await asyncio.wait_for(fetch1_cancelled.wait(), timeout=5.0)
            got_a = await asyncio.wait_for(reader_a, timeout=5.0)
            self.assertEqual(got_a, b"")

            # A fresh reader must not inherit the dead attempt and must get exact bytes.
            got_c = await asyncio.wait_for(collect(mgr.stream(
                "k", 0, 1024, 3072, fetch,
                job_key="acc", account_id="acc", playback_session_id="s3",
            )), timeout=5.0)
            self.assertEqual(got_c, blk0)
            self.assertEqual(calls_blk0, 2)
            self.assertEqual(mgr._jobs, {})
        finally:
            fetch1_gate.set()
            await mgr.close()

    async def test_abandoned_job_before_first_attempt_skips_fetch_and_forgets_job(self):
        from resolver.telegram_stream import _Job

        mgr = await self._mgr(workers=1, global_workers=1)
        try:
            calls = 0

            async def fetch(offset, length):
                nonlocal calls
                calls += 1
                return b"z" * length

            job = _Job(
                "k::acc", 0, 0, 1024, fetch, priority=0, cache_key="k", account_id="acc",
            )
            job.abandoned = True
            job.started = True
            job.reserved_bytes = 1024
            mgr._jobs[("k::acc", 0)] = job
            mgr._fetches_by_block[("acc", "k", 0)] = job
            mgr._running_jobs_by_key["k::acc"] = 1
            mgr._running_jobs_by_account["acc"] = 1
            mgr._reserved_inflight_bytes = 1024

            await mgr._execute_job(job)

            self.assertEqual(calls, 0)
            self.assertTrue(job.future.cancelled())
            self.assertNotIn(("k::acc", 0), mgr._jobs)
            self.assertNotIn(("acc", "k", 0), mgr._fetches_by_block)
            self.assertEqual(mgr._reserved_inflight_bytes, 0)
        finally:
            await mgr.close()

    async def test_abandoned_job_between_block_still_wanted_and_finally_not_rejoined(self):
        from resolver.telegram_stream import _Consumer, _Job

        mgr = await self._mgr(
            workers=1, global_workers=1, error_retries=1, download_timeout_seconds=5.0,
        )
        try:
            tok_old = _Consumer("s1")
            tok_new = _Consumer("s2")
            registered_new = {}
            attached = None

            async def failing_fetch(offset, length):
                job.consumers.discard(tok_old)
                raise ConnectionResetError("transient")

            async def fresh_fetch(offset, length):
                return b"N" * length

            job = _Job(
                "k::acc", 0, 0, 1024, failing_fetch,
                priority=0, cache_key="k", account_id="acc",
            )
            job.consumers.add(tok_old)
            job.started = True
            job.reserved_bytes = 1024
            mgr._jobs[("k::acc", 0)] = job
            mgr._fetches_by_block[("acc", "k", 0)] = job
            mgr._running_jobs_by_key["k::acc"] = 1
            mgr._running_jobs_by_account["acc"] = 1
            mgr._reserved_inflight_bytes = 1024

            real_check = mgr._block_still_wanted

            async def check_then_rejoin(j):
                nonlocal attached
                wanted = await real_check(j)
                if not wanted and attached is None:
                    # Simulate a newcomer acquiring the lock before finally runs.
                    async with mgr._lock:
                        attached = mgr._attach_demand_locked(
                            "k", "k::acc", 0, 1024, fresh_fetch,
                            tok_new, registered_new, account_id="acc",
                        )
                return wanted

            mgr._block_still_wanted = check_then_rejoin
            await mgr._execute_job(job)

            self.assertIsNotNone(attached)
            self.assertIsNot(attached, job)
            self.assertIsInstance(job.future.exception(), ConnectionResetError)
            await asyncio.wait_for(asyncio.shield(attached.future), timeout=5.0)
            self.assertEqual(mgr._cache[("k", 0)].data, b"N" * 1024)
        finally:
            await mgr.close()

    async def test_cache_hit_from_other_account_releases_stale_prefetch_consumer(self):
        import time
        from resolver.telegram_stream import _CacheEntry, _Consumer, _Job

        mgr = await self._mgr(workers=2, global_workers=2, read_ahead_bytes=1024)
        try:
            async def unused_fetch(offset, length):
                return b"u" * length

            consumer = _Consumer("s1")
            job_pref = _Job(
                "k::acc1", 1, 1024, 1024, unused_fetch,
                priority=1, cache_key="k", account_id="acc1",
            )
            job_pref.consumers.add(consumer)
            job_pref.started = True
            job_pref.stored_at = None
            mgr._jobs[("k::acc1", 1)] = job_pref
            mgr._fetches_by_block[("acc1", "k", 1)] = job_pref
            registered = {("k::acc1", 1): job_pref}

            now = time.monotonic()
            cached = _CacheEntry(data=b"C" * 1024, expires_at=now + 60.0, stored_at=now)
            mgr._cache[("k", 1)] = cached

            entry, job, from_cache, owns_pin = await mgr._acquire_block(
                "k", "k::acc1", 1, 2048, unused_fetch, consumer,
                registered, last_block=1, read_ahead_blocks=0, account_id="acc1",
            )

            self.assertIs(entry, cached)
            self.assertIsNone(job)
            self.assertTrue(from_cache)
            self.assertTrue(owns_pin)
            self.assertNotIn(consumer, job_pref.consumers)
            self.assertNotIn(("k::acc1", 1), registered)
            self.assertTrue(job_pref.abandoned)
            self.assertEqual(cached.pinned_count, 1)
        finally:
            await mgr.close()


if __name__ == "__main__":
    unittest.main()
