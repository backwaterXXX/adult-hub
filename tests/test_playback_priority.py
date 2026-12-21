"""Deterministic coverage for playback-first transfer priority (P09-P12).

The resolver proxy is exercised with a fake Telegram provider and a controlled
clock; no real Telegram connection, media file or production cache is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

from common import telegram_playback_activity as activity
from common import transfer_priority
from common.transfer_priority import PlaybackDeferred
from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response
from resolver.telegram_stream import ParallelTelegramStreamManager
from sync.video_fingerprints import FingerprintBudget

REF = "-1001140295673:4613:5325555053841380087"
PAYLOAD = bytes((i * 7) % 251 for i in range(20_000))


class _Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Provider:
    def __init__(self, payload=PAYLOAD, *, fail_first: bool = False, wait_gate: asyncio.Event | None = None):
        self.payload = payload
        self.fail_first = fail_first
        self.wait_gate = wait_gate
        self.download_calls = []
        self.lease_seen_before_first_chunk = None

    def is_channel_authorized(self, channel_ref):
        return True

    async def file_size(self, ref):
        return len(self.payload)

    async def resolve_stream(self, raw_id, variant=None):
        return f"tg://{REF}"

    async def download_range(self, ref, offset, length):
        self.download_calls.append((ref, offset, length))

        async def chunks():
            if self.wait_gate is not None:
                await self.wait_gate.wait()
            # This is the observable boundary: is protection present before
            # any byte is handed to the first chunk?
            self.lease_seen_before_first_chunk = activity.has_active_playback()
            if self.fail_first:
                raise RuntimeError("telegram failed before first byte")
            end = len(self.payload) if length is None else offset + length
            yield self.payload[offset:end]

        return chunks()


def _request(method="GET", headers=None, host="192.168.1.10"):
    class _Req:
        pass

    req = _Req()
    req.method = method
    req.headers = {k.lower(): v for k, v in (headers or {}).items()}
    req.client = type("Client", (), {"host": host})()
    return req


def _services(provider, **kwargs):
    return TelegramProxyServices(
        get_provider=lambda _name: provider,
        parse_range_request=_parse_range,
        asyncio=asyncio,
        inspect=__import__("inspect"),
        **kwargs,
    )


def _parse_range(raw, total):
    if not raw:
        return None
    unit, _, spec = raw.partition("=")
    if unit != "bytes":
        return None
    start, _, end = spec.partition("-")
    start = int(start) if start else max(0, total - int(end))
    end = int(end) if end else total - 1
    end = min(end, total - 1)
    return start, max(0, end - start + 1)


class ActivityLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="playback-activity-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "active-playbacks.json")
        self.env = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_end_keeps_short_grace_and_other_sessions_survive(self):
        clock = _Clock(1000.0)
        with patch.object(activity, "_now", clock):
            first = activity.begin_playback()
            second = activity.begin_playback()
            self.assertTrue(activity.has_active_playback())
            activity.end_playback(first)
            self.assertTrue(activity.has_active_playback())
            activity.end_playback(second)
            self.assertTrue(activity.has_active_playback(), "grace protects a seek gap")
            clock.now += 5.1
            self.assertFalse(activity.has_active_playback())

    def test_lease_ttl_expires_and_refresh_extends(self):
        clock = _Clock(2000.0)
        with patch.object(activity, "_now", clock):
            handle = activity.begin_playback()
            clock.now += 20.0
            activity.refresh_playback(handle)
            clock.now += 20.0
            self.assertTrue(activity.has_active_playback())
            clock.now += 11.0
            self.assertFalse(activity.has_active_playback())

    def test_delayed_refresh_after_expiry_restores_protection(self):
        clock = _Clock(2500.0)
        with patch.object(activity, "_now", clock):
            handle = activity.begin_playback()
            clock.now += 31.0
            self.assertFalse(activity.has_active_playback(),
                             "an overdue heartbeat lets the lease expire")
            activity.refresh_playback(handle)
            self.assertTrue(activity.has_active_playback(),
                            "the next heartbeat restores protection")

    def test_repeated_end_does_not_extend_grace(self):
        clock = _Clock(3000.0)
        with patch.object(activity, "_now", clock):
            handle = activity.begin_playback()
            activity.end_playback(handle)
            clock.now += 3.0
            activity.end_playback(handle)
            clock.now += 2.1
            self.assertFalse(activity.has_active_playback())

    def test_corrupt_ledger_fails_closed_only_for_bounded_error_window(self):
        clock = _Clock(4000.0)
        with patch.dict(os.environ, {"TELEGRAM_PLAYBACK_ERROR_GRACE_SECONDS": "2"}), \
             patch.object(activity, "_now", clock), \
             patch.object(activity, "_READ_ERROR_SINCE", {}):
            Path(self.path).write_text("{not json", encoding="utf-8")
            self.assertTrue(activity.has_active_playback())
            clock.now += 1.0
            self.assertTrue(activity.has_active_playback())
            clock.now += 2.0
            self.assertFalse(activity.has_active_playback(),
                             "a permanent read failure must not suspend background forever")
            handle = activity.begin_playback()
            self.assertTrue(activity.has_active_playback(), "a writer repairs the broken ledger")
            activity.end_playback(handle)

    def test_locked_ledger_write_is_bounded_and_does_not_block_forever(self):
        lock_path = Path(self.path + ".lock")
        clock = _Clock(4500.0)
        with patch.object(activity, "_now", clock), \
             patch.object(activity, "_READ_ERROR_SINCE", {}):
            with lock_path.open("a+") as lock:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    started = time.monotonic()
                    with self.assertRaises(TimeoutError):
                        activity.begin_playback()
                    self.assertLess(time.monotonic() - started, 2.0)
                    self.assertTrue(activity.has_active_playback(),
                                    "a locked ledger stays conservatively active for readers")
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            self.assertFalse(activity.has_active_playback())

    def test_corrupt_file_and_locked_file_fail_closed(self):
        Path(self.path).write_text("{not json", encoding="utf-8")
        self.assertTrue(activity.has_active_playback())
        Path(self.path).write_text("{}", encoding="utf-8")
        lock_path = Path(self.path + ".lock")
        with lock_path.open("a+") as lock:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                self.assertTrue(activity.has_active_playback())
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        self.assertFalse(activity.has_active_playback())


class ProxyPriorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="proxy-priority-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "active-playbacks.json")
        self.env = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
            "TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS": "60",
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "INTERNAL_API_TOKEN": "test-internal-token",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clock = _Clock(5000.0)
        self.now_patch = patch.object(activity, "_now", self.clock)
        self.now_patch.start()
        self.addCleanup(self.now_patch.stop)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    async def _drain(self, request, services):
        response = await proxy_telegram_response(request, f"tg://{REF}", services=services)
        body = bytearray()
        iterator = getattr(response, "body_iterator", None)
        if iterator is not None:
            async for chunk in iterator:
                body += chunk
        if getattr(response, "background", None) is not None:
            await response.background()
        return response, bytes(body)

    async def test_playback_lease_exists_before_first_block_and_seek(self):
        provider = _Provider()
        services = _services(provider, transfer_role="playback")
        response, body = await self._drain(_request(), services)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, PAYLOAD)
        self.assertTrue(provider.lease_seen_before_first_chunk,
                        "viewer lease must protect the first block, not follow it")
        # A seek arrives inside the grace period: protected before its first block.
        self.clock.now += 1.0
        provider2 = _Provider()
        response2, body2 = await self._drain(
            _request(headers={"Range": "bytes=1000-1999"}),
            _services(provider2, transfer_role="playback"),
        )
        self.assertEqual(response2.status_code, 206)
        self.assertEqual(body2, PAYLOAD[1000:2000])
        self.assertTrue(provider2.lease_seen_before_first_chunk)
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())

    async def test_trusted_playback_route_ignores_spoofed_background_header(self):
        # An external client might send the old internal marker from a mobile
        # IP; the trusted playback handler still records a viewer lease.
        provider = _Provider()
        services = _services(provider, transfer_role="playback")
        request = _request(headers={"X-Adult-Hub-Transfer": "phash"}, host="203.0.113.9")
        response, body = await self._drain(request, services)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, PAYLOAD)
        self.assertTrue(provider.lease_seen_before_first_chunk)

    async def test_background_is_deferred_before_any_work_and_never_self_leases(self):
        viewer_provider = _Provider()
        await self._drain(_request(), _services(viewer_provider, transfer_role="playback"))
        self.assertTrue(activity.has_active_playback())

        bg_provider = _Provider()
        with self.assertRaises(HTTPException) as raised:
            await proxy_telegram_response(
                _request(), f"tg://{REF}",
                services=_services(bg_provider, transfer_role="background"),
            )
        self.assertEqual(raised.exception.status_code, 425)
        self.assertEqual(bg_provider.download_calls, [], "deferred request must not touch Telegram")
        # Ending the viewer keeps grace, then background is allowed.
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())
        response, body = await self._drain(
            _request(), _services(_Provider(), transfer_role="background")
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body, PAYLOAD)

    async def test_head_and_probe_do_not_create_a_viewer_lease(self):
        provider = _Provider()
        response, body = await self._drain(
            _request(method="HEAD", headers={"Range": "bytes=0-99"}),
            _services(provider, transfer_role="probe"),
        )
        self.assertEqual(response.status_code, 206)
        self.assertEqual(body, b"")
        self.assertEqual(provider.download_calls, [])
        self.assertFalse(activity.has_active_playback())

    async def test_failure_before_response_releases_the_lease(self):
        provider = _Provider(fail_first=True)
        with self.assertRaises(HTTPException) as raised:
            await proxy_telegram_response(
                _request(), f"tg://{REF}",
                services=_services(provider, transfer_role="playback"),
            )
        self.assertEqual(raised.exception.status_code, 502)
        self.assertTrue(activity.has_active_playback(), "short grace protects the retry")
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())

    async def test_cancellation_before_first_chunk_releases_the_lease(self):
        gate = asyncio.Event()
        provider = _Provider(wait_gate=gate)
        task = asyncio.create_task(proxy_telegram_response(
            _request(), f"tg://{REF}",
            services=_services(provider, transfer_role="playback"),
        ))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if activity.has_active_playback():
                break
        self.assertTrue(activity.has_active_playback())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())

    async def test_heartbeat_renews_lease_while_first_block_waits_beyond_ttl(self):
        gate = asyncio.Event()
        provider = _Provider(wait_gate=gate)
        services = _services(provider, transfer_role="playback")
        with patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "5",
            "TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS": "0.05",
        }):
            task = asyncio.create_task(proxy_telegram_response(
                _request(), f"tg://{REF}", services=services))
            for _ in range(7):
                await asyncio.sleep(0.07)
                self.clock.now += 1.0
                self.assertTrue(activity.has_active_playback(),
                                "heartbeat must keep a stalled first block protected past TTL")
            gate.set()
            response = await asyncio.wait_for(task, timeout=2.0)
            body = bytearray()
            async for chunk in response.body_iterator:
                body += chunk
            await response.background()
        self.assertEqual(bytes(body), PAYLOAD)
        self.assertTrue(provider.lease_seen_before_first_chunk)
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())

    async def test_disconnect_after_seek_releases_lease_to_short_grace_and_closes_stream(self):
        closed = asyncio.Event()

        class StreamingProvider(_Provider):
            async def download_range(self, ref, offset, length):
                self.download_calls.append((ref, offset, length))
                async def chunks():
                    try:
                        self.lease_seen_before_first_chunk = activity.has_active_playback()
                        yield b"S" * 128
                        await asyncio.Event().wait()
                    finally:
                        closed.set()
                return chunks()

        provider = StreamingProvider()
        services = _services(provider, transfer_role="playback")
        response = await asyncio.wait_for(proxy_telegram_response(
            _request(headers={"Range": "bytes=500-1999"}), f"tg://{REF}", services=services),
            timeout=2.0)
        self.assertEqual(response.status_code, 206)
        self.assertTrue(provider.lease_seen_before_first_chunk)
        iterator = response.body_iterator
        first = await iterator.__anext__()
        self.assertEqual(first, b"S" * 128)
        await iterator.aclose()
        await asyncio.wait_for(closed.wait(), timeout=2.0)
        self.assertTrue(activity.has_active_playback(), "short grace covers a reconnect")
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())

    async def test_old_worker_header_alone_is_not_trusted_when_route_is_playback(self):
        provider = _Provider()
        response, _ = await self._drain(
            _request(headers={"X-Adult-Hub-Transfer": "phash"}, host="127.0.0.1"),
            _services(provider, transfer_role="playback"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(provider.lease_seen_before_first_chunk)


class StreamPriorityTests(unittest.IsolatedAsyncioTestCase):
    async def test_viewer_prefetch_does_not_block_another_viewer_demand(self):
        mgr = ParallelTelegramStreamManager(
            workers=4, global_workers=1, block_size=1024,
            read_ahead_bytes=4096, max_cache_bytes=65536,
        )
        release = asyncio.Event()
        prefetch_started = asyncio.Event()
        prefetch_calls = {"n": 0}
        data_a = bytes((i % 251) for i in range(4096))

        async def fetch_a(offset, length):
            prefetch_calls["n"] += 1
            if offset == 1024:
                prefetch_started.set()
                await release.wait()
            return data_a[offset:offset + length]

        async def fetch_b(offset, length):
            return b"B" * length

        gen_a = mgr.stream("a", 0, None, 4096, fetch_a)
        it_a = gen_a.__aiter__()
        first_chunk = await it_a.__anext__()
        self.assertEqual(first_chunk, data_a[:1024])
        await asyncio.wait_for(prefetch_started.wait(), timeout=2.0)
        # Reader A paused after its first block: the only worker is occupied by
        # A's prefetch.  B's current block must still complete promptly by
        # preempting that prefetch.
        got_b = await asyncio.wait_for(self._collect(mgr.stream(
            "b", 0, 1024, 1024, fetch_b)), timeout=2.0)
        self.assertEqual(got_b, b"B" * 1024)
        release.set()
        rest = bytearray(first_chunk)
        async for chunk in it_a:
            rest += chunk
        await gen_a.aclose()
        self.assertEqual(bytes(rest), data_a)
        await mgr.close()

    async def test_background_is_lower_priority_and_leaves_viewer_slot(self):
        mgr = ParallelTelegramStreamManager(
            workers=4, global_workers=2, block_size=1024,
            read_ahead_bytes=0, max_cache_bytes=65536,
        )
        bg_gate = asyncio.Event()
        bg_started = asyncio.Event()

        async def fetch_bg(offset, length):
            bg_started.set()
            await bg_gate.wait()
            return b"G" * length

        async def fetch_viewer(offset, length):
            return b"V" * length

        bg_task = asyncio.create_task(self._collect(mgr.stream(
            "bg", 0, 1024, 1024, fetch_bg, background=True)))
        await asyncio.wait_for(bg_started.wait(), timeout=2.0)
        got = await asyncio.wait_for(self._collect(mgr.stream(
            "viewer", 0, 1024, 1024, fetch_viewer)), timeout=2.0)
        self.assertEqual(got, b"V" * 1024)
        bg_gate.set()
        self.assertEqual(await bg_task, b"G" * 1024)
        await mgr.close()

    async def test_failed_background_fetch_does_not_block_viewer_or_leak_slots(self):
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=1024,
            read_ahead_bytes=0, max_cache_bytes=65536,
        )

        async def failing_bg(offset, length):
            raise OSError("background source failed")

        async def fetch_viewer(offset, length):
            return b"V" * length

        bg_gen = mgr.stream("bg-fail", 0, 1024, 1024, failing_bg, background=True)
        with self.assertRaises(OSError):
            await self._collect(bg_gen)
        got = await self._collect(mgr.stream("viewer-ok", 0, 1024, 1024, fetch_viewer))
        self.assertEqual(got, b"V" * 1024)
        await asyncio.sleep(0)
        self.assertEqual(dict(mgr._jobs), {})
        self.assertEqual(mgr._reserved_inflight_bytes, 0)
        self.assertEqual(mgr._active_workers, 0)
        await mgr.close()

    async def test_all_streams_release_slots_and_cache_reservations(self):
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=1024,
            read_ahead_bytes=2 * 1024, max_cache_bytes=65536,
        )

        async def fetch(offset, length):
            return b"x" * length

        await self._collect(mgr.stream("v1", 0, 4096, 4096, fetch))
        await self._collect(mgr.stream("bg", 0, 2048, 2048, fetch, background=True))
        await asyncio.sleep(0)
        self.assertEqual(dict(mgr._jobs), {})
        self.assertEqual(mgr._reserved_inflight_bytes, 0)
        self.assertEqual(mgr._active_workers, 0)
        await mgr.close()

    async def test_throttled_source_preserves_bytes_under_two_viewers_and_seek(self):
        # Controlled 0.7 MB/s source, scaled to 16 KiB blocks.  Content and order
        # are asserted for two concurrent readers and a mid-file Range request.
        block = 16 * 1024
        payload = bytes((i * 13) % 251 for i in range(4 * block))
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=block,
            read_ahead_bytes=block, max_cache_bytes=8 * block,
        )

        async def fetch(offset, length):
            await asyncio.sleep(length / 700_000.0)
            return payload[offset:offset + length]

        seek_start, seek_len = block + 123, 2 * block - 246
        first = asyncio.create_task(self._collect(mgr.stream("v1", 0, len(payload), len(payload), fetch)))
        second = asyncio.create_task(self._collect(mgr.stream("v2", 0, len(payload), len(payload), fetch)))
        seeked = asyncio.create_task(self._collect(
            mgr.stream("v1", seek_start, seek_len, len(payload), fetch)))
        got_first, got_second, got_seek = await asyncio.wait_for(
            asyncio.gather(first, second, seeked), timeout=5.0)
        self.assertEqual(got_first, payload)
        self.assertEqual(got_second, payload)
        self.assertEqual(got_seek, payload[seek_start:seek_start + seek_len])
        await asyncio.sleep(0)
        self.assertEqual(dict(mgr._jobs), {})
        self.assertEqual(mgr._reserved_inflight_bytes, 0)
        self.assertEqual(mgr._active_workers, 0)
        await mgr.close()

    async def test_viewer_promotes_shared_background_block_to_demand(self):
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=1024,
            read_ahead_bytes=0, max_cache_bytes=65536,
        )
        gate = asyncio.Event()
        started = asyncio.Event()

        async def fetch(offset, length):
            started.set()
            await gate.wait()
            return b"G" * length

        bg = asyncio.create_task(self._collect(mgr.stream(
            "shared", 0, 1024, 1024, fetch, background=True)))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        viewer = asyncio.create_task(self._collect(mgr.stream(
            "shared", 0, 1024, 1024, fetch, background=False)))
        for _ in range(50):
            await asyncio.sleep(0.01)
            jobs = list(mgr._jobs.values())
            if jobs and jobs[0].priority == 0 and not jobs[0].background:
                break
        self.assertTrue(jobs and jobs[0].priority == 0 and not jobs[0].background)
        gate.set()
        self.assertEqual(await asyncio.wait_for(viewer, timeout=2.0), b"G" * 1024)
        self.assertEqual(await asyncio.wait_for(bg, timeout=2.0), b"G" * 1024)
        await asyncio.sleep(0)
        self.assertEqual(dict(mgr._jobs), {})
        await mgr.close()

    async def test_slow_receiver_does_not_leak_slots_or_block_other_viewer(self):
        payload = bytes((i * 17) % 251 for i in range(4096))
        mgr = ParallelTelegramStreamManager(
            workers=1, global_workers=1, block_size=1024,
            read_ahead_bytes=2048, max_cache_bytes=8192,
        )

        async def fetch(offset, length):
            await asyncio.sleep(0.005)
            return payload[offset:offset + length]

        slow = mgr.stream("slow", 0, None, len(payload), fetch)
        it = slow.__aiter__()
        first = await it.__anext__()
        self.assertEqual(first, payload[:1024])
        got = await asyncio.wait_for(
            self._collect(mgr.stream("other", 0, 2048, len(payload), fetch)), timeout=2.0)
        self.assertEqual(got, payload[:2048])
        await slow.aclose()
        await asyncio.sleep(0.05)
        self.assertEqual(dict(mgr._jobs), {})
        self.assertEqual(mgr._reserved_inflight_bytes, 0)
        self.assertEqual(mgr._active_workers, 0)
        self.assertLessEqual(mgr._current_cache_bytes, mgr.max_cache_bytes)
        await mgr.close()

    async def test_rapid_seeks_return_exact_slices_and_release_cache_reservations(self):
        payload = bytes((i * 29) % 251 for i in range(8192))
        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=512,
            read_ahead_bytes=1024, max_cache_bytes=8192,
        )

        async def fetch(offset, length):
            await asyncio.sleep(0)
            return payload[offset:offset + length]

        ranges = [(0, 700), (4096, 900), (7000, 1192), (128, 2048), (0, 511), (512, 1536)]
        for start, length in ranges:
            got = await self._collect(mgr.stream(
                "seek", start, length, len(payload), fetch))
            self.assertEqual(got, payload[start:start + length])
        await asyncio.sleep(0)
        self.assertEqual(dict(mgr._jobs), {})
        self.assertEqual(mgr._reserved_inflight_bytes, 0)
        self.assertEqual(mgr._active_workers, 0)
        self.assertLessEqual(mgr._current_cache_bytes, mgr.max_cache_bytes)
        await mgr.close()

    @staticmethod
    async def _collect(agen):
        return b"".join([chunk async for chunk in agen])

    @staticmethod
    async def _next(agen):
        iterator = agen.__aiter__()
        value = await iterator.__anext__()
        await iterator.aclose()
        return value


class BackgroundGateTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "INTERNAL_API_TOKEN": "test-internal-token",
            "PLAYBACK_PRIORITY_ENABLED": "true",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_fingerprint_budget_defers_network_but_serves_local_cache(self):
        budget = FingerprintBudget("telegram:-100:1:2", budget=4 * 1024 * 1024)
        budget.total_size = 4 * 1024 * 1024
        budget.cache_segments.append((0, b"local-block"))

        with patch.object(transfer_priority, "playback_active", return_value=True), \
             patch("sync.video_fingerprints.reserve_telegram_fingerprint_bytes") as reserve:
            end, data = budget.fetch(0, 10)
            self.assertEqual(data, b"local-block")
            self.assertEqual(end, 10)
            with self.assertRaises(PlaybackDeferred):
                budget.fetch(len(b"local-block"), len(b"local-block") + 10)
            reserve.assert_not_called()
            budget.total_size = None
            with self.assertRaises(PlaybackDeferred):
                budget.load_size()

    def test_fingerprint_budget_sends_trusted_background_headers_and_handles_425(self):
        class Response:
            status_code = 425
            headers = {"x-adult-hub-deferred": "playback"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_bytes(self):
                return iter(())

        class Client:
            def __init__(self):
                self.headers = None

            def stream(self, _method, _url, *, headers, timeout):
                self.headers = headers
                return Response()

        budget = FingerprintBudget("telegram:-100:1:2", budget=1024)
        budget.total_size = 2048
        client = Client()
        budget.http_client = client
        with self.assertRaises(PlaybackDeferred):
            budget.fetch(0, 99)
        self.assertEqual(client.headers["X-Adult-Hub-Transfer"], "phash")
        self.assertEqual(client.headers["X-Internal-Token"], "test-internal-token")

    def test_oshash_reader_defers_before_ledger_or_request(self):
        from sync import scene_scraper_oshash as oshash

        class Client:
            def __init__(self):
                self.calls = []

            def stream(self, *args, **kwargs):
                self.calls.append((args, kwargs))
                raise AssertionError("must not request while deferred")

        reader = oshash._TelegramRangeReader(Client(), "http://resolver/stream", 1024)
        with patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.object(oshash, "reserve_telegram_fingerprint_bytes") as reserve:
            with self.assertRaises(PlaybackDeferred):
                reader.fetch(0, 99)
            reserve.assert_not_called()

    def test_sync_phash_deferral_raises_without_error_or_retry(self):
        from sync import scene_scraper_fingerprint_backfill as backfill

        conn = MagicMock()
        with patch.object(backfill, "_store_one_telegram_phash",
                          side_effect=PlaybackDeferred("viewer")) as store, \
             patch.object(backfill, "_record_error_attempt") as record:
            with self.assertRaises(PlaybackDeferred):
                backfill._generate_one_telegram_phash(
                    conn, "telegram:-100:1:9", 120, 1024, 30, 1000)
        store.assert_called_once()
        record.assert_not_called()
        conn.commit.assert_called()

    def test_generate_phashes_defers_before_touching_work(self):
        from sync import scene_scraper_fingerprint_backfill as backfill

        conn = MagicMock()
        with patch.object(backfill, "_fetch_phash_candidate_rows",
                          return_value=[("telegram:-100:1:9", 120)]) as rows, \
             patch.object(backfill, "_store_one_telegram_phash") as store, \
             patch.object(transfer_priority, "priority_enabled", return_value=True), \
             patch.object(transfer_priority, "playback_active", return_value=True):
            with self.assertRaises(PlaybackDeferred):
                backfill.generate_telegram_phashes(conn, video_ids=["telegram:-100:1:9"],
                                                   sleep_sec=0)
        rows.assert_called_once()
        store.assert_not_called()
        conn.commit.assert_called()

    def test_backfill_video_pauses_on_deferral_without_error_attempt(self):
        from sync import scene_scraper_fingerprint_backfill as backfill

        conn = MagicMock()
        with patch.object(backfill, "_find_telegram_match", side_effect=PlaybackDeferred("v")), \
             patch.object(backfill, "_record_error_attempt") as record:
            updated, paused = backfill._backfill_telegram_video(
                conn, Path("/tmp"), "telegram:-100:1:9", 120, None, "telegram_fingerprint")
        self.assertEqual((updated, paused), (0, True))
        record.assert_not_called()

    def test_oshash_backfill_pauses_on_deferral_without_error_attempt(self):
        from sync import scene_scraper_fingerprint_backfill as backfill

        conn = MagicMock()
        with patch.object(backfill, "_fetch_missing_oshash_rows",
                          return_value=[("telegram:-100:1:9",)]), \
             patch.object(backfill, "_store_telegram_oshash", side_effect=PlaybackDeferred("v")), \
             patch.object(backfill, "_record_error_attempt") as record:
            self.assertEqual(backfill.backfill_missing_telegram_oshashes(
                conn, limit=10, sleep_sec=0), (1, 0))
        record.assert_not_called()

    def test_artwork_generation_defers_before_extraction_and_keeps_backup_local(self):
        from sync import duplicate_job_external_handlers as handlers

        with patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.object(transfer_priority, "priority_enabled", return_value=True):
            self.assertTrue(transfer_priority.action_deferred("artwork_generate"))
            self.assertTrue(transfer_priority.action_deferred("phash_generation"))
            self.assertFalse(transfer_priority.action_deferred("backup_create"))
            self.assertFalse(transfer_priority.action_deferred("backup_restore_test"))
            with self.assertRaises(PlaybackDeferred):
                handlers.execute_external_operation(
                    "artwork_generate", MagicMock(), "job", {"video_id": "v"},
                    Path("/tmp"), MagicMock())
            with self.assertRaises(PlaybackDeferred):
                handlers._action_artwork_generate(MagicMock(), "job", {"video_id": "v"},
                                                  Path("/tmp"), MagicMock())

    def test_scheduled_stage_is_queued_not_failed_when_playback_defers(self):
        from sync import duplicate_job_external_handlers as handlers

        conn = MagicMock()
        conn._url = "postgresql://test/db"
        with patch.object(handlers.schedule_stages, "stage_for_job",
                          return_value=("library-sync", "phash-generation")), \
             patch.object(handlers.schedule_stages, "record_stage_start") as start, \
             patch.object(handlers.schedule_stages, "record_stage_finish") as finish, \
             patch.object(handlers.schedule_stages, "record_stage_deferred") as deferred, \
             patch.object(transfer_priority, "action_deferred", return_value=True):
            with self.assertRaises(PlaybackDeferred):
                handlers.execute_external_operation(
                    "phash_generation", conn, "job-1", {}, Path("/tmp"), MagicMock())
        start.assert_called_once()
        deferred.assert_called_once_with("postgresql://test/db", "library-sync",
                                         "phash-generation")
        finish.assert_not_called()

    def test_artwork_extraction_425_is_deferred_not_placeholder(self):
        from sync import duplicate_job_external_handlers as handlers

        self.assertTrue(handlers._is_deferred_artwork_error("HTTP 425 background deferred"))
        self.assertTrue(handlers._is_deferred_artwork_error("playback deferred"))
        self.assertFalse(handlers._is_deferred_artwork_error("HTTP 404 not found"))

    def test_visual_worker_claims_only_local_jobs_while_viewer_watches(self):
        from resolver import video_visual_worker as worker

        local_job = {"id": "vp-1", "kind": "verify_pair", "lease_token": "t"}
        with patch.object(worker, "claim_next", return_value=local_job) as claim, \
             patch.object(transfer_priority, "priority_enabled", return_value=True), \
             patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.object(worker, "heartbeat", return_value=True), \
             patch.object(worker, "_comparison") as comparison, \
             patch.object(worker, "_resolver_ready", return_value=True), \
             patch.object(worker, "DB_URL", "db"):
            worker._run_cycle()
        claim.assert_called_once_with("db", excluded_kinds=("signature",))
        comparison.assert_called_once_with(local_job)

    def test_phash_worker_defers_without_failure_and_skips_claim_during_viewer(self):
        from resolver import phash_worker

        queue = MagicMock()
        queue.defer_for_playback.return_value = True
        with patch.object(phash_worker, "phash_jobs", queue), \
             patch.object(phash_worker, "DB_URL", "db"):
            phash_worker._record_failed_result(
                {"id": "job-1", "lease_token": "tok"},
                {"error_code": "playback_deferred", "retryable": False},
            )
        queue.defer_for_playback.assert_called_once()
        queue.finish_failure.assert_not_called()

        leader = MagicMock()
        leader.execute.return_value.fetchone.return_value = (1,)
        with patch.object(phash_worker, "phash_jobs", queue), \
             patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.object(phash_worker, "_stop") as stop:
            phash_worker._run_cycle(leader, 0.0)
        queue.claim_next.assert_not_called()
        stop.wait.assert_called_once()

    def test_role_classification_requires_server_context_when_token_is_absent(self):
        internal = {"host": "172.18.0.5"}
        public = {"host": "93.184.216.34"}
        browser = "Mozilla/5.0 (TCL) AppleWebKit/537.36"
        httpx_ua = "python-httpx/0.28.1"
        with patch.dict(os.environ, {"INTERNAL_API_TOKEN": "secret"}, clear=False):
            self.assertFalse(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "User-Agent": httpx_ua},
                         host=public["host"])))
            self.assertFalse(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "User-Agent": browser},
                         host=internal["host"])))
            self.assertFalse(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash",
                                  "X-Internal-Token": "wrong", "User-Agent": browser},
                         host=internal["host"])))
            self.assertTrue(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "X-Internal-Token": "secret"},
                         host=public["host"])))
            self.assertTrue(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "User-Agent": httpx_ua},
                         host=internal["host"])), "staged old-sync compatibility")
        with patch.dict(os.environ, {"INTERNAL_API_TOKEN": ""}, clear=False):
            self.assertFalse(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "User-Agent": httpx_ua},
                         host=public["host"])))
            self.assertFalse(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "User-Agent": browser},
                         host=internal["host"])))
            self.assertTrue(transfer_priority.request_is_trusted_background(
                _request(headers={"X-Adult-Hub-Transfer": "phash", "User-Agent": httpx_ua},
                         host=internal["host"])))
            self.assertTrue(transfer_priority.request_is_trusted_probe(
                _request(headers={"X-Adult-Hub-Transfer": "probe", "User-Agent": browser},
                         host=internal["host"])))
            self.assertFalse(transfer_priority.request_is_trusted_probe(
                _request(headers={"X-Adult-Hub-Transfer": "probe", "User-Agent": browser},
                         host=public["host"])))

    def test_plain_425_from_another_proxy_is_not_treated_as_deferral(self):
        class Response:
            status_code = 425
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_bytes(self):
                return iter(())

        class Client:
            def stream(self, _method, _url, *, headers, timeout):
                return Response()

        budget = FingerprintBudget("telegram:-100:1:2", budget=1024)
        budget.total_size = 2048
        budget.http_client = Client()
        with self.assertRaises(Exception) as raised:
            budget.fetch(0, 99)
        self.assertNotIsInstance(raised.exception, PlaybackDeferred)

    def test_prewarm_waits_for_viewer_and_runs_as_background(self):
        from resolver import playback_prewarm

        async def run():
            class Provider:
                def __init__(self):
                    self.calls = []
                    self.roles = []

                async def download_range(self, raw_id, offset, length):
                    self.calls.append((offset, length))
                    self.roles.append(transfer_priority.current_transfer_role())
                    async def gen():
                        yield b"data"
                    return gen()

                async def file_size(self, raw_id):
                    return 10

            provider = Provider()
            with patch.dict(os.environ, {"TELEGRAM_PARALLEL_STREAM_ENABLED": "true"}), \
                 patch.object(playback_prewarm, "_assert_raw_id_read_allowed"), \
                 patch.object(transfer_priority, "priority_enabled", return_value=True), \
                 patch.object(transfer_priority, "playback_active", return_value=True), \
                 patch.object(transfer_priority, "async_wait_for_playback_end",
                              new=AsyncMock(return_value=True)) as wait:
                await playback_prewarm._read_range(provider, "ref", 0, 4)
            return provider.calls, provider.roles, wait.await_count

        calls, roles, waits = asyncio.run(run())
        self.assertEqual(calls, [(0, 4)])
        self.assertEqual(roles, ["background"])
        self.assertEqual(waits, 1)


class ResolverRoutePriorityTests(unittest.TestCase):
    """The real resolver routes, with a fake Telegram provider and a clock."""

    def setUp(self):
        from tests.test_resolver_http import ResolverHarness

        self._harness = ResolverHarness()
        self._harness.setUp()
        self.addCleanup(self._harness.doCleanups)
        self.tmp = tempfile.TemporaryDirectory(prefix="route-priority-")
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "active-playbacks.json")
        self.env = patch.dict(os.environ, {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
            "TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS": "60",
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "INTERNAL_API_TOKEN": "route-test-token",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clock = _Clock(7000.0)
        self.now_patch = patch.object(activity, "_now", self.clock)
        self.now_patch.start()
        self.addCleanup(self.now_patch.stop)

    def _load(self, provider, env=None):
        from tests.helpers.private_client import TestClient

        environment = {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": "30",
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": "5",
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "INTERNAL_API_TOKEN": "route-test-token",
        }
        environment.update(env or {})
        module = self._harness.load(env=environment)
        self._harness.use_providers(module, telegram=provider)
        module.single_candidate = lambda video_id: [video_id]
        module._get_stream_candidate_ids = lambda video_id: [video_id]
        module.db = type("Db", (), {"connect": staticmethod(lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no db")))})()
        module.record_usage_event = lambda *_a, **_k: None
        module.record_playback_attempt = lambda *_a, **_k: None
        module.record_stream_usage = lambda *_a, **_k: None
        module._record_playback_file_size = lambda *_a, **_k: None
        module._telegram_channel_unauthorized = lambda raw_id: False
        return module, TestClient(module.app)

    def test_real_route_leases_before_first_block_range_content_and_seek(self):
        provider = _Provider()
        module, client = self._load(provider)
        url = "/admin/play/telegram:-1001:42/stream?mode=proxy&usage=playback"
        response = client.get(url, headers={"Range": "bytes=1000-1999"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, PAYLOAD[1000:2000])
        self.assertEqual(response.headers["content-range"], f"bytes 1000-1999/{len(PAYLOAD)}")
        self.assertEqual(response.headers["content-length"], "1000")
        self.assertTrue(provider.lease_seen_before_first_chunk)
        self.clock.now += 1.0
        self.assertTrue(activity.has_active_playback(), "short grace covers the seek gap")
        response2 = client.get(url, headers={"Range": "bytes=1500-2499"})
        self.assertEqual(response2.status_code, 206)
        self.assertEqual(response2.content, PAYLOAD[1500:2500])
        self.assertTrue(activity.has_active_playback())
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())

    def test_real_route_defers_background_with_425_and_never_self_leases(self):
        viewer = _Provider()
        module, client = self._load(viewer)
        url = "/admin/play/telegram:-1001:42/stream?mode=proxy&usage=playback"
        self.assertEqual(client.get(url).status_code, 200)
        self.assertTrue(activity.has_active_playback())
        bg = _Provider()
        module2, client2 = self._load(bg)
        bg_url = "/admin/play/telegram:-1001:42/stream?mode=proxy"
        headers = {"X-Adult-Hub-Transfer": "phash", "X-Internal-Token": "route-test-token"}
        response = client2.get(bg_url, headers=headers)
        self.assertEqual(response.status_code, 425)
        self.assertEqual(response.headers.get("x-adult-hub-deferred"), "playback")
        self.assertIn("retry-after", response.headers)
        self.assertEqual(bg.download_calls, [])
        self.clock.now += 6.0
        self.assertFalse(activity.has_active_playback())
        from tests.helpers.private_client import TestClient

        allowed = TestClient(module2.app, client=("192.168.1.5", 5000)).get(bg_url, headers=headers)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.content, PAYLOAD)
        self.assertFalse(activity.has_active_playback(), "background must not create a viewer lease")

    def test_spoofed_header_alone_does_not_demote_an_ordinary_client(self):
        provider = _Provider()
        module, client = self._load(provider)
        url = "/admin/play/telegram:-1001:42/stream?mode=proxy"
        from tests.helpers.private_client import TestClient

        response = TestClient(module.app, client=("192.168.1.20", 5000)).get(url, headers={
            "X-Adult-Hub-Transfer": "phash",
            "User-Agent": "Mozilla/5.0 (TCL) AppleWebKit/537.36",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(provider.lease_seen_before_first_chunk)


    def test_no_token_ordinary_client_header_does_not_demote_viewer_but_old_sync_does(self):
        from tests.helpers.private_client import TestClient

        provider = _Provider()
        module, _client = self._load(provider, env={"INTERNAL_API_TOKEN": ""})
        url = "/admin/play/telegram:-1001:42/stream?mode=proxy"
        with patch.dict(os.environ, {"INTERNAL_API_TOKEN": ""}):
            # A normal LAN player/TCL copying the internal header stays a viewer.
            ordinary = TestClient(module.app, client=("192.168.1.20", 5000)).get(url, headers={
                "X-Adult-Hub-Transfer": "phash",
                "User-Agent": "Mozilla/5.0 (TCL) AppleWebKit/537.36",
            })
            self.assertEqual(ordinary.status_code, 200)
            self.assertTrue(provider.lease_seen_before_first_chunk)
            self.clock.now += 6.0
            self.assertFalse(activity.has_active_playback())

            # Old sync OSHASH (httpx from the private service network, no marker or
            # token) is recognised by the narrow staged-upgrade context instead of
            # creating a false viewer lease.
            legacy_provider = _Provider()
            legacy_module, _legacy_client = self._load(
                legacy_provider, env={"INTERNAL_API_TOKEN": ""})
            legacy = TestClient(legacy_module.app, client=("172.18.0.5", 5000)).get(
                url, headers={"User-Agent": "python-httpx/0.28.1"})
            self.assertEqual(legacy.status_code, 200)
            self.assertFalse(activity.has_active_playback())
            self.assertFalse(legacy_provider.lease_seen_before_first_chunk)

    def test_mismatched_service_tokens_keep_internal_background_classified(self):
        from tests.helpers.private_client import TestClient

        provider = _Provider()
        module, _client = self._load(provider, env={"INTERNAL_API_TOKEN": "new-token"})
        url = "/admin/play/telegram:-1001:42/stream?mode=proxy"
        # New resolver + old sync: internal httpx with the legacy marker but no
        # token is treated as background (not a viewer).
        response = TestClient(module.app, client=("172.18.0.5", 5000)).get(
            url, headers={"X-Adult-Hub-Transfer": "phash",
                          "User-Agent": "python-httpx/0.28.1"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(activity.has_active_playback())
        self.assertFalse(provider.lease_seen_before_first_chunk)

        # New sync + resolver with no token configured still defers background.
        provider2 = _Provider()
        module2, _client2 = self._load(provider2, env={"INTERNAL_API_TOKEN": ""})
        viewer = TestClient(module2.app, client=("192.168.1.30", 5000))
        with patch.dict(os.environ, {"INTERNAL_API_TOKEN": ""}):
            self.assertEqual(viewer.get(
                "/admin/play/telegram:-1001:42/stream?mode=proxy&usage=playback",
                headers={"Range": "bytes=0-99"}).status_code, 206)
            self.assertTrue(activity.has_active_playback())
            blocked = TestClient(module2.app, client=("172.18.0.5", 5000)).get(
                url, headers={"X-Adult-Hub-Transfer": "phash", "X-Internal-Token": "old-token",
                              "User-Agent": "python-httpx/0.28.1"})
            self.assertEqual(blocked.status_code, 425)
            self.assertEqual(provider2.download_calls, [(REF, 0, 100)])

    def test_compose_passes_disable_switch_and_lease_tuning_to_both_services(self):
        import yaml

        class Loader(yaml.SafeLoader):
            pass

        def construct_override(loader, node):
            if isinstance(node, yaml.SequenceNode):
                return loader.construct_sequence(node)
            return loader.construct_mapping(node)

        Loader.add_constructor("!override", construct_override)
        root = Path(__file__).resolve().parents[1]
        for filename in ("docker-compose.yml", "compose.standalone.yml"):
            data = yaml.load((root / filename).read_text(encoding="utf-8"), Loader=Loader)
            for service in ("resolver", "sync"):
                env = data["services"][service].get("environment") or []
                text = "\n".join(env) if isinstance(env, list) else "\n".join(
                    f"{key}={value}" for key, value in env.items())
                for option in (
                    "PLAYBACK_PRIORITY_ENABLED",
                    "PLAYBACK_PRIORITY_POLL_SECONDS",
                    "PLAYBACK_PRIORITY_WORKER_POLL_SECONDS",
                    "TELEGRAM_PLAYBACK_LEASE_SECONDS",
                    "TELEGRAM_PLAYBACK_GRACE_SECONDS",
                    "TELEGRAM_PLAYBACK_ERROR_GRACE_SECONDS",
                ):
                    self.assertIn(option, text, f"{filename}:{service} lacks {option}")
                self.assertIn("PLAYBACK_PRIORITY_ENABLED=${PLAYBACK_PRIORITY_ENABLED:-true}", text)

class CacheAndRefundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="phash-cache-")
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir = self.tmp.name
        self.env = patch.dict(os.environ, {
            "PHASH_PREFETCH_BYTES": str(64 * 1024),
            "PLAYBACK_PRIORITY_ENABLED": "true",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def _client(payload, *, status=206, headers=None, calls=None):
        class Response:
            def __init__(self, start, end, code):
                self.status_code = code
                self.headers = dict(headers or {})
                if code == 206:
                    self.headers.setdefault("content-range", f"bytes {start}-{end}/{len(payload)}")
                    self.data = payload[start:end + 1]
                else:
                    self.data = b""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_bytes(self):
                yield self.data

        class Client:
            def stream(self, method, _url, *, headers=None, timeout=None):
                if calls is not None:
                    calls.append((method, dict(headers or {})))
                if method == "HEAD":
                    return type("Head", (), {
                        "status_code": 200,
                        "headers": {"content-length": str(len(payload))},
                        "raise_for_status": lambda s: None,
                        "__enter__": lambda s: s,
                        "__exit__": lambda s, *a: False,
                    })()
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                return Response(start, end, status)

        return Client()

    def test_persisted_cache_and_size_are_usable_while_viewer_is_active(self):
        payload = bytes((i * 11) % 251 for i in range(3 * 64 * 1024))
        first = FingerprintBudget("telegram:-100:1:42", budget=2 * 64 * 1024,
                                  cache_dir=self.cache_dir, cache_id="job-1")
        first.http_client = self._client(payload)
        self.assertEqual(first.load_size(), len(payload))
        first.fetch(0, 1023)
        usage = json.loads(Path(first.usage_path).read_text())
        self.assertEqual(usage["total_size"], len(payload))

        calls = []
        resumed = FingerprintBudget("telegram:-100:1:42", budget=2 * 64 * 1024,
                                    cache_dir=self.cache_dir, cache_id="job-1")
        resumed.http_client = self._client(payload, calls=calls)
        self.assertEqual(resumed.total_size, len(payload))
        with patch.object(transfer_priority, "playback_active", return_value=True):
            _end, data = resumed.fetch(0, 1023)
            self.assertEqual(data, payload[:1024])
            with self.assertRaises(PlaybackDeferred):
                resumed.fetch(64 * 1024, 64 * 1024 + 1023)
        self.assertEqual(calls, [], "cache and persisted size must avoid even HEAD while watching")
        self.assertEqual(resumed.bytes_read, 64 * 1024, "deferred block must not be charged")

    def test_deferred_425_refunds_reservation_before_resume(self):
        payload = bytes([7]) * (2 * 64 * 1024)
        budget = FingerprintBudget("telegram:-100:1:42", budget=2 * 64 * 1024,
                                   cache_dir=self.cache_dir, cache_id="job-2")
        budget.total_size = len(payload)
        budget.http_client = self._client(
            payload, status=425,
            headers={"x-adult-hub-deferred": "playback", "retry-after": "1"})
        with patch.object(transfer_priority, "playback_active", return_value=False), \
             patch("sync.video_fingerprints.refund_telegram_fingerprint_bytes") as refund:
            with self.assertRaises(PlaybackDeferred):
                budget.fetch(0, 1023)
        self.assertEqual(budget.bytes_read, 0)
        refund.assert_called_once_with(64 * 1024, max_bytes_per_second=None,
                                       allow_rate_above_configured=False)
        usage = json.loads(Path(budget.usage_path).read_text())
        self.assertEqual(usage["bytes_reserved"], 0)
        self.assertEqual(usage["total_size"], len(payload))

    def test_oshash_deferred_425_refunds_shared_reservation(self):
        from sync import scene_scraper_oshash as oshash

        class Response:
            status_code = 425
            headers = {"x-adult-hub-deferred": "playback", "retry-after": "1"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class Client:
            def stream(self, *_args, **_kwargs):
                return Response()

        reader = oshash._TelegramRangeReader(Client(), "http://resolver/stream", 1024)
        with patch.object(transfer_priority, "priority_enabled", return_value=True), \
             patch.object(transfer_priority, "playback_active", return_value=False), \
             patch.object(oshash, "reserve_telegram_fingerprint_bytes") as reserve, \
             patch.object(oshash, "refund_telegram_fingerprint_bytes") as refund:
            with self.assertRaises(PlaybackDeferred):
                reader.fetch(0, 511)
        reserve.assert_called_once_with(512)
        refund.assert_called_once_with(512)

class DeferredOutcomeTests(unittest.TestCase):
    def test_phash_subprocess_reports_playback_deferred(self):
        import io
        import resolver.phash_subprocess_entry as entry

        payload = {
            "video_id": "telegram:-100:1:7", "duration_us": 120_000_000,
            "byte_budget": 50_000_000, "timeout_seconds": 30,
            "cache_dir": "/tmp/cache", "cache_id": "c1", "job_kind": "phash",
            "playback_bytes_per_second": 500_000, "idle_bytes_per_second": 2_000_000,
        }
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", out), \
             patch.object(entry, "telegram_phash", side_effect=PlaybackDeferred()):
            entry.main()
        self.assertEqual(
            json.loads(out.getvalue()),
            {"ok": False, "error_code": "playback_deferred", "retryable": False},
        )

    def test_thumbnail_job_defers_through_the_same_requeue_path(self):
        from resolver import phash_worker

        queue = MagicMock()
        queue.defer_for_playback.return_value = True
        job = {"id": "thumb-1", "job_kind": "thumbnail", "lease_token": "tok"}
        with patch.object(phash_worker, "phash_jobs", queue), \
             patch.object(phash_worker, "DB_URL", "db"):
            phash_worker._record_failed_result(
                job, {"ok": False, "error_code": "playback_deferred", "retryable": False})
        queue.defer_for_playback.assert_called_once_with("db", job)
        queue.finish_failure.assert_not_called()

    def test_oshash_plain_425_is_a_real_failure(self):
        from sync import scene_scraper_oshash as oshash

        class Response:
            status_code = 425
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class Client:
            def stream(self, *_args, **_kwargs):
                return Response()

        reader = oshash._TelegramRangeReader(Client(), "http://resolver/stream", 1024)
        with patch.object(transfer_priority, "priority_enabled", return_value=True), \
             patch.object(transfer_priority, "playback_active", return_value=False), \
             patch.object(oshash, "reserve_telegram_fingerprint_bytes"):
            with self.assertRaises(ValueError) as raised:
                reader.fetch(0, 99)
        self.assertNotIsInstance(raised.exception, PlaybackDeferred)

    def test_visual_local_comparison_runs_but_signature_defers(self):
        from resolver import video_visual_worker as worker

        with patch.object(worker, "heartbeat", return_value=True), \
             patch.object(worker, "_comparison") as comparison, \
             patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.object(worker, "DB_URL", "db"):
            deferred = worker._process_claimed_job({"id": "vp-1", "kind": "verify_pair"})
        self.assertFalse(deferred)
        comparison.assert_called_once()

        claimed = {"id": "vs-1", "kind": "signature", "lease_token": "t"}
        with patch.object(worker, "heartbeat", return_value=True), \
             patch.object(worker, "_signature") as signature, \
             patch.object(worker, "defer_for_playback", return_value=True) as defer, \
             patch.object(transfer_priority, "playback_active", return_value=True), \
             patch.object(worker, "DB_URL", "db"):
            deferred = worker._process_claimed_job(claimed)
        self.assertTrue(deferred)
        signature.assert_not_called()
        defer.assert_called_once_with("db", claimed)

    def test_phash_worker_resumes_claims_only_after_last_viewer(self):
        from resolver import phash_worker

        class Leader:
            def execute(self, _sql):
                return type("R", (), {"fetchone": lambda self: (1,)})()

        queue = MagicMock()
        queue.claim_next.return_value = None
        outcomes = iter([True, False])
        with patch.object(phash_worker, "phash_jobs", queue), \
             patch.object(phash_worker, "_stop") as stop, \
             patch.object(phash_worker, "_requeue_expired_leases"), \
             patch.object(phash_worker, "_resolver_ready", return_value=True), \
             patch.object(transfer_priority, "playback_active",
                          side_effect=lambda: next(outcomes)):
            phash_worker._run_cycle(Leader(), 0.0)
            self.assertEqual(queue.claim_next.call_count, 0)
            phash_worker._run_cycle(Leader(), 0.0)
            self.assertEqual(queue.claim_next.call_count, 1)
        self.assertTrue(stop.wait.called)


class DeferralDatabaseTests(unittest.TestCase):
    """Database invariants when PostgreSQL is configured (PgTestCase imported lazily)."""

    def test_phash_defer_requeues_without_consuming_attempt(self):
        try:
            from pg_helper import PgTestCase
        except Exception as exc:  # pragma: no cover - only without test config
            self.skipTest(f"pg_helper unavailable: {exc}")

        class _Case(PgTestCase):
            def runTest(self):
                from common import phash_jobs

                video_id = "telegram:-100:1:901"
                with self.conn:
                    self.conn.execute(
                        "INSERT INTO videos (id,provider,title) VALUES (%s,'telegram',%s)",
                        (video_id, video_id),
                    )
                phash_jobs.enqueue(
                    self.db_url, video_id=video_id, duration_us=120_000_000,
                    algorithm_version="test-v1", decoder_profile="resolver-ffmpeg-v1",
                    user_id="test-admin",
                )
                claimed = phash_jobs.claim_next(self.db_url)
                self.assertEqual(claimed["attempts"], 1)
                self.assertTrue(phash_jobs.defer_for_playback(self.db_url, claimed))
                row = self.conn.execute(
                    "SELECT state,attempts,lease_token,error_code FROM video_phash_jobs WHERE id=%s",
                    (claimed["id"],),
                ).fetchone()
                self.assertEqual(tuple(row), ("queued", 0, None, None))

        case = _Case()
        case.setUpClass()
        try:
            case.setUp()
            try:
                case.runTest()
            finally:
                case.doCleanups()
        finally:
            case.tearDownClass()


if __name__ == "__main__":
    unittest.main()
