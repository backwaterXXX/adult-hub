"""TGQA2812: transfer-monitoring accuracy probes on the released 0.8.30 base.

Each probe drives the real download and stream-manager code paths and reads the
counters back, so it asserts what the periodic log and the Usage block report:
a provider that goes silent, a resumed block, a range served from cache, a
paused client, a movie change, and the Usage sums with the traffic toggle off
and on. Deterministic and offline: scripted fakes, no network, no database.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

import resolver.providers.telegram_download as telegram_download
from resolver.providers.telegram_download import _download_block
from resolver.source_quality import telegram_source_summary
from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics
from resolver.usage_stats import usage_summary

CHUNK = 4096


class FakeClient:
    def __init__(self, iterator) -> None:
        self._iterator = iterator

    def iter_download(self, media, offset=0, limit=None, request_size=524288):
        return self._iterator


class ScriptedIterator:
    """Yields scripted (wait, size) steps, then ends, or stops answering."""

    def __init__(self, steps, then: str = "end") -> None:
        self.steps = list(steps)
        self.then = then
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.steps:
            wait, size = self.steps.pop(0)
            if wait:
                await asyncio.sleep(wait)
            return b"x" * size
        if self.then == "hang":
            await asyncio.sleep(30)
            raise StopAsyncIteration
        raise StopAsyncIteration

    def close(self) -> None:
        self.closed = True


def _source() -> dict:
    return get_transfer_metrics().snapshot()["source"]


async def _drain(n: int = 20) -> None:
    """Let cancellation and done-callbacks run, without wall-clock waiting."""
    for _ in range(n):
        await asyncio.sleep(0)


def _manager(**kw) -> "ParallelTelegramStreamManager":
    kwargs = {
        "workers": 1, "global_workers": 1, "block_size": CHUNK, "read_ahead_bytes": 0,
        "max_cache_bytes": 8 * CHUNK, "cache_ttl_seconds": 300.0,
        "download_timeout_seconds": 0.2, "timeout_retries": 0, "error_retries": 0,
    } | kw
    return ParallelTelegramStreamManager(**kwargs)


class BaseProbe(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        get_transfer_metrics().reset()

    async def asyncTearDown(self) -> None:
        get_transfer_metrics().reset()


class ProviderStallProbe(BaseProbe):
    """A block fetch whose provider goes silent, on the parallel playback path.

    The manager waits on the whole block and the read times its own await against
    the same configured deadline, but the manager's clock starts first — so it is
    the manager that abandons the attempt. What the window must still say is
    "the provider stopped answering", because the alternative reading is "the
    viewer left", which is a different operational event entirely.
    """

    async def _play(self, iterator):
        client = FakeClient(iterator)

        async def fetch(offset: int, length: int) -> bytes:
            return await _download_block(client, None, offset, length)

        mgr = _manager()
        error = None
        try:
            agen = mgr.stream("k1", 0, CHUNK, CHUNK, fetch, job_key="a", account_id="a")
            try:
                async for _ in agen:
                    pass
            finally:
                await agen.aclose()
        except BaseException as exc:  # the probe inspects the outcome
            error = exc
        await _drain()
        window = _source()["playback"]
        await mgr.close()
        return error, window

    async def test_silent_provider_is_an_aborted_stall_not_a_departure(self) -> None:
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 0.2):
            error, window = await self._play(ScriptedIterator([], then="hang"))
        self.assertIsInstance(error, asyncio.TimeoutError)
        self.assertEqual(window["reads"], 1)
        self.assertEqual(window["silence_episodes"], 1)
        self.assertEqual(window["silence_aborted"], 1)
        self.assertEqual(window["cancelled"], 0)
        self.assertGreaterEqual(window["silence_s_max"], 0.19)

    async def test_a_stall_that_delivered_nothing_has_no_rate(self) -> None:
        # provider_bps of 0.0 would read as "measured: zero bytes per second",
        # while the truth is "no payload was ever observed to divide".
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 0.2):
            _, window = await self._play(ScriptedIterator([], then="hang"))
        self.assertIsNone(window["provider_bps"])
        self.assertIsNone(window["provider_chunk_bps_min"])
        self.assertIsNone(window["first_data_ms_avg"])

    async def test_reader_departure_still_counts_as_cancellation(self) -> None:
        # Same code path, opposite cause: nobody marked the attempt as stalled,
        # so the read must keep reporting the viewer leaving rather than a stall.
        iterator = ScriptedIterator([(0.01, CHUNK)], then="hang")
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 30.0):
            agen = telegram_download._download_sequential(
                FakeClient(iterator), None, offset=0, length=2 * CHUNK
            )
            chunk = await agen.__anext__()
            self.assertEqual(len(chunk), CHUNK)

            async def consume():
                async for _ in agen:
                    pass

            task = asyncio.create_task(consume())
            await _drain(5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            window = _source()["playback"]
        self.assertEqual(window["cancelled"], 1)
        self.assertEqual(window["silence_aborted"], 0)
        self.assertEqual(window["silence_episodes"], 0)
        self.assertEqual(window["disconnects"], 0)


class EmptyReadProbe(BaseProbe):
    """A provider read that opens and lands on EOF without delivering a byte."""

    async def test_unmeasured_class_is_not_reported_as_sampled(self) -> None:
        client = FakeClient(ScriptedIterator([], then="end"))
        got = b""
        async for chunk in telegram_download._download_sequential(
            client, None, offset=0, length=CHUNK
        ):
            got += chunk
        self.assertEqual(got, b"")
        record = _source()["playback"]
        self.assertEqual(record["reads"], 1)
        self.assertEqual(record["state"], "active")

        view = telegram_source_summary()["classes"]["playback"]["window"]
        self.assertFalse(view["sampled"], "a read that never produced a byte is not evidence")
        for key in ("provider_bps", "provider_chunk_bps_min", "first_data_ms_avg"):
            self.assertIsNone(view[key])
            self.assertIn(key, view["unmeasured"])

    async def test_a_partial_class_names_only_the_fields_that_are_null(self) -> None:
        metrics = get_transfer_metrics()
        metrics.note_provider_read_start("playback")
        metrics.note_provider_chunk("playback", 1.0, CHUNK)  # not a first chunk
        view = telegram_source_summary()["classes"]["playback"]["window"]
        self.assertTrue(view["sampled"])
        self.assertEqual(view["unmeasured"], ["first_data_ms_avg"])


class ColdStartRateProbe(BaseProbe):
    """Time-to-first-data must not masquerade as the slowest sustained chunk."""

    async def test_handshake_does_not_pin_the_minimum_chunk_rate(self) -> None:
        client = FakeClient(ScriptedIterator([(2.0, CHUNK), (0.02, CHUNK), (0.02, CHUNK)]))
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 10.0):
            async for _ in telegram_download._download_sequential(
                client, None, offset=0, length=3 * CHUNK
            ):
                pass
        record = _source()["playback"]
        self.assertEqual(record["first_data_reads"], 1)
        self.assertGreater(record["first_data_ms_avg"], 1900)
        # Only the two steady chunks are throughput samples: ~200 kB/s, while the
        # 2 s handshake would have reported ~2 kB/s as the slowest chunk forever.
        self.assertGreater(record["provider_chunk_bps_min"], 10 * CHUNK)
        self.assertLess(record["provider_chunk_bps_min"], 100 * CHUNK)
        self.assertGreater(record["provider_chunk_bps_min"], record["provider_bps"])

    async def test_the_rollup_does_not_keep_a_cold_start_as_its_floor(self) -> None:
        metrics = get_transfer_metrics()
        client = FakeClient(ScriptedIterator([(2.0, CHUNK), (0.05, CHUNK)]))
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 10.0):
            async for _ in telegram_download._download_sequential(
                client, None, offset=0, length=2 * CHUNK
            ):
                pass
        metrics.period_log_record()
        client2 = FakeClient(ScriptedIterator([(0.01, CHUNK), (0.01, CHUNK)]))
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 10.0):
            async for _ in telegram_download._download_sequential(
                client2, None, offset=0, length=2 * CHUNK
            ):
                pass
        rolled = metrics.source_state()["since_start"]["playback"]
        # The floor is a flowing-chunk sample (>= 0.05 s pace), never the handshake.
        self.assertGreater(rolled["provider_chunk_bps_min"], 10 * CHUNK)
        self.assertLess(rolled["provider_chunk_bps_min"], 100 * CHUNK)


class CacheProbe(BaseProbe):
    """A block served from the stream cache must not fabricate provider samples."""

    async def test_cached_reread_adds_no_provider_samples(self) -> None:
        calls = {"n": 0}

        def client_factory():
            return FakeClient(ScriptedIterator([(0.01, CHUNK)]))


        async def fetch(offset: int, length: int) -> bytes:
            calls["n"] += 1
            return await _download_block(client_factory(), None, offset, length)

        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 5.0):
            mgr = _manager(workers=2, global_workers=2, download_timeout_seconds=5.0)
            try:
                async def play():
                    out = 0
                    agen = mgr.stream("k1", 0, CHUNK, CHUNK, fetch, job_key="a",
                                      account_id="a")
                    try:
                        async for chunk in agen:
                            out += len(chunk)
                    finally:
                        await agen.aclose()
                    return out

                first = await play()
                after_first = _source()["playback"]
                second = await play()
                after_second = _source()["playback"]
            finally:
                await mgr.close()

        self.assertEqual((first, second), (CHUNK, CHUNK))
        self.assertEqual(calls["n"], 1, "the second read has to come from the cache")
        self.assertEqual(after_first["reads"], 1)
        self.assertEqual(after_second["reads"], 1, "a cache hit is not a provider read")
        self.assertEqual(after_second["active_s"], after_first["active_s"])
        self.assertEqual(after_second["provider_bps"], after_first["provider_bps"])


class ResumeProbe(BaseProbe):
    """A resumed block: the second attempt is a second read, never a second sample."""

    async def test_resumed_block_counts_each_provider_attempt_once(self) -> None:
        calls = {"n": 0}

        async def fetch(offset: int, length: int) -> bytes:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError("provider dropped the connection")
            return b"y" * length

        metrics = get_transfer_metrics()
        mgr = _manager(workers=1, global_workers=1, download_timeout_seconds=5.0,
                       error_retries=1)
        try:
            agen = mgr.stream("k1", 0, CHUNK, CHUNK, fetch, job_key="a", account_id="a")
            got = 0
            async for chunk in agen:
                got += len(chunk)
            await agen.aclose()
            await _drain()
            record = metrics.period_log_record()["source"]["playback"]
            after = metrics.source_state()["since_start"]["playback"]
        finally:
            await mgr.close()

        self.assertEqual(got, CHUNK)
        self.assertEqual(record["retries"], 1)
        self.assertEqual(record["resumes"], 1)
        self.assertEqual(record["disconnects"], 0, "a dropped link inside the manager is not a read fault")
        self.assertEqual(record["retry_exhausted"], 0)
        # The window closed exactly once, so the rollup repeats the window, not its sum.
        self.assertEqual(after["retries"], record["retries"])
        self.assertEqual(after["resumes"], record["resumes"])
        self.assertEqual(record["reads"], 0, "the record consumed the window")

    async def test_two_windows_of_one_resumed_read_are_not_double_counted(self) -> None:
        metrics = get_transfer_metrics()
        metrics.note_provider_read_start("playback")
        metrics.note_provider_first_data("playback", 0.4)
        metrics.note_provider_chunk("playback", 0.4, CHUNK, first=True)
        first = metrics.period_log_record()["source"]["playback"]
        metrics.note_provider_read_start("playback")
        metrics.note_provider_first_data("playback", 0.2)
        metrics.note_provider_chunk("playback", 0.2, CHUNK, first=True)
        second = metrics.period_log_record()["source"]["playback"]
        rolled = metrics.source_state()["since_start"]["playback"]
        self.assertEqual(rolled["reads"], first["reads"] + second["reads"])
        self.assertEqual(rolled["first_data_reads"], 2)
        self.assertEqual(rolled["first_data_ms_avg"], 300)
        self.assertEqual(rolled["first_data_ms_max"], 400)


class PauseProbe(BaseProbe):
    """A client parked between chunks is backpressure, not provider silence."""

    async def test_consumer_pause_never_becomes_provider_silence(self) -> None:
        client = FakeClient(ScriptedIterator([(0.01, CHUNK)], then="end"))
        got = 0
        async for chunk in telegram_download._download_sequential(
            client, None, offset=0, length=2 * CHUNK
        ):
            got += len(chunk)
            time.sleep(0.25)  # the reader is paused; the provider is simply done
        record = _source()["playback"]
        self.assertEqual(got, CHUNK)
        self.assertEqual(record["silence_episodes"], 0)
        self.assertEqual(record["cancelled"], 0)
        self.assertLess(record["active_s"], 0.1)


class MovieChangeProbe(BaseProbe):
    """Leaving a movie mid-flight must not be booked as a provider stall."""

    async def test_abandoned_read_is_cancelled_once(self) -> None:
        iterator = ScriptedIterator([(0.01, CHUNK)], then="hang")
        with patch.object(telegram_download, "_get_download_timeout_seconds", lambda: 30.0):
            mgr = _manager(workers=2, global_workers=2, download_timeout_seconds=30.0,
                           read_ahead_bytes=0)
            try:
                agen = mgr.stream(
                    "k1", 0, CHUNK, 4 * CHUNK,
                    lambda offset, length: _download_block(FakeClient(iterator), None,
                                                           offset, length),
                    job_key="a", account_id="a",
                )
                seen = 0
                async for chunk in agen:
                    seen += len(chunk)
                    if seen >= CHUNK:
                        break
                await agen.aclose()
                await _drain(40)
                window = _source()["playback"]
            finally:
                await mgr.close()
        self.assertGreaterEqual(window["reads"], 1)
        self.assertEqual(window["disconnects"], 0)
        self.assertEqual(window["silence_aborted"], 0,
                         "a viewer leaving is not an aborted provider silence")
        self.assertEqual(window["retries"], 0)
        self.assertEqual(window["resumes"], 0)


class SystemTrafficSumsProbe(unittest.TestCase):
    """The telemetry block must not move a single Usage sum, in either traffic mode."""

    def setUp(self) -> None:
        get_transfer_metrics().reset()

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    def test_off_and_on_sums_stay_correct_with_the_block_present(self) -> None:
        conn_off = FixtureConn()
        conn_on = FixtureConn()
        off = usage_summary(conn_off, days=7, include_internal=False)
        on = usage_summary(conn_on, days=7, include_internal=True)

        # OFF: viewer kinds only. ON: viewer kinds plus the system bucket.
        self.assertEqual({r["kind"]: r["bytes"] for r in off["by_kind"]},
                         {"playback": 7000, "prewarm": 900})
        self.assertEqual({r["kind"]: r["bytes"] for r in on["by_kind"]},
                         {"playback": 7000, "prewarm": 900, "scan": 120000})
        for summary in (off, on):
            kinds = {r["kind"]: r for r in summary["by_kind"]}
            self.assertEqual(
                sum(r["bytes"] for r in kinds.values()),
                FixtureConn.expected_bytes(summary is on),
                "by_kind must be the exact partition, neither short nor doubled",
            )
            self.assertEqual(len(kinds), len(set(kinds)), "no kind may appear twice")

        # The block is orthogonal: same telemetry in both modes, no extra query.
        self.assertEqual(off["telegram_source"]["classes"].keys(),
                         on["telegram_source"]["classes"].keys())
        self.assertEqual(len(conn_off.statements), len(conn_on.statements))
        for sql in conn_off.statements:
            self.assertNotIn("telegram_source", sql)
        internal_filters_off = sum(
            1 for sql in conn_off.statements if "kind IN ('playback', 'prewarm')" in sql
        )
        internal_filters_on = sum(
            1 for sql in conn_on.statements if "kind IN ('playback', 'prewarm')" in sql
        )
        self.assertGreater(internal_filters_off, internal_filters_on)

    def test_the_block_adds_no_query_even_when_loaded(self) -> None:
        metrics = get_transfer_metrics()
        idle = FixtureConn()
        empty = usage_summary(idle, days=7)
        metrics.note_provider_read_start("playback")
        metrics.note_provider_chunk("playback", 1.0, CHUNK)
        busy = FixtureConn()
        loaded = usage_summary(busy, days=7)
        self.assertEqual(len(busy.statements), len(idle.statements))
        self.assertEqual(empty["telegram_source"]["sampled"], False)
        self.assertEqual(loaded["telegram_source"]["sampled"], True)
        self.assertEqual(json.dumps(idle.statements).count("telegram_source"), 0)


class FixtureConn:
    """Answers the released Usage queries from a fixed event set, honouring the filter.

    Only the columns the assertions read are populated; every other query gets an
    empty window, which is what the released panel does with a quiet database.
    """

    ROWS = (
        ("playback", 7, 7000),
        ("prewarm", 3, 900),
        ("scan", 41, 120000),
    )

    def __init__(self) -> None:
        self.statements: list[str] = []

    @staticmethod
    def expected_bytes(include_internal: bool) -> int:
        return sum(b for k, _r, b in FixtureConn.ROWS
                   if include_internal or k != "scan")

    def execute(self, sql, params=()):
        text = " ".join(str(sql).split())
        self.statements.append(text)
        return FixtureResult(text)


class FixtureResult:
    def __init__(self, text: str) -> None:
        self.text = text

    def _internal_filtered(self) -> bool:
        return "kind IN ('playback', 'prewarm')" in self.text

    def fetchall(self) -> list:
        if self.text.startswith("SELECT kind, SUM(requests)"):
            return [
                (kind, requests, sent)
                for kind, requests, sent in FixtureConn.ROWS
                if not self._internal_filtered() or kind != "scan"
            ]
        return []

    def fetchone(self):
        if self.text.startswith("SELECT COUNT(*), COUNT(*) FILTER (WHERE started)"):
            return (0, 0, None, None, 0, 0, 0, None, 0, 0, 0)
        return (None, None, 0)


class CostProbe(unittest.TestCase):
    """Sampling cost per chunk, per panel read, and the size of one record."""

    def setUp(self) -> None:
        get_transfer_metrics().reset()
        self.metrics = get_transfer_metrics()

    def tearDown(self) -> None:
        get_transfer_metrics().reset()

    def test_sampling_cost_stays_bounded(self) -> None:
        n = 20000
        start = time.perf_counter()
        for i in range(n):
            self.metrics.add_provider_payload(CHUNK, "playback")
            self.metrics.note_provider_chunk("playback", 0.01, CHUNK, first=(i == 0))
        per_chunk = (time.perf_counter() - start) / n

        self.metrics.note_provider_read_start("playback")
        start = time.perf_counter()
        for _ in range(n // 10):
            self.metrics.source_state()
        per_read = (time.perf_counter() - start) / (n // 10)

        record = self.metrics.period_log_record()
        line = len(json.dumps(record, separators=(",", ":"), sort_keys=True))
        # Rollup growth must stay flat: 500 closed windows, same read cost.
        for _ in range(500):
            self.metrics.note_provider_chunk("playback", 0.01, CHUNK)
            self.metrics.period_log_record()
        start = time.perf_counter()
        for _ in range(n // 10):
            self.metrics.source_state()
        per_read_late = (time.perf_counter() - start) / (n // 10)

        # A panel read must not cost more once history exists: the rollup is
        # fixed-shape, so 500 closed windows cannot slow the panel down.
        self.assertLess(per_read_late, per_read * 2)
        self.assertLess(per_chunk, 5e-6)
        self.assertLess(per_read_late, 500e-6)
        self.assertLess(line, 4096)


if __name__ == "__main__":
    unittest.main()
