"""TGMON2812: Telegram source-quality signals inside transfer_metrics.

Deterministic and offline: a scripted fake download iterator, a fake clock
injected into the download module and a recorded asyncio.sleep. No Telegram, no
network, no database. Covers time-to-first-data, silence inside an active read,
provider rate, the playback/probe/background split, and the rules that client
backpressure, cancellation and idleness are never reported as a fault.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

import resolver.providers.telegram_download as telegram_download
from resolver.providers.telegram_download import _download_sequential
from resolver.providers.telegram_retry import MAX_ATTEMPTS, retry_call, retry_stream
from resolver.transfer_metrics import get_transfer_metrics

CHUNK = 4096

RECORD_KEYS = {
    "reads",
    "state",
    "active_s",
    "first_data_reads",
    "first_data_ms_avg",
    "first_data_ms_max",
    "silence_episodes",
    "silence_s_max",
    "silence_aborted",
    "provider_bps",
    "provider_chunk_bps_min",
    "disconnects",
    "cancelled",
    "retries",
    "resumes",
    "retry_exhausted",
    "floodwait_s",
}


class FakeTime:
    """Stand-in for the ``time`` module: the clock only moves when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class ScriptedIterator:
    """Fake ``client.iter_download`` result.

    One ``__anext__`` advances the fake clock by that step's provider wait (the
    time a real getFile round trip would take) and returns one chunk.
    """

    def __init__(self, clock: FakeTime, waits: list, hang: bool = False) -> None:
        self.clock = clock
        self.waits = list(waits)
        self.hang = hang
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.hang:
            await asyncio.sleep(30)
            raise StopAsyncIteration
        if not self.waits:
            raise StopAsyncIteration
        self.clock.now += self.waits.pop(0)
        await asyncio.sleep(0)
        return b"x" * CHUNK

    def close(self) -> None:
        self.closed = True


class FakeClient:
    def __init__(self, iterator: ScriptedIterator) -> None:
        self._iterator = iterator

    def iter_download(self, media, offset=0, limit=None, request_size=524288):
        return self._iterator


class _ZeroFloodWait(Exception):
    """Retryable Telegram failure with a zero wait, so the test stays instant."""

    seconds = 0


class _FloodWait(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"flood wait {seconds}s")
        self.seconds = seconds


def _recording_sleep(sink: list):
    async def _sleep(delay, *args, **kwargs):
        sink.append(delay)

    return _sleep


def _source(metrics=None) -> dict:
    return (metrics or get_transfer_metrics()).snapshot()["source"]


class MetricsUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    def test_classes_split_playback_probe_and_scan_roles(self) -> None:
        bucket = self.metrics._provider_class
        self.assertEqual(bucket("playback"), "playback")
        self.assertEqual(bucket("probe"), "probe")
        for role in ("background", "phash", "thumbnail", "oshash"):
            self.assertEqual(bucket(role), "background")
        # Unknown roles stay with the viewer, matching _bucket's conservatism.
        self.assertEqual(bucket("unexpected"), "playback")

    def test_idle_process_reports_no_provider_read_not_a_zero_failure(self) -> None:
        src = _source(self.metrics)
        self.assertEqual(set(src), {"playback", "probe", "background"})
        for cls in src.values():
            self.assertEqual(cls["state"], "no_provider_read")
            self.assertEqual(cls["reads"], 0)
            self.assertIsNone(cls["provider_bps"])
            self.assertIsNone(cls["provider_chunk_bps_min"])
            self.assertIsNone(cls["first_data_ms_max"])
            self.assertEqual(cls["silence_episodes"], 0)
            self.assertEqual(cls["disconnects"], 0)

    def test_silence_needs_the_threshold_and_abort_always_counts(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_chunk("playback", 4.9, CHUNK, first=True)
        self.metrics.note_provider_chunk("playback", 5.0, CHUNK)
        self.metrics.note_provider_chunk("playback", 1.0, CHUNK)
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["silence_episodes"], 1)
        self.assertEqual(playback["silence_s_max"], 5.0)
        self.assertEqual(playback["silence_aborted"], 0)
        self.metrics.note_provider_silence("playback", 31.0, aborted=True)
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["silence_episodes"], 2)
        self.assertEqual(playback["silence_aborted"], 1)
        self.assertEqual(playback["silence_s_max"], 31.0)

    def test_only_bounded_event_names_are_accepted(self) -> None:
        self.metrics.note_provider_event("playback", "retry")
        self.metrics.note_provider_event("playback", "video_id_leak")
        self.metrics.note_provider_event("playback", "resume", 2.5)
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["retries"], 1)
        self.assertEqual(playback["resumes"], 1)
        self.assertEqual(playback["floodwait_s"], 2.5)
        self.assertEqual(playback["retry_exhausted"], 0)

    def test_source_is_a_window_and_resets_after_a_record(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_chunk("playback", 0.5, CHUNK, first=True)
        first = self.metrics.period_log_record()["source"]["playback"]
        self.assertEqual(first["reads"], 1)
        second = self.metrics.period_log_record()["source"]["playback"]
        self.assertEqual(second["reads"], 0)
        self.assertEqual(second["state"], "no_provider_read")
        # Source notes never move the byte counters (no duplicated totals): the
        # cumulative payload only grows through add_provider_payload.
        self.assertEqual(self.metrics.snapshot()["totals"]["provider_payload_bytes"], 0)

    def test_failed_emission_restores_the_window(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_silence("probe", 9.0, aborted=True)
        saved = self.metrics._source_checkpoint_locked()
        self.metrics.period_log_record()
        self.assertEqual(_source(self.metrics)["probe"]["silence_episodes"], 0)
        self.metrics._source_restore_locked(saved)
        probe = _source(self.metrics)["probe"]
        self.assertEqual(probe["silence_episodes"], 1)
        self.assertEqual(probe["silence_aborted"], 1)

    def test_record_shape_is_pinned_and_free_of_identifiers(self) -> None:
        self.metrics.note_provider_read_start("playback")
        self.metrics.note_provider_chunk("playback", 9.0, CHUNK, first=True)
        record = self.metrics.period_log_record()
        self.assertEqual(set(record["source"]["playback"]), RECORD_KEYS)
        self.assertEqual(set(record["source"]["background"]), RECORD_KEYS)
        flat = str(record["source"]).lower()
        for banned in ("video", "channel", "message", "user", "film", "ref=", "http"):
            self.assertNotIn(banned, flat)


class DownloadReadSamplingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()
        self.clock = FakeTime()

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    async def _play(self, waits, *, park=0.0, role="playback", length=None):
        iterator = ScriptedIterator(self.clock, waits)
        with patch.object(telegram_download, "time", self.clock), patch(
            "common.transfer_priority.current_transfer_role", lambda: role
        ), patch.object(
            telegram_download, "_get_download_timeout_seconds", lambda: 30.0
        ):
            agen = _download_sequential(
                FakeClient(iterator), None, 0, length if length is not None else CHUNK * len(waits)
            )
            seen = 0
            async for chunk in agen:
                seen += len(chunk)
                self.clock.now += park  # slow client: parked on yield
        return seen, iterator

    async def test_time_to_first_data_and_inflight_silence_are_separate(self) -> None:
        await self._play([0.3, 9.0, 0.1])
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["state"], "active")
        self.assertEqual(playback["reads"], 1)
        self.assertEqual(playback["first_data_reads"], 1)
        self.assertEqual(playback["first_data_ms_avg"], 300)
        self.assertEqual(playback["first_data_ms_max"], 300)
        # The cold-start 0.3 s is time-to-first-data, not a silence episode.
        self.assertEqual(playback["silence_episodes"], 1)
        self.assertEqual(playback["silence_s_max"], 9.0)
        self.assertEqual(playback["silence_aborted"], 0)
        self.assertAlmostEqual(playback["active_s"], 9.4, places=3)

    async def test_client_backpressure_is_not_provider_silence(self) -> None:
        # Provider is instant every step; the consumer parks 60 s between chunks.
        await self._play([0.001, 0.001, 0.001], park=60.0)
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["silence_episodes"], 0)
        self.assertEqual(playback["silence_s_max"], 0)
        # ~3 ms of provider time, never the ~120 s spent parked on yield.
        self.assertLess(playback["active_s"], 0.05)
        self.assertIsNotNone(playback["provider_bps"])

    async def test_rate_is_derived_from_observed_payload_and_provider_time(self) -> None:
        await self._play([0.1, 0.4])
        playback = _source(self.metrics)["playback"]
        # 4096 B over 0.4 s is the worst chunk, 8192 B over 0.5 s the window mean.
        self.assertEqual(playback["provider_chunk_bps_min"], 10240)
        self.assertEqual(playback["provider_bps"], 16384)

    async def test_silence_past_the_deadline_is_counted_as_aborted(self) -> None:
        iterator = ScriptedIterator(self.clock, [], hang=True)
        with patch.object(
            telegram_download, "_get_download_timeout_seconds", lambda: 0.05
        ):
            agen = _download_sequential(FakeClient(iterator), None, 0, CHUNK)
            with self.assertRaises(asyncio.TimeoutError):
                await agen.__anext__()
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["silence_aborted"], 1)
        self.assertEqual(playback["silence_episodes"], 1)
        # A stalled connection that timed out is not a counted link drop, and
        # the read still closed its iterator.
        self.assertEqual(playback["disconnects"], 0)
        self.assertTrue(iterator.closed)

    async def test_transport_failure_counts_one_disconnect_per_read(self) -> None:
        class _Boom(ScriptedIterator):
            async def __anext__(self):
                self.clock.now += 0.2
                raise ConnectionResetError("provider closed the connection")

        with patch.object(telegram_download, "time", self.clock):
            agen = _download_sequential(FakeClient(_Boom(self.clock, [])), None, 0, CHUNK)
            with self.assertRaises(ConnectionResetError):
                await agen.__anext__()
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["disconnects"], 1)
        self.assertEqual(playback["cancelled"], 0)
        self.assertEqual(playback["retries"], 0)

    async def test_cancellation_is_not_a_failure(self) -> None:
        iterator = ScriptedIterator(self.clock, [], hang=True)
        agen = _download_sequential(FakeClient(iterator), None, 0, CHUNK)
        task = asyncio.create_task(agen.__anext__())
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        playback = _source(self.metrics)["playback"]
        self.assertEqual(playback["cancelled"], 1)
        self.assertEqual(playback["disconnects"], 0)
        self.assertEqual(playback["retries"], 0)
        self.assertGreater(playback["active_s"], 0.0)

    async def test_scan_and_probe_never_pollute_playback(self) -> None:
        await self._play([0.1, 8.0], role="probe")
        await self._play([0.1, 0.2], role="phash")
        src = _source(self.metrics)
        self.assertEqual(src["probe"]["silence_episodes"], 1)
        self.assertEqual(src["background"]["silence_episodes"], 0)
        self.assertEqual(src["background"]["reads"], 1)
        self.assertEqual(src["playback"]["reads"], 0)
        self.assertEqual(src["playback"]["state"], "no_provider_read")


class RetryCycleEventTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()
        self.sleeps: list = []

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    def playback(self) -> dict:
        return _source(self.metrics)["playback"]

    async def test_recovered_retry_counts_retry_then_resume(self) -> None:
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _ZeroFloodWait()
            return b"ok"

        with patch.object(asyncio, "sleep", _recording_sleep(self.sleeps)):
            result = await retry_call(flaky)
        self.assertEqual(result, b"ok")
        self.assertEqual(self.playback()["retries"], 1)
        self.assertEqual(self.playback()["resumes"], 1)
        self.assertEqual(self.playback()["retry_exhausted"], 0)

    async def test_attempts_spent_counts_exhaustion(self) -> None:
        async def always_fails():
            raise _ZeroFloodWait()

        with patch.object(asyncio, "sleep", _recording_sleep(self.sleeps)):
            with self.assertRaises(_ZeroFloodWait):
                await retry_call(always_fails)
        playback = self.playback()
        self.assertEqual(playback["retries"], MAX_ATTEMPTS - 1)
        self.assertEqual(playback["retry_exhausted"], 1)
        self.assertEqual(playback["resumes"], 0)

    async def test_fatal_error_is_not_retry_exhaustion(self) -> None:
        class _Fatal(Exception):
            pass

        async def fatal():
            raise _Fatal("never retryable")

        with patch.object(asyncio, "sleep", _recording_sleep(self.sleeps)):
            with self.assertRaises(_Fatal):
                await retry_call(fatal)
        playback = self.playback()
        self.assertEqual(playback["retries"], 0)
        self.assertEqual(playback["resumes"], 0)
        self.assertEqual(playback["retry_exhausted"], 0)

    async def test_flood_wait_is_honoured_and_booked(self) -> None:
        calls = {"n": 0}

        async def throttled():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _FloodWait(2.0)
            return b"ok"

        with patch.object(asyncio, "sleep", _recording_sleep(self.sleeps)):
            await retry_call(throttled)
        self.assertEqual(self.sleeps, [2.0])  # never shortened or jittered
        self.assertEqual(self.playback()["floodwait_s"], 2.0)

    async def test_stream_retry_and_resume(self) -> None:
        runs = {"n": 0}

        def factory():
            async def gen():
                runs["n"] += 1
                if runs["n"] == 1:
                    raise _ZeroFloodWait()
                yield b"a"
                yield b"b"

            return gen()

        got = []
        with patch.object(asyncio, "sleep", _recording_sleep(self.sleeps)):
            async for chunk in retry_stream(factory):
                got.append(chunk)
        self.assertEqual(got, [b"a", b"b"])
        self.assertEqual(self.playback()["retries"], 1)
        self.assertEqual(self.playback()["resumes"], 1)

    async def test_loss_after_delivery_is_not_retry_exhaustion(self) -> None:
        def factory():
            async def gen():
                yield b"a"
                raise _ZeroFloodWait()

            return gen()

        with patch.object(asyncio, "sleep", _recording_sleep(self.sleeps)):
            with self.assertRaises(_ZeroFloodWait):
                async for _ in retry_stream(factory):
                    pass
        playback = self.playback()
        # Bytes already reached the client, so retrying was never an option.
        self.assertEqual(playback["retry_exhausted"], 0)
        self.assertEqual(playback["retries"], 0)


