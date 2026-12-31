"""serve38 end to end: a real ``.37`` Range request, the real Telegram provider, reordered MP4 bytes.

This is the integration proof for the transport question.  Nothing on the path under test is
substituted: :func:`resolver.telegram_proxy.proxy_telegram_response` parses the Range, decides the
role, builds the response and its headers; :meth:`resolver.providers.telegram.TelegramProvider.download_range`
resolves the document, builds the metered fetch and takes the block-backed stream;
:class:`resolver.telegram_stream.ParallelTelegramStreamManager` moves the bytes and caches the blocks.
Only what lives outside the resolver is synthetic — the MTProto source (a few hundred KiB of
generated MP4), the message metadata, the account lease and the router.  No network, no Telegram, no
media, no PostgreSQL, no user data, no real session.

The layout module comes from ``tests/fixtures/serve38_layout_double.py``, the marked test double of
the layout38 contract, published at the production import path for the duration of a test.

Shape of the fixture: 48 video chunks and 48 audio chunks that play *interleaved* while lying on disk
in two runs ~192 KiB apart, plus an unrelated third run between them.  So the first frames a player
needs are, in stored order, on the far side of the unrelated run — the measured 163 MiB problem at a
size a unit test can hold.  ``middle`` is the gap, and every test here counts reads inside it.
"""
from __future__ import annotations

