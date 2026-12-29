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
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, MagicMock, patch

from starlette.testclient import TestClient

from common import telegram_playback_activity as activity
from common.telegram_access_guard import TelegramAccessDeferred
from resolver.desktop_api import create_desktop_integration_app
from resolver.playback_prewarm import (
    PREWARM_PROBE_BYTES,
    _prewarm_tasks,
    _read_range,
    prewarm_stream_chain,
    reset_prewarm_state,
    start_prewarm,
)

desktop_test_app = create_desktop_integration_app()


async def drain_prewarms(timeout: float = 10.0) -> None:
    """Let the fire-and-forget tasks reach their end instead of guessing a yield count.

    Dedup flips from ``inflight`` to ``recent`` in the task's ``finally``, and the
    parallel branch of the chain hands the loop over to a thread on the way there, so a
    fixed number of ``sleep(0)`` is not a bound on when that bookkeeping lands.  The wait
    is bounded on purpose: a task that never finishes is a fault to report, not a suite to
    hang.
    """
    pending = list(_prewarm_tasks)
    if pending:
        await asyncio.wait(pending, timeout=timeout)


def _own_the_playback_ledger(test: unittest.TestCase) -> None:
    """Point the background-yield gate at a ledger this case creates and controls.

    `playback_active()` reads a file. Left ambient, a lease another suite leaked - or a default
    path this runner cannot create, which fails closed for a bounded error grace - decides
    whether a warm starts at all: awaiting the task cannot settle a question the environment
    answers, and a lease that outlives the case keeps the chain waiting past its bounded drain.
    """
    tmp = tempfile.TemporaryDirectory(prefix="prewarm-ledger-")
    test.addCleanup(tmp.cleanup)
    env = patch.dict(os.environ, {
        "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(Path(tmp.name) / "playbacks.json"),
        "TELEGRAM_PLAYBACK_GRACE_SECONDS": "0",
        "PLAYBACK_PRIORITY_ENABLED": "true",
        "PLAYBACK_PRIORITY_POLL_SECONDS": "0.02",
    }, clear=False)
    env.start()
    test.addCleanup(env.stop)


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
        _own_the_playback_ledger(self)
        reset_prewarm_state()
        guard = patch("resolver.playback_prewarm._assert_raw_id_read_allowed")
        self.access_guard = guard.start()
        self.addCleanup(guard.stop)

    async def test_sequential_mode_reads_a_probe_and_no_tail(self):
        """With the parallel manager disabled a 4 KiB probe warms the chain at minimal traffic."""
        with patch.dict(os.environ, {"TELEGRAM_PARALLEL_STREAM_ENABLED": "false"}):
            prov = FakeRangeProvider(b"x" * 65536)
            result = await prewarm_stream_chain(prov, "-100:5:6")
        self.assertEqual(prov.calls, [(0, PREWARM_PROBE_BYTES)])
        self.assertNotIn("file_size", result)
        self.assertNotIn("tail_bytes", result)
        self.assertEqual(result["head_bytes"], PREWARM_PROBE_BYTES)
        self.assertEqual(self.access_guard.call_count, 1)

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
        # One recheck before the head and another before direct file_size I/O.
        self.assertEqual(self.access_guard.call_count, 2)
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
        self.assertEqual(self.access_guard.call_count, 3)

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
    def setUp(self):
        _own_the_playback_ledger(self)
        guard = patch("resolver.playback_prewarm._assert_raw_id_read_allowed")
        self.access_guard = guard.start()
        self.addCleanup(guard.stop)

    async def test_withdrawn_source_is_rechecked_before_any_provider_io(self):
        prov = FakeRangeProvider(b"data")
        self.access_guard.side_effect = TelegramAccessDeferred(
            "withdrawn", "channel_restricted",
        )

        with self.assertRaises(TelegramAccessDeferred):
            await _read_range(
                prov, "-100:5:6", 0, 4, source_id="telegram:-100:5:6",
            )

        self.access_guard.assert_called_once_with(
            "-100:5:6", "telegram:-100:5:6", None,
        )
        self.assertEqual(prov.calls, [])

    async def test_read_passes_the_scoped_connection_factory_to_the_recheck(self):
        prov = FakeRangeProvider(b"data")
        factory = MagicMock()

        await _read_range(
            prov, "-100:5:6", 0, 4, connection_factory=factory,
        )

        self.access_guard.assert_called_once_with("-100:5:6", None, factory)
        self.assertEqual(prov.calls, [(0, 4)])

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
        _own_the_playback_ledger(self)
        reset_prewarm_state()
        guard = patch("resolver.playback_prewarm._assert_raw_id_read_allowed")
        self.access_guard = guard.start()
        self.addCleanup(guard.stop)

    async def test_a_warmer_waits_for_the_viewer_before_it_touches_the_wire(self):
        """The dedup states only mean something while playback outranks the warmer."""
        release = asyncio.Event()
        calls: list[tuple[int, int | None]] = []

        class Slow:
            async def download_range(self, ref: str, offset: int, length: int | None):
                calls.append((offset, length))

                async def _gen():
                    await release.wait()
                    yield b"x"

                return _gen()

        handle = activity.begin_playback()
        try:
            with patch("resolver.providers.get_provider", return_value=Slow()):
                self.assertEqual(start_prewarm("-100:7:7"), "started")
                await asyncio.sleep(0.2)
                self.assertEqual(start_prewarm("-100:7:7"), "inflight")
                self.assertEqual(calls, [], "a viewer is watching: nothing was fetched")
                release.set()
        finally:
            activity.end_playback(handle)

        await drain_prewarms()
        self.assertFalse(_prewarm_tasks, "the warm ended without recording its state")
        self.assertEqual(calls, [(0, ANY)])
        self.assertEqual(start_prewarm("-100:7:7"), "recent")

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
            await drain_prewarms()
            self.assertEqual(start_prewarm("-100:5:6"), "recent")

    async def test_failure_is_recorded_not_retried(self):
        """A failing prewarm is not retried on every focus event."""

        class Broken:
            async def download_range(self, ref: str, offset: int, length: int | None):
                raise RuntimeError("channel is down")
                yield b""  # pragma: no cover - makes this an async generator

        with patch("resolver.providers.get_provider", return_value=Broken()):
            self.assertEqual(start_prewarm("-100:9:9"), "started")
            await drain_prewarms()
        self.assertEqual(start_prewarm("-100:9:9"), "recent")


