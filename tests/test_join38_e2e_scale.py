"""join38: the index45-scale movie on the production HTTP Range path, with the real layout38 joined.

``test_serve38_e2e_range.py`` proves the *shape* of the answer on a few hundred KiB.  This suite puts
the same request path in front of the scale that ``index45-result.md`` measured: a 3.6 GiB faststart
movie, a 3.2 MB index, 100k chunks, ctts reorder and an ``edts`` shift, whose audio lies 163 MiB away
from the video of the same instant at 45 minutes.  Nothing is written to disk — the source derives each
stored byte from its offset, so the only bytes that ever exist are the ones a request asked for.

The layout implementation is ``resolver/mp4_layout`` itself, not the contract double: the question here
is whether the joined tree decides, proves and serves a file of this shape.  Only what lives outside the
resolver is synthetic (the MTProto source, the message, the account lease, the router); no transport
behaviour on the decision path is stubbed.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE / "fixtures"))

import join38_scale_synth as synth
import test_serve38_e2e_range as e2e
from resolver import mp4_layout, playback_view
from resolver.providers import telegram as tg
from resolver.telegram_stream import ParallelTelegramStreamManager

_Base = e2e._Base
SESSION = e2e.SESSION
OTHER = e2e.OTHER

#: The block size the shipping resolver streams in, not the 16 KiB the shape tests use.
PROD_BLOCK = 512 * 1024
#: The reported position: index45 measured 163.28 MiB between the tracks of one instant here.
DEEP_SECONDS = 2700.0
#: Presentation chunks (0.08 s each) of both tracks that one seek window must cover.
PAIRS = 24
MiB = 1 << 20

_cache: dict[tuple, object] = {}


def _scale(kind: str) -> dict:
    """One movie of this shape per process: deterministic, ~0.4 s of CPU, nothing on disk."""
    key = ("file", kind)
    if key not in _cache:
        pad, ordinary = _shape(kind)
        file = dict(synth.build(moov_pad=pad))
        if ordinary:
            file["head"] = file["prefix"].replace(b"moov", b"mdat", 1)
        _cache[key] = file
    return _cache[key]


def _shape(kind: str) -> tuple[int, bool]:
    return {"deep": (0, False), "ordinary": (0, True), "wide-index": (1_500_000, False)}[kind]


def _view(kind: str):
    """layout38's answer for this head, built here so a test can predict what it must be served."""
    key = ("view", kind)
    if key not in _cache:
        file = _scale(kind)
        _cache[key] = mp4_layout.build_layout(file["prefix"], file["file_size"])
    return _cache[key]


def _placements(kind: str):
    key = ("placements", kind)
    if key not in _cache:
        _cache[key] = synth.virtual_starts(_scale(kind), _view(kind))
    return _cache[key]


def _resident_bytes() -> int:
    """What this process holds in memory right now, rather than the largest it ever was.

    ``ru_maxrss`` is a lifetime high-water mark, so on a process that synthesised a 3.6 GiB layout it
    would charge the fixture's scratch memory to a single window of playback and say nothing about it.
    """
    with open("/proc/self/statm", "rb") as handle:
        return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


class _LazyBytes:
    """The stored file as a sequence, computed from the offset: 3.6 GiB is never materialised."""

    def __init__(self, file: dict) -> None:
        self.file = file

    def __len__(self) -> int:
        return self.file["file_size"]

    def __getitem__(self, item) -> bytes:
        if not isinstance(item, slice) or item.step not in (None, 1):
            raise TypeError("the scale fixture is addressed by byte range only")
        start = max(0, int(item.start or 0))
        stop = min(len(self), len(self) if item.stop is None else int(item.stop))
        return _stored(self.file, start, max(0, stop - start))


def _stored(file: dict, offset: int, length: int) -> bytes:
    """The stored bytes of one range, with the head replaced if this shape carries another one."""
    head = file.get("head")
    if head is None or offset >= len(head):
        return synth.source_bytes(file, offset, length)
    out = bytearray()
    pos, remaining = int(offset), int(length)
    while remaining > 0:
        take = min(remaining, len(head) - pos)
        if take <= 0:
            out += synth.source_bytes(file, pos, remaining)
            break
        out += head[pos:pos + take]
        pos, remaining = pos + take, remaining - take
    return bytes(out)