class BlockResumeSamplingTest(unittest.IsolatedAsyncioTestCase):
    """The stream manager's own resume budget, measured at the block level."""

    def setUp(self) -> None:
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()
        self.window = {}

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    async def _play(self, fetch, **kw):
        from resolver.telegram_stream import ParallelTelegramStreamManager

        mgr = ParallelTelegramStreamManager(
            workers=1,
            global_workers=1,
            block_size=CHUNK,
            read_ahead_bytes=0,
            max_cache_bytes=8 * CHUNK,
            cache_ttl_seconds=300.0,
            download_timeout_seconds=5.0,
            timeout_retries=0,
            **kw,
        )
        got = 0
        try:
            agen = mgr.stream(
                "k1", 0, CHUNK, CHUNK, fetch, job_key="a", account_id="a"
            )
            try:
                async for chunk in agen:
                    got += len(chunk)
            finally:
                await agen.aclose()
        finally:
            # Manager close flushes the window (its line carries these samples),
            # so the test reads them before it runs.
            self.window = _source(self.metrics)
            await mgr.close()
        return got

    async def test_block_that_recovered_counts_retry_and_resume(self) -> None:
        calls = {"n": 0}

        async def fetch(offset: int, length: int) -> bytes:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError("provider dropped the connection")
            return b"y" * length

        got = await self._play(fetch, error_retries=1)
        self.assertEqual(got, CHUNK)
        playback = self.window["playback"]
        self.assertEqual(playback["retries"], 1)
        self.assertEqual(playback["resumes"], 1)
        self.assertEqual(playback["retry_exhausted"], 0)
        # Close flushed exactly one window: a second record is empty again.
        self.assertEqual(
            self.metrics.period_log_record()["source"]["playback"]["reads"], 0
        )

    async def test_spent_resume_budget_counts_exhaustion(self) -> None:
        async def fetch(offset: int, length: int) -> bytes:
            raise ConnectionResetError("provider dropped the connection")

        with self.assertRaises(ConnectionResetError):
            await self._play(fetch, error_retries=0)
        playback = self.window["playback"]
        self.assertEqual(playback["retry_exhausted"], 1)
        self.assertEqual(playback["retries"], 0)
        self.assertEqual(playback["resumes"], 0)
        self.assertEqual(playback["disconnects"], 0)


if __name__ == "__main__":
    unittest.main()
