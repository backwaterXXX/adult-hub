"""CANCEL-2912: a cancelled transfer has to stay attributable to the session that caused it.

The measurement base (``docs/local/zadania/2026-12-29/goal.eu8xeM23/base-result.md``) shows
``resolver_playback_quality_events.post_cancel_bytes`` empty for all 153 rows while the same
window carries 21 HTTP 499 responses with 0 bytes and a large overage.  Three different
things are conflated there and this suite keeps them apart:

* a session that cancelled and cost the provider nothing must stay NULL, never 0;
* provider bytes that were already on their way when the viewer left are real and the
  server already knows them -- they were only summed process-wide, so no row could name
  the session they belonged to;
* a playback row that answers 499/404/502 states HTTP truth (0 bytes delivered) but must
  still carry the session id the client reported.

Everything here is synthetic: RFC 5737 addresses, fictional identifiers, gated fake
fetches.  No Telegram, no network, no media file, no PostgreSQL.
"""

from __future__ import annotations

import asyncio
import inspect as inspect_module
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from starlette.requests import Request

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault("PLAYBACK_PRIORITY_ENABLED", "true")

import resolver.app as resolver_app
import resolver.desktop_api as desktop_api
import resolver.telegram_proxy as telegram_proxy
from common import transfer_priority
from resolver import usage_stats
from resolver.proxy_utils import _parse_range_request
from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response
import resolver.telegram_stream as telegram_stream
from resolver.transfer_metrics import get_transfer_metrics

#: Read defensively so this one file fails on the candidate as it stands and passes on the
#: patched one: without a patch there is no per-session ledger to bound at all.
LEDGER_SLOTS = getattr(telegram_stream, "_SESSION_CANCEL_BYTES_TRACKED", 0)
ParallelTelegramStreamManager = telegram_stream.ParallelTelegramStreamManager

BLOCK = 1024
TOTAL_BLOCKS = 64
TOTAL = BLOCK * TOTAL_BLOCKS
KEY = "tg:chan:1:doc:65536"
VIDEO = "telegram:-1002003004005:7777:fictional-only"
IP = "203.0.113.9"  # RFC 5737 documentation range
SID = "7f3a9c1e-2b48-4d0a-9e61-00000cancel9"
OTHER_SID = "7f3a9c1e-2b48-4d0a-9e61-11111cancel9"
#: The quality route takes the shipped UUID shape, which is narrower than the header
#: grammar: hex digits only.
QUALITY_SID = "7f3a9c1e-2b48-4d0a-9e61-0000a11ce291"


async def _settle(seconds: float = 0.02, rounds: int = 4) -> None:
    for _ in range(rounds):
        await asyncio.sleep(seconds)


class _GatedFetch:
    """Provider stand-in: some blocks answer at once, the rest hang until released.

    ``add_provider_payload`` is called before the gate, exactly like a real Telegram
    read, so a fetch that is cancelled while waiting has already cost transfer.  That
    cost is what ``post_cancel_bytes`` is supposed to describe.
    """

    def __init__(self, auto=()):
        self.auto = set(auto)
        self.requests: list[int] = []
        self.gates: dict[int, asyncio.Event] = {}
        self.cancelled: list[int] = []

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        self.requests.append(blk)
        gate = self.gates.setdefault(blk, asyncio.Event())
        if blk in self.auto:
            gate.set()
        get_transfer_metrics().add_provider_payload(length, "playback")
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(blk)
            raise
        return bytes((blk * 31 + i) % 251 for i in range(length))

    def release(self) -> None:
        for gate in self.gates.values():
            gate.set()


def _request(*, sid=SID, headers=None, state=None):
    head = {} if headers is None else dict(headers)
    if sid is not None and headers is None:
        head["x-playback-session-id"] = sid
    return SimpleNamespace(
        method="GET", headers=head, client=SimpleNamespace(host=IP),
        state=SimpleNamespace() if state is None else state,
    )