import asyncio
import importlib.util
import inspect as inspect_module
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault(
    "CONFIG_PATH", str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("DATABASE_URL", "")

try:  # the resolver imports Telethon types at module scope; nothing here talks to it
    import telethon  # noqa: F401
except ImportError:  # pragma: no cover - depends on the local interpreter
    _stub = MagicMock()
    sys.modules["telethon"] = _stub
    sys.modules["telethon.tl"] = _stub.tl
    sys.modules["telethon.tl.functions"] = _stub.tl.functions
    sys.modules["telethon.tl.types"] = _stub.tl.types
    sys.modules["telethon.errors"] = _stub.errors

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

import serve38_layout_double as layout_double
from resolver import playback_view, usage_stats
from resolver import telegram_proxy
from resolver.providers import telegram as tg
from resolver.proxy_utils import _parse_range_request
from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response
from resolver.telegram_stream import ParallelTelegramStreamManager

CHUNK = layout_double.CHUNK
BLOCK = 4 * CHUNK
#: Pad ahead of moov, chosen so the head ends inside the third source block: a decision can then be
#: held on that block while a second reader still has cached blocks of its own to start from.
PAD = 2 * BLOCK + 240
VIDEO = 48
MIDDLE = 64
#: Chunks (counted in presentation order) the first 160 KiB of a film needs: 20 pairs of A/V.
WARM = 40
#: A cold position far inside the interleaved region: the deep seek of a viewer who pressed forward.
COLD = 80


def _double():
    spec = importlib.util.spec_from_file_location(
        "serve38_layout_double",
        Path(__file__).parent / "fixtures" / "serve38_layout_double.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Source:
    """The MTProto source: a synthetic file that reports every read it was asked for."""

    def __init__(self, data: bytes, runs: dict):
        self.data = data
        self.runs = runs
        self.requests: list[tuple[int, int]] = []
        self.gate: asyncio.Event | None = None
        self.gate_at: set[int] = set()

    async def fetch(self, offset: int, length: int) -> bytes:
        offset, length = int(offset), int(length)
        self.requests.append((offset, length))
        if self.gate is not None and offset in self.gate_at:
            await self.gate.wait()
        return self.data[offset:offset + length]

    async def sequential(self, offset: int, length) -> bytes:
        """What the small-probe path asks the source for: one window, no blocks."""
        end = len(self.data) if length is None else min(len(self.data), offset + length)
        return await self.fetch(offset, end - offset)

    @property
    def bytes_read(self) -> int:
        return sum(length for _off, length in self.requests)

    def touches(self, name: str, *, since: int = 0) -> int:
        """Reads that landed inside one physical run: the gap-crossing counter."""
        start, size = self.runs[name]
        return sum(1 for off, length in self.requests[since:] if start <= off < start + size)

    def in_runs(self, names: tuple[str, ...], *, since: int = 0) -> int:
        return sum(self.touches(name, since=since) for name in names)


SESSION = "e2e38session0001"
OTHER = "e2e38session0002"
REF = "telegram:-1002003004005:7777:serve38fictional"
DOC_ID = 57524


class _Base(unittest.IsolatedAsyncioTestCase):
    """One request path, one synthetic file, with only the out-of-process seams held locally.

    The file, the source, the block machinery and the environment are each behind one method, so a
    second suite can put a different scale of synthetic on the same production request path without
    restating any of it.
    """

    flag = "true"
    #: ``True`` — the layout double, ``False`` — layout38 absent, ``"real"`` — the joined module.
    layout = True
    faststart = True

    async def asyncSetUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.binding_dir = tempfile.mkdtemp(prefix="mp4-view-bindings-")
        self.addCleanup(shutil.rmtree, self.binding_dir, ignore_errors=True)
        self.module = self._load_double()
        self.file = self._build_file()
        self.total = len(self.file["bytes"])
        self.head_len = self.file["head_len"]
        self.source = self._build_source()
        self.mgr = self._build_manager()
        self.addCleanup(self.mgr.close)
        self.rows: list[dict] = []
        self._start_patches(self._env())
        self._publish_layout()

    # ------------------------------------------------------------------ what is played

    def _load_double(self):
        """The layout contract double, for the fixtures that describe a file with it."""
        return _double()

    def _build_file(self) -> dict:
        file = self.module.build_file(video=VIDEO, middle=MIDDLE, audio=VIDEO, pad=PAD)
        if not self.faststart:
            # A real non-faststart head: mdat announced where moov should be.
            head = file["bytes"][:file["head_len"]].replace(b"moov", b"mdat", 1)
            file["bytes"] = head + file["bytes"][file["head_len"]:]
        return file

    def _build_source(self):
        return _Source(self.file["bytes"], self.file["runs"])

    def _build_manager(self) -> ParallelTelegramStreamManager:
        return ParallelTelegramStreamManager(
            workers=3, global_workers=6, block_size=BLOCK, read_ahead_bytes=3 * BLOCK,
            max_cache_bytes=32 * 1024 * 1024, cache_ttl_seconds=300.0,
            download_timeout_seconds=30.0, timeout_retries=0, error_retries=0)

    def _env(self) -> dict:
        return {
            playback_view.FLAG_ENABLED: self.flag,
            playback_view.FLAG_DECIDE_WAIT: "5",
            playback_view.FLAG_PREFIX_BUDGET: str(4 * 1024 * 1024),
            playback_view.binding_store.FLAG_BINDING_PATH:
                os.path.join(self.binding_dir, "bindings.json"),
            "TELEGRAM_PARALLEL_STREAM_ENABLED": "true",
            "PLAYBACK_PRIORITY_ENABLED": "false",
        }

    def _publish_layout(self) -> None:
        """Put the layout implementation at the import path production uses, or remove it."""
        if self.layout == "real":
            return
        if self.layout:
            fake = types.ModuleType("resolver.mp4_layout")
            fake.build_layout = self.module.build_layout
            self.addCleanup(sys.modules.pop, "resolver.mp4_layout", None)
            sys.modules["resolver.mp4_layout"] = fake
            return
        # layout38 not built into this image: told the way an absent module looks to the importer.
        patcher = patch.dict(sys.modules, {"resolver.mp4_layout": None})
        patcher.start()
        self.addCleanup(patcher.stop)

    # ------------------------------------------------------------------ the seams

    def _start_patches(self, env: dict) -> None:
        @asynccontextmanager
        async def lease(channel_ref=None, affinity_account=None):
            yield ("acc_test", SimpleNamespace(account_id="acc_test"))

        message = SimpleNamespace(
            id=7777,
            media=SimpleNamespace(document=SimpleNamespace(id=DOC_ID, size=self.total,
                                                            duration=None, attributes=[]),
                                  alt_documents=[]))
        # Held on the test as well: the identity a view is chosen for is this document, so a test that
        # wants a second file of the same length has to move the document id, not the probe's size.
        self.message = message
        self.document = message.media.document
        router = SimpleNamespace(
            handle_request_exception=lambda *_a, **_k: None,
            record_buffer_init_latency=lambda *_a, **_k: None,
            record_channel_success=lambda *_a, **_k: None,
            record_bytes=lambda *_a, **_k: None)
        provider = tg.TelegramProvider()
        provider.file_size = _size_of(self.total)  # type: ignore[method-assign]
        self.provider = provider
        patches = [
            patch.object(tg, "_CLIENT_LEASE_SEAM", lease),
            patch.object(tg, "is_channel_authorized", lambda _ref: True),
            patch.object(tg, "_get_cached_message", _message_getter(message)),
            patch.object(tg, "find_variant_document", lambda media, _uid: media.document),
            patch.object(tg, "_make_metered_fetch", lambda _client, _target: self.source.fetch),
            patch.object(tg, "_get_global_stream_manager", lambda: self.mgr),
            patch.object(tg, "set_cached_file_size", lambda *_a, **_k: None),
            patch.object(tg, "_is_parallel_stream_enabled", lambda: True),
            patch.object(tg, "_stream_sequential_metered", self._sequential),
            patch("resolver.providers.telegram_router.get_telegram_router", lambda: router),
            patch.object(usage_stats, "record_usage_event", self._record_row),
            patch.object(telegram_proxy.telegram_playback_activity, "begin_playback",
                         return_value=None),
            patch.object(telegram_proxy.telegram_playback_activity, "end_playback",
                         return_value=None),
            patch.object(telegram_proxy.telegram_playback_activity, "refresh_playback",
                         return_value=None),
            patch.dict(os.environ, env, clear=False),
        ]
        for one in patches:
            one.start()
            self.addCleanup(one.stop)

    def _sequential(self, _client, _target, *, offset=0, length=None, **_kwargs):
        source = self.source

        async def _stream():
            yield await source.sequential(int(offset), None if length is None else int(length))

        return _stream()

    def _record_row(self, _kind, _video, _status, **kwargs) -> None:
        self.rows.append(kwargs)

    # ------------------------------------------------------------------ the request path

    def _request(self, range_header=None, *, method="GET", session_id=SESSION,
                 if_range=None) -> SimpleNamespace:
        headers: dict[str, str] = {}
        if range_header is not None:
            headers["range"] = range_header
        if session_id is not None:
            headers["x-playback-session-id"] = session_id
        if if_range is not None:
            headers["if-range"] = if_range
        return SimpleNamespace(method=method, headers=headers, state=SimpleNamespace(),
                               client=SimpleNamespace(host="198.51.100.7"))

    async def _stored(self, range_header=None, **kwargs):
        """The same request with the view switched off, measured in the same test."""
        self.source.requests.clear()
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            result = await self._get(range_header, **kwargs)
        playback_view.reset_state()
        self.source.requests.clear()
        return result

    async def _get(self, range_header=None, *, session_id=SESSION, role="playback", **kwargs):
        """One real proxy call: ``(status, headers, body, seconds, provider_reads)``."""
        services = TelegramProxyServices(
            get_provider=lambda _name: self.provider,
            parse_range_request=_parse_range_request,
            asyncio=asyncio, inspect=inspect_module, transfer_role=role)
        started = time.monotonic()
        response = await proxy_telegram_response(self._request(range_header, session_id=session_id,
                                                              **kwargs),
                                                 f"tg://{REF}", services=services)
        iterator = getattr(response, "body_iterator", None)
        if iterator is None:
            body = response.body
        else:
            parts: list[bytes] = []
            async for chunk in iterator:
                parts.append(chunk)
            body = b"".join(parts)
        return (response.status_code, dict(response.headers), body,
                time.monotonic() - started, list(self.source.requests))

    def _response(self, range_header=None, **kwargs):
        """The response object only, so a test can stop reading it part way through."""
        services = TelegramProxyServices(
            get_provider=lambda _name: self.provider,
            parse_range_request=_parse_range_request,
            asyncio=asyncio, inspect=inspect_module, transfer_role="playback")
        return proxy_telegram_response(self._request(range_header, **kwargs), f"tg://{REF}",
                                       services=services)

    # ------------------------------------------------------------------ windows

    def _window(self, first_chunk: int, count: int) -> str:
        """A Range over virtual bytes: ``count`` chunks of the file, starting at presentation chunk."""
        begin = self.head_len + first_chunk * CHUNK
        return f"bytes={begin}-{begin + count * CHUNK - 1}"

    @property
    def start_range(self) -> str:
        end = self.head_len + WARM * CHUNK - 1
        return f"bytes=0-{end}"

    @property
    def start_len(self) -> int:
        return self.head_len + WARM * CHUNK

    def virtual(self) -> bytes:
        layout = self.module.build_layout(self.file["bytes"][:self.head_len], self.total)
        return self.module.virtual_bytes(self.file["bytes"], layout)


def _size_of(total: int):
    async def _file_size(_ref):
        return total
    return _file_size


def _message_getter(message):
    async def _get_cached_message(_client, _channel, _mid, **_kwargs):
        return message
    return _get_cached_message


class TestViewedPlayback(_Base):
    """The P0 claim: start and deep-seek two graphically distant positions, without the gap."""

    async def test_the_first_presentation_window_is_served_without_reading_the_gap(self):
        status, headers, body, _elapsed, reads = await self._get(self.start_range)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes 0-{self.start_len - 1}/{self.total}")
        self.assertEqual(int(headers["content-length"]), len(body))
        self.assertEqual(headers.get("accept-ranges"), "bytes")
        self.assertEqual(body, self.virtual()[:self.start_len])
        self.assertTrue(headers.get("etag"), "the request that decided the view had no validator")
        video_end = self.file["runs"]["video"][0] + self.file["runs"]["video"][1]
        gap = self.file["runs"]["audio"][0] - video_end
        self.assertEqual(gap, MIDDLE * CHUNK, "the fixture stopped modelling the gap")
        self.assertEqual(self.source.touches("middle"), 0,
                         f"serving the first window read {self.source.touches('middle')} blocks"
                         " out of the run between the tracks")
        self.assertLessEqual(self.source.bytes_read, len(body) + 2 * BLOCK,
                             f"the view cost {self.source.bytes_read} bytes for a"
                             f" {len(body)} byte window")
        self.assertTrue(reads, "no provider read happened at all, so nothing was proved")

    async def test_a_cold_seek_far_into_the_window_stays_off_the_gap(self):
        await self._get(self.start_range)
        since = len(self.source.requests)
        begin = self.head_len + COLD * CHUNK
        status, headers, body, elapsed, reads = await self._get(
            self._window(COLD, 3), if_range=None)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + 3 * CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.virtual()[begin:begin + 3 * CHUNK])
        new = reads[since:]
        self.assertGreaterEqual(len(new), 1, "a cold seek asked the source for nothing at all")
        self.assertLessEqual(len(new), 4, f"a 3-chunk seek cost {len(new)} provider reads")
        self.assertEqual(self.source.in_runs(("middle",), since=since), 0,
                         "a seek inside a view walked across the gap")
        self.assertLess(elapsed, 2.0, f"a seek into an open view took {elapsed:.2f}s")
        self.assertEqual([req for req in new if req in reads[:since]], [],
                         "the seek re-read the head it already had")

    async def test_the_two_positions_of_one_frame_are_reads_per_run_not_per_chunk(self):
        """8 interleaved chunks of a window are 2 physical runs: a couple of reads, not 8."""
        _s, _h, _b, _e, reads = await self._get(self.start_range)
        since = len(reads)
        chunks = 16
        _status, _headers, body, _elapsed, after = await self._get(self._window(56, chunks))
        self.assertEqual(len(body), chunks * CHUNK)
        new = after[since:]
        self.assertLess(len(new), chunks,
                        f"{chunks} interleaved chunks cost {len(new)} reads: one per chunk")
        self.assertLessEqual(len(new), 2 * (chunks * CHUNK // BLOCK + 2),
                        f"{chunks} chunks cost {len(new)} reads: more than two per block")
        self.assertGreaterEqual(len(new), 2, "the two track runs were treated as one address")
        self.assertEqual(self.source.in_runs(("middle",), since=since), 0)

    async def test_a_second_viewer_of_the_same_file_reuses_the_verdict_not_the_work(self):
        _s, first, _b, _e, reads = await self._get(self.start_range, session_id=SESSION)
        _s2, second, body, _e2, after = await self._get(self.start_range, session_id=OTHER)
        self.assertEqual(first.get("etag"), second.get("etag"))
        self.assertEqual(body, self.virtual()[:self.start_len])
        self.assertLessEqual(len(after) - len(reads), 2,
                             "the second viewer re-read the head instead of reusing the verdict")
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})
        self.assertEqual(playback_view.view_stats()["pins"], 2)

    async def test_the_head_is_read_block_by_block_exactly_once(self):
        await self._get(self.start_range)
        head_reads = [req for req in self.source.requests if req[0] < self.head_len]
        self.assertEqual([off for off, _n in head_reads],
                         list(range(0, len(head_reads) * BLOCK, BLOCK)),
                         f"the head was pulled apart instead of block by block: {head_reads}")
        self.assertLessEqual(len(head_reads), 3, f"the head cost {len(head_reads)} reads")

    async def test_an_abandoned_response_restarts_on_the_same_bytes(self):
        response = await self._response(self.start_range)
        got = b""
        async for chunk in response.body_iterator:
            got += chunk
            if len(got) >= BLOCK:
                break
        await response.body_iterator.aclose()
        self.assertEqual(got, self.virtual()[:len(got)])
        _status, _headers, body, _elapsed, _reads = await self._get(
            f"bytes=0-{len(got) - 1}")
        self.assertEqual(body, got, "a restart after a cancel produced different bytes")
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})


