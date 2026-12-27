"""P0 Telegram playback: bounded resume after an upstream connection loss.

Reproduces the gaps the 27.12 incident exposed, against an isolated fake
upstream only -- no Telegram, no network, no files:

    D1  a reader waited without a ceiling for a block that stopped progressing
    D2  an attempt never ended because the provider ignored cancellation,
        pinning its worker slot (and every reader behind it)
    D3  connection-loss errors were not resumed at all, so a ~1.5s blip ended
        playback instead of surviving
    D4  a retry could start for a block no reader wanted anymore (seek/close)
    D5  FloodWait was slept inside the attempt, where the stall timeout killed
        it and re-triggered the flood, or was ignored entirely

One owner of the policy: ``_execute_job`` asks ``telegram_retry`` whether a
whole-block refetch can help and how long to wait. ``_make_metered_fetch``
performs a single upstream call per invocation, so a block is never retried
twice over and the resume budget is the real limit.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import unittest
from pathlib import Path

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.telegram_stream import ParallelTelegramStreamManager  # type: ignore
from resolver.transfer_metrics import get_transfer_metrics

# The manager logs a transfer_metrics snapshot on every close(); irrelevant here.
logging.getLogger("resolver.telegram_stream").setLevel(logging.ERROR)

BLOCK = 8192


class FloodWaitError(Exception):
    """Stand-in for telethon's FloodWaitError (matched by class name + seconds)."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


class FileReferenceExpiredError(Exception):
    """Needs a re-resolved message, so a block refetch cannot fix it."""


def source(total: int) -> bytes:
    return bytes((i * 7 + 3) % 256 for i in range(total))


async def collect(agen) -> bytes:
    out = bytearray()
    async for chunk in agen:
        out += chunk
    return bytes(out)


class _ManagerCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()

    def tearDown(self) -> None:
        self.metrics.reset()

    def manager(self, **kw) -> ParallelTelegramStreamManager:
        kw.setdefault("workers", 1)
        kw.setdefault("global_workers", 1)
        kw.setdefault("block_size", BLOCK)
        kw.setdefault("read_ahead_bytes", 0)
        kw.setdefault("max_cache_bytes", 16 * BLOCK)
        kw.setdefault("cache_ttl_seconds", 120)
        kw.setdefault("download_timeout_seconds", 0.2)
        kw.setdefault("timeout_retries", 0)
        kw.setdefault("error_retries", 2)
        kw.setdefault("block_resume_budget_seconds", 5.0)
        kw.setdefault("demand_wait_deadline_seconds", 10.0)
        return ParallelTelegramStreamManager(**kw)