class _Ledger(unittest.IsolatedAsyncioTestCase):
    """The per-session side of the cancel ledger, driven at the manager boundary."""

    async def asyncSetUp(self) -> None:
        get_transfer_metrics().reset()
        self.mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=6, block_size=BLOCK,
            read_ahead_bytes=4 * BLOCK, max_cache_bytes=64 * 1024 * 1024,
            cache_ttl_seconds=300.0, download_timeout_seconds=30.0, timeout_retries=0,
        )
        self.addCleanup(self._close)

    async def _close(self) -> None:
        await self.mgr.close()

    def _stream(self, offset, length, sid, fetch, key=KEY):
        """One window, opened the way the provider opens it: through the context var."""
        with transfer_priority.playback_session_id_context(sid):
            carried = transfer_priority.current_playback_session_id()
        self.assertEqual(carried, sid, "the session no longer reaches the stream layer")
        return self.mgr.stream(
            key, offset, length, TOTAL, fetch, job_key="acc1", account_id="acc1",
            playback_session_id=carried, bitrate_bps=4_000_000)

    async def _pull(self, gen, count):
        served = []
        for _ in range(count):
            served.append(await asyncio.wait_for(gen.__anext__(), timeout=2.0))
        await _settle()
        return served

    async def test_a_teardown_books_the_in_flight_transfer_to_its_session(self):
        """Cancel during a transfer: the bytes are real and they have an owner."""
        fetch = _GatedFetch(auto={0})
        gen = self._stream(0, None, SID, fetch)
        served = await self._pull(gen, 1)
        self.assertEqual(len(served), 1)
        self.assertTrue(fetch.requests, "no provider read was opened")

        await gen.aclose()
        await _settle()

        self.assertTrue(fetch.cancelled, "nothing was interrupted: the case is untested")
        abandoned = self.mgr._abandoned_cancel_bytes
        self.assertGreater(abandoned, 0, "an interrupted provider read booked nothing")
        self.assertEqual(
            self.mgr.session_post_cancel_bytes(SID), abandoned,
            "the session number and the process number disagree about the same bytes")
        self.assertEqual(self.mgr._cancelled_post_seek_bytes, 0, "a teardown is not a seek")

    async def test_a_seek_books_the_retired_window_to_the_same_session(self):
        """A jump retires the window it left behind; that belongs to the jumper."""
        fetch = _GatedFetch(auto={0, 1, 2, 40, 41})
        first = self._stream(0, None, SID, fetch)
        await self._pull(first, 3)
        second = self._stream(40 * BLOCK, 2 * BLOCK, SID, fetch)
        await self._pull(second, 2)

        self.assertGreater(self.mgr._cancelled_post_seek_bytes, 0,
                           "the seek cancelled no transfer: there is nothing to book")
        self.assertEqual(self.mgr.session_post_cancel_bytes(SID),
                         self.mgr._cancelled_post_seek_bytes)
        await first.aclose()
        await second.aclose()
        await _settle()

    async def test_a_window_that_cost_nothing_has_no_number(self):
        """A clean end is not a measured zero: absence and 0 must stay distinguishable."""
        fetch = _GatedFetch(auto=set(range(TOTAL_BLOCKS)))
        gen = self._stream(0, 3 * BLOCK, SID, fetch)
        served = await self._pull(gen, 3)
        self.assertEqual([BLOCK, BLOCK, BLOCK], [len(chunk) for chunk in served])
        await gen.aclose()
        await _settle()

        self.assertIsNone(self.mgr.session_post_cancel_bytes(SID),
                          "a session that abandoned no transfer was given a number anyway")
        self.assertEqual(self.mgr._cancelled_post_seek_bytes, 0)
        self.assertEqual(self.mgr._abandoned_cancel_bytes, 0)

    async def test_a_read_that_reported_no_session_leaves_no_identifier_behind(self):
        """No client identifier means no per-session row, and no invented one either."""
        fetch = _GatedFetch(auto={0})
        gen = self._stream(0, None, None, fetch)
        await self._pull(gen, 1)
        await gen.aclose()
        await _settle()

        self.assertGreater(self.mgr._abandoned_cancel_bytes, 0,
                           "the interrupted read booked nothing at all")
        self.assertEqual(list(self.mgr._session_cancel_bytes), [],
                          "an unattributed abandonment was given a session id")
        self.assertIsNone(self.mgr.session_post_cancel_bytes(None))
        self.assertIsNone(self.mgr.session_post_cancel_bytes(""))

    async def test_a_shared_block_is_booked_once_across_two_sessions(self):
        """Two viewers, one fetch: the bytes were paid for by whoever opened the block."""
        fetch = _GatedFetch(auto={0})
        opener = self._stream(0, None, SID, fetch)
        await self._pull(opener, 1)
        joiner = self._stream(0, None, OTHER_SID, fetch)
        await self._pull(joiner, 1)
        in_flight = len([blk for blk in fetch.requests if blk not in fetch.auto])

        await opener.aclose()
        await joiner.aclose()
        await _settle()

        abandoned = self.mgr._abandoned_cancel_bytes
        self.assertGreater(abandoned, 0)
        booked = sum(each[1] for each in self.mgr._session_cancel_bytes.values()
                     if each is not telegram_stream._SESSION_CANCEL_AMBIGUOUS)
        self.assertEqual(booked, abandoned,
                         "a shared fetch was counted once per viewer")
        self.assertGreater(in_flight, 0)

    async def test_an_id_that_names_two_films_is_retired_rather_than_merged(self):
        """Collision or reuse: one client-chosen id, two films, no honest single number."""
        first = _GatedFetch(auto={0})
        opener = self._stream(0, None, SID, first)
        await self._pull(opener, 1)
        await opener.aclose()
        await _settle()
        own = self.mgr.session_post_cancel_bytes(SID)
        self.assertEqual(own, self.mgr._abandoned_cancel_bytes,
                         "the first film's session lost its own number")

        second = _GatedFetch(auto={0})
        other = self._stream(0, None, SID, second, key="tg:chan:2:doc:65536")
        await self._pull(other, 1)
        await other.aclose()
        await _settle()

        self.assertIsNone(self.mgr.session_post_cancel_bytes(SID),
                          "two films were billed to one session id as if they were one viewer")
        self.assertGreater(self.mgr._abandoned_cancel_bytes, own,
                           "the second transfer vanished instead of only losing its label")

    async def test_a_retired_id_stays_retired_for_later_bookings(self):
        """Retiring must not reopen: a third booking cannot resurrect a merged number."""
        opener = self._stream(0, None, SID, _GatedFetch(auto={0}))
        await self._pull(opener, 1)
        await opener.aclose()
        await _settle()
        other = self._stream(0, None, SID, _GatedFetch(auto={0}),
                             key="tg:chan:3:doc:65536")
        await self._pull(other, 1)
        await other.aclose()
        await _settle()
        retired = self.mgr.session_post_cancel_bytes(SID)
        self.assertIsNone(retired, "the collision was never retired in the first place")
        before = self.mgr._abandoned_cancel_bytes

        later = self._stream(0, None, SID, _GatedFetch(auto={0}))
        await self._pull(later, 1)
        await later.aclose()
        await _settle()

        self.assertIsNone(self.mgr.session_post_cancel_bytes(SID))
        self.assertGreater(self.mgr._abandoned_cancel_bytes, before,
                           "a retired id stopped booking the process counters too")

    async def test_the_ledger_holds_a_bounded_number_of_sessions(self):
        """Idle sessions drop out; a dropped one reports nothing rather than a stale sum."""
        fetch = _GatedFetch(auto={0})
        for index in range(LEDGER_SLOTS + 3):
            sid = f"7f3a9c1e-2b48-4d0a-9e61-{index:09d}can"
            gen = self._stream(0, BLOCK, sid, fetch)
            await gen.aclose()
            await _settle(seconds=0.0)
        await _settle()

        self.assertLessEqual(len(self.mgr._session_cancel_bytes), LEDGER_SLOTS)
        self.assertIsNone(
            self.mgr.session_post_cancel_bytes("7f3a9c1e-2b48-4d0a-9e61-000000000can"),
            "an evicted session was handed someone else's number or a fake zero")

    async def test_the_reader_never_invents_a_number_for_an_unknown_session(self):
        self.assertIsNone(self.mgr.session_post_cancel_bytes("7f3a9c1e-0000-4000-8000-00nothing"))