class TestReadersDoNotBlock(_Base):
    """A decision in flight must not hold up anybody else's first byte."""

    async def test_a_second_session_starts_while_a_decision_is_stuck(self):
        self.source.gate = asyncio.Event()
        self.source.gate_at = {2 * BLOCK}  # the block this head still needs to be judged
        busy = asyncio.create_task(self._get(self.start_range, session_id=SESSION))
        self.addCleanup(self._release)
        await asyncio.sleep(0.05)
        started = time.monotonic()
        response = await self._response(self.start_range, session_id=OTHER)
        elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 206)
        self.assertIsNone(response.headers.get("etag"),
                          "a validator was advertised for a session with no bound view")
        first = await anext(response.body_iterator)
        self.assertEqual(first, self.file["bytes"][:len(first)],
                         "an unbound reader was handed reordered bytes it never agreed to")
        self.assertLess(elapsed, 1.0, f"an uninvolved reader waited {elapsed:.2f}s for a decision")
        self.source.gate.set()
        await self._drain(response)
        await busy

    async def test_the_stuck_decision_leaves_the_file_undecided_and_reusable(self):
        self.source.gate = asyncio.Event()
        self.source.gate_at = {2 * BLOCK}
        busy = asyncio.create_task(self._get(self.start_range, session_id=SESSION))
        await asyncio.sleep(0.05)
        states = playback_view.view_stats()["states"]
        self.assertEqual(states, {"pending": 1},
                         f"a decision that never settled was recorded as {states}")
        self.source.gate.set()
        await busy
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})

    async def test_a_small_probe_is_answered_while_a_decision_is_stuck(self):
        self.source.gate = asyncio.Event()
        self.source.gate_at = {2 * BLOCK}
        busy = asyncio.create_task(self._get(self.start_range, session_id=SESSION))
        self.addCleanup(self._release)
        await asyncio.sleep(0.05)
        started = time.monotonic()
        response = await self._response("bytes=0-4095", session_id=OTHER)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0, f"a 4 KiB probe waited {elapsed:.2f}s behind a decision")
        body = await self._drain(response)
        self.assertEqual(body, self.file["bytes"][:4096])
        self.assertIsNone(response.headers.get("etag"))
        self.source.gate.set()
        await busy

    async def _release(self):
        if self.source.gate is not None:
            self.source.gate.set()

    async def _drain(self, response) -> bytes:
        parts: list[bytes] = []
        async for chunk in response.body_iterator:
            parts.append(chunk)
        return b"".join(parts)