class TestBlockResume(_ManagerCase):
    """D3/D5: a failed block is refetched from its own offset, byte-exactly."""

    def fake(self, total, failures, *, partial_bytes=0):
        """Upstream whose ``failures``-indexed calls die; other calls serve bytes.

        Keying faults by call number lands a break on a chosen block instead of
        depending on how the manager happens to schedule.
        """
        data = source(total)
        calls = []

        async def fetch(offset, length):
            calls.append((offset, length))
            fault = failures.get(len(calls))
            if fault is not None:
                if partial_bytes:
                    # Bytes pulled before the connection died: never delivered,
                    # so they may only be booked as dropped.
                    self.metrics.add_provider_payload(partial_bytes, "playback")
                raise fault
            self.metrics.add_provider_payload(length, "playback")
            return data[offset:offset + length]

        return data, calls, fetch

    async def test_mid_block_break_resumes_from_the_same_offset(self):
        key = "tg:1:2:3:4"
        total = 4 * BLOCK
        data, calls, fetch = self.fake(
            total, {3: ConnectionResetError("0 bytes read on a total of 8 expected bytes")},
            partial_bytes=BLOCK // 2)
        mgr = self.manager()
        try:
            got = await asyncio.wait_for(collect(mgr.stream(key, 0, None, total, fetch)),
                                         timeout=10.0)
            cached = {(k, i): e.data for (k, i), e in mgr._cache.items()}
        finally:
            await mgr.close()

        self.assertEqual(got, data, "a resumed stream must be byte-exact")
        self.assertEqual(len(calls), 5, f"expected one refetch, got {calls}")
        broken = (2 * BLOCK, BLOCK)
        self.assertEqual(calls[2], broken)
        self.assertEqual(calls[3], broken, "the refetch repeats the whole block range")
        self.assertEqual(calls.count(broken), 2)
        totals = self.metrics.snapshot()["totals"]
        self.assertEqual(totals["provider_dropped_bytes"], BLOCK // 2)
        self.assertEqual(totals["provider_payload_bytes"], 4 * BLOCK + BLOCK // 2)
        self.assertEqual(sorted(cached), [(key, i) for i in range(4)])
        self.assertEqual(cached[(key, 2)], data[broken[0]:broken[0] + BLOCK])

    async def test_silence_until_the_stall_timeout_then_recovers(self):
        total = 2 * BLOCK
        data = source(total)
        calls = []

        async def fetch(offset, length):
            calls.append((offset, length))
            if len(calls) == 1:
                await asyncio.sleep(30.0)  # the connection stops answering
            return data[offset:offset + length]

        mgr = self.manager(timeout_retries=1)
        try:
            got = await asyncio.wait_for(collect(
                mgr.stream("silence", 0, None, total, fetch)), timeout=10.0)
        finally:
            await mgr.close()

        self.assertEqual(got, data)
        self.assertEqual(calls[0], calls[1], "the stalled block is refetched whole")

    async def test_short_block_is_never_written_to_the_cache(self):
        data = source(BLOCK)
        calls = []

        async def fetch(offset, length):
            calls.append((offset, length))
            if len(calls) == 1:
                return data[:length // 2]  # a truncated answer
            return data[offset:offset + length]

        mgr = self.manager()
        try:
            with self.assertRaises(Exception) as ctx:
                await asyncio.wait_for(collect(
                    mgr.stream("tail", 0, None, BLOCK, fetch)), timeout=10.0)
            entry = mgr._cache.get(("tail", 0))
        finally:
            await mgr.close()

        self.assertIn("expected 8192 bytes", str(ctx.exception))
        self.assertTrue(entry is None or len(entry.data) == BLOCK,
                        "an incomplete block must not be published")
        self.assertEqual(calls, [(0, BLOCK)],
                         "a short read is a corrupt answer, not a retryable failure")

    async def test_flood_wait_is_slept_in_full_before_the_refetch(self):
        data = source(BLOCK)
        stamps = []

        async def fetch(offset, length):
            stamps.append(time.monotonic())
            if len(stamps) == 1:
                raise FloodWaitError(0.25)
            return data[offset:offset + length]

        mgr = self.manager()
        try:
            got = await asyncio.wait_for(collect(
                mgr.stream("flood", 0, None, BLOCK, fetch)), timeout=10.0)
        finally:
            await mgr.close()

        self.assertEqual(got, data)
        self.assertEqual(len(stamps), 2)
        self.assertGreaterEqual(stamps[1] - stamps[0], 0.25,
                                "Telegram's full wait is honoured, not shortened")


class TestBoundedWaits(_ManagerCase):
    """D1/D2: neither the reader wait nor the attempt wait can run unbounded."""

    async def test_reader_gives_up_while_the_attempt_is_still_open(self):
        async def fetch(offset, length):
            await asyncio.sleep(3600)  # cooperative: cancelled by close()

        mgr = self.manager(download_timeout_seconds=30.0,
                           demand_wait_deadline_seconds=0.3)
        started = time.monotonic()
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(collect(mgr.stream("slow", 0, None, BLOCK, fetch)),
                                       timeout=10.0)
            failed_after = time.monotonic() - started
        finally:
            await asyncio.wait_for(mgr.close(), timeout=5.0)
        self.assertLess(failed_after, 3.0, "the reader wait is capped, not open-ended")

    async def test_provider_ignoring_cancellation_cannot_pin_the_stream(self):
        calls = {"n": 0}
        dies_at = time.monotonic() + 1.0

        async def fetch(offset, length):
            """Silence that also ignores cancellation, like a wedged transport.

            The fake ends on its own clock: a task that could never be cancelled
            would hang the test runner rather than the manager under test.
            """
            calls["n"] += 1
            while time.monotonic() < dies_at:
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), timeout=0.05)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    continue
            return b""

        mgr = self.manager(download_timeout_seconds=0.1, block_resume_budget_seconds=0.1)
        started = time.monotonic()
        try:
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(collect(mgr.stream("hung", 0, None, BLOCK, fetch)),
                                       timeout=10.0)
            failed_after = time.monotonic() - started
        finally:
            await mgr.close()
        closed_after = time.monotonic() - started
        self.assertLess(failed_after, 3.0)
        self.assertLess(closed_after, 4.0, "shutdown stays bounded behind a hung provider")
        self.assertEqual(calls["n"], 1, "an abandoned attempt is not refetched")


class TestRetryAfterAbandon(_ManagerCase):
    """D4: a seek or a client disconnect ends the block, it does not restart it."""

    async def test_no_refetch_after_the_reader_disconnects(self):
        calls = []

        async def fetch(offset, length):
            calls.append((offset, length))
            raise ConnectionResetError("break")

        mgr = self.manager(error_retries=10, block_resume_budget_seconds=60.0,
                           demand_wait_deadline_seconds=60.0)
        try:
            agen = mgr.stream("gone", 0, None, BLOCK, fetch)
            reader = asyncio.create_task(collect(agen))
            while not calls:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)  # let the worker enter its backoff sleep
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
            await agen.aclose()
            after = len(calls)
            await asyncio.sleep(0.6)  # long enough for several more backoffs
            self.assertEqual(len(calls), after,
                             "a block nobody reads must not be refetched")
            self.assertFalse(mgr._jobs, "the abandoned job left the queue")
        finally:
            await asyncio.wait_for(mgr.close(), timeout=5.0)

    async def test_a_sibling_reader_still_gets_its_block(self):
        """Abandonment is per job: another live reader keeps fetching."""
        data = source(BLOCK)
        calls = []

        async def fetch(offset, length):
            calls.append((offset, length))
            if len(calls) == 1:
                raise ConnectionResetError("break")
            return data[offset:offset + length]

        mgr = self.manager(error_retries=2, download_timeout_seconds=1.0)
        try:
            doomed = asyncio.create_task(collect(mgr.stream("shared", 0, None, BLOCK, fetch)))
            kept = asyncio.create_task(collect(mgr.stream("shared", 0, None, BLOCK, fetch)))
            while not calls:
                await asyncio.sleep(0.01)
            doomed.cancel()
            try:
                await doomed
            except asyncio.CancelledError:
                pass
            got = await asyncio.wait_for(kept, timeout=10.0)
        finally:
            await mgr.close()

        self.assertEqual(got, data, "a second session must not lose its block")


class TestResumePolicy(_ManagerCase):
    """Backoff cap, FloodWait ceiling, and the failures a block refetch cannot fix."""

    def delay(self, mgr, exc, *, seen_error=1, seen_timeout=0, budget=60.0):
        return mgr._resume_delay(exc, seen_timeout, seen_error,
                                 time.monotonic() + budget, 1, 2)

    async def test_policy_bounds(self):
        from resolver.providers import telegram_retry

        mgr = self.manager()
        try:
            d = self.delay(mgr, ConnectionResetError("break"))
            self.assertIsNotNone(d)
            self.assertLessEqual(d, telegram_retry.MAX_BACKOFF_SECONDS)
            self.assertIsNone(self.delay(mgr, ConnectionResetError("break"), seen_error=2),
                              "the error allowance caps the attempts")
            self.assertIsNone(self.delay(mgr, ValueError("short")),
                              "an unretryable failure ends the block")
            self.assertIsNone(self.delay(mgr, FileReferenceExpiredError("stale")),
                              "a stale file reference must reach the message refresher")
            self.assertEqual(self.delay(mgr, FloodWaitError(5.0)), 5.0)
            self.assertIsNone(self.delay(mgr, FloodWaitError(999.0)),
                              "a flood past the ceiling is reported, not slept")
            self.assertIsNone(self.delay(mgr, FloodWaitError(5.0), budget=1.0),
                              "a flood that cannot still fit is not started")
            self.assertIsNone(self.delay(mgr, asyncio.TimeoutError(), seen_timeout=1),
                              "timeouts are capped by timeout_retries")
        finally:
            await mgr.close()


class TestSessionIsolation(_ManagerCase):
    """Shared blocks stay shared; a dying session does not damage the others."""

    async def test_one_fetch_serves_every_reader_of_a_block(self):
        total = 2 * BLOCK
        data = source(total)
        calls = []

        async def fetch(offset, length):
            calls.append((offset, length))
            await asyncio.sleep(0.02)
            return data[offset:offset + length]

        mgr = self.manager(workers=2, global_workers=2)
        try:
            first, second = await asyncio.wait_for(asyncio.gather(
                collect(mgr.stream("tg:ch:msg:doc", 0, None, total, fetch)),
                collect(mgr.stream("tg:ch:msg:doc", 0, None, total, fetch)),
            ), timeout=10.0)
        finally:
            await mgr.close()

        self.assertEqual(first, data)
        self.assertEqual(second, data)
        self.assertEqual(len(calls), len(set(calls)), f"a block was fetched twice: {calls}")
        self.assertEqual(calls.count((0, BLOCK)), 1, "readers share one block fetch")

    async def test_a_failing_stream_does_not_affect_other_sessions(self):
        good = source(2 * BLOCK)

        async def broken_fetch(offset, length):
            raise ConnectionResetError("upstream gone")

        async def healthy_fetch(offset, length):
            return good[offset:offset + length]

        mgr = self.manager(workers=2, global_workers=2, error_retries=1,
                           block_resume_budget_seconds=1.0)
        started = time.monotonic()
        try:
            with self.assertRaises(ConnectionResetError):
                await asyncio.wait_for(collect(
                    mgr.stream("dead", 0, None, 2 * BLOCK, broken_fetch)), timeout=10.0)
            failed_after = time.monotonic() - started
            later = await asyncio.wait_for(collect(
                mgr.stream("alive", 0, None, 2 * BLOCK, healthy_fetch)), timeout=10.0)
        finally:
            await mgr.close()

        self.assertLess(failed_after, 3.0, "the failed stream reported within its budget")
        self.assertEqual(later, good, "worker slots and cache survived the failure")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