class _ProxyTruthfulness(unittest.IsolatedAsyncioTestCase):
    """The whole transport: a real ASGI disconnect in the middle of a served Range."""

    async def asyncSetUp(self) -> None:
        get_transfer_metrics().reset()
        self.rows: list[dict] = []

        def capture(kind, video_id, status, **kwargs):
            self.rows.append(dict(kwargs, kind=kind, video_id=video_id, status=status))

        patcher = patch.object(usage_stats, "record_usage_event", capture)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("begin_playback", "end_playback", "refresh_playback"):
            patcher = patch.object(getattr(telegram_proxy, "telegram_playback_activity"),
                                   name, return_value="handle" if name == "begin_playback" else None)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=6, block_size=BLOCK,
            read_ahead_bytes=4 * BLOCK, max_cache_bytes=64 * 1024 * 1024,
            cache_ttl_seconds=300.0, download_timeout_seconds=30.0, timeout_retries=0,
        )
        self.addCleanup(self.mgr.close)
        self.fetch = _GatedFetch(auto={0})
        self.downloads = 0

    async def _open(self, request):
        provider = self._provider()
        services = TelegramProxyServices(
            get_provider=lambda name: provider,
            parse_range_request=_parse_range_request,
            asyncio=asyncio, inspect=inspect_module, transfer_role="playback")
        return await proxy_telegram_response(request, "tg://testchan:1:doc", services=services)

    def _provider(self):
        mgr, fetch = self.mgr, self.fetch

        class _Provider:
            def is_channel_authorized(self, channel_ref):
                return True

            async def file_size(self, ref):
                return TOTAL

            async def download_range(self, ref, offset, length):
                self.calls.append((offset, length))
                from resolver.providers.telegram import TelegramProvider
                kwargs = TelegramProvider._build_parallel_stream_kwargs(
                    mgr, "acc_test",
                    transfer_priority.current_transfer_role() != "playback", 4_000_000)
                stream = mgr.stream(KEY, offset, length, TOTAL, fetch, **kwargs)
                try:
                    async for chunk in stream:
                        yield chunk
                finally:
                    await stream.aclose()

            calls: list = []

        return _Provider()

    async def test_an_abandoned_range_separates_http_bytes_from_provider_bytes(self):
        """0 HTTP bytes and a real provider cost are both true, and only one is stored."""
        receive = _FakeReceive()
        request = _request(headers={"x-playback-session-id": SID, "range": "bytes=0-"})
        request.receive = receive
        response = await self._open(request)
        self.assertEqual(206, response.status_code)
        usage_stats.record_stream_usage(
            request, response, kind=usage_stats.KIND_PLAYBACK, video_id=VIDEO)

        sent = []

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "asgi": {"spec_version": "2.1"}}
        streaming = asyncio.create_task(response(scope, receive, send))
        await _settle(seconds=0.01)
        receive.push({"type": "http.disconnect"})
        await asyncio.wait_for(streaming, timeout=5.0)
        await _settle()

        delivered = sum(len(m.get("body", b"")) for m in sent if m["type"] == "http.response.body")
        self.assertEqual(self.rows[0]["bytes_sent"], delivered,
                         "the usage row no longer describes what HTTP actually sent")
        self.assertEqual(SID, self.rows[0].get("playback_session_id"),
                         "the abandoned response lost the session it was issued for")
        self.assertGreater(self.mgr._abandoned_cancel_bytes, 0,
                           "the interrupted provider read booked nothing")
        self.assertEqual(self.mgr.session_post_cancel_bytes(SID),
                         self.mgr._abandoned_cancel_bytes,
                         "the abandoned transfer cannot be tied to the session that caused it")


    async def test_a_zero_byte_499_still_names_a_paid_transfer(self):
        """The base measurement's 21 rows: 0 delivered bytes was HTTP truth, not the cost.

        A viewer that leaves before the first byte gets a 499 with an empty body, so the
        usage row honestly says 0.  The provider reads that were already running were
        paid for, and until now the only place they existed was a process-wide total no
        row could point at.
        """
        self.fetch = _GatedFetch(auto=set())
        receive = _FakeReceive()
        request = _request(headers={"x-playback-session-id": SID, "range": "bytes=0-"})
        request.receive = receive
        proxy_task = asyncio.create_task(self._open(request))
        await _settle(seconds=0.01, rounds=10)
        receive.push({"type": "http.disconnect"})
        response = await asyncio.wait_for(proxy_task, timeout=5.0)
        self.assertEqual(499, response.status_code)

        usage_stats.record_stream_usage(
            request, response, kind=usage_stats.KIND_PLAYBACK, video_id=VIDEO)
        await _settle()

        self.assertEqual(1, len(self.rows))
        self.assertEqual(499, self.rows[0]["status"])
        self.assertEqual(0, self.rows[0]["bytes_sent"], "a 499 must keep reporting no HTTP bytes")
        self.assertEqual(SID, self.rows[0].get("playback_session_id"))
        self.assertGreater(self.mgr._abandoned_cancel_bytes, 0,
                           "no provider read was in flight: the case is untested")
        self.assertEqual(self.mgr.session_post_cancel_bytes(SID),
                         self.mgr._abandoned_cancel_bytes,
                         "the abandoned transfer cannot be tied to the session that caused it")