class TestOrdinarySourcesAreUntouched(_Base):
    """The no-regression promise: a file that does not qualify behaves exactly as 0.8.37 did."""

    faststart = False

    async def test_an_ordinary_movie_costs_no_more_reads_than_the_shipped_path(self):
        _status_off, headers_off, _body_off, _elapsed, reads_off = await self._stored(
            self.start_range)
        status, headers, body, _elapsed, reads = await self._get(self.start_range)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertEqual(headers.get("etag"), headers_off.get("etag"))
        self.assertEqual(playback_view.view_stats()["states"], {"none": 1})
        self.assertLessEqual(len(reads), len(reads_off) + 1,
                             f"the flag cost an ordinary movie {len(reads) - len(reads_off)}"
                             " extra reads")
        head_reads = [req for req in reads if req[0] < self.head_len]
        self.assertLessEqual(len(head_reads), 2, f"a rejected head was read {len(head_reads)} times")

    async def test_an_ordinary_movie_is_judged_once_and_never_re_probed(self):
        _s, _h, _b, _e, before = await self._get(self.start_range)
        head_before = [req for req in before if req[0] < self.head_len]
        _s2, _h2, body, _e2, after = await self._get(self._window(0, 3), session_id=OTHER)
        self.assertEqual(body, self.file["bytes"][self.head_len:self.head_len + 3 * CHUNK])
        self.assertEqual([req for req in after if req[0] < self.head_len], head_before,
                         "a decided file was read in its head again")
        self.assertEqual(playback_view.view_stats()["states"], {"none": 1})

    async def test_a_head_and_a_probe_do_no_decision_work_at_all(self):
        _status, headers, body, _elapsed, reads = await self._get("bytes=0-4095")
        self.assertEqual(body, self.file["bytes"][:4096])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(reads, [(0, 4096)], f"a small probe was not a small read: {reads}")
        self.assertEqual(playback_view.view_stats()["file_views"], 0)
        self.assertNotIn("|v38:", str(list(self.mgr._cache)))
        _s, head_headers, head_body, _e, reads2 = await self._get(None, method="HEAD")
        self.assertEqual(head_body, b"")
        self.assertIsNone(head_headers.get("etag"))
        self.assertEqual(reads2, reads, "a HEAD read the file")

    async def test_a_background_read_never_becomes_a_view(self):
        _status, headers, body, _elapsed, _reads = await self._get(self.start_range,
                                                                   role="background")
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})


