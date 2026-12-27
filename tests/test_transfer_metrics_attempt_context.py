"""SEEK93: provider-attempt ContextVar must stay inside one asyncio context.

Production path (resolver 0.8.8): ``telegram_proxy._open_first_chunk`` peeks
the first chunk in its own asyncio task while ``_tg_gen`` consumes the rest of
the body in the response task. ``_stream_sequential_metered`` used to hold one
ContextVar Token across that boundary, so ``end_provider_attempt()`` raised
``ValueError: Token was created in a different Context`` on completion, source
error, cancellation and aclose — masking the real outcome and losing the
dropped-byte accounting (198 exceptions, 2026-12-20 07:00–07:03 UTC).

The parallel paths stay valid because begin/end wrap a single await or a
single task: the child task keeps the same payload object through the copied
context (see ``test_parallel_*`` controls).

All providers here are synthetic: no Telegram, no network, no files.
"""

from __future__ import annotations

import asyncio
import gc
import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.transfer_metrics import get_transfer_metrics
from tests.test_transfer_metrics import _import_sequential_metered


class AttemptContextRegressionTest(unittest.IsolatedAsyncioTestCase):
    """Cross-task attempt lifecycle on a synthetic sequential provider."""

    def setUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self._stream = _import_sequential_metered()

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    # -- helpers ------------------------------------------------------------

    def _metered(self):
        return self._stream(MagicMock(), MagicMock(), offset=0, length=1024)

    @staticmethod
    def _factory(created, fake):
        """Patch target: records the inner generator so tests can close it."""

        def build(client, target, *, offset, length):
            gen = fake(client, target, offset=offset, length=length)
            created.append(gen)
            return gen

        return build

    def _totals(self):
        return self.metrics.snapshot()["totals"]

    def _assert_idle_balanced(self) -> None:
        self.assertEqual(self.metrics._playback_streams_sequential, 0)
        self.assertEqual(self.metrics._playback_streams_active, 0)

    # -- 1: first read in task A, continuation in task B (production path) --

    async def test_completion_across_peek_and_body_tasks(self) -> None:
        m = self.metrics

        async def fake(client, target, *, offset, length):
            for i in range(3):
                m.add_provider_payload(100, "playback")
                yield bytes([i]) * 100

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            first = await asyncio.create_task(gen.__anext__())
            got = [first]
            with self.assertRaises(StopAsyncIteration):
                while True:
                    got.append(await gen.__anext__())

        totals = self._totals()
        self.assertEqual([len(c) for c in got], [100, 100, 100])
        self.assertEqual(totals["client_bytes"], 300)
        self.assertEqual(totals["provider_payload_bytes"], 300)
        self.assertEqual(totals["provider_dropped_bytes"], 0)
        self._assert_idle_balanced()

    # -- 2: source error must not be masked by ValueError -------------------

    async def test_source_error_survives_cross_task_end(self) -> None:
        m = self.metrics

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(100, "playback")
            yield b"a" * 100
            m.add_provider_payload(50, "playback")
            raise ConnectionResetError("simulated source failure")

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            received = len(await asyncio.create_task(gen.__anext__()))
            with self.assertRaises(ConnectionResetError):
                while True:
                    received += len(await gen.__anext__())

        totals = self._totals()
        self.assertEqual(received, 100)
        self.assertEqual(totals["client_bytes"], 100)
        self.assertEqual(totals["provider_payload_bytes"], 150)
        self.assertEqual(totals["provider_dropped_bytes"], 50)
        self._assert_idle_balanced()

    # -- 3: cancellation after a yield must stay CancelledError -------------

    async def test_cancel_after_yield_keeps_cancelled_error(self) -> None:
        m = self.metrics
        fetched = asyncio.Event()
        blocked = asyncio.Event()

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(100, "playback")
            yield b"a" * 100
            m.add_provider_payload(40, "playback")
            fetched.set()
            await blocked.wait()
            yield b"b" * 40

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            await asyncio.create_task(gen.__anext__())
            consumer = asyncio.create_task(gen.__anext__())
            await fetched.wait()
            consumer.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await consumer
            await gen.aclose()

        totals = self._totals()
        self.assertEqual(totals["client_bytes"], 100)
        self.assertEqual(totals["provider_payload_bytes"], 140)
        self.assertEqual(totals["provider_dropped_bytes"], 40)
        self._assert_idle_balanced()

    # -- 4: cancellation during the very first read (peek task) -------------

    async def test_cancel_before_first_yield(self) -> None:
        m = self.metrics
        fetched = asyncio.Event()
        blocked = asyncio.Event()

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(70, "playback")
            fetched.set()
            await blocked.wait()
            yield b"x" * 70

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            peek = asyncio.create_task(gen.__anext__())
            await fetched.wait()
            peek.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await peek
            # The generator is finished; closing it again must stay silent.
            await gen.aclose()

        totals = self._totals()
        self.assertEqual(totals["client_bytes"], 0)
        self.assertEqual(totals["provider_dropped_bytes"], 70)
        self._assert_idle_balanced()

    # -- 5: aclose in another task after the first block --------------------

    async def test_aclose_after_peek_in_another_task(self) -> None:
        m = self.metrics
        created = []

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(100, "playback")
            yield b"a" * 100
            m.add_provider_payload(900, "playback")
            yield b"b" * 900

        with patch(
            "resolver.providers.telegram._download_sequential",
            self._factory(created, fake),
        ):
            gen = self._metered()
            await asyncio.create_task(gen.__anext__())
            await gen.aclose()
            # Close the inner generator explicitly: no GC-dependent cleanup.
            await created[0].aclose()
            gc.collect()
            await asyncio.sleep(0)

        totals = self._totals()
        self.assertEqual(totals["client_bytes"], 100)
        self.assertEqual(totals["provider_payload_bytes"], 100)
        self.assertEqual(totals["provider_dropped_bytes"], 0)
        self._assert_idle_balanced()
        self.assertEqual(len(asyncio.all_tasks()), 1)

    # -- 6: normal completion inside a single task (control) ----------------

    async def test_single_task_completion_control(self) -> None:
        m = self.metrics

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(64, "playback")
            yield b"c" * 64

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            received = 0
            async for chunk in gen:
                received += len(chunk)

        totals = self._totals()
        self.assertEqual(received, 64)
        self.assertEqual(totals["client_bytes"], 64)
        self.assertEqual(totals["provider_payload_bytes"], 64)
        self.assertEqual(totals["provider_dropped_bytes"], 0)
        self._assert_idle_balanced()

    # -- 7: internal retry, then cross-task completion ----------------------

    async def test_retry_then_cross_task_completion(self) -> None:
        from resolver.providers.telegram_retry import retry_stream

        m = self.metrics
        calls = {"n": 0}

        async def fake(client, target, *, offset, length):
            calls["n"] += 1
            if calls["n"] == 1:
                m.add_provider_payload(64, "playback")
                raise ConnectionResetError("flaky first attempt")
            m.add_provider_payload(128, "playback")
            yield b"x" * 128
            m.add_provider_payload(32, "playback")
            yield b"y" * 32

        with patch("resolver.providers.telegram._download_sequential", fake), \
                patch("resolver.providers.telegram_retry.BACKOFF_BASE_SECONDS", 0):
            outer = retry_stream(
                lambda: self._stream(
                    MagicMock(), MagicMock(), offset=0, length=160
                )
            )
            first = await asyncio.create_task(outer.__anext__())
            got = [first]
            with self.assertRaises(StopAsyncIteration):
                while True:
                    got.append(await outer.__anext__())

        totals = self._totals()
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sum(len(c) for c in got), 160)
        self.assertEqual(totals["client_bytes"], 160)
        self.assertEqual(totals["provider_payload_bytes"], 224)
        self.assertEqual(totals["provider_dropped_bytes"], 64)
        self._assert_idle_balanced()

    # -- 8: two concurrent streams with different byte counts ---------------

    @staticmethod
    def _ok_provider(metrics):
        async def fake(client, target, *, offset, length):
            for _ in range(3):
                metrics.add_provider_payload(100, "playback")
                yield b"o" * 100

        return fake

    @staticmethod
    def _fail_provider(metrics):
        async def fake(client, target, *, offset, length):
            metrics.add_provider_payload(50, "playback")
            yield b"f" * 50
            metrics.add_provider_payload(30, "playback")
            raise ConnectionResetError("second stream fails")

        return fake

    async def _drive_stream(self, gen, expect_error) -> None:
        """Peek the first chunk in its own task, then consume in this task."""
        await asyncio.create_task(gen.__anext__())
        if expect_error is None:
            async for _chunk in gen:
                pass
            return
        try:
            async for _chunk in gen:
                pass
        except expect_error:
            return
        raise AssertionError(f"{expect_error.__name__} not raised")

    async def test_concurrent_streams_do_not_share_attempts(self) -> None:
        m = self.metrics
        ok = self._ok_provider(m)
        fail = self._fail_provider(m)

        # One patch for both streams: overlapping patches on the same target
        # would restore each other's fakes. offset routes the provider.
        def dispatcher(client, target, *, offset, length):
            fake = ok if offset == 0 else fail
            return fake(client, target, offset=offset, length=length)

        def stream(offset):
            return self._stream(
                MagicMock(), MagicMock(), offset=offset, length=1024
            )

        with patch(
            "resolver.providers.telegram._download_sequential", dispatcher
        ):
            results = await asyncio.gather(
                self._drive_stream(stream(0), None),
                self._drive_stream(stream(1), ConnectionResetError),
                return_exceptions=True,
            )
        for res in results:
            if isinstance(res, BaseException) and not isinstance(
                res, ConnectionResetError
            ):
                raise res

        totals = self._totals()
        self.assertEqual(totals["client_bytes"], 350)
        self.assertEqual(totals["provider_payload_bytes"], 380)
        self.assertEqual(totals["provider_dropped_bytes"], 30)
        self._assert_idle_balanced()

    # -- 9: parallel fetch path (control — begin/end inside one task) -------

    async def test_parallel_fetch_attempt_scoped_to_call(self) -> None:
        from resolver.providers import telegram as telegram_module

        m = self.metrics
        attempts = {"n": 0}

        async def fake_block(client, target, offset, length):
            attempts["n"] += 1
            if attempts["n"] == 1:
                m.add_provider_payload(40, "playback")
                raise ConnectionResetError("flaky block")
            m.add_provider_payload(100, "playback")
            return b"z" * 100

        with patch.object(telegram_module, "_download_block", fake_block):
            fetch = telegram_module._make_metered_fetch(MagicMock(), MagicMock())
            # The stream manager runs the fetch in its own task (context copy).
            with self.assertRaises(ConnectionResetError):
                await asyncio.create_task(fetch(0, 100))
            result = await asyncio.create_task(fetch(0, 100))

        totals = self._totals()
        self.assertEqual(result, b"z" * 100)
        # One upstream request per fetch call: the resume budget lives in the
        # stream manager, so a block is never retried twice over.
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(totals["provider_payload_bytes"], 140)
        self.assertEqual(totals["provider_dropped_bytes"], 40)

    # -- 10: execute_job-style child task shares the payload by reference ----

    async def test_attempt_payload_shared_into_child_task(self) -> None:
        from resolver.transfer_metrics import (
            begin_provider_attempt,
            end_provider_attempt,
        )

        token = begin_provider_attempt()

        async def child() -> None:
            self.metrics.add_provider_payload(77, "playback")

        await asyncio.create_task(child())
        self.assertEqual(end_provider_attempt(token), 77)

    # -- 11: ≥200 interrupted reads, loop exception handler captured --------

    async def test_stress_200_interrupted_reads(self) -> None:
        loop = asyncio.get_running_loop()
        handler_errors: list = []
        loop.set_exception_handler(lambda _lp, ctx: handler_errors.append(ctx))

        expected = {"client": 0, "payload": 0, "dropped": 0}
        scenarios = (
            self._stress_success,
            self._stress_source_error,
            self._stress_cancel,
            self._stress_aclose,
        )
        try:
            for i in range(200):
                step = 10 + i
                await scenarios[i % 4](step, expected)
                # Let any generator finalizers run between iterations.
                await asyncio.sleep(0)
            gc.collect()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(None)

        totals = self._totals()
        self.assertEqual(totals["client_bytes"], expected["client"])
        self.assertEqual(totals["provider_payload_bytes"], expected["payload"])
        self.assertEqual(totals["provider_dropped_bytes"], expected["dropped"])
        # No context bleed or double counting: every payload byte is either
        # delivered to the client or recorded as dropped.
        self.assertEqual(
            totals["provider_payload_bytes"],
            totals["client_bytes"] + totals["provider_dropped_bytes"],
        )
        self.assertEqual(
            [
                ctx.get("exception")
                for ctx in handler_errors
                if isinstance(ctx.get("exception"), ValueError)
            ],
            [],
        )
        self._assert_idle_balanced()
        self.assertEqual(len(asyncio.all_tasks()), 1)

    async def _stress_success(self, step: int, expected: dict) -> None:
        """Full success across the peek task and the body task."""
        m = self.metrics
        chunks = 2 + (step % 3)

        async def fake(client, target, *, offset, length):
            for _ in range(chunks):
                m.add_provider_payload(step, "playback")
                yield b"s" * step

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            got = len(await asyncio.create_task(gen.__anext__()))
            with self.assertRaises(StopAsyncIteration):
                while True:
                    got += len(await gen.__anext__())
        assert got == chunks * step, (got, chunks * step)
        expected["client"] += chunks * step
        expected["payload"] += chunks * step

    async def _stress_source_error(self, step: int, expected: dict) -> None:
        """Source error after partial delivery — must not be masked."""
        m = self.metrics

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(step, "playback")
            yield b"e" * step
            m.add_provider_payload(step // 2, "playback")
            raise ConnectionResetError("stress source error")

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            got = len(await asyncio.create_task(gen.__anext__()))
            with self.assertRaises(ConnectionResetError):
                while True:
                    got += len(await gen.__anext__())
        assert got == step, got
        expected["client"] += step
        expected["payload"] += step + step // 2
        expected["dropped"] += step // 2

    async def _stress_cancel(self, step: int, expected: dict) -> None:
        """Cancellation while fetching the second chunk (after a yield)."""
        m = self.metrics
        fetched = asyncio.Event()
        blocked = asyncio.Event()

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(step, "playback")
            yield b"c" * step
            m.add_provider_payload(step // 2, "playback")
            fetched.set()
            await blocked.wait()
            yield b"u" * step

        with patch("resolver.providers.telegram._download_sequential", fake):
            gen = self._metered()
            await asyncio.create_task(gen.__anext__())
            consumer = asyncio.create_task(gen.__anext__())
            await fetched.wait()
            consumer.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await consumer
            await gen.aclose()
        expected["client"] += step
        expected["payload"] += step + step // 2
        expected["dropped"] += step // 2

    async def _stress_aclose(self, step: int, expected: dict) -> None:
        """Cleanup right after the first block (generator closed elsewhere)."""
        m = self.metrics
        created = []

        async def fake(client, target, *, offset, length):
            m.add_provider_payload(step, "playback")
            yield b"a" * step
            m.add_provider_payload(step * 4, "playback")
            yield b"b" * step

        with patch(
            "resolver.providers.telegram._download_sequential",
            self._factory(created, fake),
        ):
            gen = self._metered()
            await asyncio.create_task(gen.__anext__())
            await gen.aclose()
            await created[0].aclose()
        expected["client"] += step
        expected["payload"] += step


if __name__ == "__main__":
    unittest.main()
