"""SHIP832-SESSION: one client session must tie its seek and its cancelled window together.

The server-side half of the ``playback_session_id`` contract.  A viewer seeks, the
resolver retires the window it left behind, and the Admin panel has to show both the
new fetch and the abandoned one as the *same* session the client reported in its
quality row.  That only works if every usage row of the request carries the client's
identifier -- including the responses that never reach the byte-moving part of the
proxy (a HEAD probe, a buffered pre-play error, a non-Telegram source).

Everything here is synthetic: RFC 5737 addresses, fictional identifiers, gated fake
fetches.  No Telegram, no network, no media file, no production database.
"""

from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from starlette.requests import Request as starlette_Request

try:
    from tests import pg_helper
except ImportError:  # pragma: no cover - direct unittest discover -s tests
    import pg_helper

if pg_helper.TEST_URL:
    os.environ["DATABASE_URL"] = pg_helper.TEST_URL

from common import adaptive_throttle, db
from common import transfer_priority
from resolver import usage_stats
from resolver.playback_advice_scope import advice_session
from resolver.telegram_stream import ParallelTelegramStreamManager

BLOCK = 1024
TOTAL_BLOCKS = 120
TOTAL = BLOCK * TOTAL_BLOCKS
KEY = "tg:chan:1:doc:122880"
FICTIONAL_SID = "7f3a9c1e-2b48-4d0a-9e61-00000ship832"
FICTIONAL_VIDEO = "telegram:-1002003004005:7777:fictional-only"
FICTIONAL_IP = "203.0.113.77"  # RFC 5737 documentation range


def _request(*, sid=FICTIONAL_SID, headers=None, bound_state=False):
    """A request shaped like the one the resolver handlers record usage for.

    ``bound_state`` reproduces the request the proxy already annotated, so the
    tests can tell "the proxy bound it" apart from "nobody bound it at all".
    """
    head = {} if headers is None else dict(headers)
    if sid is not None and headers is None:
        head["x-playback-session-id"] = sid
    state = SimpleNamespace()
    if bound_state:
        state.playback_session_id = sid
    return SimpleNamespace(
        method="GET", headers=head, client=SimpleNamespace(host=FICTIONAL_IP),
        state=state, usage_start=None,
    )


def _response(*, body_iterator=None, body=None, status=206):
    return SimpleNamespace(status_code=status, body_iterator=body_iterator, body=body)


def _rows():
    """Collect the keyword arguments of every event row the code under test writes."""
    collected = []

    def _capture(kind, video_id, status, **kwargs):
        collected.append(dict(kwargs, kind=kind, video_id=video_id, status=status))

    return collected, _capture


async def _chunks(count: int, size: int = BLOCK):
    for i in range(count):
        yield bytes([(i * 7 + j) % 251 for j in range(size)])


class _QuietGovernor:
    def snapshot(self):
        return {"level": 0, "cpu_utilization": 0.1, "memory_utilization": 0.2}