class _ScaleSource:
    """The MTProto side: every read is recorded, and a whole-file pull is refused out loud."""

    def __init__(self, file: dict) -> None:
        self.file = file
        self.requests: list[tuple[int, int]] = []
        self.gate: asyncio.Event | None = None
        self.gate_at: set[int] = set()

    async def fetch(self, offset: int, length: int) -> bytes:
        offset, length = int(offset), int(length)
        if length <= 0:
            raise AssertionError(f"an empty read at {offset} was planned")
        if offset + length > self.file["file_size"]:
            raise AssertionError(f"a read walked past the declared size: {offset}+{length}")
        self.requests.append((offset, length))
        if self.gate is not None and offset in self.gate_at:
            await self.gate.wait()
        return _stored(self.file, offset, length)

    async def sequential(self, offset: int, length) -> bytes:
        if length is None or int(length) > 8 * MiB:
            raise AssertionError(f"the sequential path tried to pull {length} B from {offset}")
        return await self.fetch(offset, int(length))

    @property
    def bytes_read(self) -> int:
        return sum(length for _off, length in self.requests)


class _Scale(_Base):
    """One request path at index45 scale; the file, the source and the machinery come from here."""

    layout = "real"
    #: ``deep`` — the qualifying movie, ``ordinary`` — mdat where moov should be, ``wide-index`` — a
    #: head past the prefix budget.
    shape = "deep"

    # ------------------------------------------------------------------ the fixture

    def _load_double(self):
        """Nothing here is described with the contract double: this suite plays the real layout38."""
        return None

    def _build_file(self) -> dict:
        file = dict(_scale(self.shape))
        file["bytes"] = _LazyBytes(file)
        file["runs"] = {"head": (0, file["head_len"])}
        return file

    def _build_source(self) -> _ScaleSource:
        return _ScaleSource(self.file)

    def _build_manager(self) -> ParallelTelegramStreamManager:
        return ParallelTelegramStreamManager(
            workers=3, global_workers=6, block_size=PROD_BLOCK, read_ahead_bytes=3 * PROD_BLOCK,
            max_cache_bytes=64 * MiB, cache_ttl_seconds=300.0,
            download_timeout_seconds=30.0, timeout_retries=0, error_retries=0)

    # ------------------------------------------------------------------ predictions

    @property
    def layout_obj(self):
        return _view(self.shape)

    @property
    def head(self) -> bytes:
        return bytes(self.layout_obj.header)

    @property
    def vstarts(self) -> dict:
        return _placements(self.shape)

    def _view_bytes(self, start: int, length: int) -> bytes:
        """What this Range must return: the rewritten head, then the payload in presentation order."""
        end = start + length
        out = bytearray()
        if start < len(self.head):
            out += self.head[start:min(end, len(self.head))]
        if end > len(self.head):
            for phys, count in self.layout_obj.iter_spans(max(start, len(self.head)), end):
                out += synth.source_bytes(self.file, phys, count)
        return bytes(out)

    def _instant(self, seconds: float) -> tuple[int, int, int]:
        """``(presentation chunk, stored video offset, stored audio offset)`` at that moment."""
        chunk = int(seconds / synth.CHUNK_SECONDS)
        return (chunk, int(self.file["starts"][synth.VIDEO][chunk]),
                int(self.file["starts"][synth.AUDIO][chunk]))

    def _window_at(self, chunk: int, pairs: int = PAIRS) -> tuple[int, int]:
        """Virtual span holding both tracks of ``pairs`` consecutive instants."""
        rows = sorted([(int(self.vstarts[t][k]), int(self.file["sizes"][t][k]))
                       for k in range(chunk, chunk + pairs)
                       for t in (synth.VIDEO, synth.AUDIO)])
        begin = rows[0][0]
        return begin, max(off + size for off, size in rows) - begin

    def _planned_reads(self, begin: int, length: int) -> list[tuple[int, int]]:
        """The provider reads this virtual window needs, computed with production's own planner.

        The deep-seek cost assertions quote this instead of a constant: a window is served one virtual
        block at a time, and each block's spans are joined into maximal runs, so the number and the
        byte total of the reads follows from the layout rather than from the length asked for.
        """
        out: list[tuple[int, int]] = []
        for blk in range(begin // PROD_BLOCK, (begin + length - 1) // PROD_BLOCK + 1):
            off = blk * PROD_BLOCK
            out.extend(playback_view._physical_runs(playback_view._spans(
                self.layout_obj, off, min(off + PROD_BLOCK, self.total), total=self.total)))
        return out

    def _stored_hull(self, chunk: int, pairs: int) -> int:
        """Stored bytes one Range would have to cover to hold both tracks of ``pairs`` instants."""
        spans = [(int(self.file["starts"][t][k]), int(self.file["sizes"][t][k]))
                 for t in (synth.VIDEO, synth.AUDIO) for k in range(chunk, chunk + pairs)]
        return max(off + size for off, size in spans) - min(off for off, _size in spans)

    @staticmethod
    def _range(start: int, length: int) -> str:
        return f"bytes={start}-{start + length - 1}"

    # ------------------------------------------------------------------ partial reads

    async def _open_start(self, session_id: str = SESSION, blocks: int = 2) -> bytes:
        """The read a player really makes first: an open-ended request, then a stop."""
        response = await self._response("bytes=0-", session_id=session_id)
        return await self._head_of(response, blocks)

    async def _head_of(self, response, blocks: int = 2) -> bytes:
        parts: list[bytes] = []
        seen = 0
        async for chunk in response.body_iterator:
            parts.append(chunk)
            seen += len(chunk)
            if seen >= blocks * PROD_BLOCK:
                break
        await self._close(response)
        return b"".join(parts)

    async def _close(self, response) -> None:
        aclose = getattr(getattr(response, "body_iterator", None), "aclose", None)
        if callable(aclose):
            await aclose()

    def _stats(self) -> dict:
        return playback_view.view_stats()


class TestDeepSeekAtScale(_Scale):
    """The P0 claim at the measured scale: a seek to 45 minutes plays one instant per window."""

    async def test_the_two_tracks_of_one_instant_arrive_as_one_contiguous_window(self):
        await self._open_start()
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk)
        since = len(self.source.requests)
        started = time.monotonic()
        status, headers, body, _elapsed, _reads = await self._get(self._range(begin, length))
        new = self.source.requests[since:]
        took = time.monotonic() - started
        planned = self._planned_reads(begin, length)
        own_bytes = sum(count for _off, count in planned)
        fetched = sum(count for _off, count in new)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + length - 1}/{self.total}")
        self.assertEqual(int(headers["content-length"]), length)
        self.assertEqual(body, self._view_bytes(begin, length),
                         "the served window is not the presentation order layout38 describes")
        # Every run the planner derives for the blocks this window lands on was read, and nothing
        # else was: the 163 MiB of stored distance between the two tracks is a fact about the file,
        # not a cost the viewer pays.  The bound is the plan itself rather than a multiple of it.
        self.assertEqual(sorted(new), sorted(planned),
                         f"the seek cost {len(new)} reads for {len(planned)} planned: "
                         f"{sorted(set(new) ^ set(planned))[:4]}")
        self.assertEqual(fetched, own_bytes,
                         f"a window planned at {own_bytes} B cost {fetched} B from the source")
        self.assertLessEqual(fetched, length + 2 * PROD_BLOCK,
                             f"a {length} B window of {len(planned)} runs cost {fetched} B")
        self.assertLess(fetched * 20, self._stored_hull(chunk, PAIRS),
                         "the view costs no materially less than the stored span it replaces")
        self.assertLess(took, 3.0, f"the deep seek took {took:.2f}s")

    async def test_the_same_range_of_the_stored_file_is_the_defect(self):
        """Before: those addresses name another moment, and both tracks of this one are elsewhere."""
        chunk, pv, pa = self._instant(DEEP_SECONDS)
        self.assertGreater(abs(pv - pa) // MiB, 100,
                           "the fixture stopped modelling the measured separation")
        begin, length = self._window_at(chunk, 12)
        hull = self._stored_hull(chunk, 12)
        self.assertGreater(hull // MiB, 100,
                           f"the stored span of 12 instants fell to {hull // MiB} MiB")
        self.assertLess(length * 60, hull,
                       f"the view window ({length} B) is no shorter than the stored span ({hull} B)")
        _s, _h, stored, _e, reads = await self._stored(self._range(begin, length))
        self.assertEqual(stored, self.file["bytes"][begin:begin + length])
        seen, pos = [], begin
        while pos < begin + length:
            found = synth.chunk_at(self.file, pos)
            self.assertIsNotNone(found, "the window left the media area")
            seen.append((found[0], found[1]))
            pos = found[2] + found[3]
        for track in (synth.VIDEO, synth.AUDIO):
            self.assertNotIn(
                (track, chunk), seen,
                f"a stored read of the view's addresses yielded track {track} of the asked-for instant")
        blocks = list(range(begin // PROD_BLOCK, (begin + length - 1) // PROD_BLOCK + 1))
        self.assertEqual(reads[:len(blocks)],
                         [(blk * PROD_BLOCK, PROD_BLOCK) for blk in blocks],
                         f"the stored path did not read its own whole blocks: {reads[:4]}")
        self.assertLessEqual(len(reads), len(blocks) + 3,
                             f"a {length} B stored Range cost {len(reads)} reads")
        self.assertEqual(self._stats(), {"file_views": 0, "pins": 0, "retained_bytes": 0,
                                         "states": {}}, "the flag was consulted while switched off")

    async def test_every_delivered_sample_matches_the_source_and_the_track_tables(self):
        await self._open_start()
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk)
        _s, _h, body, _e, _r = await self._get(self._range(begin, length))
        tags = synth.read_tags(self.file, body, virtual_start=begin, vstarts=self.vstarts)
        checked = synth.check_samples(self.file, body, tags, virtual_start=begin)
        self.assertGreaterEqual(len(tags), 2 * PAIRS - 2,
                                f"only {len(tags)} chunks arrived for {PAIRS} instants")
        self.assertEqual([t for t in tags if t["misplaced"]], [],
                         "a chunk landed where the rewritten index does not say it lives")
        self.assertGreaterEqual(checked, 4 * PAIRS,
                                f"only {checked} samples were compared against the stored bytes")
        self.assertEqual((tags[0]["track"], tags[0]["index"]), (synth.VIDEO, chunk),
                         "the window did not open on the requested instant")
        for track in (synth.VIDEO, synth.AUDIO):
            rows = [t for t in tags if t["track"] == track]
            self.assertEqual([t["index"] for t in rows],
                             list(range(chunk, chunk + len(rows))),
                             f"track {track} skipped or repeated chunks in the served order")
            dts = [dts for t in rows for (_s, dts, _p) in t["table"]]
            self.assertEqual(dts, sorted(dts), f"track {track} lost its decode order")
            # A chunk's own sample order is the ``ctts`` reorder of the file, which ``check_samples``
            # compares against the source row by row: the view orders chunks, never samples, so the
            # presentation claim is that consecutive chunks start later on the timeline.
            leading = [t["table"][0][2] for t in rows]
            self.assertEqual(leading, sorted(leading),
                             f"track {track} arrived out of presentation order")
        video = [t for t in tags if t["track"] == synth.VIDEO]
        audio = [t for t in tags if t["track"] == synth.AUDIO]
        self.assertEqual([t["index"] for t in audio][:len(video)],
                         [t["index"] for t in video][:len(audio)],
                         "the audio in the window is not the audio of the same instants")
        first_pts = synth.sample_seconds(synth.VIDEO, video[0]["index"])[0][1]
        last_pts = synth.sample_seconds(synth.VIDEO, video[-1]["index"])[-1][1]
        self.assertAlmostEqual(last_pts - first_pts,
                               (video[-1]["index"] - video[0]["index"]) * synth.CHUNK_SECONDS,
                               places=6)

    async def test_a_window_inside_an_already_fetched_region_costs_no_new_read(self):
        await self._open_start()
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk)
        _s, _h, _b, _e, first = await self._get(self._range(begin, length))
        covered = [(off, off + count) for off, count in first]
        _s2, _h2, again, _e2, after = await self._get(self._range(begin, length // 2))
        self.assertEqual(again, self._view_bytes(begin, length // 2))
        fresh = [req for req in after[len(first):]
                 if not any(lo <= req[0] < hi for lo, hi in covered)]
        self.assertEqual(fresh, [], f"a re-read of cached bytes went to the source: {fresh}")

    async def test_successive_seeks_never_cost_more_than_the_first_one(self):
        """Four seeks in one session: each pays for its own blocks, and the return trip pays least.

        The number of reads a seek costs is not a constant: the transport works in whole 512 KiB
        blocks, so a window that happens to straddle three of them needs more runs than one that fits
        in two (measured: 26 runs across three blocks against 17 across two, for windows of the same
        790 kB).  What the planner reports before the request is therefore the bound, and what must
        not grow as the session goes on is the cost of a same-sized window: back at ten minutes after
        a trip to an hour, the seek still pays one window's blocks and never the head again.
        """
        await self._open_start()
        costs = []
        for seconds in (DEEP_SECONDS, 1200.0, 3600.0, 600.0):
            chunk, _pv, _pa = self._instant(seconds)
            begin, length = self._window_at(chunk, 12)
            since = len(self.source.requests)
            _s, _h, body, _e, _r = await self._get(self._range(begin, length))
            self.assertEqual(body, self._view_bytes(begin, length),
                             f"the seek to {seconds:.0f}s was not the view's own bytes")
            new = self.source.requests[since:]
            planned = self._planned_reads(begin, length)
            own_bytes = sum(count for _off, count in planned)
            fetched = sum(count for _off, count in new)
            # The reads of a seek are exactly the runs of its own blocks: none of its plan missing,
            # none beyond it, and no byte of the head.
            self.assertEqual(sorted(new), sorted(planned),
                             f"the seek to {seconds:.0f}s cost {len(new)} reads for "
                             f"{len(planned)} planned: {sorted(set(new) ^ set(planned))[:4]}")
            self.assertEqual(fetched, own_bytes,
                             f"the seek to {seconds:.0f}s fetched {fetched} B for a plan of "
                             f"{own_bytes} B")
            self.assertLessEqual(fetched, length + 2 * PROD_BLOCK,
                                 f"the seek to {seconds:.0f}s cost {fetched} B for a {length} B window")
            self.assertEqual([off for off, _c in new if off < len(self.head)], [],
                             f"the seek to {seconds:.0f}s re-read the head")
            costs.append((len(new), fetched, length))
        first_rows, first_bytes, _first_length = costs[0]
        self.assertTrue(all(fetched <= first_bytes + 2 * PROD_BLOCK
                            for _r, fetched, _l in costs),
                        f"a later seek cost more bytes than the first: {costs}")
        # The comparable pair is the first seek and the return to an earlier moment: two windows of
        # the same ~790 kB, so their costs per served byte are comparable and the return must not pay
        # for the round trip it just made.  The 1200 s seek is excluded on purpose -- its window
        # straddles three blocks, which its exact plan above already says.
        rate = [fetched * 1000 // window for (_r, fetched, window) in costs]
        self.assertLessEqual(rate[3], rate[0] * 105 // 100,
                             f"the seek back to 600 s pays more per served byte than the first: "
                             f"milli-bytes per byte {rate} for {costs}")
        self.assertLessEqual(costs[3][0], first_rows + 2,
                             f"the seek back to 600 s costs more reads than the first: {costs}")
        self.assertEqual(self._stats()["states"], {"layout": 1},
                         "a second decision ran during one session")


class TestSondesAndOpenStart(_Scale):
    """HEAD, one-byte sondes and the open-ended start, at a scale where a mistake costs gigabytes."""

    async def test_microsondes_cost_only_their_own_bytes_and_disqualify_nothing(self):
        head = await self._response(None, method="HEAD", session_id=SESSION)
        self.assertEqual(head.status_code, 200)
        self.assertEqual(int(head.headers["content-length"]), self.total)
        self.assertEqual(getattr(head, "body", b"") or b"", b"")
        self.assertEqual(self.source.requests, [], "a HEAD read the file")
        for spec, want in (("bytes=0-0", 1), ("bytes=0-1", 2)):
            self.source.requests.clear()
            status, headers, body, _e, _r = await self._get(spec, session_id=OTHER)
            self.assertEqual(status, 206)
            self.assertEqual(body, self.file["bytes"][0:want])
            self.assertEqual(headers.get("content-range"), f"bytes 0-{want - 1}/{self.total}")
            self.assertEqual([req[1] for req in self.source.requests], [want],
                             f"{spec} cost {self.source.bytes_read} bytes from the source")
            self.assertIsNone(headers.get("etag"), "a sonde was handed a view validator")
        self.assertNotIn("|v38:", str(list(self.mgr._cache)))
        self.assertEqual(self._stats()["file_views"], 0,
                         "a one-byte sonde recorded a judgement about the whole file")
        response = await self._response("bytes=0-", session_id="join38fresh0001")
        self.assertTrue(response.headers.get("etag"),
                        "the first qualifying request published no validator")
        first = await self._head_of(response, 1)
        self.assertEqual(first, self.head[:len(first)],
                         "the movie was never qualified for the viewer that asked properly")

    async def test_the_open_start_declares_the_whole_file_and_leads_with_the_rewritten_head(self):
        started = time.monotonic()
        response = await self._response("bytes=0-")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.headers.get("content-range"),
                         f"bytes 0-{self.total - 1}/{self.total}")
        self.assertEqual(int(response.headers["content-length"]), self.total,
                         "an open-ended request was answered with a truncated length")
        self.assertEqual(response.headers.get("accept-ranges"), "bytes")
        self.assertTrue(response.headers.get("etag"),
                        "the request that decided the view published no validator")
        first = await self._head_of(response, 2)
        self.assertEqual(first, self.head[:len(first)],
                         "the open start did not begin with the rewritten head")
        self.assertNotEqual(first, self.file["bytes"][:len(first)],
                            "the view was served as stored bytes: nothing was integrated")
        self.assertLess(time.monotonic() - started, 6.0,
                        "answering the start took unbounded time")
        changed = sum(1 for a, b in zip(self.file["prefix"], self.head) if a != b)
        self.assertGreater(changed, 0, "the rewritten head does not differ from the stored one")
        self.assertEqual(len(self.head), len(self.file["prefix"]),
                         "the head changed length, so every payload byte shifted")

    async def test_a_cancelled_start_is_served_again_without_a_second_head_download(self):
        response = await self._response("bytes=0-")
        await self._head_of(response, 2)
        after_cancel = len(self.source.requests)
        again = await self._response(self._range(0, 3 * PROD_BLOCK), session_id=SESSION)
        body = await self._head_of(again, 3)
        self.assertEqual(body, self._view_bytes(0, len(body)))
        self.assertEqual([req for req in self.source.requests[after_cancel:]
                          if req[0] < self.head_len], [],
                         "cancellation made the session read its head from the source again")


class TestContinuityOfRepresentation(_Scale):
    """One session, one representation: validators, If-Range, concurrency, and what is retained."""

    async def test_a_stale_validator_returns_the_bound_representation_whole(self):
        await self._open_start()
        _s, headers, _b, _e, _r = await self._get(self._range(0, 4096), session_id=SESSION)
        etag = headers.get("etag")
        self.assertTrue(etag, "a bound view was served without a validator")
        self.assertEqual(etag, playback_view.session_etag(ref=e2e.REF, total=self.total,
                                                          session_id=SESSION),
                         "the response validator is not the one the binding publishes")
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk, 4)
        status, whole_headers, _body, _e2, _r2 = await self._get(self._range(begin, length),
                                                                if_range='"join38-stale"',
                                                                session_id=SESSION)
        self.assertEqual(status, 200, "a stale validator was answered with a spliced range")
        self.assertEqual(int(whole_headers["content-length"]), self.total)
        self.assertIsNone(whole_headers.get("content-range"))
        self.assertEqual(whole_headers.get("etag"), etag)

    async def test_two_receivers_of_one_window_cost_one_download(self):
        await self._open_start()
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk, 8)
        before = len(self.source.requests)
        first, second = await asyncio.gather(
            self._get(self._range(begin, length), session_id=SESSION),
            self._get(self._range(begin, length), session_id=OTHER))
        spent = self.source.requests[before:]
        self.assertEqual(first[2], second[2])
        self.assertEqual(first[2], self._view_bytes(begin, length))
        self.assertEqual(first[1].get("etag"), second[1].get("etag"))
        # Two viewers, one block window: the plan is the same list of physical runs either way, so the
        # second reader attaches to the fetch already in flight instead of asking the source for those
        # bytes again.  This is the whole-window plan, block by block, not a guessed constant.
        planned = self._planned_reads(begin, length)
        self.assertEqual(sorted(spent), sorted(planned),
                         f"two receivers cost {len(spent)} reads where {len(planned)} suffice")
        self.assertEqual(self._stats()["states"], {"layout": 1}, "two decisions ran for one file")

    async def test_the_registry_bounds_what_a_long_session_can_hold(self):
        await self._open_start()
        stats = self._stats()
        held = list(playback_view._REGISTRY._views.values())
        self.assertEqual(len(held), 1, "one file was decided more than once")
        self.assertLessEqual(held[0].head_len, playback_view.CONTRACT_PREFIX_CEILING,
                             "more than one head is retained for one file")
        # The head is not the whole entry: what the layout keeps on top of it belongs to the same
        # decision, so the registry's figure is that sum and nothing else.
        self.assertEqual(stats["retained_bytes"], held[0].retained_bytes,
                         "the retained figure is not the cost of the view that is really held")
        self.assertEqual(stats["file_views"], 1)
        self.assertLessEqual(stats["pins"], 2)
        self.assertEqual(stats["states"], {"layout": 1})

    async def test_a_session_that_saw_stored_bytes_is_never_switched_underneath(self):
        """The mixing hole, closed by the record: a probe first, somebody else's verdict after, one session.

        The deep-seek-first shape of this test is what ``gate38r`` B2 rejected: a first read at an offset
        is not evidence that the viewer started in the stored order, only that this process cannot tell,
        so it is judged from the file instead (``test_a_reconnecting_seek_joins_the_files_view``).  A read
        too narrow to carry a verdict is still answered from the stored file, and that binding is what
        holds the session afterwards.
        """
        sid = "join38stored0001"
        _s, headers, probe, _e, _r = await self._get(self._range(0, 4096), session_id=sid)
        self.assertEqual(probe, self.file["bytes"][:4096])
        self.assertIsNone(headers.get("etag"), "a session served stored bytes got a view validator")
        await self._open_start(session_id=OTHER)      # another viewer proves the view for this movie
        self.assertEqual(self._stats()["states"], {"layout": 1})
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk, 4)
        _s2, h2, body, _e2, _r2 = await self._get(self._range(begin, length), session_id=sid)
        self.assertEqual(body, self.file["bytes"][begin:begin + length],
                         "the same session was moved onto the view between two requests")
        self.assertIsNone(h2.get("etag"))

    async def test_a_reconnecting_seek_joins_the_files_view_instead_of_guessing_stored(self):
        """gate38r B2: a seek into a movie this process knows nothing about is recovered, not assumed."""
        sid = "join38resume0001"
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk, 4)
        self.assertGreater(length, playback_view.SMALL_PROBE_BYTES,
                           "the window stopped being one that can carry a verdict")
        self.assertLess(length, self.file["head_len"],
                        "the window now holds the index, so this stopped being a bounded seek")
        spent_before = self.source.bytes_read
        _s, headers, body, _e, _r = await self._get(self._range(begin, length), session_id=sid)
        self.assertEqual(body, self._view_bytes(begin, length),
                         "a reconnecting seek was answered from the stored file after a view")
        self.assertEqual(headers.get("etag"),
                         playback_view.session_etag(ref=e2e.REF, total=self.total, session_id=sid))
        self.assertEqual(self._stats()["states"], {"layout": 1})
        # The verdict is bought with the operator's head budget, never with the window: at this offset the
        # requested bytes cannot contain the index at any size, so the bound that stops a bounded *start*
        # from prefetching would leave a reconnecting viewer spliced.  One head, then ordinary payload.
        self.assertLessEqual(self.source.bytes_read - spent_before,
                             length + playback_view.prefix_budget_bytes() + 2 * PROD_BLOCK,
                             "recovering the order cost more than one head budget plus the window")
        _s2, _h2, head, _e2, _r2 = await self._get(self._range(0, 4096), session_id=sid)
        self.assertEqual(head, self.head[:4096],
                         "the recovered session was served stored bytes for its next request")


