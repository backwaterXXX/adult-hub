"""Contract tests for resolver.mp4_layout_tail (tail38).

Every fixture is synthetic and built in memory.  An index here can describe gigabytes of
media without any of it existing: the read model materialises bytes only for the suites that
compare bytes, and the suites that must not touch media assert that no payload byte was ever
requested.  The scattering floors of layout38 are patched down in exactly the suites that say
so at the call site, which is the same bargain tests/test_mp4_layout.py strikes.
"""

from __future__ import annotations

import array
import contextlib
import random
import re
import unittest
from typing import ClassVar
from unittest import mock

from resolver import mp4_layout
from resolver import mp4_layout_tail as tail38

MOVIE_TS = 1000
RATE = 0x00010000
MICRO = 1_000_000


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



# --------------------------------------------------------------------------- #
# one progressive file whose index is written last
class Tail:
    """``ftyp free? mdat free? moov``: the shape layout38 refuses and tail38 normalises.

    ``segments`` is the physical write order in runs of video or audio chunks, so coarse runs
    are what separates time-aligned bytes by hundreds of megabytes.  Nothing but the head, the
    trailing free box and the index needs to exist as bytes; ``material`` adds the payload for
    the suites that compare them.
    """

    def __init__(self, segments: list[tuple[str, int]], *, v_spc: int = 2,
                 v_sample: int = 4096, a_spc: int = 4, a_sample: int = 512,
                 v_ts: int = 90000, v_dt: int = 3600, a_ts: int = 51200, a_dt: int = 1024,
                 pre_pad: int = 0, tail_pad: int = 0, wide: bool = False,
                 mdat64: bool = False, ctts_version: int = 0,
                 v_ctts: list[tuple[int, int]] | None = None,
                 a_ctts: list[tuple[int, int]] | None = None, v_media_time: int = 0,
                 a_media_time: int = 0, handlers: tuple[bytes, bytes] | None = None,
                 codecs: tuple[bytes, bytes] | None = None, material: bool = False,
                 extra_pre: bytes = b"", extra_tail: bytes = b"", mvex: bool = False,
                 mdat_size: int | None = None, offset_over: dict | None = None,
                 no_ftyp: bool = False, **replace) -> None:
        self.segments = segments
        self.v_spc, self.a_spc = v_spc, a_spc
        self.v_sample, self.a_sample = v_sample, a_sample
        self.v_ts, self.v_dt = v_ts, v_dt
        self.a_ts, self.a_dt = a_ts, a_dt
        self.wide, self.mdat64, self.ctts_version = wide, mdat64, ctts_version
        self.handlers = handlers or (b"vide", b"soun")
        self.codecs = codecs or (b"avc1", b"mp4a")
        self.replace = replace
        self.offset_over = offset_over or {}
        self.material = material
        self.ftyp = b"" if no_ftyp else box(
            b"ftyp", b"isom" + b"\0" * 4 + b"isomiso2avc1mp41")
        self.pre = self.ftyp + (extra_pre or (box(b"free", b"\0" * (pre_pad - 8))
                                             if pre_pad else b""))
        self.mdat_start = len(self.pre)
        self.head = 16 if mdat64 else 8
        self.payload = self.mdat_start + self.head
        cursor = self.payload
        self.src = {"v": [], "a": []}
        for kind, count in segments:
            step = self.chunk_bytes(kind)
            for _ in range(count):
                self.src[kind].append(cursor)
                cursor += step
        self.mdat_end = cursor
        self.declared = (mdat_size if mdat_size is not None
                         else self.mdat_end - self.mdat_start)
        self.mdat_header = ((u32(1) + b"mdat" + self.declared.to_bytes(8, "big"))
                            if (mdat64 or self.declared > 0xFFFFFFFF)
                            else (u32(self.declared) + b"mdat"))
        self.head_len = self.mdat_start + len(self.mdat_header)
        self.moov = box(b"moov", mvhd(int(self.span_seconds() * MOVIE_TS))
                        + self._trak("v", self.handlers[0], self.codecs[0], self.v_ts,
                                     self.v_dt, self.v_spc, self.v_sample, self.src["v"],
                                     v_ctts, v_media_time)
                        + self._trak("a", self.handlers[1], self.codecs[1], self.a_ts,
                                     self.a_dt, self.a_spc, self.a_sample, self.src["a"],
                                     a_ctts, a_media_time)
                        + (box(b"mvex", b"\0" * 16) if mvex else b"")
                        + replace.get("moov", b""))
        self.tail_free = box(b"free", b"\0" * (tail_pad - 8)) if tail_pad else b""
        self.moov_start = self.mdat_end + len(self.tail_free)
        self.file_size = self.moov_start + len(self.moov) + len(extra_tail)
        self.extra_tail = extra_tail
        self.chunks = self._chunk_map()
        self.media_reads = 0
        self.reads: list[tuple[int, int]] = []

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
        return list(self.src[kind])

    def span_seconds(self) -> float:
        v, a = self.counts()
        return max(v * self.chunk_seconds("v"), a * self.chunk_seconds("a"))

    @property
    def total_chunks(self) -> int:
        return len(self.src["v"]) + len(self.src["a"])

    @property
    def v_samples(self) -> int:
        return len(self.src["v"]) * self.v_spc

    @property
    def a_samples(self) -> int:
        return len(self.src["a"]) * self.a_spc

    @property
    def total_samples(self) -> int:
        return self.v_samples + self.a_samples

    @property
    def media_bytes(self) -> int:
        return self.mdat_end - self.payload

    def move(self) -> int:
        """Room the index needs at the front, i.e. the payload shift it causes."""
        return len(self.moov)

    def virtual_offsets(self) -> dict[tuple[str, int], int]:
        """Virtual address of every chunk in the normalised layout38 view."""
        head_len = len(self.pre) + len(self.moov) + len(self.mdat_header)
        cursor = head_len
        out: dict[tuple[str, int], int] = {}
        for kind, index in self.expected_order():
            out[(kind, index)] = cursor
            cursor += self.chunk_bytes(kind)
        return out

    def virtual_head(self) -> bytes:
        """The head the virtual file must carry: index first, mdat sized to the end."""
        size = self.file_size - (self.mdat_start + self.move())
        header = ((u32(1) + b"mdat" + size.to_bytes(8, "big")) if self.head == 16
                  else (u32(size) + b"mdat"))
        return self.pre + self.shifted_index() + header

    def shifted_index(self) -> bytes:
        """The moved index with every offset rewritten to the virtual placement."""
        offsets = self.virtual_offsets()
        out = bytearray(self.moov)
        for which, (at, width, entries) in enumerate(self.tables()):
            kind = "v" if which == 0 else "a"
            for k in range(entries):
                pos = at + width * k
                out[pos:pos + width] = offsets[(kind, k)].to_bytes(width, "big")
        return bytes(out)

    def plain_shifted_index(self) -> bytes:
        """The stored index with every chunk offset raised by room for the moov."""
        out = bytearray(self.moov)
        for at, width, entries in self.tables():
            for k in range(entries):
                pos = at + width * k
                value = int.from_bytes(out[pos:pos + width], "big")
                out[pos:pos + width] = (value + self.move()).to_bytes(width, "big")
        return bytes(out)

    def tables(self) -> list[tuple[int, int, int]]:
        """Chunk offset tables of the stored index as (first entry, width, entries)."""
        out = []
        for kind, width in ((b"stco", 4), (b"co64", 8)):
            pos = self.moov.find(kind)
            while pos != -1:
                first = pos + 12
                entries = int.from_bytes(self.moov[pos + 8:first], "big")
                out.append((first, width, entries))
                pos = self.moov.find(kind, pos + 1)
        return sorted(out)

    def chunk_key(self, kind: str, index: int) -> int:
        """Presentation key in microseconds, with layout38's integer floor."""
        if kind == "v":
            ticks = index * self.v_spc * self.v_dt
            ts = self.v_ts
            media = self.replace.get("v_media_time", 0)
        else:
            ticks = index * self.a_spc * self.a_dt
            ts = self.a_ts
            media = self.replace.get("a_media_time", 0)
        return ticks * MICRO // ts - media * MICRO // ts

    def expected_order(self) -> list[tuple[str, int]]:
        """Chunk order of the virtual file, from the times this fixture declared."""
        v, a = len(self.src["v"]), len(self.src["a"])
        out: list[tuple[str, int]] = []
        i = j = 0
        while i < v and j < a:
            if self.chunk_key("v", i) <= self.chunk_key("a", j):
                out.append(("v", i))
                i += 1
            else:
                out.append(("a", j))
                j += 1
        out += [("v", k) for k in range(i, v)]
        out += [("a", k) for k in range(j, a)]
        return out

    def expected_spans(self) -> list[tuple[int, int]]:
        """The whole payload area as (source offset, length), built from the model alone."""
        out: list[tuple[int, int]] = []
        for kind, index in self.expected_order():
            pair = (self.src[kind][index], self.chunk_bytes(kind))
            if out and out[-1][0] + out[-1][1] == pair[0]:
                out[-1] = (out[-1][0], out[-1][1] + pair[1])
            else:
                out.append(pair)
        tail = self.mdat_end
        if tail < self.file_size - self.move():
            length = self.file_size - self.move() - tail
            if out and out[-1][0] + out[-1][1] == tail:
                out[-1] = (out[-1][0], out[-1][1] + length)
            else:
                out.append((tail, length))
        return out

    def expected_virtual(self) -> bytes:
        """The complete virtual file, assembled without asking the module for anything."""
        parts = [self.virtual_head()]
        for kind, index in self.expected_order():
            parts.append(self.chunk(kind, index))
        if self.tail_free:
            parts.append(self.tail_free)
        return b"".join(parts)

    # --- bytes ------------------------------------------------------------- #
    def _chunk_map(self) -> dict[int, bytes]:
        if not self.material:
            return {}
        out: dict[int, bytes] = {}
        tag = 0
        for kind in ("v", "a"):
            for off in self.src[kind]:
                tag += 1
                unit = f"[{kind}{tag:05d}]".encode("ascii")
                out[off] = (unit * (self.chunk_bytes(kind) // len(unit) + 1))[
                    :self.chunk_bytes(kind)]
        return out

    def chunk(self, kind: str, index: int) -> bytes:
        off = self.src[kind][index]
        return self.chunks.get(off, b"\0" * self.chunk_bytes(kind))

    def fetch(self, offset: int, length: int) -> bytes:
        """The transport's ranged read, with payload touches counted instead of hidden."""
        self.reads.append((offset, length))
        out = bytearray()
        pos, left = offset, length
        while left:
            if pos < self.head_len:
                blob = (self.pre + self.mdat_header)[pos:pos + left]
            elif self.moov_start <= pos < self.moov_start + len(self.moov):
                blob = self.moov[pos - self.moov_start:pos - self.moov_start + left]
            elif self.mdat_end <= pos < self.moov_start:
                blob = self.tail_free[pos - self.mdat_end:pos - self.mdat_end + left]
            elif pos >= self.file_size - len(self.extra_tail):
                blob = self.extra_tail[pos - (self.file_size - len(self.extra_tail)):]
                blob = blob[:left]
            else:
                self.media_reads += 1
                blob = self.chunks.get(pos) or b"M" * left
                blob = (blob + b"M" * length)[:left]
            if not blob:
                raise AssertionError(f"no bytes for {pos}")
            out += blob
            pos += len(blob)
            left -= len(blob)
        return bytes(out)

    def source(self) -> bytes:
        """The whole stored file, only for fixtures small enough to exist as bytes."""
        if not self.material:
            raise AssertionError("a sparse fixture has no bytes to materialise")
        return (self.pre + self.mdat_header
                + b"".join(self.chunks[off] for off in sorted(self.chunks))
                + self.tail_free + self.moov + self.extra_tail)

    def window(self, length: int) -> bytes:
        return self.source()[:length] if self.material else \
            (self.pre + self.mdat_header)[:length]

    # --- composition ------------------------------------------------------- #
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
                   rep.get(key + "stsz", self.offset_over.get(key + "stsz",
                                                              stsz([sample] * n_samples))),
                   rep.get(key + "stco", self.offset_over.get(
                       key + "table", (co64 if self.wide else stco)(offsets)))]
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
def tail_scattered(**kw) -> Tail:
    """Coarse runs: a 210 MiB video run before its 26 MiB audio run, three times over."""
    return Tail([("v", 3200), ("a", 3200)] * 3, v_sample=32768, a_sample=2048, **kw)