class RowAttributionTests(unittest.TestCase):
    """Every usage row of a request speaks for the session that issued it."""

    def setUp(self):
        self.rows, self.capture = _rows()
        patches = [
            patch.object(usage_stats, "record_usage_event", self.capture),
            patch.object(adaptive_throttle, "get_default_governor", _QuietGovernor),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _record(self, request, response, **kwargs):
        usage_stats.record_stream_usage(
            request, response, kind=usage_stats.KIND_PLAYBACK,
            video_id=FICTIONAL_VIDEO, **kwargs)

    def test_head_probe_row_carries_the_session(self):
        """A HEAD range probe is booked as playback, so it has to be traceable too."""
        self._record(_request(), _response(body=b"", status=206))
        self.assertEqual(1, len(self.rows))
        self.assertEqual(FICTIONAL_SID, self.rows[0].get("playback_session_id"))

    def test_pre_play_error_row_carries_the_session(self):
        """A buffered error answer still belongs to the session that asked for it."""
        self._record(_request(), _response(body=b'{"error":"no source"}', status=425),
                     status=425, detail="source_unavailable")
        self.assertEqual(FICTIONAL_SID, self.rows[0].get("playback_session_id"))

    def test_served_window_row_carries_the_session(self):
        """The streamed window is booked with the session, wherever it came from."""
        response = _response(body_iterator=_chunks(3))
        self._record(_request(), response)

        async def drain():
            return [len(chunk) async for chunk in response.body_iterator]

        self.assertEqual([BLOCK, BLOCK, BLOCK], asyncio.run(drain()))
        self.assertEqual(FICTIONAL_SID, self.rows[0].get("playback_session_id"))

    def test_a_proxy_bound_request_is_not_rebound_to_a_second_value(self):
        """One request, one session: the proxy's annotation stays authoritative."""
        request = _request(bound_state=True)
        self._record(request, _response(body=b"", status=206))
        self.assertEqual(FICTIONAL_SID, self.rows[0].get("playback_session_id"))
        self._record(request, _response(body=b"", status=206))
        self.assertEqual(
            self.rows[0]["playback_session_id"], self.rows[1]["playback_session_id"])

    def test_a_client_without_a_session_stays_null_not_zero(self):
        """No identifier must not be invented: NULL is "not reported", not "no session"."""
        self._record(_request(sid=None, headers={}), _response(body=b"", status=206))
        self.assertNotIn("playback_session_id", self.rows[0])
        self.assertIsNone(self.rows[0].get("playback_session_id"))

    def test_a_request_that_cannot_answer_for_headers_still_books_its_row(self):
        """Binding must never be the reason a usage row is lost."""
        request = starlette_Request({"type": "http", "method": "GET"})
        self._record(request, _response(body=b"", status=206))
        self.assertEqual(1, len(self.rows))
        self.assertIsNone(self.rows[0].get("playback_session_id"))

    def test_hostile_identifier_is_dropped(self):
        """The column is text: a header that is not an opaque id never reaches the row."""
        for hostile in ("nope\nINSERT INTO x", "a" * 65, "short", "with dots.and.more",
                        "spaced out value"):
            with self.subTest(hostile=hostile):
                self.rows.clear()
                self._record(_request(sid=None, headers={"x-playback-session-id": hostile}),
                             _response(body=b"", status=206))
                self.assertIsNone(self.rows[0].get("playback_session_id"))


class SingleSourceGuardTests(unittest.TestCase):
    """One accepted session shape, owned by the module the advice route already uses."""

    SHAPE = "A-Za-z0-9_-]{8,64}"
    RESOLVER = pathlib.Path(usage_stats.__file__).parent

    def test_exactly_one_module_compiles_the_session_shape(self):
        owners = sorted(p.name for p in self.RESOLVER.glob("*.py")
                        if self.SHAPE in p.read_text(encoding="utf-8"))
        self.assertEqual(["playback_advice_scope.py"], owners,
                         "a second definition of a playback session started to drift")

    def test_the_row_writer_accepts_what_the_advice_route_accepts(self):
        for value in (FICTIONAL_SID, "a" * 64, "short", "nope\nINSERT INTO x", "spaced out",
                      "dots.not.allowed", "a" * 65, ""):
            with self.subTest(value=value):
                headers = {"x-playback-session-id": value}
                request = _request(sid=None, headers=headers)
                self.assertEqual(
                    advice_session(headers),
                    usage_stats.bind_playback_session_id(request),
                    "the usage row and the advice route disagree about one session")


class LogPrivacyTests(unittest.TestCase):
    """Correlation must not turn the identifier into something printable."""

    def _capture_logs(self, logger_name):
        records = []

        class _Collect(logging.Handler):
            def emit(self, record):
                records.append(record)

        logger = logging.getLogger(logger_name)
        handler = _Collect(level=logging.DEBUG)
        previous, propagate = logger.level, logger.propagate
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        self.addCleanup(lambda: (logger.removeHandler(handler),
                                 setattr(logger, "level", previous),
                                 setattr(logger, "propagate", propagate)))
        return records

    def test_the_identifier_never_enters_a_log_record_or_the_detail_column(self):
        rows, capture = _rows()
        with patch.object(usage_stats, "record_usage_event", capture), \
                patch.object(adaptive_throttle, "get_default_governor", _QuietGovernor), \
                patch.object(transfer_priority, "priority_enabled", lambda: True):
            records = self._capture_logs("resolver.usage")
            usage_stats.record_stream_usage(
                _request(), _response(body_iterator=_chunks(2)),
                kind=usage_stats.KIND_PLAYBACK, video_id=FICTIONAL_VIDEO,
                detail="rendition_720p")
            for row in rows:
                if row.get("playback_session_id"):
                    # A row is data, not a log line: it must go to the column only.
                    self.assertNotIn(FICTIONAL_SID, str(row.get("detail") or ""))
            self.assertEqual([], [r for r in records if FICTIONAL_SID in r.getMessage()])

    def test_a_failing_insert_does_not_leak_the_identifier(self):
        rows, capture = _rows()

        def _boom(kind, video_id, status, **kwargs):
            capture(kind, video_id, status, **kwargs)
            raise RuntimeError("insert refused")

        records = self._capture_logs("resolver.usage")
        with patch.object(usage_stats, "record_usage_event", side_effect=_boom), \
                patch.object(adaptive_throttle, "get_default_governor", _QuietGovernor):
            try:
                usage_stats.record_stream_usage(
                    _request(), _response(body=b"", status=206),
                    kind=usage_stats.KIND_PLAYBACK, video_id=FICTIONAL_VIDEO)
            except RuntimeError:
                pass
        self.assertEqual([], [r for r in records if FICTIONAL_SID in r.getMessage()])
        self.assertTrue(rows, "the row was still handed to the insert path")


class SeekCancellationCorrelationTests(unittest.IsolatedAsyncioTestCase):
    """The seek and the window it cancelled are one session, end to end."""

    async def asyncSetUp(self):
        self.mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=6, block_size=BLOCK,
            read_ahead_bytes=4 * BLOCK, max_cache_bytes=64 * 1024 * 1024,
            cache_ttl_seconds=300.0, download_timeout_seconds=30.0, timeout_retries=0,
        )
        self.fetch = _GatedFetch()
        self.rows, self.capture = _rows()
        patcher = patch.object(usage_stats, "record_usage_event", self.capture)
        patcher.start()
        self.addCleanup(patcher.stop)
        governor = patch.object(adaptive_throttle, "get_default_governor", _QuietGovernor)
        governor.start()
        self.addCleanup(governor.stop)

    async def asyncTearDown(self):
        await self.mgr.close()

    async def _open(self, offset, length, sid, pull):
        """Open one served window and read `pull` blocks, leaving the reader alive."""
        with transfer_priority.playback_session_id_context(sid):
            carried = transfer_priority.current_playback_session_id()
        gen = self.mgr.stream(KEY, offset, length, TOTAL, self.fetch, job_key="acc1",
                              account_id="acc1", playback_session_id=carried)
        response = _response(body_iterator=_relay(gen))
        usage_stats.record_stream_usage(
            _request(bound_state=True, sid=sid), response,
            kind=usage_stats.KIND_PLAYBACK, video_id=FICTIONAL_VIDEO)
        served = []
        for _ in range(pull):
            served.append(await anext(response.body_iterator))
        await _settle()
        return gen, response, served

    async def _settle_reader(self, gen, response):
        """The reader goes away: the row of that window is booked at that moment."""
        await response.body_iterator.aclose()
        await gen.aclose()
        await _settle()

    async def test_seek_and_its_cancelled_window_share_one_session_id(self):
        self.fetch = _GatedFetch(auto={0, 1, 2, 50, 51})
        gen_a, resp_a, served_a = await self._open(0, None, FICTIONAL_SID, 3)
        gen_b, resp_b, served_b = await self._open(BLOCK * 50, 2 * BLOCK, FICTIONAL_SID, 2)

        self.assertEqual(3, len(served_a), "the first window delivered nothing")
        self.assertEqual(2, len(served_b), "the seek window delivered nothing")
        self.assertGreater(self.mgr._cancelled_post_seek_jobs, 0,
                           "the seek cancelled no window: there is nothing to correlate")

        await self._settle_reader(gen_a, resp_a)
        await self._settle_reader(gen_b, resp_b)

        self.assertEqual(2, len(self.rows), f"expected one row per window, got {self.rows}")
        self.assertEqual([FICTIONAL_SID, FICTIONAL_SID],
                         [r.get("playback_session_id") for r in self.rows],
                         "a seek row lost the session it was issued for")
        for row in self.rows:
            self.assertGreater(row["bytes_sent"], 0, "a served window booked zero bytes")
            self.assertNotIn(FICTIONAL_SID, str(row.get("detail") or ""))

    async def test_a_second_tab_on_the_same_film_keeps_its_own_rows(self):
        """Two sessions must not be merged, and neither may cancel the other's window."""
        other = "7f3a9c1e-2b48-4d0a-9e61-00000other2"
        self.fetch = _GatedFetch(auto={0, 1, 60, 61})
        gen_a, resp_a, _ = await self._open(0, 2 * BLOCK, FICTIONAL_SID, 2)
        gen_b, resp_b, _ = await self._open(BLOCK * 60, 2 * BLOCK, other, 2)
        await self._settle_reader(gen_a, resp_a)
        await self._settle_reader(gen_b, resp_b)

        self.assertEqual([FICTIONAL_SID, other],
                         [r.get("playback_session_id") for r in self.rows])
        self.assertEqual(0, self.mgr._cancelled_post_seek_jobs,
                         "another session's window was retired as if it were the same viewer")