class _FakeReceive:
    def __init__(self):
        self._queue: asyncio.Queue = asyncio.Queue()

    async def __call__(self):
        return await self._queue.get()

    def push(self, message):
        self._queue.put_nowait(message)


class _QualityIngest(unittest.TestCase):
    """What the ingest route stores for ``post_cancel_bytes``."""

    def _payload(self, **overrides):
        payload = {
            "session_id": QUALITY_SID,
            "started": True,
            "metrics_version": 2,
            "rebuffer_count": 2,
            "rebuffer_duration_ms": 900,
            "seek_resume_count": 1,
            "seek_instant_count": 4,
            "dropped_frames": 0,
            "retry_count": 1,
        }
        payload.update(overrides)
        return payload

    def _drive(self, payload, *, measured):
        records: list[dict] = []
        conn = Mock()

        def reader(session_id):
            return measured(session_id) if callable(measured) else measured

        manager = SimpleNamespace(session_post_cancel_bytes=reader)

        async def run():
            with patch.object(desktop_api, "_parse_json_object",
                              new=AsyncMock(return_value=(payload, None))), \
                patch.object(desktop_api, "_db_connection", new=Mock(return_value=conn)), \
                patch.object(desktop_api, "_verify_client_session",
                             new=Mock(return_value={"device_id": "web-1", "session_id": "auth"})), \
                patch.object(desktop_api, "record_playback_quality_event",
                             new=Mock(side_effect=lambda *a, **kw: records.append(kw))), \
                patch.object(desktop_api, "client_from_request",
                             new=Mock(return_value=(IP, "fictional-agent"))), \
                patch("resolver.providers.telegram_download._global_stream_manager", manager):
                    return await desktop_api.post_playback_quality(
                        Mock(state=Mock(), headers={"authorization": "Bearer token"}))
        response = asyncio.run(run())
        self.assertEqual(200, response.status_code, json.loads(response.body))
        return records[0]

    def test_a_client_that_reports_the_number_is_never_overwritten(self):
        row = self._drive(self._payload(post_cancel_bytes=1234), measured=99_999)
        self.assertEqual(1234, row["post_cancel_bytes"])

    def test_a_client_that_reports_nothing_gets_the_servers_number(self):
        """No released player sends the field, so the server has to book its own measure."""
        row = self._drive(self._payload(), measured=4096)
        self.assertEqual(4096, row["post_cancel_bytes"])

    def test_a_session_the_server_measured_nothing_keeps_the_column_null(self):
        row = self._drive(self._payload(), measured=None)
        self.assertIsNone(row.get("post_cancel_bytes"),
                          "an unmeasured cancel was stored as a claim of zero")

    def test_a_number_beyond_one_sessions_transfer_is_not_stored(self):
        for absurd in (-5, 0, 10 ** 12, "4096", True):
            with self.subTest(absurd=absurd):
                row = self._drive(self._payload(), measured=absurd)
                self.assertIsNone(row.get("post_cancel_bytes"))

    def test_a_manager_that_cannot_answer_still_stores_the_report(self):
        exploding = Mock(side_effect=RuntimeError("boom"))
        row = self._drive(self._payload(), measured=exploding)
        self.assertIsNone(row.get("post_cancel_bytes"))
        self.assertEqual(2, row["rebuffer_count"])