class TestFlagOff(_Base):
    """With the flag off the response is the one 0.8.37 produced, byte for byte."""

    flag = "false"

    async def test_with_the_flag_off_every_byte_and_header_is_the_shipped_one(self):
        status, headers, body, _elapsed, reads = await self._get(self.start_range)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"), "a validator was published for a stored response")
        self.assertNotIn("|v38:", str(list(self.mgr._cache)))
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})
        self.assertTrue(all(off % BLOCK == 0 and length == BLOCK for off, length in reads),
                        f"the stored path did not read whole blocks: {reads}")

    async def test_the_view_changes_the_byte_order_of_the_same_length_file(self):
        _s, _h, off_body, _e, _r = await self._get(self.start_range)
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "true"}):
            playback_view.reset_state()
            _s2, _h2, on_body, _e2, _r2 = await self._get(self.start_range, session_id=OTHER)
        self.assertEqual(off_body, self.file["bytes"][:self.start_len])
        self.assertEqual(on_body, self.virtual()[:self.start_len])
        self.assertEqual(len(off_body), len(on_body))
        self.assertNotEqual(off_body, on_body, "the view moved no bytes: nothing was integrated")


class TestConditionalRequests(_Base):
    """The virtual representation is a versioned representation: If-Range must not splice it."""

    async def test_if_range_holds_the_view_and_a_stale_validator_never_splices(self):
        _status, headers, _body, _elapsed, _reads = await self._get(self.start_range)
        etag = headers.get("etag")
        self.assertTrue(etag, "a bound view was served without a validator")
        begin = self.head_len + 4 * CHUNK
        _s, second, sliced, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(second.get("content-range"), f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(sliced, self.virtual()[begin:begin + CHUNK])
        status, whole_headers, whole, _e2, _r2 = await self._get(self._window(4, 1),
                                                                if_range='"stale"')
        self.assertEqual(status, 200, "a stale validator was answered with a spliced range")
        self.assertEqual(whole, self.virtual(),
                         "after a stale validator the client got bytes of another representation")
        self.assertEqual(int(whole_headers["content-length"]), self.total)
        self.assertEqual(whole_headers.get("etag"), etag)
        self.assertIsNone(whole_headers.get("content-range"))

    async def test_one_validator_never_covers_two_different_files(self):
        _s, headers, _b, _e, _r = await self._get(self.start_range)
        self.provider.file_size = _size_of(self.total + BLOCK)  # type: ignore[method-assign]
        _s2, second, _b2, _e2, _r2 = await self._get(self.start_range)
        self.assertNotEqual(headers.get("etag"), second.get("etag"))


class TestWithoutTheLayoutModule(_Base):
    """No layout38 yet: the transport must stay silent, not fail, not guess."""

    layout = False

    async def test_bytes_and_headers_are_the_shipped_path_when_no_layout_module_exists(self):
        status, headers, body, _elapsed, _reads = await self._get(self.start_range)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(playback_view.view_stats()["states"], {"none": 1})
        self.assertNotIn("|v38:", str(list(self.mgr._cache)))


if __name__ == "__main__":
    unittest.main()
