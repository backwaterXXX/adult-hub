"""SEEK03/04: client disconnect while the proxy waits for the first block.

Regression tests for the request-lifecycle fix in
``resolver/telegram_proxy.py``.  Before the fix, a client that abandoned a
Range before the first byte arrived was invisible to the server: nothing read
the ASGI receive channel until ``StreamingResponse`` started, so the
download jobs stayed queued/running and held worker slots until the first
block completed.  After the fix a single disconnect watcher owns the receive
channel from before ``_open_first_chunk`` through the streaming phase and the
abandoned request's tokens are released immediately.

All data is synthetic; no Telegram, network, DB or production access.
"""

from __future__ import annotations

import asyncio
import inspect as inspect_module
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PLAYBACK_PRIORITY_ENABLED", "true")

import resolver.telegram_proxy as telegram_proxy
from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response
from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.proxy_utils import _parse_range_request

BLOCK = 512 * 1024
TOTAL = 4 * BLOCK  # 4 blocks, small bounded synthetic file


class _FakeReceive:
    """Controllable ASGI receive channel for tests.

    Messages are queued; the test pushes ``http.disconnect`` when it wants
    to simulate the client going away.  A real uvicorn server delivers
    ``http.request`` first and ``http.disconnect`` on client close; we model
    only the disconnect because the proxy never reads the request body.
    """

    def __init__(self):
        self._queue: asyncio.Queue = asyncio.Queue()
        self._closed = False

    async def __call__(self):
        if self._closed and self._queue.empty():
            # After close with no more messages, block forever like a real
            # receive channel whose client stayed connected.
            await asyncio.Event().wait()
        return await self._queue.get()

    def push(self, message):
        self._queue.put_nowait(message)

    def disconnect(self):
        self.push({"type": "http.disconnect"})


class _BlockingProvider:
    """Provider whose block fetches wait on a controllable barrier.

    Each fetch records its lifecycle so tests can assert whether it was
    cancelled (client gone) or ran to completion (bug: server never noticed).
    """

    def __init__(self, manager: ParallelTelegramStreamManager):
        self._manager = manager
        self.fetch_started = asyncio.Event()
        self.fetch_release = asyncio.Event()
        self.fetch_records = []
        self.download_calls = []

    def is_channel_authorized(self, channel_ref):
        return True

    async def file_size(self, ref):
        return TOTAL

    async def download_range(self, ref, offset, length):
        self.download_calls.append((offset, length))
        manager = self._manager
        provider = self

        async def fetch(off, ln):
            rec = {"off": off, "len": ln, "cancelled": False, "completed": False}
            provider.fetch_records.append(rec)
            provider.fetch_started.set()
            try:
                await provider.fetch_release.wait()
                rec["completed"] = True
                return b"A" * ln
            except asyncio.CancelledError:
                rec["cancelled"] = True
                raise

        agen = manager.stream(
            "tg:testchan:1:doc:2MiB", offset, length, TOTAL, fetch,
            job_key="acc_test", account_id="acc_test", background=False,
        )
        try:
            async for chunk in agen:
                yield chunk
        finally:
            try:
                await agen.aclose()
            except BaseException:
                pass


def _make_services(provider, **overrides):
    fields = {
        "get_provider": lambda name: provider,
        "parse_range_request": _parse_range_request,
        "asyncio": asyncio,
        "inspect": inspect_module,
        "transfer_role": "playback",
    }
    fields.update(overrides)
    return TelegramProxyServices(**fields)


def _make_request(receive=None, method="GET", range_header="bytes=0-"):
    headers = {}
    if range_header is not None:
        headers["range"] = range_header
    req = SimpleNamespace(
        method=method,
        headers=headers,
        client=SimpleNamespace(host="192.168.1.10"),
    )
    if receive is not None:
        req.receive = receive
    return req