class TestOrdinaryMoov(_Scale):
    """A representative ordinary moov: mdat announced where moov should be, as packagers write it."""

    shape = "ordinary"

    async def test_an_ordinary_moov_is_declined_once_and_costs_the_head_only(self):
        _s, headers, body, _e, reads = await self._get(self._range(0, PROD_BLOCK))
        self.assertEqual(body, self.file["bytes"][:PROD_BLOCK])
        self.assertIsNone(headers.get("etag"), "an ordinary movie was given a view validator")
        self.assertEqual(self._stats()["states"], {"none": 1})
        self.assertNotIn("|v38:", str(list(self.mgr._cache)))
        self.assertLessEqual(len([r for r in reads if r[0] < self.head_len]), 2,
                             f"a rejected head was read {len(reads)} times")
        before = len(self.source.requests)
        _s2, _h2, body2, _e2, after = await self._get(self._range(PROD_BLOCK, PROD_BLOCK),
                                                      session_id=OTHER)
        self.assertEqual(body2, self.file["bytes"][PROD_BLOCK:2 * PROD_BLOCK])
        self.assertEqual(len(after[:before]), before,
                         "the decided file was probed again for the next viewer")


class _WideIndex(_Scale):
    shape = "wide-index"


class TestOversizedIndex(_WideIndex):
    async def test_an_index_larger_than_the_budget_is_read_only_up_to_the_budget(self):
        self.assertGreater(len(self.file["prefix"]), playback_view.CONTRACT_PREFIX_CEILING,
                           "the fixture no longer exceeds the prefix budget")
        # The request has to be at least as wide as the budget, or the hunt stops on the caller's
        # window instead of on the budget and says nothing about the file (see the bounded start).
        window = playback_view.CONTRACT_PREFIX_CEILING
        _s, headers, body, _e, _r = await self._get(self._range(0, window))
        self.assertEqual(self.source.bytes_read, window,
                         f"{self.source.bytes_read} B were read hunting for a head outside its budget")
        self.assertEqual(len(self.source.requests), window // PROD_BLOCK,
                         "the head hunt did not stop on block boundaries")
        self.assertEqual(body, self.file["bytes"][:window],
                         "an over-budget head was served as anything but the stored bytes")
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(self._stats()["states"], {"none": 1},
                         "a head that outgrew the budget was left undecided")
        before = len(self.source.requests)
        _s2, _h2, body2, _e2, after = await self._get(self._range(PROD_BLOCK, PROD_BLOCK),
                                                      session_id=OTHER)
        self.assertEqual(body2, self.file["bytes"][PROD_BLOCK:2 * PROD_BLOCK])
        self.assertEqual(len(after), before,
                         "the refused file was probed again for the next viewer")