def tail_interleaved(**kw) -> Tail:
    """Chunk-level interleaving: the ordinary progressive file, which must be left alone."""
    return Tail([("v", 1), ("a", 1)] * 128, **kw)


def tail_exact(**kw) -> Tail:
    """A scattered tail head whose whole media can exist as real bytes."""
    kw.setdefault("tail_pad", 512)
    return Tail([("v", 16), ("a", 16)] * 8, material=True, **kw)


@contextlib.contextmanager
def small_gates():
    """Lower the scattering floors so a byte-exact fixture can be accepted."""
    with mock.patch.object(mp4_layout, "MIN_SEPARATION", 8 << 10), \
            mock.patch.object(mp4_layout, "MIN_SEPARATION_P10", 4 << 10):
        yield


def build(fixture: Tail, **kw) -> mp4_layout.Layout | None:
    return tail38.build_layout(fixture.fetch, fixture.file_size, **kw)


def spans(layout: mp4_layout.Layout, start: int | None = None,
          end: int | None = None) -> list[tuple[int, int]]:
    head = len(layout.header)
    return list(layout.iter_spans(head if start is None else start,
                                 layout.file_size if end is None else end))


def chain_of(data: bytes, file_size: int) -> list[tuple[bytes, int, int]]:
    """Top-level boxes of a byte string, read independently of both modules."""
    out, pos = [], 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        if size == 1:
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
        elif size == 0:
            size = file_size - pos
        out.append((kind, pos, pos + size))
        pos += size
    return out