def _make_manager():
    return ParallelTelegramStreamManager(
        workers=4, global_workers=12, block_size=BLOCK,
        read_ahead_bytes=16 * 1024 * 1024, max_cache_bytes=256 * 1024 * 1024,
        cache_ttl_seconds=300.0, download_timeout_seconds=45.0, timeout_retries=1,
    )


class DisconnectBeforeFirstBlockTests(unittest.IsolatedAsyncioTestCase):
    """Client abandons the Range before the first block arrives."""

    def setUp(self):
        patcher = patch.object(
            telegram_proxy.telegram_playback_activity, "begin_playback",
            return_value="handle-1")
        patcher2 = patch.object(
            telegram_proxy.telegram_playback_activity, "end_playback",
            return_value=None)
        patcher3 = patch.object(
            telegram_proxy.telegram_playback_activity, "refresh_playback",
            return_value=None)
        self.begin = patcher.start()
        self.end = patcher2.start()
        patcher3.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(patcher2.stop)
        self.addCleanup(patcher3.stop)

    async def _start_proxy(self, request, services):
        """Start proxy_telegram_response as a task; returns the task."""
        return asyncio.create_task(
            proxy_telegram_response(request, "tg://testchan:1:doc", services=services))

    async def test_disconnect_before_first_block_cancels_fetch(self):
        """SEEK03 reproduction: abandon Range before first block.

        Before the fix the fetch stayed blocked on the barrier and the manager
        kept the jobs; the test would time out waiting for cancellation.
        After the fix the disconnect is detected while waiting for the first
        chunk and the fetch is cancelled without delivering any block.
        """
        manager = _make_manager()
        provider = _BlockingProvider(manager)
        services = _make_services(provider)
        receive = _FakeReceive()
        request = _make_request(receive=receive)

        proxy_task = await self._start_proxy(request, services)

        # Wait until the demand fetch is blocked on the barrier (first block
        # has NOT been delivered to the client yet).
        await asyncio.wait_for(provider.fetch_started.wait(), timeout=5.0)
        jobs_before = len(manager._jobs)
        self.assertGreater(jobs_before, 0, "expected queued jobs before disconnect")

        # Client gives up and disconnects before any byte was sent.
        receive.disconnect()

        # The proxy should notice and abort; it must not hang forever.
        done, _ = await asyncio.wait({proxy_task}, timeout=5.0)
        self.assertIn(proxy_task, done,
                      "proxy did not react to disconnect before first block")

        # The fetch must have been cancelled, not left running.
        await asyncio.sleep(0.05)  # let cancellation propagate through the manager
        cancelled = [r for r in provider.fetch_records if r["cancelled"]]
        completed = [r for r in provider.fetch_records if r["completed"]]
        self.assertGreater(len(cancelled), 0,
                           "expected the blocked fetch to be cancelled on disconnect")
        self.assertEqual(len(completed), 0,
                         "no block may complete after the client disconnected")

        # Manager slots must be released: no leftover jobs or active workers.
        await asyncio.sleep(0.05)
        self.assertEqual(len(manager._jobs), 0,
                         f"orphaned jobs left: {list(manager._jobs)}")
        self.assertEqual(manager._active_workers, 0,
                         "worker leaked after disconnect")
        self.assertEqual(manager._reserved_inflight_bytes, 0,
                         "reserved bytes leaked after disconnect")

        await manager.close()

    async def test_disconnect_before_first_block_releases_only_own_tokens(self):
        """A second viewer on a different block must not be disturbed."""
        manager = _make_manager()
        provider_a = _BlockingProvider(manager)
        services_a = _make_services(provider_a)
        receive_a = _FakeReceive()
        request_a = _make_request(receive=receive_a)

        # Viewer B uses a different account and a different position.
        provider_b = _BlockingProvider(manager)
        provider_b.fetch_release.set()  # B's fetches complete immediately
        services_b = _make_services(provider_b)

        task_a = await self._start_proxy(request_a, services_a)
        await asyncio.wait_for(provider_a.fetch_started.wait(), timeout=5.0)

        # Start viewer B on a different account / position.
        async def _run_b():
            agen = manager.stream(
                "tg:testchan:1:doc:2MiB", 2 * BLOCK, None, TOTAL,
                self._instant_fetch, job_key="acc_B", account_id="acc_B",
                background=False,
            )
            async for _ in agen:
                pass

        task_b = asyncio.create_task(_run_b())
        await asyncio.sleep(0.05)

        jobs_with_b = len(manager._jobs)
        self.assertGreater(jobs_with_b, 0)

        # A disconnects; B must survive.
        receive_a.disconnect()
        done, _ = await asyncio.wait({task_a}, timeout=5.0)
        self.assertIn(task_a, done)
        await asyncio.sleep(0.1)

        # B's stream should still be able to complete.
        done_b, _ = await asyncio.wait({task_b}, timeout=5.0)
        self.assertIn(task_b, done_b,
                      "second viewer was disturbed by first viewer's disconnect")
        if task_b.done() and not task_b.cancelled():
            exc = task_b.exception()
            self.assertIsNone(exc, f"second viewer failed: {exc}")

        await manager.close()

    async def _instant_fetch(self, off, ln):
        return b"B" * ln

    async def test_no_disconnect_normal_completion_unchanged(self):
        """Without disconnect the stream completes and delivers all bytes."""
        manager = _make_manager()
        provider = _BlockingProvider(manager)
        provider.fetch_release.set()  # fetches complete immediately
        services = _make_services(provider)
        receive = _FakeReceive()
        request = _make_request(receive=receive)

        response = await proxy_telegram_response(
            request, "tg://testchan:1:doc", services=services)
        self.assertEqual(response.status_code, 206)

        body = bytearray()
        async for chunk in response.body_iterator:
            body += chunk
        self.assertEqual(len(body), TOTAL)

        await asyncio.sleep(0.05)
        self.assertEqual(len(manager._jobs), 0)
        await manager.close()

    async def test_legacy_request_without_receive_still_works(self):
        """Requests without a receive channel (old tests/callers) are unaffected."""
        manager = _make_manager()
        provider = _BlockingProvider(manager)
        provider.fetch_release.set()
        services = _make_services(provider)
        request = _make_request(receive=None)  # no receive attribute

        response = await proxy_telegram_response(
            request, "tg://testchan:1:doc", services=services)
        self.assertEqual(response.status_code, 206)
        body = bytearray()
        async for chunk in response.body_iterator:
            body += chunk
        self.assertEqual(len(body), TOTAL)
        await manager.close()

    async def test_head_request_unaffected(self):
        """HEAD requests return headers without creating a download iterator."""
        manager = _make_manager()
        provider = _BlockingProvider(manager)
        services = _make_services(provider)
        receive = _FakeReceive()
        request = _make_request(receive=receive, method="HEAD")

        response = await proxy_telegram_response(
            request, "tg://testchan:1:doc", services=services)
        self.assertEqual(response.status_code, 206)
        self.assertEqual(provider.download_calls, [],
                         "HEAD must not start a download")
        await manager.close()