class TestBoundedFirstRequest(_Scale):
    """A start request smaller than the head says nothing about the file and must not decide it."""

    async def test_a_window_under_the_head_length_leaves_the_movie_decidable(self):
        window = 1 * MiB
        self.assertLess(window, len(self.file["prefix"]),
                        "the fixture head shrank, so this no longer tests a bounded start")
        _s, headers, body, _e, _r = await self._get(self._range(0, window), session_id=SESSION)
        self.assertEqual(body, self.file["bytes"][:window])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(self._stats()["file_views"], 1, "no decision was even attempted")
        self.assertNotEqual(self._stats()["states"].get("none"), 1,
                            "a bounded request became a permanent judgement about the file")
        self.assertEqual(self._stats()["pins"], 1, "the bounded reader was not bound to stored bytes")
        response = await self._response("bytes=0-", session_id=OTHER)
        self.assertTrue(response.headers.get("etag"),
                        "a bounded first request made the file unviewable for the next viewer")
        first = await self._head_of(response, 1)
        self.assertEqual(first, self.head[:len(first)])


class TestNoRegressionElsewhere(_Scale):
    """The rest of the transport: other roles, no session, the flag off, no block machinery."""

    async def test_a_background_read_is_left_entirely_alone(self):
        _s, headers, body, _e, _r = await self._get(self._range(0, PROD_BLOCK), role="background")
        self.assertEqual(body, self.file["bytes"][:PROD_BLOCK])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(self._stats(), {"file_views": 0, "pins": 0, "retained_bytes": 0,
                                         "states": {}})

    async def test_a_read_without_a_session_id_is_left_entirely_alone(self):
        # No decision, no head hunt, no reordered byte and no record of its own (ttl38): a reader that
        # cannot name itself is served the stored file and is forgotten the moment the bytes go out.
        _s, headers, body, _e, _r = await self._get(self._range(0, PROD_BLOCK), session_id=None)
        self.assertEqual(body, self.file["bytes"][:PROD_BLOCK])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(self._stats(), {"file_views": 0, "pins": 0, "retained_bytes": 0,
                                         "states": {}})

    async def test_with_the_flag_off_the_response_is_the_shipped_one_and_the_registry_is_empty(self):
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            chunk, _pv, _pa = self._instant(DEEP_SECONDS)
            begin, length = self._window_at(chunk, 8)
            _s, headers, body, _e, reads = await self._get(self._range(begin, length))
        self.assertEqual(body, self.file["bytes"][begin:begin + length])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(self._stats(), {"file_views": 0, "pins": 0, "retained_bytes": 0,
                                         "states": {}})
        self.assertNotIn("|v38:", str(list(self.mgr._cache)))
        self.assertLessEqual(len(reads), 3)

    async def test_the_view_never_starts_without_the_block_machinery(self):
        """Parallel streaming off is an operator decision the view has to respect."""
        length = 4 * PROD_BLOCK
        with patch.object(tg, "_is_parallel_stream_enabled", lambda: False):
            _s, headers, body, _e, reads = await self._get(self._range(0, length),
                                                           session_id=SESSION)
            stats_off = self._stats()
        self.assertEqual(body, self.file["bytes"][:length])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(stats_off["file_views"], 0,
                         "a layout decision started on a transport with no block machinery")
        self.assertEqual(len(reads), 1, f"the parallel-off path cost {len(reads)} source reads")