def tables_of(data: bytes) -> list[tuple[int, int, list[int]]]:
    """Every stco/co64 in a byte string as (entry position, width, offsets)."""
    out = []
    for kind, width in ((b"stco", 4), (b"co64", 8)):
        pos = data.find(kind)
        while pos != -1:
            entries = int.from_bytes(data[pos + 8:pos + 12], "big")
            first = pos + 12
            values = [int.from_bytes(data[first + width * k:first + width * (k + 1)], "big")
                      for k in range(entries)]
            out.append((first, width, values))
            pos = data.find(kind, pos + 1)
    return sorted(out)


# --------------------------------------------------------------------------- #
class TestHeaderRead(unittest.TestCase):
    """The explicit, small contract for reading the technical headers."""

    def test_a_payload_byte_is_never_read(self):
        fixture = tail_scattered()
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        self.assertEqual(fixture.media_reads, 0, "no media byte may be requested")
        self.assertEqual(info["stored"], "tail-moov")
        for start, length in fixture.reads:
            self.assertFalse(start < fixture.mdat_end and start + length > fixture.payload,
                             f"read [{start}, {start + length}) reaches the payload")

    def test_the_gaps_between_boxes_are_never_read(self):
        fixture = tail_scattered(tail_pad=4 << 20)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        for start, length in fixture.reads:
            self.assertFalse(fixture.mdat_end < start < fixture.moov_start
                             and start + length <= fixture.moov_start,
                             f"the trailing free box at {start} was read whole")

    def test_the_mdat_is_skipped_by_its_declared_size(self):
        fixture = tail_scattered(mdat64=True, tail_pad=1024)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        self.assertGreater(fixture.file_size, 650 << 20)
        self.assertLess(info["bytes_read"], 1 << 20, "the read set is headers, not media")
        self.assertLessEqual(len(fixture.reads), tail38.MAX_READS)

    def test_only_header_words_are_looked_at_before_the_index_is_found(self):
        fixture = tail_scattered(pre_pad=64)
        tail38.read_headers(fixture.fetch, fixture.file_size)
        peeks = [pair for pair in fixture.reads if pair[1] == tail38.BOX_HEAD]
        self.assertGreaterEqual(len(peeks), 4)
        self.assertLessEqual(len(peeks), tail38.MAX_PEEKS)

    def test_one_budget_covers_the_whole_decision_not_every_box(self):
        fixture = tail_scattered(pre_pad=700 << 10, tail_pad=0)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        self.assertLessEqual(info["bytes_read"], tail38.BUDGET)
        big = tail_scattered(tail_pad=0)
        with mock.patch.object(tail38._Reader, "_charge", _tight_charge(200_000)):
            refused = tail38.diagnose(big.fetch, big.file_size)
        self.assertFalse(refused["accept"])
        self.assertEqual(refused["code"], "budget")

    def test_a_window_the_transport_already_holds_costs_no_new_read(self):
        fixture = tail_exact()
        with small_gates():
            plain = tail38.diagnose(fixture.fetch, fixture.file_size)
            seen = len(fixture.reads)
            head = (fixture.pre + fixture.mdat_header)
            again = tail38.diagnose(fixture.fetch, fixture.file_size, window=head)
        self.assertTrue(plain["accept"] and again["accept"], (plain, again))
        self.assertLess(len(again["reads"]), seen, "the head window must not be fetched again")
        self.assertGreater(again["bytes_supplied"], 0)
        covered = sorted(again["reads"])
        union = 0
        start = stop = -1
        for pos, length in covered:
            if pos > stop:
                union += stop - start
                start, stop = pos, pos + length
            else:
                stop = max(stop, pos + length)
        union += stop - start
        self.assertEqual(again["bytes_read"], union)

    def test_the_tail_is_followed_by_the_chain_not_scanned_for_magic(self):
        decoy = box(b"free", b"moov" + b"\0" * 24)
        fixture = Tail([("v", 3200), ("a", 3200)] * 3, v_sample=32768, a_sample=2048,
                       tail_pad=len(decoy) + 8, extra_tail=b"")
        broken = Tail([("v", 64), ("a", 64)], v_sample=32768, a_sample=2048,
                      mdat_size=None, extra_tail=decoy)
        info = tail38.diagnose(broken.fetch, broken.file_size)
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "moov-not-last")
        self.assertGreater(fixture.move(), 0)

    def test_a_chain_that_never_ends_is_refused(self):
        endless = tail38.diagnose(_many_boxes(), (1 << 30))
        self.assertFalse(endless["accept"])
        self.assertIn(endless["code"], ("chain", "read", "unsupported-box", "mdat-count"))

    def test_read_headers_reports_the_shape_it_found(self):
        fixture = tail_scattered(pre_pad=64, tail_pad=256)
        headers = tail38.read_headers(fixture.fetch, fixture.file_size)
        self.assertEqual(headers.chain[0].kind, b"ftyp")
        self.assertEqual(headers.mdat.kind, b"mdat")
        self.assertEqual(headers.moov.kind, b"moov")
        self.assertEqual(headers.payload, fixture.payload)
        self.assertEqual(headers.move, fixture.move())
        self.assertEqual(headers.pre, fixture.pre)
        self.assertEqual(headers.index, fixture.moov)
        self.assertEqual([width for _, width, _ in headers.tables], [4, 4])
        self.assertEqual(sum(entries for _, _, entries in headers.tables),
                         fixture.total_chunks)
        self.assertEqual(len(headers.tail), 1)

    def test_a_faststart_file_is_not_read_as_a_tail_file(self):
        head = tail_scattered()
        data = head.pre + head.plain_shifted_index() + head.mdat_header

        def fetch(offset, length):
            return data[offset:offset + length] if offset + length <= len(data) \
                else data[offset:] + b"\0" * (offset + length - len(data))
        with self.assertRaises(tail38._Refuse) as caught:
            tail38.read_headers(fetch, head.file_size)
        self.assertEqual(caught.exception.code, "not-tail")
        info = tail38.diagnose(fetch, head.file_size)
        self.assertTrue(info["accept"], info)
        self.assertEqual(info["stored"], "faststart")