class PreemptedJobRaceTests(unittest.IsolatedAsyncioTestCase):
    """SEEK05: _release_preempted_job_locked must not leave zombie jobs.

    Race (observed in the SEEK01 simulator, ~1/132 runs): a prefetch job is
    cancelled by ``_preempt_prefetch_locked`` while ``_release_consumer_locked``
    drops the last consumer in the same window.  The consumer release sees
    ``started=True`` (cancellation in flight) and keeps the job; then
    ``_release_preempted_job_locked`` resets ``started=False`` without checking
    ``consumers``, leaving a job with zero consumers parked in ``_jobs`` until
    manager shutdown.
    """

    async def test_preempted_job_with_no_consumers_is_removed(self):
        """Demonstrates the defect: preempted + last consumer lost = zombie job.

        Before the fix this test FAILS: the job stays in ``_jobs`` with zero
        consumers.  After the fix the job is removed and its future cancelled.
        """
        manager = _make_manager()
        try:
            # Simulate the exact post-race state: a prefetch job that was
            # started, then preempted, and whose last consumer was released
            # while the cancellation was still in flight.
            cancel_gate = asyncio.Event()
            fetch_started = asyncio.Event()

            async def fetch(off, ln):
                fetch_started.set()
                try:
                    await asyncio.Event().wait()  # block until cancelled
                except asyncio.CancelledError:
                    # Hold the cancellation briefly so the test can interleave
                    # _release_consumer_locked before _execute_job's finally.
                    await cancel_gate.wait()
                    raise

            token = object()
            job_key = "tg:test:1:doc:2MiB::acc_test"
            blk = 1

            # Manually create a prefetch job in the started state.
            from resolver.telegram_stream import _Job
            job = _Job(
                job_key, blk, blk * BLOCK, BLOCK, fetch,
                priority=1, cache_key="tg:test:1:doc:2MiB",
                account_id="acc_test", background=False,
            )
            job.consumers.add(token)
            manager._jobs[(job_key, blk)] = job

            async with manager._lock:
                job.started = True
                job.reserved_bytes = BLOCK
                manager._reserved_inflight_bytes += BLOCK
                manager._running_jobs_by_key[job_key] += 1
                manager._running_jobs_by_account["acc_test"] += 1

            # Start _execute_job as a worker would.
            exec_task = asyncio.create_task(manager._execute_job(job))
            await asyncio.wait_for(fetch_started.wait(), timeout=5.0)

            # Step 1: preemption cancels the fetch (sets preempted).
            async with manager._lock:
                job.preempted = True
                job.fetch_task.cancel()

            # Step 2: while cancellation is held at the gate, the last
            # consumer is released.  _release_consumer_locked sees
            # started=True and fetch_task not yet done, so it does NOT remove
            # the job from _jobs.
            async with manager._lock:
                manager._release_consumer_locked(job, token)
            self.assertEqual(len(job.consumers), 0)

            # Step 3: let the cancellation propagate; _execute_job's finally
            # calls _release_preempted_job_locked.
            cancel_gate.set()
            await asyncio.wait_for(exec_task, timeout=5.0)

            # Defect check: the job must NOT remain as a zombie.
            zombie = manager._jobs.get((job_key, blk))
            self.assertIsNone(
                zombie,
                f"zombie job left in _jobs: consumers={len(job.consumers)} "
                f"started={job.started} future_done={job.future.done()}")
            self.assertEqual(manager._reserved_inflight_bytes, 0)
            self.assertEqual(manager._running_jobs_by_key.get(job_key, 0), 0)
        finally:
            await manager.close()

    async def test_preempted_job_with_remaining_consumers_is_kept(self):
        """A preempted job that still has consumers must return to the queue."""
        manager = _make_manager()
        try:
            async def fetch(off, ln):
                return b"A" * ln

            from resolver.telegram_stream import _Job
            token_a, token_b = object(), object()
            job_key = "tg:test:1:doc:2MiB::acc_test"
            blk = 1
            job = _Job(
                job_key, blk, blk * BLOCK, BLOCK, fetch,
                priority=1, cache_key="tg:test:1:doc:2MiB",
                account_id="acc_test", background=False,
            )
            job.consumers.update({token_a, token_b})
            manager._jobs[(job_key, blk)] = job

            async with manager._lock:
                job.started = True
                job.preempted = True
                job.reserved_bytes = BLOCK
                manager._reserved_inflight_bytes += BLOCK
                manager._running_jobs_by_key[job_key] += 1

            async with manager._lock:
                manager._release_preempted_job_locked(job)

            # Still has consumers: job stays, available for re-run.
            self.assertIn((job_key, blk), manager._jobs)
            self.assertFalse(job.started)
            self.assertFalse(job.preempted)
            self.assertEqual(manager._reserved_inflight_bytes, 0)
        finally:
            await manager.close()


if __name__ == "__main__":
    unittest.main()
