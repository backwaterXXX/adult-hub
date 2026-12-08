"""Tests for the playback prewarm chain and its endpoint.

Covers:
- The resolve chain warm-up: probe-sized head read when the parallel
  stream manager is disabled (production default), full block (plus the
  tail block for non-faststart files) when it is enabled
- The bounded range read
- Server-side dedup of in-flight and recently warmed files
- The endpoint contract: bearer auth, query strictness, 404s, and the
  fire-and-forget 202 with noop for non-Telegram candidates
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from resolver.desktop_api import create_desktop_integration_app
from resolver.playback_prewarm import (
    PREWARM_PROBE_BYTES,
    _read_range,
    prewarm_stream_chain,
    reset_prewarm_state,
    start_prewarm,
)

desktop_test_app = create_desktop_integration_app()


class FakeRangeProvider:
    """Telegram-shaped provider that records download_range calls."""

    def __init__(self, data: bytes, total: int | None = None):
        self.data = data
        self.total = total if total is not None else len(data)
        self.calls: list[tuple[int, int | None]] = []
        self.file_size_calls = 0

    async def file_size(self, ref: str) -> int | None:
        self.file_size_calls += 1
        return self.total

    async def download_range(self, ref: str, offset: int, length: int | None):
        self.calls.append((offset, length))

        async def _gen():
            end = len(self.data) if length is None else min(len(self.data), offset + length)
            yield self.data[offset:end]

        return _gen()


class TestPrewarmStreamChain(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_prewarm_state()

    async def test_sequential_mode_reads_a_probe_and_no_tail(self):
        """With the parallel manager disabled a 4 KiB probe warms the chain at minimal traffic."""
        with patch.dict(os.environ, {"TELEGRAM_PARALLEL_STREAM_ENABLED": "false"}):
            prov = FakeRangeProvider(b"x" * 65536)
            result = await prewarm_stream_chain(prov, "-100:5:6")
        self.assertEqual(prov.calls, [(0, PREWARM_PROBE_BYTES)])
        self.assertNotIn("file_size", result)
        self.assertNotIn("tail_bytes", result)
        self.assertEqual(result["head_bytes"], PREWARM_PROBE_BYTES)

    async def test_parallel_mode_reads_a_full_block(self):
        """With the parallel manager enabled the head read is one full block."""
        with patch.dict(os.environ, {
            "TELEGRAM_PARALLEL_STREAM_ENABLED": "true",
            "TELEGRAM_DOWNLOAD_BLOCK_BYTES": "524288",
        }):
            prov = FakeRangeProvider(b"moov" + b"x" * 65536)
            result = await prewarm_stream_chain(prov, "-100:5:6")
        self.assertEqual(prov.calls, [(0, 524288)])
        self.assertEqual(prov.file_size_calls, 1)
        # Faststart: moov is in the head, no tail fetch.
        self.assertNotIn("tail_bytes", result)

    async def test_parallel_mode_fetches_tail_for_non_faststart(self):
        """Without moov in the head the tail block is warmed for the player's moov fetch."""
        with patch.dict(os.environ, {
            "TELEGRAM_PARALLEL_STREAM_ENABLED": "true",
            "TELEGRAM_DOWNLOAD_BLOCK_BYTES": "524288",
        }):
            prov = FakeRangeProvider(b"mdat" + b"x" * (1024 * 1024))
            result = await prewarm_stream_chain(prov, "-100:5:6")
        self.assertEqual(len(prov.calls), 2)
        head_call, tail_call = prov.calls
        self.assertEqual(head_call, (0, 524288))
        expected_tail = min(prov.total, 524288)
        self.assertEqual(tail_call, (prov.total - expected_tail, expected_tail))
        self.assertEqual(result["tail_bytes"], expected_tail)

    async def test_parallel_mode_skips_tail_when_size_unknown(self):
        """An unknown file size means the tail offset cannot be computed; head-only."""

        class UnknownSize(FakeRangeProvider):
            async def file_size(self, ref: str) -> int | None:
                self.file_size_calls += 1
                return None

        with patch.dict(os.environ, {
            "TELEGRAM_PARALLEL_STREAM_ENABLED": "true",
            "TELEGRAM_DOWNLOAD_BLOCK_BYTES": "524288",
        }):
            prov = UnknownSize(b"mdat" + b"x" * 65536)
            result = await prewarm_stream_chain(prov, "-100:5:6")
        self.assertEqual(prov.calls, [(0, 524288)])
        self.assertEqual(prov.file_size_calls, 1)
        self.assertNotIn("tail_bytes", result)


class TestBoundedRangeRead(unittest.IsolatedAsyncioTestCase):
    async def test_read_is_capped_at_max_bytes(self):
        """An endless upstream cannot turn a prewarm into an unbounded download."""

        class Endless:
            async def download_range(self, ref: str, offset: int, length: int | None):
                async def _gen():
                    while True:
                        yield b"y" * 4096

                return _gen()

        data = await _read_range(Endless(), "-100:5:6", 0, None, max_bytes=16384)
        self.assertGreaterEqual(len(data), 16384)  # cap checked after the chunk lands
        self.assertLess(len(data), 16384 + 8192)  # but no further chunk is consumed

    async def test_read_closes_the_underlying_iterator(self):
        """Breaking out of the generator still closes it so downloads are not left open."""
        closed = []

        class Tracking:
            async def download_range(self, ref: str, offset: int, length: int | None):
                async def _gen():
                    try:
                        yield b"z" * 16
                    finally:
                        closed.append(True)

                return _gen()

        data = await _read_range(Tracking(), "-100:5:6", 0, 16, max_bytes=8)
        self.assertEqual(len(data), 16)
        self.assertEqual(closed, [True])