class _ErrorRows(unittest.TestCase):
    """A playback error row has to name its session or it can never be correlated."""

    def _request(self, sid=SID):
        headers = [] if sid is None else [(b"x-playback-session-id", sid.encode())]
        return Request({
            "type": "http", "method": "GET", "path": "/play/telegram:primary/stream",
            "query_string": b"", "headers": headers, "client": (IP, 5000),
        })

    def _rows(self):
        rows: list[dict] = []

        def record(*args, **kwargs):
            rows.append(dict(kwargs, kind=args[0] if args else None,
                             status=args[2] if len(args) > 2 else None))

        return rows, record

    def _play_stream(self, request, *patches):
        rows, record = self._rows()
        guards = [
            patch.object(resolver_app.play_signing, "signature_required", lambda: False),
            patch.object(resolver_app, "record_usage_event", record),
            patch.object(resolver_app, "record_playback_attempt", lambda *a, **k: None),
        ]
        guards += patches
        for guard in guards:
            guard.start()
            self.addCleanup(guard.stop)
        with self.assertRaises(HTTPException):
            asyncio.run(resolver_app.play_stream(
                request, "telegram:primary", "proxy", None, None, "playback"))
        return rows

    def test_a_source_lookup_error_row_names_the_session(self):
        """A 404 written before a single byte moved is still this session's request."""
        rows = self._play_stream(
            self._request(),
            patch.object(resolver_app, "_get_stream_candidate_ids",
                         Mock(side_effect=HTTPException(status_code=404, detail="no video"))))
        self.assertEqual(1, len(rows))
        self.assertEqual(404, rows[0]["status"])
        self.assertEqual(usage_stats.KIND_PLAYBACK, rows[0]["kind"])
        self.assertEqual(SID, rows[0].get("playback_session_id"))

    def test_a_resolved_but_unplayable_source_row_names_the_session(self):
        rows = self._play_stream(
            self._request(),
            patch.object(resolver_app, "_get_stream_candidate_ids",
                         Mock(return_value=["telegram:primary"])),
            patch.object(resolver_app, "_resolve_play_candidate",
                         AsyncMock(return_value=("cache", "tg://-1001:42", None))),
            patch.object(resolver_app, "_open_play_candidate",
                         AsyncMock(side_effect=HTTPException(status_code=404, detail="gone"))))
        self.assertEqual([404], [row["status"] for row in rows])
        self.assertEqual(SID, rows[0].get("playback_session_id"))

    def test_a_502_row_names_the_session(self):
        rows = self._play_stream(
            self._request(),
            patch.object(resolver_app, "_get_stream_candidate_ids",
                         Mock(return_value=["telegram:primary"])),
            patch.object(resolver_app, "_resolve_play_candidate",
                         AsyncMock(return_value=(None, None, RuntimeError("provider down")))))
        self.assertEqual([502], [row["status"] for row in rows])
        self.assertEqual(SID, rows[0].get("playback_session_id"))

    def test_a_client_that_reported_no_session_is_not_given_one(self):
        rows = self._play_stream(
            self._request(sid=None),
            patch.object(resolver_app, "_get_stream_candidate_ids",
                         Mock(side_effect=HTTPException(status_code=404, detail="no video"))))
        self.assertIsNone(rows[0].get("playback_session_id"))

    def _direct_stream(self, request):
        rows, record = self._rows()
        with patch.object(desktop_api, "_unexpected_stream_query_response",
                          Mock(return_value=None)), \
            patch.object(desktop_api, "_parse_stream_request_params",
                         Mock(return_value=("token", "telegram:-1001:42:1", None))), \
            patch.object(desktop_api, "_load_stream_candidates_response",
                         AsyncMock(return_value=None)), \
            patch.object(desktop_api, "record_usage_event", record), \
            patch.object(desktop_api, "record_playback_attempt", lambda *a, **k: None):
            response = asyncio.run(desktop_api.play_stream_direct(
                request, "telegram:-1001:42:1", None, None))
        self.assertEqual(404, response.status_code)
        return rows

    def test_a_desktop_pre_play_404_row_names_the_session(self):
        """The desktop route is the one the mpv player actually uses."""
        rows = self._direct_stream(self._request())
        self.assertEqual(1, len(rows))
        self.assertEqual(usage_stats.KIND_PLAYBACK, rows[0]["kind"])
        self.assertEqual(SID, rows[0].get("playback_session_id"))


if __name__ == "__main__":
    unittest.main()
