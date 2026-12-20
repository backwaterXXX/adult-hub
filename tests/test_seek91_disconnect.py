"""SEEK91 regressions: confirmed client disconnects and sequential metering.

Covers:
* confirmed disconnect before headers answers 499 without an ASGI error;
* confirmed disconnect during streaming finishes cleanly, without relying on
  GC of the response/body generator, including while send() is blocked;
* unconfirmed ClientDisconnect and real provider failures stay visible;
* sequential metering keeps the provider-attempt ContextVar scoped to one
  await, because the proxy peeks the first chunk in a separate asyncio task.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PLAYBACK_PRIORITY_ENABLED", "true")

from starlette.requests import ClientDisconnect
import resolver.providers.telegram as telegram_module
import resolver.telegram_proxy as telegram_proxy
from resolver.proxy_utils import _parse_range_request
from resolver.telegram_proxy import (
    TelegramProxyServices,
    _DisconnectAwareStreamingResponse,
    proxy_telegram_response,
)
from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics


class _Receive:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()

    def disconnect(self):
        self.queue.put_nowait({"type": "http.disconnect"})

    async def __call__(self):
        return await self.queue.get()


def _request(receive, range_header="bytes=0-"):
    return SimpleNamespace(
        method="GET",
        headers={"range": range_header} if range_header is not None else {},
        client=SimpleNamespace(host="192.168.1.50"),
        receive=receive,
        state=SimpleNamespace(),
    )


def _services(provider):
    return TelegramProxyServices(
        get_provider=lambda _name: provider,
        parse_range_request=_parse_range_request,
        asyncio=asyncio,
        inspect=inspect,
        transfer_role="playback",
    )


def _scope():
    return {"type": "http", "asgi": {"spec_version": "2.3"}}


def _pending_worker_tasks():
    return [
        t for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and not t.done()
        and any(name in getattr(t.get_coro(), "__qualname__", "")
                for name in ("_heartbeat_loop", "_watch_for_disconnect"))
    ]


class _StreamingProvider:
    def __init__(self, chunks, *, wait_after=True, fail_after=None, first_gate=None):
        self.chunks = list(chunks)
        self.wait_after = wait_after
        self.fail_after = fail_after
        self.first_gate = first_gate
        self.started = asyncio.Event()
        self.closed = False
        self.download_calls = []

    def is_channel_authorized(self, channel_ref):
        return True

    async def file_size(self, ref):
        return sum(len(c) for c in self.chunks) + 1024

    async def download_range(self, ref, offset, length):
        self.download_calls.append((ref, offset, length))

        async def gen():
            try:
                self.started.set()
                if self.first_gate is not None:
                    await self.first_gate.wait()
                for index, chunk in enumerate(self.chunks):
                    yield chunk
                    if self.fail_after is not None and index == self.fail_after:
                        raise RuntimeError("simulated provider failure")
                if self.wait_after:
                    await asyncio.Event().wait()
            finally:
                self.closed = True

        return gen()


class _ManagerProvider:
    """Provider backed by the release ParallelTelegramStreamManager."""

    def __init__(self, manager, total):
        self.manager = manager
        self.total = total
        self.fetch_calls = []

    def is_channel_authorized(self, channel_ref):
        return True

    async def file_size(self, ref):
        return self.total

    async def download_range(self, ref, offset, length):
        async def fetch(off, ln):
            self.fetch_calls.append((off, ln))
            if off == 0:
                return b"A" * ln
            await asyncio.Event().wait()

        async for chunk in self.manager.stream(
                "seek91", offset, length, self.total, fetch,
                job_key="acc", account_id="acc", background=False):
            yield chunk


class ConfirmedDisconnectBeforeHeadersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.begin = patch.object(
            telegram_proxy.telegram_playback_activity, "begin_playback",
            return_value="handle-91").start()
        self.end = patch.object(
            telegram_proxy.telegram_playback_activity, "end_playback",
            return_value=None).start()
        self.refresh = patch.object(
            telegram_proxy.telegram_playback_activity, "refresh_playback",
            return_value=None).start()
        self.addCleanup(patch.stopall)

    async def test_disconnect_before_first_chunk_returns_499_without_warning(self):
        gate = asyncio.Event()
        provider = _StreamingProvider([b"payload"], first_gate=gate)
        receive = _Receive()
        task = asyncio.create_task(proxy_telegram_response(
            _request(receive), "tg://testchan:1:doc", services=_services(provider)))
        await asyncio.wait_for(provider.started.wait(), 2.0)
        receive.disconnect()
        with self.assertNoLogs("resolver.telegram_proxy", level="WARNING"):
            response = await asyncio.wait_for(task, 2.0)
        self.assertEqual(response.status_code, 499)
        self.assertTrue(provider.closed)
        self.end.assert_called_with("handle-91")
        self.assertEqual(_pending_worker_tasks(), [])


class StreamingDisconnectCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS": "0.02",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.begin = patch.object(
            telegram_proxy.telegram_playback_activity, "begin_playback",
            return_value="handle-stream").start()
        self.end = patch.object(
            telegram_proxy.telegram_playback_activity, "end_playback",
            return_value=None).start()
        self.refresh = patch.object(
            telegram_proxy.telegram_playback_activity, "refresh_playback",
            return_value=None).start()
        self.addCleanup(patch.stopall)

    async def _assert_clean_after_disconnect(self, response, task, provider, receive):
        if not task.done():
            await asyncio.wait_for(task, 2.0)
        # No exception: confirmed disconnect is not an ASGI failure.
        self.assertIsNone(task.exception() if task.done() and not task.cancelled() else None)
        self.assertTrue(provider.closed, "provider iterator must be closed deterministically")
        self.assertIsNone(getattr(response.body_iterator, "ag_frame", None),
                          "body generator must be closed without waiting for GC")
        self.end.assert_called_with("handle-stream")
        refreshes_before = self.refresh.call_count
        await asyncio.sleep(0.1)
        self.assertEqual(self.refresh.call_count, refreshes_before,
                         "heartbeat must stop after disconnect cleanup")
        self.assertEqual(_pending_worker_tasks(), [])
        self.assertIsNone(getattr(response.body_iterator, "ag_frame", None))

    async def test_disconnect_while_send_blocked_cleans_even_with_refs_held(self):
        provider = _StreamingProvider([b"A" * 1024, b"B" * 1024])
        receive = _Receive()
        response = await proxy_telegram_response(
            _request(receive), "tg://testchan:1:doc", services=_services(provider))
        sent = 0
        second_send = asyncio.Event()

        async def send(message):
            nonlocal sent
            if message["type"] == "http.response.body" and message.get("body"):
                sent += 1
                if sent == 2:
                    second_send.set()
                    await asyncio.Event().wait()

        task = asyncio.create_task(response(_scope(), receive, send))
        await asyncio.wait_for(second_send.wait(), 2.0)
        receive.disconnect()
        await asyncio.wait_for(task, 2.0)
        # Deliberately keep response/task references alive: cleanup must not
        # depend on GC (a retained traceback would otherwise keep heartbeat/lease).
        await self._assert_clean_after_disconnect(response, task, provider, receive)

    async def test_disconnect_while_waiting_next_block_releases_manager_state(self):
        block = 64 * 1024
        manager = ParallelTelegramStreamManager(
            workers=1, global_workers=1, block_size=block,
            read_ahead_bytes=0, max_cache_bytes=8 * block,
            cache_ttl_seconds=300.0, download_timeout_seconds=2.0,
            timeout_retries=0)
        provider = _ManagerProvider(manager, total=4 * block)
        receive = _Receive()
        response = await proxy_telegram_response(
            _request(receive), "tg://testchan:1:doc", services=_services(provider))
        first_body = asyncio.Event()
        sent = 0

        async def send(message):
            nonlocal sent
            if message["type"] == "http.response.body" and message.get("body"):
                sent += 1
                if sent == 1:
                    first_body.set()

        task = asyncio.create_task(response(_scope(), receive, send))
        await asyncio.wait_for(first_body.wait(), 2.0)
        receive.disconnect()
        await asyncio.wait_for(task, 2.0)
        self.assertIsNone(task.exception())
        await asyncio.sleep(0.02)
        self.assertEqual(len(manager._jobs), 0)
        self.assertEqual(manager._active_workers, 0)
        self.assertEqual(manager._reserved_inflight_bytes, 0)
        self.assertEqual(sum(e.pinned_count for e in manager._cache.values()), 0)
        self.end.assert_called_with("handle-stream")
        await manager.close()

    async def test_real_provider_failure_stays_visible_and_cleans_up(self):
        provider = _StreamingProvider([b"A" * 1024], wait_after=False, fail_after=0)
        receive = _Receive()
        response = await proxy_telegram_response(
            _request(receive), "tg://testchan:1:doc", services=_services(provider))

        async def send(_message):
            return None

        with self.assertLogs("resolver.telegram_proxy", level="WARNING") as logs:
            with self.assertRaises(RuntimeError):
                await response(_scope(), receive, send)
        self.assertTrue(any("Telegram stream failed" in line for line in logs.output))
        self.assertTrue(provider.closed)
        self.end.assert_called_with("handle-stream")
        self.assertEqual(_pending_worker_tasks(), [])


class UnconfirmedDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_disconnect_without_confirmed_event_is_not_swallowed(self):
        closed = {"body": False}

        async def spurious_body():
            try:
                yield b"start"
                raise ClientDisconnect("not from receive watcher")
            finally:
                closed["body"] = True

        event = asyncio.Event()
        response = _DisconnectAwareStreamingResponse(
            spurious_body(), status_code=206,
            disconnect_event=event, raw_iterator=None)
        receive = _Receive()

        async def send(_message):
            return None

        with self.assertRaises(ClientDisconnect):
            await response(_scope(), receive, send)
        self.assertTrue(closed["body"])


class SequentialMeteringContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    async def asyncTearDown(self):
        get_transfer_metrics().reset()

    async def test_sequential_stream_peeked_in_another_task_completes(self):
        first = b"a" * 100
        second = b"b" * 100

        async def fake_download(client, target, *, offset, length):
            self.metrics.add_provider_payload(len(first), "playback")
            yield first
            self.metrics.add_provider_payload(len(second), "playback")
            yield second

        with patch.object(telegram_module, "_download_sequential", fake_download):
            gen = telegram_module._stream_sequential_metered(
                MagicMock(), MagicMock(), offset=0, length=200)
            # Proxy _open_first_chunk peeks the first chunk in a child task;
            # the response body continues iteration in another task/Context.
            head = await asyncio.create_task(gen.__anext__())
            tail = [chunk async for chunk in gen]
        self.assertEqual(head + b"".join(tail), first + second)
        snap = self.metrics.snapshot()["totals"]
        self.assertEqual(snap["provider_payload_bytes"], 200)
        self.assertEqual(snap["client_bytes"], 200)
        self.assertEqual(snap["provider_dropped_bytes"], 0)

    async def test_sequential_error_after_cross_task_peek_keeps_real_error_and_dropped(self):
        first = b"a" * 100
        second = b"b" * 50

        async def fake_download(client, target, *, offset, length):
            self.metrics.add_provider_payload(len(first), "playback")
            yield first
            self.metrics.add_provider_payload(len(second), "playback")
            raise ConnectionResetError("simulated reset")

        with patch.object(telegram_module, "_download_sequential", fake_download):
            gen = telegram_module._stream_sequential_metered(
                MagicMock(), MagicMock(), offset=0, length=200)
            head = await asyncio.create_task(gen.__anext__())
            self.assertEqual(head, first)
            with self.assertRaises(ConnectionResetError):
                await gen.__anext__()
        snap = self.metrics.snapshot()["totals"]
        self.assertEqual(snap["provider_payload_bytes"], 150)
        self.assertEqual(snap["client_bytes"], 100)
        self.assertEqual(snap["provider_dropped_bytes"], 50)

    async def test_sequential_proxy_response_completes_after_child_task_peek(self):
        payload = b"x" * 128 + b"y" * 128
        provider = _StreamingProvider([payload[:128], payload[128:]], wait_after=False)
        # Route download_range through the release sequential metering wrapper.
        async def sequential_download(ref, offset, length):
            async for chunk in telegram_module._stream_sequential_metered(
                    MagicMock(), MagicMock(), offset=offset or 0, length=length):
                yield chunk
        provider.download_range = sequential_download

        async def fake_download(client, target, *, offset, length):
            self.metrics.add_provider_payload(128, "playback")
            yield payload[:128]
            self.metrics.add_provider_payload(128, "playback")
            yield payload[128:]

        receive = _Receive()
        with patch.object(telegram_module, "_download_sequential", fake_download):
            response = await proxy_telegram_response(
                _request(receive, "bytes=0-255"), "tg://testchan:1:doc",
                services=_services(provider))
            sent = bytearray()

            async def send(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    sent.extend(message["body"])

            await response(_scope(), receive, send)
        self.assertEqual(bytes(sent), payload)
        snap = self.metrics.snapshot()["totals"]
        self.assertEqual(snap["client_bytes"], 256)
        self.assertEqual(snap["provider_dropped_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