class TestPrewarmDedup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset_prewarm_state()

    async def test_inflight_and_recent_are_free(self):
        """A second prewarm for a warming or recently warmed file does no work."""
        release = asyncio.Event()

        class Slow:
            async def download_range(self, ref: str, offset: int, length: int | None):
                async def _gen():
                    await release.wait()
                    yield b"x"

                return _gen()

        with patch("resolver.providers.get_provider", return_value=Slow()):
            self.assertEqual(start_prewarm("-100:5:6"), "started")
            self.assertEqual(start_prewarm("-100:5:6"), "inflight")
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(start_prewarm("-100:5:6"), "recent")

    async def test_failure_is_recorded_not_retried(self):
        """A failing prewarm is not retried on every focus event."""

        class Broken:
            async def download_range(self, ref: str, offset: int, length: int | None):
                raise RuntimeError("channel is down")
                yield b""  # pragma: no cover - makes this an async generator

        with patch("resolver.providers.get_provider", return_value=Broken()):
            self.assertEqual(start_prewarm("-100:9:9"), "started")
            for _ in range(4):
                await asyncio.sleep(0)
        self.assertEqual(start_prewarm("-100:9:9"), "recent")


class TestPrewarmEndpoint(unittest.TestCase):
    def setUp(self):
        reset_prewarm_state()

    def _auth_patch(self, prov=None):
        patches = [
            patch("resolver.desktop_api._db_connection"),
            patch(
                "resolver.desktop_api._verify_client_session",
                return_value={"user_id": "usr_1"},
            ),
            patch(
                "resolver.desktop_api._get_stream_candidate_ids",
                return_value=["telegram:cand_prewarm_1"],
            ),
            patch(
                "resolver.desktop_api._is_video_visible_and_playable",
                return_value=True,
            ),
        ]
        if prov is not None:
            patches.append(
                patch("resolver.providers.get_provider", return_value=prov),
            )
        return patches

    def test_prewarm_requires_bearer_authorization(self):
        client = TestClient(desktop_test_app)
        res = client.post("/api/v1/playback/prewarm/telegram:cand_prewarm_1")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")

    def test_prewarm_rejects_unexpected_query_parameters(self):
        client = TestClient(desktop_test_app)
        res = client.post(
            "/api/v1/playback/prewarm/telegram:cand_prewarm_1?foo=1",
            headers={"Authorization": "Bearer ah_tok_prewarm"},
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")

    def test_prewarm_schedules_background_warm_and_answers_202(self):
        class DummyStreamProvider:
            async def resolve_stream(self, raw_id: str, variant: str | None = None) -> str:
                return f"tg://{raw_id}"

        client = TestClient(desktop_test_app)
        with patch("resolver.playback_prewarm.start_prewarm", return_value="started") as started, \
             patch("resolver.desktop_api._load_stream_candidates_response") as loader:
            async def _candidates(request, token, clean_id, source_id):
                return "telegram:cand_prewarm_1", ["telegram:cand_prewarm_1"], False

            loader.side_effect = _candidates
            patches = self._auth_patch(DummyStreamProvider())
            for p in patches:
                p.start()
            try:
                res = client.post(
                    "/api/v1/playback/prewarm/telegram:cand_prewarm_1",
                    headers={"Authorization": "Bearer ah_tok_prewarm"},
                )
            finally:
                for p in patches:
                    p.stop()
        self.assertEqual(res.status_code, 202)
        self.assertEqual(res.json(), {
            "status": "started",
            "video_id": "telegram:cand_prewarm_1",
        })
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")
        started.assert_called_once_with("cand_prewarm_1", "telegram:cand_prewarm_1")

    def test_prewarm_answers_404_for_missing_video(self):
        client = TestClient(desktop_test_app)
        with patch("resolver.desktop_api._load_stream_candidates_response", return_value=None):
            res = client.post(
                "/api/v1/playback/prewarm/telegram:nope",
                headers={"Authorization": "Bearer ah_tok_prewarm"},
            )
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")

    def test_prewarm_answers_noop_without_telegram_candidate(self):
        client = TestClient(desktop_test_app)
        with patch("resolver.desktop_api._load_stream_candidates_response") as loader, \
             patch("resolver.playback_prewarm.start_prewarm") as started:
            async def _candidates(request, token, clean_id, source_id):
                return "web:thing", ["web:thing"], False

            loader.side_effect = _candidates
            with patch("resolver.desktop_api._pre_play_telegram_stream") as preplay:
                async def _resolve(candidates, variant):
                    return None, None, None, None

                preplay.side_effect = _resolve
                res = client.post(
                    "/api/v1/playback/prewarm/web:thing",
                    headers={"Authorization": "Bearer ah_tok_prewarm"},
                )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "noop", "video_id": "web:thing"})
        started.assert_not_called()


if __name__ == "__main__":
    unittest.main()