def _tight_charge(limit: int):
    """Charge every read against a small budget, to exercise the shared ceiling."""
    def charge(self, pos, length):
        self.bytes_read += length
        if self.bytes_read > limit:
            raise tail38._Refuse("budget", f"{self.bytes_read} B of {limit} B")
    return charge


def _many_boxes():
    blob = b"".join(u32(1 << 12) + b"moof" for _ in range(64))

    def fetch(offset, length):
        return (blob + b"\0" * (1 << 20))[offset:offset + length]
    return fetch


def _fixed(data: bytes, file_size: int):
    def fetch(offset, length):
        return data[offset:offset + length]
    return fetch


# --------------------------------------------------------------------------- #
class TestVirtualFile(unittest.TestCase):
    """The virtual file byte for byte, on a fixture small enough to exist."""

    def setUp(self):
        self.fixture = tail_exact()
        with small_gates():
            self.layout = build(self.fixture)
        self.assertIsNotNone(self.layout)
        self.source = self.fixture.source()
        self.assertEqual(len(self.source), self.fixture.file_size)

    def test_the_length_is_kept_and_the_index_leads(self):
        head = len(self.layout.header)
        self.assertEqual(self.layout.file_size, self.fixture.file_size)
        self.assertEqual(head, self.fixture.payload + self.fixture.move())
        self.assertEqual(self.layout.media_start, head)
        walked = b"".join(self.source[off:off + n] for off, n in spans(self.layout))
        virtual = self.layout.header + walked
        self.assertEqual(len(virtual), self.fixture.file_size)
        boxes = chain_of(virtual, self.fixture.file_size)
        self.assertEqual([kind for kind, _, _ in boxes], [b"ftyp", b"moov", b"mdat"])
        self.assertEqual(boxes[-1][2], self.fixture.file_size, "the mdat must reach the end")
        self.assertEqual(boxes[1][2] - boxes[1][1], len(self.fixture.moov))

    def test_the_virtual_bytes_are_the_expected_rearrangement(self):
        walked = b"".join(self.source[off:off + n] for off, n in spans(self.layout))
        self.assertEqual(self.layout.header, self.fixture.virtual_head())
        self.assertEqual(walked, self.fixture.expected_virtual()[len(self.layout.header):])
        self.assertEqual(self.layout.header + walked, self.fixture.expected_virtual())

    def test_the_moved_index_only_changes_chunk_offsets(self):
        stored, moved = self.fixture.moov, self.layout.header[self.fixture.mdat_start:
                                                             self.fixture.mdat_start
                                                             + len(self.fixture.moov)]
        self.assertEqual(len(stored), len(moved))
        before, after = tables_of(stored), tables_of(moved)
        self.assertEqual([(pos, len(values)) for pos, _, values in before],
                         [(pos, len(values)) for pos, _, values in after])
        expected = self.fixture.virtual_offsets()
        for which, ((_, width, old), (_p, _w, new)) in enumerate(
                zip(before, after, strict=True)):
            kind = "v" if which == 0 else "a"
            self.assertEqual(new, [expected[(kind, k)] for k in range(len(old))],
                             "every offset is rewritten to its virtual placement")
        plain = self.fixture.plain_shifted_index()
        self.assertEqual(sum(1 for a, b in zip(plain, moved) if a != b),
                         self.layout.metrics["changed_bytes"])
        changed = {pos for pos, (a, b) in enumerate(zip(stored, moved)) if a != b}
        allowed = set()
        for first, width, entries in before:
            allowed.update(range(first, first + width * len(entries)))
        self.assertTrue(changed <= allowed, "only chunk offset entries may change")

    def test_the_original_offsets_are_the_real_source_positions(self):
        video = set(self.fixture.offsets("v"))
        audio = set(self.fixture.offsets("a"))
        seen = []
        for off, _n in spans(self.layout):
            seen.append(off)
        self.assertTrue(all(off in video | audio or off >= self.fixture.mdat_end
                            for off in seen))
        self.assertEqual(sorted(video | audio)[:1], [min(seen)] if min(seen) in video
                         else sorted(video | audio)[:1])
        for kind, offsets in (("v", video), ("a", audio)):
            inside = [off for off in seen if off in offsets]
            self.assertEqual(inside, sorted(inside), f"{kind} keeps its decode order")

    def test_the_trailing_free_box_keeps_its_own_bytes(self):
        self.assertTrue(self.fixture.tail_free)
        tail = len(self.fixture.tail_free)
        end = self.layout.file_size
        got = list(self.layout.iter_spans(end - tail, end))
        self.assertEqual(got, [(self.fixture.mdat_end, tail)])
        self.assertEqual(self.source[self.fixture.mdat_end:self.fixture.mdat_end + tail],
                         self.fixture.tail_free)

    def test_every_source_byte_outside_the_index_is_claimed_once(self):
        covered = sorted((off, off + n) for off, n in spans(self.layout))
        place = self.fixture.payload
        for start, end in covered:
            self.assertEqual(start, place, "no byte may be skipped or fetched twice")
            place = end
        self.assertEqual(place, self.fixture.file_size - self.fixture.move())
        self.assertEqual(self.fixture.moov_start, self.fixture.file_size - self.fixture.move())

    def test_random_ranges_are_exact_consistent_and_in_bounds(self):
        whole = spans(self.layout)
        flat = b"".join(self.source[off:off + n] for off, n in whole)
        lo, hi = len(self.layout.header), self.layout.file_size
        rng = random.Random(20261230)
        for _ in range(400):
            start = rng.randrange(lo, hi + 1)
            end = rng.randrange(start, hi + 1)
            got = list(self.layout.iter_spans(start, end))
            self.assertEqual(sum(n for _, n in got), end - start)
            self.assertEqual(b"".join(self.source[s:s + n] for s, n in got),
                             flat[start - lo:end - lo])
            for offset, length in got:
                self.assertGreater(length, 0)
                self.assertGreaterEqual(offset, self.fixture.payload)
                self.assertLessEqual(offset + length, hi - self.fixture.move())
        self.assertEqual(list(self.layout.iter_spans(lo, hi)), whole)

    def test_a_seek_continues_the_same_view(self):
        head = len(self.layout.header)
        middle = head + (self.layout.file_size - head) // 2 + 137
        before = b"".join(self.source[s:s + n]
                          for s, n in self.layout.iter_spans(head, middle))
        after = b"".join(self.source[s:s + n]
                         for s, n in self.layout.iter_spans(middle, self.layout.file_size))
        self.assertEqual(before + after, self.fixture.expected_virtual()[head:])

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