async def _settle(seconds: float = 0.02, rounds: int = 3) -> None:
    for _ in range(rounds):
        await asyncio.sleep(seconds)


class _GatedFetch:
    """Provider stand-in whose blocks are released by the test, never by a timer."""

    def __init__(self, auto=()):
        self.auto = set(auto)
        self.requests = []
        self.gates = {}
        self.cancelled = []

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        self.requests.append(blk)
        gate = self.gates.setdefault(blk, asyncio.Event())
        if blk in self.auto:
            gate.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(blk)
            raise
        return bytes((blk * 31 + i) % 251 for i in range(length))


async def _relay(gen):
    async for chunk in gen:
        yield chunk


@unittest.skipUnless(pg_helper.TEST_URL, "TEST_DATABASE_URL is not configured")
class SessionCorrelationPgTests(pg_helper.PgTestCase):
    """Real PostgreSQL: the row is written, stored and read back as one session."""

    def setUp(self):
        # The shared base clears a catalog count cache, whose import chain needs
        # `telethon`. This test only writes and reads usage rows, so it takes the
        # same fresh-schema handle without that dependency.
        pg_helper.reset_db(self.db_url)
        self.conn = db.connect(self.db_url)
        self.addCleanup(self.conn.close)

    def test_write_then_read_correlates_a_seek_pair_by_session(self):
        conn = self.conn
        decoy_sid = "00000000-0000-4000-8000-00000decoy83"
        shared = {
            "client_ip": FICTIONAL_IP,
            "user_agent": "AdultHubFakeClient/1.0 fictional",
            "bytes_sent": BLOCK * 4,
            "detail": "rendition_720p",
            "device_id": "device-fake-1",
        }
        for offset in (0, 1):
            usage_stats._insert_event(
                usage_stats.KIND_PLAYBACK, FICTIONAL_VIDEO, 206,
                start_ms=120 + offset, playback_session_id=FICTIONAL_SID, **shared)
        # Same device, same film, same second: one row of a rival session and one row
        # of a client that reported nothing. Only the identifier separates them from
        # the seek pair -- a time/device window would happily merge all four.
        usage_stats._insert_event(usage_stats.KIND_PLAYBACK, FICTIONAL_VIDEO, 206,
                                  start_ms=121, playback_session_id=decoy_sid, **shared)
        usage_stats._insert_event(usage_stats.KIND_PLAYBACK, FICTIONAL_VIDEO, 206,
                                  start_ms=122, **shared)
        for sid, seeks in ((FICTIONAL_SID, 1), (decoy_sid, 0)):
            usage_stats.record_playback_quality_event(
                conn, session_id=sid, device_id="device-fake-1",
                client_ip=FICTIONAL_IP, user_agent="AdultHubFakeClient/1.0 fictional",
                started=True, first_frame_ms=900, rebuffer_count=1,
                rebuffer_duration_ms=400, seek_resume_count=seeks, seek_resume_avg_ms=700,
                seek_instant_count=0, dropped_frames=0, retry_count=0,
                video_id=FICTIONAL_VIDEO, client_platform="web",
                playback_duration_ms=60_000)

        stored = conn.execute(
            "SELECT count(*) FROM resolver_usage_events WHERE playback_session_id = %s",
            (FICTIONAL_SID,),
        ).fetchone()[0]
        self.assertEqual(2, int(stored), "the seek pair was not stored under one session")

        from resolver import playback_session_diagnostics as diag
        out = diag.read_playback_sessions(conn, limit=10, server_snapshot={"level": 0})
        sessions = {s["session_id"]: s for s in out["sessions"]}
        self.assertEqual(2, sessions[FICTIONAL_SID]["server_events_count"],
                         "the panel did not show the seek and its cancelled window as one session")
        self.assertEqual(2 * BLOCK * 4, sessions[FICTIONAL_SID]["server_bytes_sent"])
        self.assertEqual(1, sessions[decoy_sid]["server_events_count"],
                         "a rival session borrowed rows that were never its own")
        self.assertEqual(4, conn.execute(
            "SELECT count(*) FROM resolver_usage_events WHERE kind = 'playback'").fetchone()[0],
            "all four rows share device, film and second: the split above is the identifier's doing")


if __name__ == "__main__":
    unittest.main()
