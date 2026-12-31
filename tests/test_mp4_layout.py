"""Contract tests for resolver.mp4_layout (layout38).

Every fixture is a synthetic head.  ``build_layout`` only ever sees a prefix and a file
size, so an index here can describe gigabytes of media without any of it existing; the one
suite that compares real bytes lowers the scattering floors, and says so at the call site.
"""

from __future__ import annotations

import array
import contextlib
import random
import re
import time
import unittest
from typing import ClassVar
from unittest import mock

from resolver import mp4_layout

MOVIE_TS = 1000
RATE = 0x00010000


# --------------------------------------------------------------------------- #
# box writers, laid out as ISO/IEC 14496-12 numbers them
def u32(value: int) -> bytes:
    return value.to_bytes(4, "big")


def i16(value: int) -> bytes:
    return value.to_bytes(2, "big", signed=True)


def box(kind: bytes, payload: bytes) -> bytes:
    return u32(len(payload) + 8) + kind + payload


def fullbox(kind: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return box(kind, bytes([version]) + flags.to_bytes(3, "big") + payload)


def mvhd(duration: int, timescale: int = MOVIE_TS) -> bytes:
    return fullbox(b"mvhd", b"\0" * 8 + u32(timescale) + u32(duration) + b"\0" * 72)


def tkhd(duration: int, *, version: int = 0, flags: int = 3, layer: int = 0,
         group: int = 0, track_id: int = 1, volume: int = 0) -> bytes:
    if version == 1:
        lead = b"\0" * 16 + u32(track_id) + b"\0" * 4 + duration.to_bytes(8, "big")
    else:
        lead = b"\0" * 8 + u32(track_id) + b"\0" * 4 + u32(duration)
    return fullbox(b"tkhd", lead + b"\0" * 8 + i16(layer) + i16(group) + i16(volume)
                   + b"\0" * 2 + b"\0" * 36 + u32(0) + u32(0), version=version, flags=flags)


def mdhd(timescale: int, duration: int, *, version: int = 0) -> bytes:
    if version == 1:
        body = b"\0" * 16 + u32(timescale) + duration.to_bytes(8, "big") + b"\0" * 4
    else:
        body = b"\0" * 8 + u32(timescale) + u32(duration) + b"\0" * 4
    return fullbox(b"mdhd", body, version=version)


def hdlr(handler: bytes) -> bytes:
    return fullbox(b"hdlr", b"\0" * 4 + handler + b"\0" * 12 + b"\0")


def mhdr(handler: bytes) -> bytes:
    return fullbox(b"vmhd", b"\0" * 8) if handler == b"vide" else fullbox(b"smhd", b"\0" * 4)


def dinf(*, external: bool = False, entries: int = 1, flags: int = 1,
         kind: bytes = b"url ") -> bytes:
    entry = fullbox(kind, b"", flags=0 if external else 1)
    if external:
        entry = box(kind, b"\0\0\0\0" + b"https://elsewhere")
    return box(b"dinf", fullbox(b"dref", u32(entries) + entry, flags=flags))


def stsd(codec: bytes, *, entries: int = 1) -> bytes:
    return fullbox(b"stsd", u32(entries) + box(codec, b"\0" * 8))


def stts(runs: list[tuple[int, int]]) -> bytes:
    return fullbox(b"stts", u32(len(runs))
                   + b"".join(u32(count) + u32(delta) for count, delta in runs))


def ctts(runs: list[tuple[int, int]], *, version: int = 0) -> bytes:
    return fullbox(b"ctts", u32(len(runs))
                   + b"".join(u32(count) + offset.to_bytes(4, "big", signed=True)
                              for count, offset in runs),
                   version=version)


def stsc(runs: list[tuple[int, int, int]]) -> bytes:
    return fullbox(b"stsc", u32(len(runs)) + b"".join(u32(a) + u32(b) + u32(c)
                                                     for a, b, c in runs))


def stsz(sizes: list[int], *, fixed: int = 0) -> bytes:
    return fullbox(b"stsz", u32(fixed) + u32(len(sizes))
                   + b"".join(u32(size) for size in sizes))


def stsz_fixed(size: int, count: int) -> bytes:
    return fullbox(b"stsz", u32(size) + u32(count))


def stco(offsets: list[int]) -> bytes:
    return fullbox(b"stco", u32(len(offsets)) + b"".join(u32(off) for off in offsets))


def co64(offsets: list[int]) -> bytes:
    return fullbox(b"co64", u32(len(offsets)) + b"".join(off.to_bytes(8, "big")
                                                        for off in offsets))


def stss(numbers: list[int]) -> bytes:
    return fullbox(b"stss", u32(len(numbers)) + b"".join(u32(n) for n in numbers))


def elst(entries: list[tuple[int, int, int]], *, version: int = 0) -> bytes:
    body = u32(len(entries))
    for segment, media, rate in entries:
        if version == 1:
            body += (segment.to_bytes(8, "big") + media.to_bytes(8, "big", signed=True)
                     + u32(rate))
        else:
            body += u32(segment) + media.to_bytes(4, "big", signed=True) + u32(rate)
    return fullbox(b"elst", body, version=version)


def sgpd(grouping: bytes, *distances: int, version: int = 1, structure: int = 0,
         width: int | None = None, trailing: bytes = b"") -> bytes:
    """One ``sgpd`` as 14496-12 numbers it: type, [structure at v1], default_length, count, entries.

    ``default_length`` is the size of a single description, not the length of the entry block,
    and ``group_description_count`` follows it; a roll description is one signed 16-bit
    ``roll_distance``.  Writing the count where the length belongs makes a track appear to
    declare no preroll, or a preroll of the entry count, which is a different number.
    """
    entry = (2 if grouping == b"roll" else 4) if width is None else width
    body = grouping
    if version >= 1:
        body += u32(structure)
    body += u32(entry) + u32(len(distances))
    body += b"".join(d.to_bytes(entry, "big", signed=True) for d in distances)
    return fullbox(b"sgpd", body + trailing, version=version)


def sbgp(grouping: bytes, indices: tuple[int, ...] = (1,), *, version: int = 0,
         purpose: bytes = b"all ") -> bytes:
    """One ``sbgp``: type, then the grouping_purpose at version 0 or the repeated type at 1."""
    return fullbox(b"sbgp", grouping + (grouping if version == 1 else purpose)
                   + u32(len(indices)) + b"".join(u32(i) for i in indices), version=version)


# --------------------------------------------------------------------------- #
# one progressive faststart head: two tracks whose chunks tile the mdat payload
class Fixture:
    """``segments`` is the physical write order, in runs of video or audio chunks.

    Coarse runs are what separates time-aligned bytes by hundreds of megabytes; one-chunk
    runs are the ordinary interleaved file.  Chunk offsets are absolute, so the head length
    is only known after the moov is written: the geometry settles in a second pass.
    """

    def __init__(self, segments: list[tuple[str, int]], *, v_spc: int = 2,
                 v_sample: int = 4096, a_spc: int = 4, a_sample: int = 512,
                 v_ts: int = 90000, v_dt: int = 3600, a_ts: int = 51200, a_dt: int = 1024,
                 head_pad: int = 0, tail_pad: int = 0, wide: bool = False,
                 mdat64: bool = False, ctts_version: int = 0,
                 v_ctts: list[tuple[int, int]] | None = None,
                 a_ctts: list[tuple[int, int]] | None = None, v_media_time: int = 0,
                 a_media_time: int = 0, handlers: tuple[bytes, bytes] | None = None,
                 codecs: tuple[bytes, bytes] | None = None, **replace) -> None:
        self.segments = segments
        self.v_spc, self.a_spc = v_spc, a_spc
        self.v_sample, self.a_sample = v_sample, a_sample
        self.v_ts, self.v_dt = v_ts, v_dt
        self.a_ts, self.a_dt = a_ts, a_dt
        self.head_pad, self.tail_pad = head_pad, tail_pad
        self.wide, self.mdat64, self.ctts_version = wide, mdat64, ctts_version
        self.v_ctts, self.a_ctts = v_ctts, a_ctts
        self.v_media_time, self.a_media_time = v_media_time, a_media_time
        self.handlers = handlers or (b"vide", b"soun")
        self.codecs = codecs or (b"avc1", b"mp4a")
        self.replace = replace
        for index, key in ((0, "v_codec"), (1, "a_codec")):
            if key in replace:
                self.codecs = tuple(replace.pop(key) if i == index else c
                                    for i, c in enumerate(self.codecs))
        self.ftyp = box(b"ftyp", b"isom" + b"\0\0\0\0" + b"isom")
        self.head_len = 1 << 16
        for _ in range(6):
            prefix = self._compose(self.head_len)
            if len(prefix) == self.head_len:
                break
            self.head_len = len(prefix)
        else:
            raise AssertionError("the head length does not settle")
        self.prefix = prefix
        self.wide_mdat = prefix[self.head_len - 12:self.head_len - 8] == b"mdat"
        self.mdat_box = self.head_len - (16 if self.wide_mdat else 8)
        assert prefix[self.mdat_box + 4:self.mdat_box + 8] == b"mdat"

    def args(self) -> tuple[bytes, int]:
        return self.prefix, self.file_size

    @property
    def n_video(self) -> int:
        return self.counts()[0]

    @property
    def n_audio(self) -> int:
        return self.counts()[1]

    @property
    def v_samples(self) -> int:
        return self.n_video * self.v_spc

    @property
    def a_samples(self) -> int:
        return self.n_audio * self.a_spc

    @property
    def total_chunks(self) -> int:
        return self.n_video + self.n_audio

    @property
    def total_samples(self) -> int:
        return self.v_samples + self.a_samples

    # --- geometry ---------------------------------------------------------- #
    def counts(self) -> tuple[int, int]:
        return (sum(n for kind, n in self.segments if kind == "v"),
                sum(n for kind, n in self.segments if kind == "a"))

    def chunk_bytes(self, kind: str) -> int:
        return self.v_spc * self.v_sample if kind == "v" else self.a_spc * self.a_sample

    def chunk_seconds(self, kind: str) -> float:
        if kind == "v":
            return self.v_spc * self.v_dt / self.v_ts
        return self.a_spc * self.a_dt / self.a_ts

    def offsets(self, kind: str) -> list[int]:
        cursor = self.head_len + self.head_pad
        out: list[int] = []
        for seg_kind, count in self.segments:
            step = self.chunk_bytes(seg_kind)
            for _ in range(count):
                if seg_kind == kind:
                    out.append(cursor)
                cursor += step
        return out

    @property
    def media_bytes(self) -> int:
        v, a = self.counts()
        return v * self.chunk_bytes("v") + a * self.chunk_bytes("a")

    @property
    def region(self) -> tuple[int, int]:
        start = self.head_len + self.head_pad
        return start, start + self.media_bytes

    @property
    def file_size(self) -> int:
        return self.region[1] + self.tail_pad

    def span_seconds(self) -> float:
        v, a = self.counts()
        return max(v * self.chunk_seconds("v"), a * self.chunk_seconds("a"))

    # --- composition ------------------------------------------------------- #
    def _compose(self, base: int) -> bytes:
        cursor = base + self.head_pad
        v_offsets: list[int] = []
        a_offsets: list[int] = []
        for seg_kind, count in self.segments:
            step = self.chunk_bytes(seg_kind)
            for _ in range(count):
                (v_offsets if seg_kind == "v" else a_offsets).append(cursor)
                cursor += step
        video = self._trak("v", self.handlers[0], self.codecs[0], self.v_ts, self.v_dt,
                           self.v_spc, self.v_sample, v_offsets, self.v_ctts,
                           self.v_media_time)
        audio = self._trak("a", self.handlers[1], self.codecs[1], self.a_ts, self.a_dt,
                           self.a_spc, self.a_sample, a_offsets, self.a_ctts,
                           self.a_media_time)
        movie_ms = int(self.span_seconds() * MOVIE_TS)
        payload = mvhd(movie_ms) + video + audio + self.replace.get("moov", b"")
        head = self.ftyp + box(b"moov", payload) + self.replace.get("top", b"")
        mdat_start = len(head)
        size = cursor + self.tail_pad - mdat_start
        header = ((u32(1) + b"mdat" + size.to_bytes(8, "big"))
                  if (self.mdat64 or size > 0xFFFFFFFF) else (u32(size) + b"mdat"))
        return head + header

    def _trak(self, kind: str, handler: bytes, codec: bytes, timescale: int, delta: int,
              spc: int, sample: int, offsets: list[int], table_ctts, media_time: int) -> bytes:
        rep = self.replace
        key = f"{kind}_"
        n_chunks = len(offsets)
        n_samples = n_chunks * spc
        duration = n_samples * delta
        tables = [rep.get(key + "stsd", stsd(codec)),
                  rep.get(key + "stts", stts([(n_samples, delta)]))]
        if table_ctts is not None or key + "ctts" in rep:
            tables.append(rep.get(key + "ctts",
                                  ctts(table_ctts or [], version=self.ctts_version)))
        tables += [rep.get(key + "stsc", stsc([(1, spc, 1)])),
                   rep.get(key + "stsz", stsz([sample] * n_samples)),
                   rep.get(key + "stco", (co64 if self.wide else stco)(offsets))]
        if kind == "v":
            tables.append(rep.get("stss", stss([1 + 12 * k for k in range(
                max(1, n_samples // 12))])))
        if key + "extra" in rep:
            tables.append(rep[key + "extra"])
        minf = box(b"minf", mhdr(handler) + rep.get(key + "dinf", dinf())
                   + box(b"stbl", b"".join(tables)))
        mdia = box(b"mdia", rep.get(key + "mdhd", mdhd(timescale, duration))
                   + rep.get(key + "hdlr", hdlr(handler)) + minf)
        if media_time or key + "edts" in rep:
            segment = (duration - media_time) * MOVIE_TS // timescale
            edit = rep.get(key + "edts", elst([(segment, media_time, RATE)]))
            return box(b"trak", tkhd(duration) + box(b"edts", edit) + mdia)
        return box(b"trak", tkhd(duration) + mdia)


# --- named shapes ----------------------------------------------------------- #
def scattered(**kw) -> Fixture:
    """Segments of a 200 MiB video run then its 25 MiB audio run, 64 KiB video chunks."""
    return Fixture([("v", 3200), ("a", 3200)] * 3, v_sample=32768, a_sample=2048, **kw)


def interleaved(**kw) -> Fixture:
    """Chunk-level interleaving: the ordinary faststart file."""
    return Fixture([("v", 1), ("a", 1)] * 128, **kw)


def heavy(**kw) -> Fixture:
    """The scattered shape, parked past the 4 GiB line so only co64 can carry it."""
    kw.setdefault("head_pad", 4 << 30)
    kw.setdefault("wide", True)
    return Fixture([("v", 3200), ("a", 3200)] * 2, v_sample=32768, a_sample=2048, **kw)


def byte_exact(**kw) -> Fixture:
    """Scattered head whose whole media can exist as real bytes (128 KiB runs)."""
    return Fixture([("v", 16), ("a", 16)] * 8, **kw)


@contextlib.contextmanager
def small_gates():
    """Lower the scattering floors so a byte-exact fixture can be accepted."""
    with mock.patch.object(mp4_layout, "MIN_SEPARATION", 8 << 10), \
            mock.patch.object(mp4_layout, "MIN_SEPARATION_P10", 4 << 10):
        yield


def offset_tables(prefix: bytes) -> list[tuple[int, int, list[int]]]:
    """Every stco/co64 in a head as (entry position, entry width, offsets), in file order."""
    out: list[tuple[int, int, list[int]]] = []
    for kind, width in ((b"stco", 4), (b"co64", 8)):
        pos = prefix.find(kind)
        while pos != -1:
            entries = pos + 12
            count = int.from_bytes(prefix[pos + 8:entries], "big")
            values = [int.from_bytes(prefix[entries + width * k:entries + width * (k + 1)],
                                     "big") for k in range(count)]
            out.append((entries, width, values))
            pos = prefix.find(kind, pos + 1)
    return sorted(out)


def virtual_spans(layout: mp4_layout.Layout, start: int | None = None,
                  end: int | None = None) -> list[tuple[int, int]]:
    head = len(layout.header)
    return list(layout.iter_spans(head if start is None else start,
                                  layout.file_size if end is None else end))


class TestSelection(unittest.TestCase):
    def test_a_scattered_head_is_accepted_with_evidence(self):
        fixture = scattered()
        info = mp4_layout.diagnose(*fixture.args())
        self.assertTrue(info["accept"], info)
        self.assertEqual(info["code"], "ok")
        self.assertEqual(info["chunks"], fixture.total_chunks)
        self.assertEqual(info["samples"], fixture.total_samples)
        self.assertEqual(info["chunks"], 19200)
        self.assertEqual(info["samples"], 57600)
        self.assertEqual(info["header_len"], fixture.head_len)
        self.assertEqual(info["region"], list(fixture.region))
        self.assertGreaterEqual(info["separation_median"], mp4_layout.MIN_SEPARATION)
        self.assertGreaterEqual(info["separation_p10"], mp4_layout.MIN_SEPARATION_P10)
        self.assertGreaterEqual(info["cut"], mp4_layout.MIN_CUT)
        self.assertGreaterEqual(info["worst_stored_ranges"], mp4_layout.MIN_IDENTITY_RANGES)
        self.assertGreaterEqual(info["worst_stored_blocks"], mp4_layout.MIN_IDENTITY_BLOCKS)

    def test_the_virtual_view_costs_one_range_per_window(self):
        layout = mp4_layout.build_layout(*scattered().args())
        self.assertIsNotNone(layout)
        windows = layout.metrics["windows"]
        self.assertEqual(len(windows), len(mp4_layout.GAIN_WINDOWS))
        for row in windows:
            self.assertEqual(row["virtual_ranges"], 1, row)
            self.assertLessEqual(row["virtual_blocks"],
                                 -(-row["media_bytes"] // mp4_layout.BLOCK) + 1, row)
            self.assertGreater(row["stored_ranges"], mp4_layout.MIN_IDENTITY_RANGES, row)
            self.assertGreater(row["stored_back"], 0, row)
            self.assertGreater(row["stored_blocks"], 4 * row["virtual_blocks"], row)

    def test_an_ordinary_interleaved_file_is_left_alone(self):
        fixture = interleaved()
        self.assertIsNone(mp4_layout.build_layout(*fixture.args()))
        info = mp4_layout.diagnose(*fixture.args())
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "not-scattered")

    def test_a_mildly_scattered_file_is_left_alone(self):
        fixture = Fixture([("v", 8), ("a", 8)] * 24, v_sample=32768, a_sample=2048)
        self.assertEqual(mp4_layout.diagnose(*fixture.args())["code"], "not-scattered")

    def test_padding_and_tail_bytes_keep_their_place(self):
        fixture = scattered(head_pad=64, tail_pad=1024)
        layout = mp4_layout.build_layout(*fixture.args())
        self.assertIsNotNone(layout)
        self.assertEqual(len(layout.header), fixture.head_len)
        self.assertEqual(layout.file_size, fixture.file_size)
        spans = virtual_spans(layout)
        self.assertEqual(spans[0][0], fixture.head_len, "the pad is served from its own place")
        self.assertGreaterEqual(spans[0][1], 64)
        self.assertEqual(spans[-1][0] + spans[-1][1], fixture.file_size)
        self.assertGreaterEqual(spans[-1][1], fixture.tail_pad)
        self.assertEqual(sum(n for _, n in spans), fixture.file_size - fixture.head_len)

    def test_edit_lists_and_fixed_sample_sizes_are_carried_through(self):
        probe = heavy()
        fixture = heavy(v_ctts=[(1, 0), (1, 7200), (2, -3600)] * (probe.v_samples // 4),
                        a_media_time=1024,
                        v_stsz=stsz_fixed(probe.v_sample, probe.v_samples),
                        a_stsz=stsz_fixed(probe.a_sample, probe.a_samples))
        info = mp4_layout.diagnose(*fixture.args())
        self.assertTrue(info["accept"], info)
        self.assertEqual(info["edits"], {"soun": "constant-shift", "vide": "none"})


class TestHeaderPatch(unittest.TestCase):
    def setUp(self):
        self.fixture = scattered()
        self.layout = mp4_layout.build_layout(*self.fixture.args())
        self.assertIsNotNone(self.layout)

    def test_only_offset_entries_change_and_the_length_is_kept(self):
        prefix, header = self.fixture.prefix, self.layout.header
        self.assertEqual(len(header), len(prefix))
        tables = offset_tables(prefix)
        self.assertEqual(len(tables), 2)
        inside = [range(pos, pos + width * len(values)) for pos, width, values in tables]
        changed = 0
        for pos in range(len(prefix)):
            if prefix[pos] != header[pos]:
                changed += 1
                self.assertTrue(any(span.start <= pos < span.stop for span in inside),
                                f"byte {pos} changed outside an offset table")
        self.assertGreater(changed, 100)
        self.assertEqual(self.layout.metrics["changed_bytes"], changed)

    def test_offsets_are_repacked_but_never_resized(self):
        region = self.fixture.region
        original = offset_tables(self.fixture.prefix)
        patched = offset_tables(self.layout.header)
        self.assertEqual([(pos, width) for pos, width, _ in original],
                         [(pos, width) for pos, width, _ in patched])
        extents: list[tuple[int, int]] = []
        for (_pos, width, old), (_p, _w, new), per in zip(
                original, patched, (self.fixture.chunk_bytes("v"),
                                    self.fixture.chunk_bytes("a"))):
            self.assertEqual(len(old), len(new), "one entry per chunk, no re-typing")
            self.assertTrue(all(b > a for a, b in zip(new, new[1:])),
                            "chunks of one track keep their decode order")
            self.assertNotEqual(old, new)
            self.assertTrue(all(value < (1 << (width * 8)) for value in new))
            self.assertTrue(all(region[0] <= value and value + per <= region[1]
                                for value in new))
            extents.extend((value, value + per) for value in new)
        cursor = region[0]
        for start, stop in sorted(extents):
            self.assertEqual(start, cursor, "the virtual offsets tile the payload once")
            cursor = stop
        self.assertEqual(cursor, region[1])
        self.assertEqual(patched[0][2][0], region[0])
        self.assertEqual(min(value for _, _, values in patched for value in values), region[0])

    def test_the_mdat_header_and_declared_size_survive(self):
        head = self.fixture.head_len
        start = self.fixture.mdat_box
        self.assertEqual(self.fixture.prefix[start:head], self.layout.header[start:head])
        self.assertEqual(self.fixture.prefix[:8], self.layout.header[:8])
        mdat_size = int.from_bytes(self.layout.header[start:start + 4], "big")
        self.assertEqual(start + mdat_size, self.fixture.file_size)

    def test_files_past_four_gibibytes_keep_sixty_four_bit_offsets(self):
        fixture = heavy(wide=True, head_pad=4 << 30)
        self.assertGreater(fixture.file_size, 1 << 32)
        layout = mp4_layout.build_layout(*fixture.args())
        self.assertIsNotNone(layout)
        tables = offset_tables(layout.header)
        self.assertEqual([width for _, width, _ in tables], [8, 8])
        self.assertGreater(max(value for _, _, values in tables for value in values), 1 << 32)
        self.assertEqual(min(value for _, _, values in tables for value in values),
                         fixture.region[0])


class TestSpanContract(unittest.TestCase):
    def setUp(self):
        """A scattered head with real media bytes, accepted under patched floors."""
        self.fixture = byte_exact()
        with small_gates():
            self.layout = mp4_layout.build_layout(*self.fixture.args())
        self.assertIsNotNone(self.layout)
        payload: dict[int, bytes] = {}
        cursor = self.fixture.region[0]
        tag = 1
        for seg_kind, count in self.fixture.segments:
            for _ in range(count):
                size = self.fixture.chunk_bytes(seg_kind)
                blob = (tag.to_bytes(4, "big") * (size // 4 + 1))[:size]
                payload[cursor] = blob
                cursor += len(blob)
                tag += 1
        self.source = (self.fixture.prefix
                       + b"".join(payload[off] for off in sorted(payload))
                       + b"\0" * self.fixture.tail_pad)
        self.assertEqual(len(self.source), self.fixture.file_size)
        walk = list(zip(self.fixture.offsets("v"), self.fixture.offsets("a"), strict=True))
        self.expected = b"".join(payload[off] for pair in walk for off in pair)

    def test_the_virtual_bytes_are_the_presentation_order_of_the_chunks(self):
        read = b"".join(self.source[off:off + n] for off, n in virtual_spans(self.layout))
        self.assertEqual(read, self.expected)

    def test_random_ranges_are_exact_consistent_and_in_bounds(self):
        whole = virtual_spans(self.layout)
        flat = b"".join(self.source[off:off + n] for off, n in whole)
        self.assertEqual(flat, self.expected)
        lo, hi = len(self.layout.header), self.layout.file_size
        rng = random.Random(20261230)
        for _ in range(500):
            start = rng.randrange(lo, hi + 1)
            end = rng.randrange(start, hi + 1)
            spans = list(self.layout.iter_spans(start, end))
            self.assertEqual(sum(n for _, n in spans), end - start)
            self.assertEqual(b"".join(self.source[s:s + n] for s, n in spans),
                             flat[start - lo:end - lo])
            for offset, length in spans:
                self.assertGreater(length, 0)
                self.assertGreaterEqual(offset, lo)
                self.assertLessEqual(offset + length, hi)
        self.assertEqual(list(self.layout.iter_spans(lo, hi)), whole,
                         "the view must not depend on how it was reached")
        self.assertEqual(list(self.layout.iter_spans(lo + 7000, lo + 7000)), [])

    def test_every_payload_byte_is_claimed_exactly_once(self):
        covered = sorted((off, off + n) for off, n in virtual_spans(self.layout))
        cursor = len(self.layout.header)
        for start, end in covered:
            self.assertEqual(start, cursor, "no byte may be skipped or fetched twice")
            cursor = end
        self.assertEqual(cursor, self.layout.file_size)

    def test_a_seek_into_the_middle_continues_the_same_view(self):
        head = len(self.layout.header)
        middle = head + (self.layout.file_size - head) // 2 + 137
        before = b"".join(self.source[s:s + n]
                          for s, n in self.layout.iter_spans(head, middle))
        after = b"".join(self.source[s:s + n]
                         for s, n in self.layout.iter_spans(middle, self.layout.file_size))
        self.assertEqual(before + after, self.expected)

    def test_spans_reach_no_further_than_the_chunks_they_carry(self):
        head = len(self.layout.header)
        spans = virtual_spans(self.layout)
        chunks = sum(self.fixture.counts())
        self.assertLessEqual(len(spans), chunks + 1)
        self.assertEqual(sum(n for _, n in spans), self.layout.file_size - head)

    def test_out_of_range_and_bad_arguments_are_refused_loudly(self):
        head = len(self.layout.header)
        for start, end in ((head - 1, head + 10), (head, self.layout.file_size + 1),
                           (head + 100, head + 10), (0, self.layout.file_size + 1)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(ValueError):
                    list(self.layout.iter_spans(start, end))
        for start, end in (("10", 20), (None, 1), (head, 1.5), (True, 4), ([0], 2)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(TypeError):
                    list(self.layout.iter_spans(start, end))


class TestPresentationOrder(unittest.TestCase):
    def test_composition_offsets_never_reorder_a_tracks_bytes(self):
        pattern = [(1, 0), (1, 7200), (2, -3600)]
        fixture = scattered(v_ctts=pattern * (scattered().v_samples // 4))
        self.assertTrue(mp4_layout.diagnose(*fixture.args())["accept"])
        layout = mp4_layout.build_layout(*fixture.args())
        video = set(fixture.offsets("v"))
        seen = [start for start, _ in virtual_spans(layout) if start in video]
        self.assertEqual(seen, sorted(seen), "video bytes must keep their decode order")

    def test_ctts_version_one_negative_offsets_are_accepted(self):
        fixture = scattered(v_ctts=[(1, 0), (1, 7200), (2, -3600)]
                         * (scattered().v_samples // 4), ctts_version=1)
        self.assertTrue(mp4_layout.diagnose(*fixture.args())["accept"])

    def test_ctts_must_cover_the_same_sample_count_and_stay_sane(self):
        n = scattered().v_samples
        for runs in ([(2, 3600)] * 24, [(2, 3600)] * 100,
                     [(16, 11 * 90000)] * (n // 16), [(400, 3600)], [(1, 3600)] * 96):
            fixture = scattered(v_ctts=runs)
            with self.subTest(entries=runs[0], runs=len(runs)):
                self.assertEqual(mp4_layout.diagnose(*fixture.args())["code"], "ctts")

    def test_a_constant_edit_shift_moves_where_the_other_track_interleaves(self):
        plain = scattered()
        early = scattered(a_media_time=4096)
        late = scattered(v_media_time=200000)
        first = mp4_layout.build_layout(*plain.args())
        second = mp4_layout.build_layout(*early.args())
        third = mp4_layout.build_layout(*late.args())
        for layout in (first, second, third):
            self.assertIsNotNone(layout)
        self.assertEqual(mp4_layout.diagnose(*early.args())["edits"]["soun"], "constant-shift")
        self.assertEqual(mp4_layout.diagnose(*late.args())["edits"]["vide"], "constant-shift")

        def opening(fixture: Fixture, layout: mp4_layout.Layout) -> tuple[str, int]:
            """Which track the virtual view serves first, and how many bytes of it."""
            video = set(fixture.offsets("v"))
            spans = virtual_spans(layout)
            kind = "v" if spans[0][0] in video else "a"
            total = 0
            for start, length in spans:
                if (start in video) != (kind == "v"):
                    break
                total += length
            return kind, total

        self.assertEqual(opening(plain, first), ("v", plain.chunk_bytes("v")),
                         "equal keys keep video first and audio interleaves at once")
        self.assertEqual(opening(early, second)[0], "a",
                         "audio shifted before zero must be served first")
        track, total = opening(late, third)
        self.assertEqual(track, "v")
        self.assertGreater(total, 20 * late.chunk_bytes("v"),
                           "video shifted before zero delays the audio interleaving")

    def test_edit_shapes_that_cannot_be_permuted_are_refused(self):
        cases = (("edit-rate", elst([(1000, 0, 0x00020000)])),
                 ("edit-shape", elst([(1000, 0, RATE), (1, 0, RATE)])),
                 ("edit-shape", elst([(1000, -4, RATE)])),
                 ("edit-coverage", elst([(1, 0, RATE)])),
                 ("table", fullbox(b"elst", u32(0))))
        for code, payload in cases:
            with self.subTest(code=code):
                fixture = scattered(a_edts=payload)
                info = mp4_layout.diagnose(*fixture.args())
                self.assertFalse(info["accept"], info)
                self.assertEqual(info["code"], code)

    def test_declared_preroll_needs_a_covering_edit(self):
        bare = scattered(a_extra=sgpd(b"roll", 4))
        self.assertEqual(mp4_layout.diagnose(*bare.args())["code"], "priming-unexpressed")
        thin = scattered(a_extra=sgpd(b"roll", 4), a_media_time=1024)
        self.assertEqual(mp4_layout.diagnose(*thin.args())["code"], "priming-unexpressed")
        for distance, version in ((4, 1), (-4, 1), (3, 0)):
            primed = scattered(a_extra=sgpd(b"roll", distance, version=version),
                               a_media_time=4096)
            with self.subTest(distance=distance, version=version):
                self.assertTrue(mp4_layout.diagnose(*primed.args())["accept"])
        video_roll = scattered(v_extra=sgpd(b"roll", 4, version=0))
        self.assertEqual(mp4_layout.diagnose(*video_roll.args())["code"],
                         "priming-unexpressed")
        both = scattered(v_extra=sgpd(b"roll", 4, version=0), v_media_time=4 * 3600,
                         a_extra=sgpd(b"roll", 4), a_media_time=4096)
        self.assertTrue(mp4_layout.diagnose(*both.args())["accept"],
                        mp4_layout.diagnose(*both.args()))

    def test_groupings_that_mean_something_are_refused(self):
        for extra in (sgpd(b"segr", 4), sgpd(b"roll", 4, version=2), sbgp(b"alis")):
            with self.subTest(head=extra[4:12]):
                fixture = scattered(v_extra=extra)
                self.assertEqual(mp4_layout.diagnose(*fixture.args())["code"], "grouping")

    def test_an_inert_grouping_box_is_transparent(self):
        fixture = scattered(a_extra=sgpd(b"alst", 4))
        self.assertTrue(mp4_layout.diagnose(*fixture.args())["accept"])


class TestRefusals(unittest.TestCase):
    def assert_refused(self, code: str, fixture: Fixture) -> None:
        self.assertIsNone(mp4_layout.build_layout(*fixture.args()))
        info = mp4_layout.diagnose(*fixture.args())
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], code, info)
        self.assertIsInstance(info.get("detail", ""), str)

    def test_fragmented_and_extra_top_level_boxes(self):
        self.assert_refused("fragmented",
                            scattered(moov=box(b"mvex", fullbox(b"trex", b"\0" * 20))))
        self.assert_refused("unsupported-box",
                            scattered(top=box(b"moof", fullbox(b"mfhd", u32(1)))))
        self.assert_refused("unsupported-box", scattered(top=box(b"sidx", b"\0" * 24)))
        self.assert_refused("unsupported-box", scattered(top=box(b"uuid", b"\0" * 16)))

    def test_a_tail_moov_is_refused(self):
        fixture = scattered()
        head = fixture.prefix
        moov = head[head.index(b"moov") - 4:fixture.mdat_box]
        placeholder = u32(8 + 16) + b"mdat" + b"\0" * 16
        prefix = fixture.ftyp + placeholder + moov
        size = len(prefix) + fixture.media_bytes
        self.assertEqual(mp4_layout.diagnose(prefix, size)["code"], "unsupported-box")

    def test_track_mix(self):
        self.assert_refused("track-count", scattered(moov=box(b"trak", b"")))
        self.assert_refused("track-mix", Fixture([("v", 8), ("a", 8)] * 24,
                                                handlers=(b"vide", b"vide"),
                                                codecs=(b"avc1", b"avc1")))
        self.assert_refused("handler", Fixture([("v", 8), ("a", 8)] * 24,
                                               handlers=(b"vide", b"text")))

    def test_codec_whitelist(self):
        self.assert_refused("codec", scattered(v_codec=b"hev1"))
        self.assert_refused("codec", scattered(v_codec=b"mp4v"))
        self.assert_refused("codec", scattered(a_codec=b"ac-3"))
        self.assertTrue(mp4_layout.diagnose(*scattered(v_codec=b"avc3").args())["accept"])

    def test_unsupported_sample_tables(self):
        for kind in (b"stz2", b"stsh", b"sdtp", b"saio", b"senc", b"pdf ", b"sub_"):
            with self.subTest(kind=kind):
                self.assert_refused("unknown-table", scattered(v_extra=box(kind, b"\0" * 12)))

    def test_offset_table_shape(self):
        self.assert_refused("offsets", scattered(v_extra=co64([1 << 40])))
        self.assert_refused("offsets", scattered(v_stco=stss([1, 2])))
        self.assert_refused("table", scattered(v_stco=stco([])))
        short = box(b"stco", b"\0" * 4 + u32(2) + u32(1000))
        self.assert_refused("table", scattered(v_stco=short))

    def test_chunk_extents_must_tile_without_gaps_or_overlap(self):
        fixture = scattered()
        offsets = fixture.offsets("v")
        overlapped = list(offsets)
        overlapped[3] += fixture.chunk_bytes("v")
        self.assert_refused("layout-tiles", scattered(v_stco=stco(overlapped)))
        gapped = list(offsets)
        gapped[4] += 8192
        self.assert_refused("layout-tiles", scattered(v_stco=stco(gapped)))
        back = 8
        self.assert_refused("layout-region",
                            scattered(v_stco=stco([o - back for o in offsets]),
                                      a_stco=stco([o - back for o in fixture.offsets("a")])))
        self.assert_refused("layout-tiles",
                            heavy(wide=True, v_stco=co64(
                                [off + mp4_layout.BLOCK for off in heavy(wide=True).offsets("v")])))

    def test_the_whole_region_must_stay_inside_the_mdat(self):
        fixture = scattered()
        shift = 1 << 20
        self.assert_refused("layout-region",
                            scattered(v_stco=stco([o + shift for o in fixture.offsets("v")]),
                                      a_stco=stco([o + shift for o in fixture.offsets("a")])))

    def test_tables_must_agree_about_the_sample_count(self):
        self.assert_refused("stsc-exhausted", scattered(v_stsc=stsc([(1, 3, 1)])))
        self.assert_refused("stsc-exhausted", scattered(v_stsz=stsz([4096] * 100)))
        self.assert_refused("duration", scattered(v_stts=stts([(scattered().v_samples, 3000)])))
        self.assert_refused("table", scattered(v_stsz=fullbox(b"stsz", u32(0) + u32(4))))
        self.assert_refused("table", scattered(v_stts=box(b"stts", b"\0" * 8)))
        self.assert_refused("table", scattered(v_stts=fullbox(
            b"stts", u32(mp4_layout.MAX_RUNS + 1) + b"\0" * 8)))
        self.assert_refused("stsz", scattered(v_stsz=fullbox(
            b"stsz", u32(0) + u32(mp4_layout.MAX_SAMPLES + 1))))
        self.assert_refused("stsd", scattered(v_stsd=stsd(b"avc1", entries=2)))
        self.assert_refused("stsd", scattered(v_stsd=stsd(b"avc1", entries=0)))
        self.assert_refused("stsd", scattered(v_stsd=stsd(b"avc1", entries=99)))

    def test_stsc_is_read_at_its_twelve_byte_stride(self):
        """Runs are 12 bytes wide: reading them contiguously mixes the columns."""
        third = scattered().n_video // 3
        runs = [(1, 2, 1), (third, 2, 1), (2 * third, 2, 1)]
        fixture = scattered(v_stsc=stsc(runs))
        info = mp4_layout.diagnose(*fixture.args())
        self.assertTrue(info["accept"], info)
        self.assert_refused("stsc", scattered(v_stsc=stsc([(1, 2, 2)])))
        self.assert_refused("stsc", scattered(v_stsc=stsc([(2, 2, 1)])))
        self.assert_refused("stsc", scattered(v_stsc=stsc([(1, 0, 1)])))
        self.assert_refused("stsc", scattered(v_stsc=stsc(
            [(1, 2, 1), (scattered().n_video + 1, 2, 1)])))

    def test_media_that_lives_elsewhere_is_refused(self):
        self.assert_refused("external-media", scattered(v_dinf=dinf(external=True)))
        self.assert_refused("external-media", scattered(v_dinf=dinf(entries=2)))
        self.assert_refused("external-media", scattered(v_dinf=dinf(flags=0)))
        self.assert_refused("external-media", scattered(v_dinf=dinf(kind=b"urn ")))
        self.assert_refused("external-media",
                            scattered(v_dinf=box(b"dinf", fullbox(b"dref", u32(1)
                                                                  + u32(12) + b"xxxx" + b"\0" * 4))))

    def test_only_a_default_track_is_rewritten(self):
        fixture = scattered()
        payload = fixture.prefix.index(b"tkhd") + 4      # the version/flags word
        layer_at = payload + 4 + 28                      # after duration and two reserved words
        cases = (("layer", layer_at, 1), ("group", layer_at + 2, 1),
                 ("flags", payload + 3, 0))
        for name, position, value in cases:
            with self.subTest(case=name):
                prefix = bytearray(fixture.prefix)
                prefix[position] = value
                self.assertEqual(mp4_layout.diagnose(bytes(prefix),
                                                     fixture.file_size)["code"], "not-default")
        untouched = bytearray(fixture.prefix)
        untouched[payload + 3] = 3
        self.assertEqual(bytes(untouched), fixture.prefix)

    def test_boxes_must_be_whole_inside_the_prefix(self):
        fixture = scattered()
        for cut in range(8, min(len(fixture.prefix), 1500), 97):
            self.assertIsNone(mp4_layout.build_layout(fixture.prefix[:cut], fixture.file_size))
        self.assert_refused("box", scattered(moov=b"\xff\xff\xff\xff" + b"\0" * 4))

    def test_mdat_header_must_be_inside_the_prefix(self):
        fixture = scattered()
        self.assertEqual(mp4_layout.diagnose(fixture.prefix[:-4], fixture.file_size)["code"],
                         "probe")
        self.assertEqual(mp4_layout.diagnose(fixture.prefix, fixture.head_len)["code"], "probe")

    def test_declared_file_sizes_that_do_not_match_the_chain(self):
        fixture = scattered()
        for size in (fixture.file_size - 1, fixture.file_size + 4096, 1 << 20, 16,
                     1 << 40):
            with self.subTest(size=size):
                self.assertIsNone(mp4_layout.build_layout(fixture.prefix, size))

    def test_bad_argument_types(self):
        for prefix in (None, 40, [0] * 40, "x" * 40, (b"x" * 40,), object(), {},
                       memoryview(b"x" * 40)):
            with self.subTest(prefix=type(prefix).__name__):
                self.assertIsNone(mp4_layout.build_layout(prefix, 1 << 20))
                self.assertEqual(mp4_layout.diagnose(prefix, 1 << 20)["code"], "input")

    def test_bad_file_sizes(self):
        for size in (4, -40, 0, "40", True, 1.5, None, [], 1 << 50):
            with self.subTest(size=size):
                self.assertIsNone(mp4_layout.build_layout(b"x" * 40, size))
                self.assertEqual(mp4_layout.diagnose(b"x" * 40, size)["code"], "input")

    def test_empty_and_oversized_prefixes(self):
        self.assertEqual(mp4_layout.diagnose(b"", 1 << 20)["code"], "input")
        prefix = b"\0" * (mp4_layout.MAX_PREFIX + 1)
        self.assertEqual(mp4_layout.diagnose(prefix, len(prefix) * 2)["code"], "input")
        self.assertIsNone(mp4_layout.build_layout(prefix, len(prefix) * 2))

    def test_a_prefix_longer_than_the_file(self):
        self.assertEqual(mp4_layout.diagnose(b"x" * 4096, 100)["code"], "input")


class TestRobustness(unittest.TestCase):
    def test_mutated_heads_never_raise_and_almost_never_accept(self):
        fixture = scattered()
        rng = random.Random(4321)
        accepted = refused = 0
        for _ in range(3000):
            blob = bytearray(fixture.prefix)
            for _ in range(rng.randint(1, 12)):
                blob[rng.randrange(len(blob))] = rng.getrandbits(8)
            size = rng.choice([fixture.file_size, fixture.file_size + 8192, 1 << 30])
            try:
                layout = mp4_layout.build_layout(bytes(blob), size)
            except Exception as exc:
                self.fail(f"build_layout raised {type(exc).__name__}: {exc}")
            if layout is None:
                refused += 1
                continue
            accepted += 1
            self.assertEqual(len(layout.header), len(bytes(blob)))
            spans = list(layout.iter_spans(len(layout.header), layout.file_size))
            self.assertEqual(sum(n for _, n in spans), layout.file_size - len(layout.header))
            for start, length in spans:
                self.assertGreater(length, 0)
                self.assertLessEqual(start + length, layout.file_size)
        self.assertGreater(refused, 2000, f"accepted {accepted} of 3000 mutated heads")

    def test_truncation_at_every_offset_never_raises(self):
        fixture = scattered()
        for cut in range(0, len(fixture.prefix), 251):
            try:
                self.assertIsNone(mp4_layout.build_layout(fixture.prefix[:cut],
                                                           fixture.file_size))
            except Exception as exc:
                self.fail(f"cut {cut} raised {type(exc).__name__}: {exc}")

    def test_random_bytes_never_raise(self):
        rng = random.Random(99)
        for _ in range(400):
            blob = bytes(rng.getrandbits(8) for _ in range(rng.randrange(1, 400)))
            self.assertIsNone(mp4_layout.build_layout(blob, rng.randrange(1, 1 << 30)))
            self.assertIn("accept", mp4_layout.diagnose(blob, rng.randrange(1, 1 << 30)))

    def test_diagnose_agrees_with_build_layout(self):
        fixture = scattered()
        good = mp4_layout.diagnose(*fixture.args())
        bad = mp4_layout.diagnose(b"not an mp4 at all", 20)
        self.assertTrue(good["accept"])
        self.assertIsNotNone(mp4_layout.build_layout(*fixture.args()))
        self.assertFalse(bad["accept"])
        self.assertIsNone(mp4_layout.build_layout(b"not an mp4 at all", 20))
        self.assertEqual(bad["code"], "probe")

class TestIndex45Scale(unittest.TestCase):
    """A near index45 synthetic: 100,750 chunks, 299,000 samples, 3.5 GiB, a 2 MB moov."""

    SEGMENTS = 13
    V_CHUNKS = 4000
    A_CHUNKS = 3750
    V_SAMPLE = 32000
    fixture: ClassVar[Fixture]

    @classmethod
    def setUpClass(cls):
        n_video_samples = cls.V_CHUNKS * cls.SEGMENTS * 2
        cls.fixture = Fixture([("v", cls.V_CHUNKS), ("a", cls.A_CHUNKS)] * cls.SEGMENTS,
                              v_spc=2, v_sample=cls.V_SAMPLE, a_spc=4, a_sample=2000,
                              v_ts=90000, v_dt=3600, a_ts=48000, a_dt=1024,
                              v_ctts=[(1, 0), (1, 7200), (2, -3600)] * (n_video_samples // 4))
        cls.layout = mp4_layout.build_layout(*cls.fixture.args())

    @staticmethod
    def resident() -> int:
        try:
            text = open("/proc/self/status", encoding="ascii").read()
        except OSError:                                     # pragma: no cover
            return 0
        match = re.search(r"VmRSS:\s+(\d+) kB", text)
        return int(match.group(1)) * 1024 if match else 0

    def test_shape_matches_the_reported_case(self):
        fixture = self.fixture
        self.assertEqual(sum(fixture.counts()), 100750)
        self.assertEqual(fixture.counts()[0] * fixture.v_spc
                         + fixture.counts()[1] * fixture.a_spc, 299000)
        self.assertGreater(len(fixture.prefix), 1 << 20)
        self.assertLess(len(fixture.prefix), 4 << 20)
        self.assertGreater(fixture.file_size, 3 << 30)
        self.assertLess(fixture.file_size, 1 << 32)
        self.assertAlmostEqual(fixture.span_seconds(), 4160, delta=1)
        self.assertAlmostEqual(fixture.chunk_seconds("v"), fixture.chunk_seconds("a"), delta=0.01)

    def test_time_and_memory_stay_inside_the_budget(self):
        before = self.resident()
        start = time.perf_counter()
        layout = mp4_layout.build_layout(*self.fixture.args())
        elapsed = time.perf_counter() - start
        growth = self.resident() - before
        self.assertIsNotNone(layout)
        self.assertLess(elapsed, 25.0, f"build took {elapsed:.2f} s")
        self.assertLess(growth, 256 << 20, f"resident growth {growth} B")

    def test_measured_separation_and_gain_at_that_scale(self):
        self.assertIsNotNone(self.layout)
        info = self.layout.metrics
        self.assertEqual(info["chunks"], 100750)
        self.assertEqual(info["samples"], 299000)
        self.assertGreaterEqual(info["separation_median"], 133 << 20)
        self.assertLessEqual(info["separation_median"], 206 << 20)
        self.assertGreaterEqual(info["separation_p10"], 8 << 20)
        self.assertGreaterEqual(info["cut"], 0.5)
        self.assertEqual(len(offset_tables(self.layout.header)), 2)
        for row in info["windows"]:
            self.assertEqual(row["virtual_ranges"], 1, row)
            self.assertGreater(row["stored_ranges"], 300, row)
            self.assertLess(row["stored_ranges"] / 30.0, 40.0, "ranges per second of programme")
            self.assertGreater(row["stored_back"], 100, row)
            self.assertGreater(row["stored_blocks"], 8 * row["virtual_blocks"], row)

    def test_random_ranges_at_scale(self):
        head, size = len(self.layout.header), self.layout.file_size
        whole = list(self.layout.iter_spans(head, size))
        self.assertEqual(sum(n for _, n in whole), size - head)
        bounds = [head]
        for _, n in whole:
            bounds.append(bounds[-1] + n)
        self.assertEqual(bounds[-1], size)
        rng = random.Random(4545)
        for _ in range(200):
            start = rng.randrange(head, size + 1)
            end = rng.randrange(start, size + 1)
            spans = list(self.layout.iter_spans(start, end))
            self.assertEqual(sum(n for _, n in spans), end - start)
            self.assertTrue(all(n > 0 and head <= off and off + n <= size
                                for off, n in spans))
            self.assertLessEqual(len(spans), len(whole))
        for _ in range(60):
            i = rng.randrange(len(bounds))
            j = rng.randrange(i, len(bounds))
            self.assertEqual(list(self.layout.iter_spans(bounds[i], bounds[j])), whole[i:j],
                             "a view reached on piece boundaries is the same view")

class TestModuleHygiene(unittest.TestCase):
    def test_the_module_stands_alone(self):
        import inspect

        source = inspect.getsource(mp4_layout)
        for banned in ("import socket", "import urllib", "import http", "requests",
                       "docs/local", "open(", "subprocess", "os.environ", "tempfile"):
            self.assertNotIn(banned, source, banned)
        self.assertEqual(mp4_layout.CONTRACT, "layout38")
        self.assertEqual(sorted(mp4_layout.__all__),
                         ["CONTRACT", "Layout", "build_layout", "diagnose"])

    def test_the_index_is_held_in_compact_arrays(self):
        layout = mp4_layout.build_layout(*scattered().args())
        self.assertIsNotNone(layout)
        for name in ("_virt", "_phys", "_run"):
            self.assertIsInstance(getattr(layout, name), array.array)
        self.assertEqual(layout.media_start, len(layout.header))


if __name__ == "__main__":
    unittest.main()