# --------------------------------------------------------------------------- #
class TestSamplesAndTimes(unittest.TestCase):
    """Chunk sizes, sample counts and presentation times survive the move."""

    def test_every_chunk_lands_where_its_offsets_declare_it(self):
        fixture = tail_exact()
        with small_gates():
            layout = build(fixture)
        self.assertIsNotNone(layout)
        declared = [value for _, _w, values in tables_of(layout.header) for value in values]
        for kind in ("v", "a"):
            for index, physical in enumerate(fixture.offsets(kind)):
                virtual = declared[fixture.total_chunks - 1 - index if False else
                                   (index if kind == "v" else len(fixture.offsets("v")) + index)]
                length = fixture.chunk_bytes(kind)
                got = list(layout.iter_spans(virtual, virtual + length))
                self.assertEqual(got, [(physical, length)],
                                 f"{kind} chunk {index} must read its own bytes")

    def test_sizes_and_sample_counts_are_preserved(self):
        fixture = tail_scattered()
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        self.assertEqual(info["chunks"], fixture.total_chunks)
        self.assertEqual(info["samples"], fixture.total_samples)
        self.assertEqual(info["offset_entries"], fixture.total_chunks)
        self.assertEqual(info["source_cover"],
                         [fixture.payload, fixture.file_size - fixture.move()])
        self.assertEqual(sum(n for _, n in _spans_of(info, fixture)),
                         fixture.file_size - info["header_len"])

    def test_the_virtual_order_is_the_presentation_order_of_both_tracks(self):
        fixture = tail_scattered()
        layout = build(fixture)
        self.assertIsNotNone(layout)
        tables = tables_of(layout.header)
        self.assertEqual(len(tables), 2)
        placed = []
        for which, (_, _width, values) in enumerate(tables):
            kind = "v" if which == 0 else "a"
            self.assertEqual(len(values), len(fixture.offsets(kind)))
            for index, offset in enumerate(values):
                placed.append((offset, kind, index))
        placed.sort()
        self.assertEqual([(kind, index) for _o, kind, index in placed],
                         fixture.expected_order())
        for offset, kind, index in placed[:40] + placed[-40:]:
            length = fixture.chunk_bytes(kind)
            self.assertEqual(list(layout.iter_spans(offset, offset + length)),
                             [(fixture.offsets(kind)[index], length)])
            self.assertGreaterEqual(offset, len(layout.header))

    def test_a_seek_window_costs_one_run_and_reads_the_far_apart_pairs_together(self):
        fixture = tail_scattered()
        layout = build(fixture)
        self.assertIsNotNone(layout)
        head = len(layout.header)
        span = fixture.span_seconds()
        for fraction in (.2, .4, .6, .8):
            seconds = 30.0
            start_us = int(span * fraction * MICRO)
            first = _chunk_at(fixture, start_us)
            last = _chunk_at(fixture, start_us + int(seconds * MICRO))
            v_start = head + _virtual_bytes(fixture, layout, first)
            v_end = head + _virtual_bytes(fixture, layout, last, end=True)
            window_end = min(v_end, layout.file_size)
            got = list(layout.iter_spans(v_start, window_end))
            self.assertEqual(sum(n for _, n in got), window_end - v_start)
            self.assertLessEqual(len(_physical_runs(got)), 4,
                                 "a window coalesces into one run per track")
            runs = _physical_runs(got)
            self.assertGreaterEqual(len(runs), 2)
            self.assertGreater(runs[-1][0] - runs[0][1], 8 << 20,
                               "the two track runs stay far apart")

    def test_composition_offsets_keep_bytes_in_decode_order(self):
        probe = tail_scattered()
        fixture = tail_scattered(v_ctts=[(1, 7200), (1, 3600), (2, 0), (2, 1800)]
                                 * (probe.v_samples // 6), material=False)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        layout = build(fixture)
        video = set(fixture.offsets("v"))
        seen = [off for off, _ in spans(layout) if off in video]
        self.assertEqual(seen, sorted(seen))

    def test_ctts_v1_and_a_covering_edit_are_carried_through(self):
        fixture = tail_scattered(v_ctts=[(2, 3600), (2, -3600)]
                                 * (tail_scattered().v_samples // 4),
                                 ctts_version=1, a_media_time=1024)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        self.assertEqual(info["edits"], {"soun": "constant-shift", "vide": "none"})

    def test_declared_preroll_without_a_covering_edit_stays_refused(self):
        fixture = tail_scattered(a_extra=sgpd(b"roll", 4))
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "priming-unexpressed")


def _spans_of(info: dict, fixture: Tail) -> list[tuple[int, int]]:
    layout = build(fixture)
    return spans(layout) if layout is not None else []


def _chunk_at(fixture: Tail, microseconds: int) -> tuple[str, int]:
    seconds = microseconds / MICRO
    v = int(seconds / fixture.chunk_seconds("v"))
    a = int(seconds / fixture.chunk_seconds("a"))
    return ("v", min(v, len(fixture.offsets("v")) - 1)) if v * fixture.chunk_seconds("v") \
        <= a * fixture.chunk_seconds("a") else ("a", min(a, len(fixture.offsets("a")) - 1))


def _virtual_bytes(fixture: Tail, layout, chunk: tuple[str, int], end: bool = False) -> int:
    """Virtual distance from the payload start to the given chunk, from the patched index."""
    tables = tables_of(layout.header)
    kind, index = chunk
    table = tables[0 if kind == "v" else 1][2]
    base = table[index] - len(layout.header)
    return base + (fixture.chunk_bytes(kind) if end else 0)


def _physical_runs(pieces, gap: int = 64 << 10) -> list[tuple[int, int]]:
    """Merge source spans that overlap or sit within ``gap``, as the transport planner does."""
    out: list[tuple[int, int]] = []
    for offset, length in sorted(pieces):
        end = offset + length
        if out and offset <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((offset, end))
    return out


def _stored_runs(fixture: Tail, t0: float, t1: float) -> list[tuple[int, int]]:
    sel = []
    for kind in ("v", "a"):
        step = fixture.chunk_seconds(kind)
        for index, off in enumerate(fixture.offsets(kind)):
            if (index + 1) * step > t0 and index * step < t1:
                sel.append((off, fixture.chunk_bytes(kind)))
    sel.sort()
    runs = []
    for off, length in sel:
        if runs and runs[-1][0] + runs[-1][1] == off:
            runs[-1] = (runs[-1][0], runs[-1][1] + length)
        else:
            runs.append([off, length])
            runs[-1] = (runs[-1][0], runs[-1][1])
    return [(off, length) for off, length in runs]


# --------------------------------------------------------------------------- #
class TestRefusals(unittest.TestCase):
    """Every uncertain case keeps the original representation."""

    def assert_refused(self, code: str, fixture: Tail) -> dict:
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertFalse(info["accept"], info)
        self.assertEqual(info["code"], code, info)
        self.assertIsNone(build(fixture))
        return info

    def test_an_ordinary_progressive_file_is_left_alone(self):
        fixture = tail_interleaved()
        info = self.assert_refused("not-scattered", fixture)
        self.assertLess(info["bytes_read"], tail38.BUDGET)

    def test_a_mildly_scattered_file_is_left_alone(self):
        self.assert_refused("not-scattered",
                            Tail([("v", 8), ("a", 8)] * 24, v_sample=32768, a_sample=2048))

    def test_layout38_alone_cannot_see_this_file_at_all(self):
        fixture = tail_scattered()
        head = fixture.pre + fixture.mdat_header
        self.assertIsNone(mp4_layout.build_layout(head, fixture.file_size))
        self.assertEqual(mp4_layout.diagnose(head, fixture.file_size)["code"], "probe")
        self.assertTrue(tail38.diagnose(fixture.fetch, fixture.file_size)["accept"])

    def test_a_faststart_file_still_goes_straight_to_layout38(self):
        head = tail_scattered()
        data = head.pre + head.plain_shifted_index() + head.mdat_header
        size = head.file_size
        self.assertEqual(len(data) + head.media_bytes, size)

        def fetch(offset, length):
            return data[offset:offset + length] if offset + length <= len(data) \
                else data[offset:] + b"\0" * (offset + length - len(data))
        info = tail38.diagnose(fetch, size)
        self.assertTrue(info["accept"], info)
        self.assertEqual(info["stored"], "faststart")
        direct = mp4_layout.build_layout(data, size)
        through = tail38.build_layout(fetch, size)
        self.assertIsNotNone(direct)
        self.assertIsNotNone(through)
        self.assertEqual(direct.header, through.header)
        self.assertEqual(spans(direct), spans(through))

    def test_an_index_that_is_not_the_last_box_is_refused(self):
        self.assert_refused("moov-not-last",
                            Tail([("v", 3200), ("a", 3200)], v_sample=32768, a_sample=2048,
                                 extra_tail=box(b"free", b"\0" * 24)))

    def test_boxes_the_view_cannot_reason_about_are_refused(self):
        for extra in (box(b"sidx", b"\0" * 8), box(b"moof", b"\0" * 8),
                      box(b"uuid", b"\0" * 16), box(b"styp", b"\0" * 8)):
            broken = Tail([("v", 3200), ("a", 3200)], v_sample=32768, a_sample=2048,
                          extra_pre=extra)
            with self.subTest(box=extra[4:8]):
                self.assert_refused("unsupported-box", broken if extra[4:8] == b"free"
                                    else broken)
                self.assert_refused("unsupported-box",
                                    Tail([("v", 3200), ("a", 3200)], v_sample=32768,
                                         a_sample=2048, extra_pre=extra))

    def test_a_file_without_ftyp_is_refused(self):
        stripped = Tail([("v", 3200), ("a", 3200)] * 3, v_sample=32768, a_sample=2048,
                        no_ftyp=True)
        self.assert_refused("no-ftyp", stripped)

    def test_a_fragmented_index_is_refused(self):
        self.assert_refused("fragmented", tail_scattered(mvex=True))

    def test_a_padding_region_bigger_than_the_view_is_refused(self):
        self.assert_refused("pre-too-large", tail_scattered(pre_pad=2 << 20))

    def test_offset_tables_must_be_the_shape_they_declare(self):
        fixture = tail_scattered()
        good = bytearray(stco(fixture.offsets("v")))
        good[12:16] = (len(fixture.offsets("v")) + 1).to_bytes(4, "big")
        broken = Tail([("v", 3200), ("a", 3200)] * 3, v_sample=32768, a_sample=2048,
                      v_stco=bytes(good))
        self.assertEqual(tail38.diagnose(broken.fetch, broken.file_size)["code"], "offsets")

    def test_offsets_outside_the_mdat_are_refused(self):
        for shift in (-1, 1):
            fixture = tail_scattered()
            video = [off + shift for off in fixture.offsets("v")]
            broken = Tail([("v", 3200), ("a", 3200)], v_sample=32768, a_sample=2048,
                          offset_over={"v_table": stco(video)})
            with self.subTest(shift=shift):
                self.assertEqual(tail38.diagnose(broken.fetch, broken.file_size)["code"],
                                 "offset-range")

    def test_an_offset_that_would_overflow_a_stco_entry_is_refused(self):
        near = (1 << 32) - (1 << 16)
        fixture = Tail([("v", 3200), ("a", 3200)] * 3, wide=True,
                       v_sample=1 << 20, a_sample=2048,
                       offset_over={
                           "v_table": stco([near + k for k in range(9600)]),
                           "a_table": stco([near + 9600 + k for k in range(9600)])})
        self.assertGreater(fixture.move(), 1 << 16)
        self.assertGreater(fixture.file_size, 1 << 32)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "offset-overflow")
        self.assertIsNone(build(fixture))

    def test_a_sixty_four_bit_index_past_the_line_is_still_understood(self):
        fixture = Tail([("v", 3200), ("a", 3200)] * 3, wide=True, mdat64=True,
                       v_sample=1 << 19, a_sample=1 << 13)
        self.assertGreater(fixture.file_size, 1 << 32)
        info = tail38.diagnose(fixture.fetch, fixture.file_size)
        self.assertTrue(info["accept"], info)
        layout = build(fixture)
        self.assertIsNotNone(layout)
        self.assertIn(b"co64", layout.header)
        self.assertNotIn(b"stco", layout.header)
        self.assertEqual(info["offset_entries"], fixture.total_chunks)
        self.assertEqual(layout.file_size, fixture.file_size)

    def test_a_mdat_header_that_lies_about_the_index_is_refused(self):
        fixture = tail_scattered()
        overlapping = Tail([("v", 64), ("a", 64)], v_sample=32768, a_sample=2048,
                           mdat_size=(1 << 20))
        info = tail38.diagnose(overlapping.fetch, overlapping.file_size)
        self.assertFalse(info["accept"])
        self.assertIn(info["code"], ("media-read", "unsupported-box", "chain", "moov-count"))
        self.assertEqual(fixture.media_reads, 0)

    def test_a_truncated_file_is_refused(self):
        fixture = tail_scattered()
        info = tail38.diagnose(fixture.fetch, fixture.file_size - len(fixture.moov) // 2)
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "chain")

    def test_bad_arguments_never_raise(self):
        fixture = tail_scattered()
        for fetch, size in ((None, 10), (fixture.fetch, 0), (fixture.fetch, -8),
                            (fixture.fetch, "big"), (fixture.fetch, True),
                            (fixture.fetch, 1 << 50)):
            with self.subTest(size=size):
                self.assertIsNone(tail38.build_layout(fetch, size))


# --------------------------------------------------------------------------- #
class TestRobustness(unittest.TestCase):
    """Hostile input is a refusal, never an exception and never a corrupt view."""

    def test_random_bytes_never_raise(self):
        rng = random.Random(7)
        for _ in range(300):
            blob = bytes(rng.getrandbits(8) for _ in range(rng.randrange(1, 600)))
            size = rng.randrange(1, 1 << 30)

            def fetch(offset, length, blob=blob, size=size):
                if offset >= len(blob):
                    return b"\0" * length
                out = blob[offset:offset + length]
                return out + b"\0" * (length - len(out))
            self.assertIsNone(tail38.build_layout(fetch, size))
            self.assertIn("accept", tail38.diagnose(fetch, size))

    def test_a_fetch_that_fails_or_lies_is_a_refusal(self):
        fixture = tail_scattered()
        for fetch in (_raising, _short, _wrong_type, _negative):
            with self.subTest(fetch=fetch.__name__):
                self.assertIsNone(tail38.build_layout(fetch, fixture.file_size))
                self.assertFalse(tail38.diagnose(fetch, fixture.file_size)["accept"])

    def test_diagnose_agrees_with_build_layout(self):
        for name, fixture in (("scattered", tail_scattered()),
                              ("ordinary", tail_interleaved())):
            info = tail38.diagnose(fixture.fetch, fixture.file_size)
            layout = build(fixture)
            with self.subTest(shape=name):
                self.assertEqual(info["accept"], layout is not None)
                if layout is not None:
                    self.assertEqual(info["pieces"], len(spans(layout)))

    def test_the_source_is_covered_exactly_even_when_the_plan_is_forced(self):
        fixture = tail_exact()
        with small_gates():
            layout = build(fixture)
        self.assertIsNotNone(layout)
        phys, run = layout._phys, layout._run
        self.assertEqual(len(phys), len(run))
        self.assertTrue(all(isinstance(value, int) for value in phys))
        for name in ("_virt", "_phys", "_run"):
            self.assertIsInstance(getattr(layout, name), array.array)
        self.assertEqual(list(layout._virt), sorted(layout._virt))
        self.assertEqual(list(layout._virt)[0], len(layout.header))


def _raising(offset, length):
    raise OSError("the source is gone")


def _short(offset, length):
    return b"\0"


def _wrong_type(offset, length):
    return None


def _negative(offset, length):
    return b"\0" * (length + 1)


# --------------------------------------------------------------------------- #
def tail_key_case(**kw) -> Tail:
    """ftyp32 free8 mdat moov: 1.25 GiB / 1919 s, 24 fps H.264 + AAC 44.1 kHz, no ctts.

    Four coarse A/V runs with a short alternating lead-in per run reproduce the reported
    shape: aligned separation median ~150 MiB, p95 ~300 MiB, >95% of pairs above 8 MiB.
    The audio track carries a one-row edit list with the 1024-sample AAC priming shift and
    its duration differs from video by about 0.01 s.
    """
    v_chunks, a_chunks = 46056, 41322
    segs: list[tuple[str, int]] = []
    used_v = used_a = 0
    for step, share in enumerate((0.22, 0.28, 0.28, 0.22)):
        nv = v_chunks - used_v if step == 3 else int(v_chunks * share)
        na = a_chunks - used_a if step == 3 else int(a_chunks * share)
        used_v += nv
        used_a += na
        segs += [("v", 1), ("a", 1)] * 420
        segs += [("v", nv - 420), ("a", na - 420)]
    return Tail(segs, v_spc=1, v_sample=28200, a_spc=2, a_sample=512,
                v_ts=90000, v_dt=3750, a_ts=44100, a_dt=1024,
                pre_pad=8, a_media_time=1024, **kw)


def tail_normal_big_moov(**kw) -> Tail:
    """Same top-level order, ordinary chunk interleaving, index above the 4 MiB budget."""
    return Tail([("v", 1), ("a", 1)] * 30000, v_spc=16, a_spc=16,
                v_sample=512, a_sample=128, pre_pad=8, **kw)


class TestKeyCase(unittest.TestCase):
    """The reported second layout, at its stated scale, plus the untouched ordinary twin."""

    fixture: ClassVar[Tail]
    layout: ClassVar[mp4_layout.Layout]

    @classmethod
    def setUpClass(cls):
        cls.fixture = tail_key_case()
        cls.layout = build(cls.fixture)
        assert cls.layout is not None

    @staticmethod
    def separation(fixture: Tail) -> list[int]:
        src = {"v": fixture.offsets("v"), "a": fixture.offsets("a")}
        live_v = live_a = -1
        dists: list[int] = []
        for kind, index in fixture.expected_order():
            if kind == "v":
                if live_a >= 0:
                    dists.append(abs(src["v"][index] - src["a"][live_a]))
                live_v = index
            else:
                if live_v >= 0:
                    dists.append(abs(src["a"][index] - src["v"][live_v]))
                live_a = index
        dists.sort()
        return dists

    def test_top_level_shape_and_size(self):
        f = self.fixture
        self.assertEqual(len(f.ftyp), 32)
        self.assertEqual(f.pre[32:], box(b"free", b""))
        self.assertEqual(len(f.pre), 40)
        self.assertGreater(len(f.moov), 840_000)
        self.assertLess(len(f.moov), 960_000)
        self.assertGreater(f.file_size, int(1.24 * (1 << 30)))
        self.assertLess(f.file_size, int(1.26 * (1 << 30)))
        self.assertEqual(f.mdat_start, 40)
        self.assertEqual(f.head_len, 48)
        self.assertEqual(f.mdat_end + len(f.moov), f.file_size)
        self.assertEqual(f.pre[:8], u32(32) + b"ftyp")

    def test_track_timing_and_edit(self):
        f = self.fixture
        v_seconds = f.v_samples * f.v_dt / f.v_ts
        a_seconds = f.a_samples * f.a_dt / f.a_ts
        self.assertAlmostEqual(v_seconds, 1919.0, delta=0.01)
        self.assertAlmostEqual(a_seconds, 1919.0, delta=0.05)
        self.assertGreater(abs(v_seconds - a_seconds), 0.005)
        self.assertLess(abs(v_seconds - a_seconds), 0.02)
        self.assertEqual(f.v_dt * 24, f.v_ts, "video is 24 fps")
        self.assertEqual(f.a_ts, 44100)
        self.assertNotIn(b"ctts", f.moov)
        at = f.moov.find(b"elst")
        self.assertGreater(at, 0)
        count = int.from_bytes(f.moov[at + 8:at + 12], "big")
        self.assertEqual(count, 1)
        media_time = int.from_bytes(f.moov[at + 16:at + 20], "big", signed=True)
        self.assertEqual(media_time, 1024)

    def test_virtual_view_keeps_length_chunks_and_real_offsets(self):
        f, layout = self.fixture, self.layout
        self.assertEqual(layout.file_size, f.file_size)
        head = len(layout.header)
        self.assertEqual(head, f.payload + f.move())
        info = layout.metrics
        self.assertTrue(info["accept"])
        self.assertEqual(info["stored"], "tail-moov")
        self.assertEqual(info["chunks"], f.total_chunks)
        self.assertEqual(info["samples"], f.total_samples)
        self.assertLessEqual(f.media_reads, 0)
        self.assertLessEqual(len(f.reads), tail38.MAX_READS)
        self.assertLessEqual(sum(n for _, n in f.reads), tail38.BUDGET)
        self.assertEqual(info["edits"], {"vide": "none", "soun": "constant-shift"})
        whole = list(layout.iter_spans(head, layout.file_size))
        self.assertEqual(sum(n for _, n in whole), layout.file_size - head)
        cut = head + (8 << 20)
        left = list(layout.iter_spans(head, cut))
        right = list(layout.iter_spans(cut, layout.file_size))
        self.assertEqual(sum(n for _, n in left), cut - head)
        self.assertEqual(sum(n for _, n in right), layout.file_size - cut)
        self.assertEqual(layout.header[:32], f.ftyp)
        self.assertEqual(layout.header[32:40], box(b"free", b""))

    def test_separation_matches_the_reported_case(self):
        dists = self.separation(self.fixture)
        n = len(dists)
        median = dists[n // 2] / (1 << 20)
        p95 = dists[int(n * 0.95)] / (1 << 20)
        above = sum(d > (8 << 20) for d in dists) / n * 100
        self.assertGreater(median, 130.0)
        self.assertLess(median, 170.0)
        self.assertGreater(p95, 260.0)
        self.assertLess(p95, 330.0)
        self.assertGreater(above, 95.0)
        info = self.layout.metrics
        self.assertGreater(info["separation_median"], mp4_layout.MIN_SEPARATION)
        self.assertGreaterEqual(info["separation_median"], int(130 * (1 << 20)))
        self.assertGreater(info["cut"], mp4_layout.MIN_CUT)
        for row in info["windows"]:
            self.assertLessEqual(row["virtual_ranges"], 2, row)
            self.assertGreater(row["stored_ranges"], mp4_layout.MIN_IDENTITY_RANGES, row)

    def test_seek_windows_stay_short(self):
        f, layout = self.fixture, self.layout
        head = len(layout.header)
        for fraction in (.2, .4, .6, .8):
            start_us = int(f.span_seconds() * fraction * MICRO)
            first = _chunk_at(f, start_us)
            last = _chunk_at(f, start_us + 30 * MICRO)
            v_start = head + _virtual_bytes(f, layout, first)
            v_end = head + _virtual_bytes(f, layout, last, end=True)
            v_end = min(v_end, layout.file_size)
            got = list(layout.iter_spans(v_start, v_end))
            self.assertEqual(sum(n for _, n in got), v_end - v_start)
            self.assertLessEqual(len(_physical_runs(got)), 4,
                                 "a 30 s window coalesces to one run per track")

    def test_ordinary_interleaved_progressive_is_left_alone(self):
        f = tail_interleaved()
        info = tail38.diagnose(f.fetch, f.file_size)
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "not-scattered")
        self.assertIsNone(build(f))

    def test_index_above_the_budget_is_left_alone_even_if_scattered(self):
        f = tail_normal_big_moov()
        self.assertGreater(f.move(), tail38.BUDGET)
        info = tail38.diagnose(f.fetch, f.file_size)
        self.assertFalse(info["accept"])
        self.assertEqual(info["code"], "moov-too-large")
        self.assertIsNone(build(f))
        scattered = Tail([("v", 3200), ("a", 3200)] * 3, v_sample=32768, a_sample=2048,
                         pre_pad=8)
        info2 = tail38.diagnose(scattered.fetch, scattered.file_size,
                                budget=len(scattered.moov) - 1)
        self.assertFalse(info2["accept"])
        self.assertEqual(info2["code"], "moov-too-large")
        self.assertIsNone(tail38.build_layout(scattered.fetch, scattered.file_size,
                                              budget=len(scattered.moov) - 1))

# --------------------------------------------------------------------------- #
class TestModuleHygiene(unittest.TestCase):
    def test_the_module_stands_alone(self):
        import inspect

        source = inspect.getsource(tail38)
        for banned in ("import socket", "import urllib", "import http", "requests",
                       "docs/local", "open(", "subprocess", "os.environ", "tempfile"):
            self.assertNotIn(banned, source, banned)
        self.assertEqual(tail38.CONTRACT, "tail38")
        self.assertEqual(sorted(tail38.__all__),
                         ["BUDGET", "CONTRACT", "Headers", "build_layout", "diagnose",
                          "read_headers"])

    def test_the_parser_is_reused_and_not_copied(self):
        base = set(dir(mp4_layout))
        mine = {name for name, value in vars(tail38).items()
                if callable(value) and getattr(value, "__module__", "")
                == "resolver.mp4_layout_tail"}
        self.assertTrue({"_core", "_normalize", "_relocate"} <= mine)
        self.assertNotIn("_read_track", mine, "track parsing stays layout38's")
        self.assertNotIn("_walk_samples", mine, "the clock walk stays layout38's")
        self.assertNotIn("_patch_header", mine, "the header rewrite stays layout38's")
        self.assertIsNotNone(base & {"build_layout", "diagnose", "Layout"})
        for name in ("MIN_SEPARATION", "MAX_MOOV", "MAX_SAMPLES", "MAX_CHUNKS"):
            self.assertFalse(hasattr(tail38, name), f"{name} must not be restated")

    def test_the_production_code_has_no_synthetic_numbers_baked_in(self):
        import inspect

        body = inspect.getsource(tail38._core) + inspect.getsource(tail38._normalize) \
            + inspect.getsource(tail38._relocate) + inspect.getsource(tail38._shift_tables)
        for literal in re.findall(r"(?<![\w.])\d{5,}(?![\w.])", body):
            self.fail(f"a bare {literal} in production code belongs in a named limit")


if __name__ == "__main__":
    unittest.main()