class TestPrewarmAccessFilter(unittest.TestCase):
    def test_withdrawn_and_inactive_sources_are_skipped_before_planning(self):
        from resolver.playback_prewarm import filter_background_candidates

        conn = MagicMock()

        def execute(sql, params):
            if "FROM telegram_channel_access" in sql:
                aliases = set(params[0])
                rows = []
                if aliases.intersection({"@one", "one"}):
                    rows = [("withdrawn", "channel_restricted", None, None, None)]
                return SimpleNamespace(
                    fetchall=lambda: rows,
                    fetchone=lambda: rows[0] if rows else None,
                )
            if "FROM video_sources" in sql:
                source_id = params[0]
                active = 0 if source_id.startswith("telegram:@two:") else 1
                return SimpleNamespace(fetchone=lambda: (active,))
            raise AssertionError(f"Unexpected SQL: {sql}")

        conn.execute.side_effect = execute
        candidates = [
            "telegram:@one:1:a",
            "telegram:@two:2:b",
            "telegram:@three:3:c",
            "web:thing",
        ]
        with patch("resolver.playback_prewarm._access_db_connection", return_value=conn):
            allowed = filter_background_candidates(candidates)

        self.assertEqual(allowed, ["telegram:@three:3:c", "web:thing"])
        conn.close.assert_called_once_with()

    def test_access_database_error_fails_closed(self):
        from resolver.playback_prewarm import filter_background_candidates

        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("database unavailable")
        with patch("resolver.playback_prewarm._access_db_connection", return_value=conn):
            with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                filter_background_candidates(["telegram:@one:1:a"])
        conn.close.assert_called_once_with()

    def test_queued_recheck_uses_the_supplied_connection_factory(self):
        from resolver.playback_prewarm import _assert_raw_id_read_allowed

        conn = MagicMock()
        access = ("accessible", "", None, None, None)

        def execute(sql, _params):
            if "FROM telegram_channel_access" in sql:
                return SimpleNamespace(fetchall=lambda: [access], fetchone=lambda: access)
            if "FROM video_sources" in sql:
                return SimpleNamespace(fetchone=lambda: (1,))
            raise AssertionError(f"Unexpected SQL: {sql}")

        conn.execute.side_effect = execute
        factory = MagicMock(return_value=conn)
        with patch("resolver.playback_prewarm._access_db_connection") as canonical:
            _assert_raw_id_read_allowed(
                "-100:5:6", "telegram:-100:5:6", factory,
            )

        factory.assert_called_once_with()
        canonical.assert_not_called()
        conn.close.assert_called_once_with()