class TestBudgetIsKept(_Scale):
    """The promise the whole design rests on: one budget per window, and a bounded process."""

    async def test_one_instant_of_playback_costs_one_window_and_no_second_budget(self):
        await self._open_start()
        chunk, _pv, _pa = self._instant(DEEP_SECONDS)
        begin, length = self._window_at(chunk, PAIRS)
        before_source = self.source.bytes_read
        resident = _resident_bytes()
        _s, _h, body, _e, _r = await self._get(self._range(begin, length))
        spent = self.source.bytes_read - before_source
        self.assertEqual(len(body), length)
        self.assertLessEqual(spent, length + 2 * PROD_BLOCK,
                             f"playing {length} B of presentation cost {spent} B of source")
        held = sum(len(piece) for entry in self.mgr._cache.values()
                   for piece in getattr(entry, "blocks", {}).values())
        self.assertLessEqual(held, 64 * MiB, f"the block cache holds {held // MiB} MiB")
        # What one window leaves behind, not the lifetime peak of a process that built a 3.6 GiB
        # index: a window is ~1.5 MiB of media, so anything past a few blocks is retention.
        growth = _resident_bytes() - resident
        self.assertLess(growth, 32 * MiB, f"one window of playback kept {growth // MiB} MiB")
        held = list(playback_view._REGISTRY._views.values())
        self.assertEqual(len(held), 1, "one window decided more than one file")
        self.assertLessEqual(held[0].head_len, playback_view.CONTRACT_PREFIX_CEILING,
                             "the registry holds more than the head budget it was given")
        self.assertLessEqual(self._stats()["retained_bytes"],
                             held[0].head_len + playback_view.layout_table_bytes(held[0].layout),
                             "the registry holds more than the one view it decided")


if __name__ == "__main__":
    unittest.main()
