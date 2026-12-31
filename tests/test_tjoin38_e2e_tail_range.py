"""tjoin38 end to end: the reported tail-shaped 1080p file through the real Range path.

One request, nothing substituted: :func:`resolver.telegram_proxy.proxy_telegram_response` parses the
Range, :meth:`resolver.providers.telegram.TelegramProvider.download_range` builds the metered fetch,
:class:`resolver.telegram_stream.ParallelTelegramStreamManager` moves the blocks,
:mod:`resolver.playback_view` decides, :mod:`resolver.playback_view_tail` reaches the index behind the
payload through :mod:`resolver.mp4_layout_tail`, and the bytes that leave the handler are the reordered
film.  Only the file is synthetic: the reported shape at the reported size (1.25 GiB, 1919 s, 24 fps
H.264 + AAC 44.1 kHz, A/V separation median ~147 MiB) served *by rule* from
``tests/fixtures/tjoin38_sparse_source.py``.  No network, no Telegram, no media, no PostgreSQL, no user
data, no real session, no HTTP server, no writes.

What is claimed here is checked against a model of the response built from the index tables the
response itself carries plus the fixture's physical byte rule, so it does not ask the modules under
test to explain themselves:

* the second shape gets an active view, and only under the conditions the first variant required;
* every chunk offset the moved index declares is the offset whose bytes the body actually carries,
  the tables tile the file with no hole and no overlap, and the order is the order of the track times;
* seek, retry and abandoned reads stay inside the chosen representation, and the transfer never grows
  past one block of alignment plus what the decision itself needed;
* an ordinary film whose index sits behind its payload is refused and served exactly as stored.
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import shutil
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

# Imported first so the Telethon stub and the test config are in place before any resolver module.
from tests import test_serve38_e2e_range as e2e

import tjoin38_sparse_source as sparse
from resolver import playback_view
from resolver import playback_view_tail as tail_view
from resolver.proxy_utils import _parse_range_request
from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response
from resolver.telegram_stream import ParallelTelegramStreamManager
from tests.test_mp4_layout_tail import chain_of, tail_interleaved, tail_key_case

#: One source block, the manager's own production size.
BLOCK = sparse.BLOCK
BUDGET = 4 * 1024 * 1024
#: A 2 MiB playback window: the first frames of a 1080p film, and the request that decides the view.
WINDOW = 2 * 1024 * 1024
START = f"bytes=0-{WINDOW - 1}"
SEEK_LEN = 1024 * 1024
PROBE = f"bytes=0-{playback_view.SMALL_PROBE_BYTES - 1}"


# --------------------------------------------------------------------------- an independent reader

_CONTAINERS = frozenset({b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"})


def _boxes(payload: bytes, *, trailing: bool = False):
    """``(kind, body)`` for each top-level box of ``payload``.

    Deliberately local to this file: the point of the end-to-end proof is that the served index is
    read back by something other than the code that wrote it.  ``trailing`` accepts a final box whose
    declared size runs past the buffer, which is what an ``mdat`` header at the end of a head is.
    """
    pos = 0
    while pos + 8 <= len(payload):
        size = int.from_bytes(payload[pos:pos + 4], "big")
        kind = payload[pos + 4:pos + 8]
        width = 16 if size == 1 else 8
        if size == 1:
            size = int.from_bytes(payload[pos + 8:pos + 16], "big")
        elif size == 0:
            size = len(payload) - pos
        if size < width or (pos + size > len(payload) and not (trailing and pos + width ==
                                                              len(payload))):
            raise AssertionError(f"broken {kind!r} header at {pos}")
        yield kind, payload[pos + width:pos + size]
        pos += size


def _below(payload: bytes, kind: bytes) -> Optional[bytes]:
    """Body of the first box of ``kind`` anywhere below ``payload``, breadth first."""
    queue = [payload]
    while queue:
        for sub, body in _boxes(queue.pop()):
            if sub == kind:
                return body
            if sub in _CONTAINERS:
                queue.append(body)
    return None


def _table(data: bytes, kind: bytes) -> Optional[tuple[int, list[int]]]:
    """Chunk offset table of one box kind as ``(entry width, offsets)``."""
    body = _below(data, kind)
    if body is None:
        return None
    width = 4 if kind == b"stco" else 8
    entries = int.from_bytes(body[4:8], "big")
    return width, [int.from_bytes(body[8 + width * i:8 + width * (i + 1)], "big")
                   for i in range(entries)]


class _Track:
    """What one ``trak`` of the served index says about its chunks."""

    def __init__(self, handler: bytes, timescale: int, delta: int, per_chunk: int,
                 sample: int, delay: int, offsets: list[int]) -> None:
        self.kind = "v" if handler == b"vide" else "a"
        self.timescale = timescale
        self.delta = delta
        self.per_chunk = per_chunk
        self.sample = sample
        self.delay = delay
        self.offsets = offsets

    @property
    def chunk_bytes(self) -> int:
        return self.per_chunk * self.sample

    def time(self, index: int) -> float:
        """Presentation seconds of the chunk: decode time minus the edit-list delay."""
        return (index * self.per_chunk * self.delta - self.delay) / self.timescale


def _track(trak: bytes) -> _Track:
    stts, stsc, stsz = _below(trak, b"stts"), _below(trak, b"stsc"), _below(trak, b"stsz")
    mdhd, hdlr, elst = _below(trak, b"mdhd"), _below(trak, b"hdlr"), _below(trak, b"elst")
    table = _table(trak, b"stco") or _table(trak, b"co64")
    assert table is not None, "a trak with no chunk offset table"
    assert int.from_bytes(stts[4:8], "big") == 1, "this fixture has one run of sample deltas"
    return _Track(handler=hdlr[8:12],
                  timescale=int.from_bytes(mdhd[12:16], "big"),
                  delta=int.from_bytes(stts[12:16], "big"),
                  per_chunk=int.from_bytes(stsc[12:16], "big"),
                  sample=int.from_bytes(stsz[4:8], "big") or int.from_bytes(stsz[12:16], "big"),
                  delay=int.from_bytes(elst[12:16], "big", signed=True) if elst else 0,
                  offsets=table[1])


class _Virtual:
    """The file the response says it is: its index tables plus the fixture's physical byte rule.

    ``head`` is the head region of the response, whose *structure* is proved separately against the
    stored bytes (see ``test_the_index_that_moved_is_the_stored_index_apart_from_offsets``); every
    payload byte this model produces comes from the fixture's physical geometry alone.
    """

    def __init__(self, fixture, head: bytes, total: int) -> None:
        self.fixture = fixture
        self.head = head
        chain = list(_boxes(head, trailing=True))
        self.kinds = [kind for kind, _body in chain]
        if self.kinds[-1] != b"mdat":
            raise AssertionError(f"the served head does not end in an mdat header: {self.kinds}")
        self.head_len = len(head)
        self.moov_len = next(stop - start for kind, start, stop
                             in chain_of(head, total) if kind == b"moov")
        moov = next(body for kind, body in chain if kind == b"moov")
        assert moov, "the served head carries an empty index"
        self.tracks = [_track(trak) for kind, trak in _boxes(moov) if kind == b"trak"]
        #: ``(virtual, kind, index, physical, size)`` per chunk, in the order of the served file.
        self.entries: list[tuple[int, str, int, int, int]] = []
        for track in self.tracks:
            stored = fixture.offsets(track.kind)
            assert len(stored) == len(track.offsets), f"track {track.kind} changed chunk count"
            assert track.chunk_bytes == fixture.chunk_bytes(track.kind)
            for index, virtual in enumerate(track.offsets):
                self.entries.append((virtual, track.kind, index, stored[index],
                                     track.chunk_bytes))
        self.entries.sort(key=lambda item: (item[0], item[1], item[2]))

    def tiling(self, total: int) -> list[str]:
        """Why the payload area is not exactly covered; empty means it is."""
        if not self.entries:
            return ["the served index lists no chunks"]
        out: list[str] = []
        if self.entries[0][0] != self.head_len:
            out.append(f"first chunk at {self.entries[0][0]}, head ends at {self.head_len}")
        for previous, item in zip(self.entries, self.entries[1:]):
            if previous[0] + previous[4] != item[0]:
                out.append(f"hole or overlap before chunk {item[1]}{item[2]}")
        last = self.entries[-1]
        if last[0] + last[4] != total:
            out.append(f"payload ends at {last[0] + last[4]} of {total}")
        return out

    def body(self, first: int, last: int) -> bytes:
        """The bytes a truthful view must return for the virtual range ``[first, last)``."""
        out = bytearray()
        if first < self.head_len:
            out += self.head[first:min(last, self.head_len)]
            first = max(first, self.head_len)
        for virtual, kind, index, physical, size in self.entries:
            stop = virtual + size
            if stop <= first or virtual >= last:
                continue
            begin, end = max(virtual, first), min(stop, last)
            piece = bytearray(sparse.pattern(physical + (begin - virtual), end - begin))
            if begin == virtual:
                mark = sparse.tag(kind, index)
                piece[:len(mark)] = mark
            out += piece
        return bytes(out)


_KEY: Optional[Any] = None
_ORDINARY: Optional[Any] = None


def key_case() -> Any:
    """The reported shape at the reported scale, built once per process."""
    global _KEY
    if _KEY is None:
        _KEY = tail_key_case()
    return _KEY


def ordinary_case() -> Any:
    """An ordinary progressive film: chunk-level interleaving, index at the end."""
    global _ORDINARY
    if _ORDINARY is None:
        _ORDINARY = tail_interleaved()
    return _ORDINARY


# --------------------------------------------------------------------------- the shared path


class _TailRange(e2e._Base):
    """The inherited real request path, aimed at a tail-shaped file instead of the marked double."""

    layout = False  # nothing is published over ``resolver.mp4_layout``: the real parser decides
    flag = "true"

    def fixture(self) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    async def asyncSetUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.binding_dir = tempfile.mkdtemp(prefix="mp4-view-bindings-")
        self.addCleanup(shutil.rmtree, self.binding_dir, ignore_errors=True)
        tail_view.reset_state()
        self.addCleanup(tail_view.reset_state)
        self.fx = self.fixture()
        self.source = sparse.SparseSource(self.fx)
        self.total = self.fx.file_size
        self.head_len = self.fx.head_len
        self.mgr = ParallelTelegramStreamManager(
            workers=3, global_workers=6, block_size=BLOCK, read_ahead_bytes=32 * BLOCK,
            max_cache_bytes=128 * 1024 * 1024, cache_ttl_seconds=120.0,
            download_timeout_seconds=30.0, timeout_retries=0, error_retries=0)
        self.addCleanup(self.mgr.close)
        self.rows: list[dict] = []
        self._start_patches({
            playback_view.FLAG_ENABLED: self.flag,
            playback_view.FLAG_DECIDE_WAIT: "5",
            playback_view.FLAG_PREFIX_BUDGET: str(BUDGET),
            playback_view.binding_store.FLAG_BINDING_PATH:
                os.path.join(self.binding_dir, "bindings.json"),
            "TELEGRAM_PARALLEL_STREAM_ENABLED": "true",
            "PLAYBACK_PRIORITY_ENABLED": "false",
        })
        # ``test_serve38_view_binding`` publishes a contract double at this import key and pops the key
        # when it leaves, so a later import legitimately makes a second module object for the same file.
        # What has to hold is that the parser the selector will reach for is the real layout38 one, with
        # its constants, not a double that only carries ``build_layout``.
        live = importlib.import_module("resolver.mp4_layout")
        self.assertEqual(getattr(live, "CONTRACT", None), "layout38",
                         "a layout double outlived the suite that installed it")
        self.assertEqual(Path(live.__file__).name, "mp4_layout.py")
        self.assertEqual(live.BLOCK, BLOCK)
        self.model: Optional[_Virtual] = None
        self._started = False

    def _sequential(self, _client, _target, *, offset=0, length=None, **_kwargs):
        source = self.source

        async def _stream():
            start = int(offset)
            stop = min(source.total, start + (WINDOW if length is None else int(length)))
            yield source(start, stop - start)

        return _stream()

    # ------------------------------------------------------------------ helpers

    async def start(self) -> None:
        """Run the deciding request once; keep its headers, body and model on the instance."""
        if self._started:
            return
        status, headers, body, elapsed, reads = await self._get(START)
        self.status, self.headers, self.body = status, headers, body
        self.elapsed, self.reads = elapsed, reads
        boxes = chain_of(body, self.total)
        mdat = next(start for kind, start, _stop in boxes if kind == b"mdat")
        self.model = _Virtual(self.fx, body[:mdat + 8], self.total)
        self._started = True

    @property
    def metrics(self) -> dict:
        return self.views()[0].layout.metrics

    def views(self) -> list[Any]:
        return list(playback_view._REGISTRY._views.values())

    async def stored_run(self, range_header: str, **kwargs):
        """The same request with the view switched off, with the source cost it caused kept visible."""
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            playback_view.reset_state()
            self.source.requests.clear()
            result = await self._get(range_header, **kwargs)
        measured = self.source.bytes_read
        playback_view.reset_state()
        self.source.requests.clear()
        return result, measured

    @property
    def seek_range(self) -> str:
        begin = (self.model.head_len if self.model else BLOCK) + 8 * self.fx.chunk_bytes("v")
        return f"bytes={begin}-{begin + SEEK_LEN - 1}"

    @property
    def deep_range(self) -> str:
        """A window whose virtual bytes lie at the very end of the stored payload."""
        return f"bytes={self.total - SEEK_LEN}-{self.total - 1}"

    def stored(self, first: int, last: int) -> bytes:
        return self.source(first, last - first)

    async def drained(self, range_header: Optional[str], limit: int, **kwargs):
        """A bounded prefix of a streamed response, closed early, so no test buffers a film."""
        services = TelegramProxyServices(
            get_provider=lambda _name: self.provider,
            parse_range_request=_parse_range_request,
            asyncio=asyncio, inspect=inspect, transfer_role=kwargs.pop("role", "playback"))
        response = await proxy_telegram_response(self._request(range_header, **kwargs),
                                                f"tg://{e2e.REF}", services=services)
        iterator = getattr(response, "body_iterator", None)
        if iterator is None:
            return response.status_code, dict(response.headers), response.body[:limit]
        got = bytearray()
        async for chunk in iterator:
            got += chunk
            if len(got) >= limit:
                break
        with suppress(Exception):
            await iterator.aclose()
        return response.status_code, dict(response.headers), bytes(got[:limit])


class TestTailViewOnTheRealPath(_TailRange):
    """The P0 claim: the second irregular shape is now actually served from a view."""

    def fixture(self) -> Any:
        return key_case()

    async def test_the_tail_shaped_file_is_now_served_reordered(self):
        await self.start()
        self.assertEqual(self.status, 206)
        self.assertEqual(self.headers.get("content-range"), f"bytes 0-{WINDOW - 1}/{self.total}")
        self.assertEqual(int(self.headers["content-length"]), WINDOW)
        self.assertEqual(self.headers.get("accept-ranges"), "bytes")
        self.assertTrue(self.headers.get("etag"), "the view was served without a validator")
        self.assertEqual(self.model.kinds, [b"ftyp", b"free", b"moov", b"mdat"],
                         "the index did not move in front of the payload")
        self.assertEqual(self.model.tiling(self.total), [])
        self.assertEqual(self.body, self.model.body(0, WINDOW), "the window is not the mapped file")
        self.assertEqual([view.state for view in self.views()], ["layout"])
        self.assertLess(self.elapsed, 10.0, f"the deciding request took {self.elapsed:.1f}s")
        self.assertTrue(self.reads, "no provider read happened, so nothing was integrated")

    async def test_the_moved_index_points_at_the_bytes_the_body_carries(self):
        await self.start()
        model = self.model
        checked = 0
        for virtual, kind, index, physical, size in model.entries:
            if virtual + size > WINDOW:
                break
            served = self.body[virtual:virtual + size]
            self.assertEqual(served, model.body(virtual, virtual + size),
                             f"chunk {kind}{index} is not where its table says it is")
            self.assertEqual(served[:len(sparse.tag(kind, index))], sparse.tag(kind, index),
                             f"offset {virtual} carries the wrong sample: the index lies")
            self.assertEqual(served[11:19], sparse.pattern(physical + 11, 8),
                             f"chunk {kind}{index} came from the wrong physical position")
            checked += 1
        self.assertGreater(checked, 20, f"only {checked} chunks of the window were exercised")

    async def test_the_presentation_order_follows_the_track_times(self):
        await self.start()
        model = self.model
        times = [next(track for track in model.tracks if track.kind == kind).time(index)
                 for virtual, kind, index, _physical, _size in model.entries
                 if virtual < WINDOW]
        self.assertEqual(times, sorted(times), "the served window is not in presentation order")
        self.assertEqual(model.entries[0][1:3], ("a", 0),
                         "the edit list did not put the priming audio chunk first")
        self.assertEqual(model.entries[1][1:3], ("v", 0))
        self.assertLess(times[0], times[1], "the first two chunks present at the same instant")
        v_times = [next(t for t in model.tracks if t.kind == "v").time(i)
                   for _v, kind, i, _p, _s in model.entries if kind == "v" and _v < WINDOW]
        self.assertEqual(v_times, sorted(v_times), "video chunks were reordered inside the track")

    async def test_the_index_that_moved_is_the_stored_index_apart_from_offsets(self):
        await self.start()
        model = self.model
        head = model.head
        pre = len(self.fx.pre)
        self.assertEqual(head[:pre], self.fx.pre, "the bytes ahead of the index changed")
        moved = head[pre:pre + len(self.fx.moov)]
        self.assertEqual(len(moved), len(self.fx.moov), "the index changed size while it moved")

        def blanked(data: bytes) -> bytes:
            out = bytearray(data)
            for first, width, values in _tables(data):
                for k in range(len(values)):
                    at = first + width * k
                    out[at:at + width] = b"\0" * width
            return bytes(out)

        self.assertEqual(blanked(moved), blanked(self.fx.moov),
                         "besides chunk offsets, the moved index is not the stored index")
        declared = int.from_bytes(head[model.head_len - 8:model.head_len - 4], "big")
        self.assertEqual(model.head_len - 8 + declared, self.total, "mdat no longer reaches EOF")
        self.assertGreater(model.head_len, self.fx.head_len)
        self.assertEqual(model.moov_len, len(self.fx.moov))

    async def test_the_payload_bytes_are_the_stored_sample_bytes(self):
        """No sample was edited: each served byte exists at that physical offset in the file."""
        await self.start()
        model = self.model
        rebuilt = bytearray()
        for virtual, _kind, _index, physical, size in model.entries:
            if virtual >= WINDOW:
                break
            rebuilt += self.stored(physical, physical + min(size, WINDOW - virtual))
        served = self.body[model.head_len:WINDOW]
        self.assertEqual(len(served), len(rebuilt))
        self.assertEqual(served, bytes(rebuilt), "the view altered or invented payload bytes")

    async def test_a_seek_stays_inside_the_representation_that_was_chosen(self):
        await self.start()
        decisions = self.metrics["view_reads"]
        since = self.source.mark()
        status, headers, body, _elapsed, _reads = await self._get(self.seek_range)
        begin, end = _bounds(self.seek_range)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("etag"), self.headers.get("etag"),
                         "a seek was answered from a different representation")
        self.assertEqual(body, self.model.body(begin, end))
        self.assertEqual(self.metrics["view_reads"], decisions,
                         "a seek inside an open view decided the view again")
        self.assertEqual(self.source.offsets_in(self.fx.mdat_end, self.total, since=since), [],
                         "a seek re-read the index behind the payload")
        self.assertEqual(self.source.offsets_in(0, self.fx.head_len, since=since), [],
                         "a seek re-read the head it was already given")

    async def test_a_retry_of_the_same_window_costs_the_source_nothing(self):
        await self.start()
        before = self.source.mark()
        status, headers, body, _elapsed, _reads = await self._get(START)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("etag"), self.headers.get("etag"))
        self.assertEqual(body, self.body, "a retry of the identical Range served different bytes")
        self.assertEqual(self.source.requests[before:], [],
                         "the same Range was fetched from the source a second time")

    async def test_the_end_of_the_view_is_payload_and_not_the_stored_index(self):
        await self.start()
        since = self.source.mark()
        status, _headers, body, _elapsed, _reads = await self._get(self.deep_range)
        begin, end = _bounds(self.deep_range)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.model.body(begin, end))
        self.assertNotIn(b"moov", body, "the end of the virtual file still holds the stored index")
        self.assertEqual([off for off, length in self.source.requests[since:]
                          if off + length > self.fx.mdat_end], [],
                         "a seek into the payload read past the end of the mdat")

    async def test_the_transfer_beyond_the_stored_file_is_only_the_decision(self):
        await self.start()
        decision_bytes = self.metrics["view_block_bytes"]
        viewed_bytes = self.source.bytes_read
        (status, off_headers, off_body, _e, _r), stored_bytes = await self.stored_run(START)
        self.assertEqual(status, 206)
        self.assertEqual(len(self.body), len(off_body), "the viewer received a different length")
        self.assertNotEqual(self.body, off_body, "the view moved no bytes at all")
        self.assertNotEqual(self.headers.get("etag"), off_headers.get("etag"),
                            "the view and the stored file share one validator")
        self.assertLessEqual(viewed_bytes, stored_bytes + decision_bytes + BLOCK,
                             f"the viewed window cost {viewed_bytes} B against {stored_bytes} B"
                             f" stored, of which {decision_bytes} B was the decision")
        # ``stored_bytes`` above is the cache-warm stored run, so it is the harder of the two baselines.
        # This window starts at 0 and is block aligned, which makes the cold stored read exactly its
        # length, and that is the ceiling worth naming: the view may add its own index blocks plus one
        # block of alignment, nothing else.
        self.assertLessEqual(viewed_bytes, len(self.body) + decision_bytes + BLOCK,
                             f"the view pulled {viewed_bytes} B for a {len(self.body)} B window that"
                             f" needed {decision_bytes} B of index")
        self.assertLessEqual(decision_bytes, BUDGET, "the decision outspent its budget")

    async def test_the_view_holds_a_bounded_amount_of_memory(self):
        await self.start()
        stats = playback_view.view_stats()
        self.assertEqual(stats["file_views"], 1)
        self.assertEqual(stats["states"], {"layout": 1})
        # What the registry keeps per file is one head plus the piece tables of its layout, not a
        # copy of the film or a thread.  The tables are the layout's own cost, so the bound below is
        # one head budget plus what the chunk count of this fixture can add — the model's entries are
        # counted from the fixture's byte rule, not from the layout, so this is not a restatement.
        held = self.views()
        self.assertEqual(len(held), 1, "one file was decided more than once")
        self.assertEqual(held[0].head_len, self.model.head_len,
                         "more than one head is retained for this file")
        self.assertEqual(stats["retained_bytes"],
                         self.model.head_len + playback_view.layout_table_bytes(held[0].layout),
                         "the retained figure is not the cost of the view that is really held")
        self.assertLessEqual(stats["retained_bytes"], BUDGET + 3 * len(self.model.entries) * 8,
                             "the view outgrew one head budget plus its chunk tables")
        self.assertLess(len(self.model.entries), 100_000)
        self.assertLessEqual(self.metrics["view_block_bytes"], BUDGET)

    async def test_an_abandoned_response_leaves_the_next_one_on_the_same_bytes(self):
        status, headers, partial = await self.drained(START, BLOCK)
        self.assertEqual(status, 206)
        self.assertEqual(len(partial), BLOCK)
        await self.start()
        self.assertEqual(partial, self.body[:BLOCK])
        self.assertEqual(headers.get("etag"), self.headers.get("etag"))
        since = self.source.mark()
        _s2, _h2, body, _e2, _r2 = await self._get(START)
        self.assertEqual(body, self.body)
        self.assertEqual(self.source.offsets_in(self.fx.mdat_end, self.total, since=since), [],
                         "finishing a stopped response read the index again")

    async def test_a_stale_validator_never_splices_the_two_orders(self):
        await self.start()
        status, headers, body = await self.drained(START, BLOCK, if_range='"' + "0" * 24 + '"')
        self.assertEqual(status, 200, "a stale If-Range produced a partial splice")
        self.assertIsNone(headers.get("content-range"))
        self.assertEqual(body, self.model.body(0, BLOCK),
                         "the whole-representation answer was not the view this session is bound to")


class TestOrdinaryFilmStaysStored(_TailRange):
    """A normal film with its index behind the payload is refused and left exactly as stored."""

    def fixture(self) -> Any:
        return ordinary_case()

    async def test_a_film_without_scattering_is_served_as_stored(self):
        status, headers, body, _elapsed, reads = await self._get(START)
        self.assertEqual(status, 206)
        self.assertEqual(len(body), self.total, "the fixture stopped being a small file")
        self.assertEqual(body, self.stored(0, self.total),
                         "an ordinary progressive film was reordered")
        self.assertEqual(body[:self.fx.head_len], self.fx.pre + self.fx.mdat_header,
                         "the stored head was rewritten")
        self.assertEqual([view.state for view in self.views()], ["none"])
        self.assertEqual(self.views()[0].reason, "tail-refused")
        self.assertTrue(reads)
        (_s, off_headers, _b, _e, _r), _bytes = await self.stored_run(START)
        self.assertEqual(headers.get("etag"), off_headers.get("etag"),
                         "a refused file got a validator that 0.8.37 would not have sent")

    async def test_the_refusal_is_paid_for_once(self):
        _status, _headers, _body, _elapsed, first_reads = await self._get(START)
        blocks, trips = self.source.blocks_touched(), self.source.trips
        _s2, _h2, _b2, _e2, _reads2 = await self._get(START)
        self.assertEqual(self.source.blocks_touched(), blocks,
                         "a refused file was fetched for a second time")
        self.assertEqual(self.source.trips, trips, f"the second request re-read the source: {first_reads}")
        self.assertEqual(len(self.views()), 1, "the refusal left more than one file record")

    async def test_the_head_the_decision_read_is_the_head_the_reader_uses(self):
        _status, _headers, _body, _elapsed, reads = await self._get(START)
        self.assertEqual(reads[0][0], 0, "the decision did not start at block zero")
        leading = [off for off, _length in reads if off < BLOCK]
        self.assertEqual(len(leading), len(set(leading)),
                         f"block 0 reached the source {len(leading)} times: {reads}")
        self.assertLessEqual(self.source.bytes_read, self.total + BUDGET,
                             "refusing this file cost more than its whole content plus a budget")


class TestNothingIsViewedWithoutTheConditions(_TailRange):
    """Every gate that holds the first variant back holds the second one back too."""

    def fixture(self) -> Any:
        return key_case()

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.start()
        self.view_etag = self.headers.get("etag")
        self.view_body = self.body
        (_s, off_headers, off_body, _e, _r), _bytes = await self.stored_run(START)
        self.stored_etag = off_headers.get("etag")
        self.stored_body = off_body
        # These gates test what a session with no prior durable binding is served; the baseline
        # view decision above was this same session, so clear its ledger before the cases run.
        playback_view.reset_state(durable=True)

    async def _assert_stored(self, range_header: str, **kwargs) -> None:
        (_s, off_headers, off_body, _e, _r), _stored_bytes = await self.stored_run(range_header)
        status, headers, body, _elapsed, _reads = await self._get(range_header, **kwargs)
        self.assertEqual(status, 206)
        self.assertEqual(body, off_body,
                         f"{kwargs or range_header} was not served as the stored file")
        self.assertEqual(headers.get("etag"), off_headers.get("etag"))
        self.assertNotIn("layout", playback_view.view_stats()["states"])
        self.assertEqual(self.source.offsets_in(self.fx.mdat_end, self.total), [],
                         "the index behind the payload was read for a request that cannot view")

    async def test_flag_off_serves_the_stored_file(self):
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            await self._assert_stored(START)

    async def test_a_read_with_no_session_id_serves_the_stored_file(self):
        await self._assert_stored(START, session_id=None)

    async def test_a_background_read_serves_the_stored_file(self):
        await self._assert_stored(START, role="background")

    async def test_a_probe_window_serves_the_stored_file(self):
        await self._assert_stored(PROBE)

    async def test_a_narrow_seek_before_any_decision_serves_the_stored_file(self):
        # The gate that stayed: a request too small to carry a verdict is answered without judging, and
        # bound so that the verdict a later open start publishes cannot move this reader.
        await self._assert_stored(f"bytes={WINDOW}-{WINDOW + playback_view.SMALL_PROBE_BYTES // 2 - 1}")

    async def test_a_seek_before_any_decision_judges_the_file_it_cannot_know(self):
        """gate38r B2: this case moved out of the gates that hold the view off, into the reads that decide.

        A wide seek at a deep offset used to be answered from the stored file on the assumption that
        whoever asked had started there.  A process that lost the binding cannot tell that apart from a
        player resuming a stream it had been served in view order, and guessing wrong splices two byte
        orders into one playback with no validator involved — so the answer comes from the file, which
        gives a restarted process the same bytes the process it replaced served.
        """
        playback_view.reset_state()
        self.source.requests.clear()
        first, last = WINDOW, 2 * WINDOW
        status, headers, body, _elapsed, _reads = await self._get(f"bytes={first}-{last - 1}")
        self.assertEqual(status, 206)
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1},
                         "a reconnecting seek left the movie undecided")
        self.assertEqual(body, self.model.body(first, last),
                         "a reconnecting seek was answered from the stored file after a view")
        self.assertEqual(headers.get("etag"), self.view_etag,
                         "the recovered representation is not the one the viewer was given before")
        self.assertLessEqual(self.source.bytes_read, (last - first) + BUDGET + BLOCK,
                             "recovering the order cost more than the window plus one head budget")

    async def test_flag_off_serves_the_bytes_the_stored_file_has(self):
        # The comparisons in the cases above are against a real flag-off request of this same file,
        # and that request really is the stored file: head first, mdat announced where it lies.
        self.assertEqual(self.stored_body, self.stored(0, WINDOW))
        self.assertEqual(self.stored_body[:self.fx.head_len], self.fx.pre + self.fx.mdat_header)
        self.assertEqual(self.model.kinds, [b"ftyp", b"free", b"moov", b"mdat"],
                         "the request this control class decided on is not a view")

    async def test_the_bridge_is_not_reached_while_the_flag_is_off(self):
        def boom(**_kwargs):  # pragma: no cover - reaching this line is the failure
            raise AssertionError("the tail bridge ran with the view switched off")

        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}), \
                patch.object(tail_view, "tail_layout", boom):
            status, _headers, body, _elapsed, _reads = await self._get(START)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.stored(0, WINDOW))
        self.assertNotEqual(body, self.view_body)

    async def test_the_conditions_above_are_the_only_thing_that_kept_the_view_off(self):
        # Positive control for the cases above: with every condition present the same request is a
        # view, so none of those assertions passed because the harness never views anything.
        playback_view.reset_state()
        self.source.requests.clear()
        status, headers, body, _elapsed, _reads = await self._get(START)
        self.assertEqual(status, 206)
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})
        self.assertEqual(body, self.view_body)
        self.assertNotEqual(body, self.stored_body)
        self.assertEqual(headers.get("etag"), self.view_etag)
        self.assertNotEqual(self.view_etag, self.stored_etag,
                            "the view and the stored file share one validator")


def _bounds(range_header: str) -> tuple[int, int]:
    first, last = range_header.split("=", 1)[1].split("-")
    return int(first), int(last) + 1


def _tables(data: bytes) -> list[tuple[int, int, list[int]]]:
    """Every chunk offset table in a byte string, as ``(first_entry, width, offsets)``."""
    out: list[tuple[int, int, list[int]]] = []
    for kind, width in ((b"stco", 4), (b"co64", 8)):
        pos = data.find(kind)
        while pos != -1:
            entries = int.from_bytes(data[pos + 8:pos + 12], "big")
            first = pos + 12
            out.append((first, width,
                        [int.from_bytes(data[first + width * k:first + width * (k + 1)], "big")
                         for k in range(entries)]))
            pos = data.find(kind, pos + 1)
    return sorted(out)