class TestPrewarmEndpoint(unittest.TestCase):
    def setUp(self):
        reset_prewarm_state()
        _own_the_playback_ledger(self)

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
            patch(
                "resolver.playback_prewarm.filter_background_candidates",
                side_effect=lambda candidates, *, connection_factory=None: candidates,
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
        started.assert_called_once_with(
            "cand_prewarm_1", "telegram:cand_prewarm_1",
            source_id="telegram:cand_prewarm_1", connection_factory=ANY,
        )

    def test_prewarm_defers_before_resolve_when_no_source_is_available(self):
        client = TestClient(desktop_test_app)
        with patch(
            "resolver.desktop_api._load_stream_candidates_response",
            return_value=(
                "telegram:cand_prewarm_1", ["telegram:cand_prewarm_1"], False,
            ),
        ), patch(
            "resolver.playback_prewarm.filter_background_candidates", return_value=[],
        ), patch(
            "resolver.playback_prewarm.start_prewarm"
        ) as started, patch(
            "resolver.desktop_api._pre_play_telegram_stream"
        ) as preplay, patch(
            "resolver.desktop_api.record_usage_event"
        ):
            res = client.post(
                "/api/v1/playback/prewarm/telegram:cand_prewarm_1",
                headers={"Authorization": "Bearer ah_tok_prewarm"},
            )

        self.assertEqual(res.status_code, 425)
        self.assertEqual(res.headers.get("x-adult-hub-deferred"), "source_unavailable")
        self.assertEqual(res.json()["status"], "deferred")
        preplay.assert_not_called()
        started.assert_not_called()

    def test_prewarm_access_database_error_blocks_resolve_and_scheduling(self):
        client = TestClient(desktop_test_app)
        with patch(
            "resolver.desktop_api._load_stream_candidates_response",
            return_value=(
                "telegram:cand_prewarm_1", ["telegram:cand_prewarm_1"], False,
            ),
        ), patch(
            "resolver.playback_prewarm.filter_background_candidates",
            side_effect=RuntimeError("database unavailable"),
        ), patch(
            "resolver.playback_prewarm.start_prewarm"
        ) as started, patch(
            "resolver.desktop_api._pre_play_telegram_stream"
        ) as preplay:
            res = client.post(
                "/api/v1/playback/prewarm/telegram:cand_prewarm_1",
                headers={"Authorization": "Bearer ah_tok_prewarm"},
            )

        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json(), {"error": "Playback catalog unavailable"})
        preplay.assert_not_called()
        started.assert_not_called()

    def test_prewarm_uses_the_isolated_apps_db_without_canonical_fallback(self):
        db_url = "postgresql://isolated.invalid/prewarm_test"
        client = TestClient(create_desktop_integration_app(db_url=db_url))
        conn = MagicMock()
        row = ("withdrawn", "channel_restricted", None, None, None)
        conn.execute.return_value = SimpleNamespace(
            fetchall=lambda: [row], fetchone=lambda: row,
        )

        with patch(
            "resolver.desktop_api._load_stream_candidates_response",
            return_value=(
                "telegram:cand_prewarm_1", ["telegram:cand_prewarm_1"], False,
            ),
        ), patch(
            "resolver.desktop_api.db.connect", return_value=conn,
        ) as connect, patch(
            "resolver.playback_prewarm._access_db_connection"
        ) as canonical, patch(
            "resolver.playback_prewarm.start_prewarm"
        ) as started, patch(
            "resolver.desktop_api.record_usage_event"
        ):
            res = client.post(
                "/api/v1/playback/prewarm/telegram:cand_prewarm_1",
                headers={"Authorization": "Bearer ah_tok_prewarm"},
            )

        self.assertEqual(res.status_code, 425)
        connect.assert_called_once_with(db_url)
        canonical.assert_not_called()
        started.assert_not_called()
        conn.close.assert_called_once_with()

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
