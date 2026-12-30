"""parsefix38: independent acceptance tests for the MP4 layout parser.

These tests carry their own box writers on purpose.  The layout38 fixture factory laid
``sgpd`` out as ``grouping_type, count, entries`` and chose an audio timescale that divides a
second exactly, which is precisely the pair of assumptions the parser got wrong: the real box
numbers ``default_length`` before ``group_description_count`` (and carries
``grouping_type_structure`` at version 1), and 1024 ticks at 44100 Hz does not survive a floor
to microseconds.  A test written against that factory can only ever agree with it, so every
field below is written from ISO/IEC 14496-12 and each geometry is measured from its own plan
before the parser is asked anything about it.

Synthetic metadata only: no file, socket, service or media byte is touched.
"""

from __future__ import annotations

import random
import unittest

try:                                            # the project tree, as GitHub CI runs it
    from resolver import mp4_layout
    from resolver import mp4_layout_tail as tail38
except ImportError:                             # testguard: flat /src, modules staged by name
    import sys
    import types

    _pkg = types.ModuleType("resolver")
    _pkg.__path__ = []
    sys.modules["resolver"] = _pkg
    mp4_layout = __import__("mp4_layout")
    _pkg.mp4_layout = mp4_layout
    sys.modules["resolver.mp4_layout"] = mp4_layout
    tail38 = __import__("mp4_layout_tail")
    _pkg.mp4_layout_tail = tail38
    sys.modules["resolver.mp4_layout_tail"] = tail38

MOVIE_TS = 1000
US = 1_000_000
FLOOR = 8 << 20                                 # mp4_layout.MIN_SEPARATION_P10
MEDIAN = 32 << 20                               # mp4_layout.MIN_SEPARATION
AAC_TS = 44100                                  # the reported audio timescale
PRIME = 1024                                    # AAC priming, in audio ticks
VIDEO_TS = 24                                   # the reported video timescale
V_BYTES = 33_000                                # 6.5 Mbit/s at 24 fps, so two samples fill
A_BYTES = 560                                   # 65 kB and four audio samples 2.2 kB: the
#                                                median chunk sizes the aggregate tables show
IDENTITY = (0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
ROLL = (b"\x00\x00\x00\x1a" + b"sgpd" + b"\x00\x00\x00\x00" + b"roll"
        + b"\x00\x00\x00\x02" + b"\x00\x00\x00\x01" + b"\xff\xff")


# --------------------------------------------------------------------------- #
# one writer per box, fields in reference order
def u32(value: int) -> bytes:
    return int(value).to_bytes(4, "big")


def s16(value: int) -> bytes:
    return int(value).to_bytes(2, "big", signed=True)


def box(kind: bytes, payload: bytes) -> bytes:
    return u32(len(payload) + 8) + kind + payload


def fullbox(kind: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return box(kind, bytes([version]) + flags.to_bytes(3, "big") + payload)


def mvhd(timescale: int, duration: int) -> bytes:
    """creation(4) modification(4) timescale(4) duration(4) rate(4) volume(2) reserved(2)
    reserved(8) matrix(36) predefined(24) next_track_ID(4)."""
    return fullbox(b"mvhd", b"".join((
        b"\0" * 4, b"\0" * 4, u32(timescale), u32(duration), u32(0x00010000),
        (0x0100).to_bytes(2, "big"), b"\0" * 2, b"\0" * 8,
        b"".join(u32(v) for v in IDENTITY), b"\0" * 24, u32(4))))


def tkhd(*, version: int = 0, flags: int = 3, track_id: int = 1, duration: int = 0,
         layer: int = 0, group: int = 0, volume: int = 0, width: int = 1920,
         short: bool = False) -> bytes:
    """The version-dependent lead, then layer/alternate_group/volume/reserved/matrix/size.

    version 0 lead: creation(4) modification(4) track_id(4) reserved(4) duration(4)
                    reserved(8)                              -> 28 bytes
    version 1 lead: creation(8) modification(8) track_id(4) reserved(4) duration(8)
                    reserved(8)                              -> 40 bytes
    ``short`` ends the box after alternate_group, so the volume field is not there at all.
    """
    if version == 1:
        lead = (b"\0" * 16 + u32(track_id) + b"\0" * 4
                + duration.to_bytes(8, "big") + b"\0" * 8)
    else:
        lead = b"\0" * 8 + u32(track_id) + b"\0" * 4 + u32(duration) + b"\0" * 8
    body = lead + s16(layer) + s16(group)
    if not short:
        body += ((volume & 0xFFFF).to_bytes(2, "big") + b"\0" * 2
                 + b"".join(u32(v) for v in IDENTITY) + u32(width * 65536))
    return fullbox(b"tkhd", body, version=version, flags=flags)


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


def dref() -> bytes:
    """One self-contained data entry: a 12 B 'url ' box whose version/flags word is 1."""
    return box(b"dinf", fullbox(b"dref", u32(1) + u32(12) + b"url " + u32(1), flags=1))


def stsd(codec: bytes) -> bytes:
    return fullbox(b"stsd", u32(1) + box(codec, b"\0" * 6 + b"\0\1" + b"\0" * 16))


def stts(runs: list[tuple[int, int]]) -> bytes:
    return fullbox(b"stts", u32(len(runs))
                   + b"".join(u32(count) + u32(delta) for count, delta in runs))


def ctts(runs: list[tuple[int, int]], *, version: int = 0) -> bytes:
    return fullbox(b"ctts", u32(len(runs))
                   + b"".join(u32(count) + offset.to_bytes(4, "big", signed=True)
                              for count, offset in runs), version=version)


def stsc(runs: list[tuple[int, int, int]]) -> bytes:
    return fullbox(b"stsc", u32(len(runs))
                   + b"".join(u32(a) + u32(b) + u32(c) for a, b, c in runs))


def stsz(*, fixed: int, count: int) -> bytes:
    return fullbox(b"stsz", u32(fixed) + u32(count))


def stco(offsets: list[int]) -> bytes:
    return fullbox(b"stco", u32(len(offsets)) + b"".join(u32(o) for o in offsets))


def co64(offsets: list[int]) -> bytes:
    return fullbox(b"co64", u32(len(offsets)) + b"".join(o.to_bytes(8, "big")
                                                          for o in offsets))


def stss(numbers: list[int]) -> bytes:
    return fullbox(b"stss", u32(len(numbers)) + b"".join(u32(n) for n in numbers))


def elst(entries: list[tuple[int, int]], *, version: int = 0) -> bytes:
    """entries are (segment_duration, media_time); media_rate stays 1.0."""
    body = u32(len(entries))
    for segment, media in entries:
        if version == 1:
            body += (segment.to_bytes(8, "big") + media.to_bytes(8, "big", signed=True)
                     + u32(1 << 16))
        else:
            body += u32(segment) + int(media).to_bytes(4, "big", signed=True) + u32(1 << 16)
    return fullbox(b"elst", body, version=version)


def sgpd(grouping: bytes = b"roll", *distances: int, version: int = 0,
         default_length: int | None = None, structure: int = 0, count: int | None = None,
         entry_width: int = 2, trailing: bytes = b"") -> bytes:
    """Sample group descriptions: type, [structure at v1], default_length, count, entries.

    default_length is the length of one description, two bytes for roll, not the total.
    """
    body = grouping
    if version >= 1:
        body += u32(structure)
    width = entry_width if distances else 0 if default_length is None else default_length
    body += u32(width) + u32(len(distances) if count is None else count)
    body += b"".join((distance & 0xFFFF).to_bytes(entry_width, "big")
                     for distance in distances)
    return fullbox(b"sgpd", body + trailing, version=version)


def sbgp(grouping: bytes = b"roll", indices: tuple[int, ...] = (1,), *, version: int = 0,
         purpose: bytes | None = None, repeat: bytes | None = None,
         trailing: bytes = b"") -> bytes:
    """Sample-to-group: type, purpose (v0) or repeated type (v1), count, group indices."""
    body = grouping + (grouping if version == 1 else b"all ")
    if purpose is not None:
        body = grouping + purpose
    if repeat is not None:
        body = grouping + repeat
    return fullbox(b"sbgp", body + u32(len(indices))
                   + b"".join(u32(index) for index in indices) + trailing, version=version)


FTYP = box(b"ftyp", b"isom" + b"\0" * 4 + b"isommp42")


# --------------------------------------------------------------------------- #
# geometry: a plan of chunks, their physical order, and what the file is worth
def compress(values: list[int]) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    for value in values:
        if runs and runs[-1][1] == value:
            runs[-1] = (runs[-1][0] + 1, value)
        else:
            runs.append((1, value))
    return runs


def stsc_of(per_chunk: list[int]) -> list[tuple[int, int, int]]:
    """(first_chunk, samples_per_chunk, description 1) runs, as a muxer writes stsc."""
    runs: list[tuple[int, int, int]] = []
    first = 1
    for count, samples in compress(per_chunk):
        runs.append((first, samples, 1))
        first += count
    return runs


class Media:
    """One synthetic file, described as regions and written as far as its headers go.

    A region is ``(seconds, video_samples_per_chunk, audio_samples_per_chunk, mode)``.
    ``"interleaved"`` alternates one video and one audio chunk, which is what a packed prologue
    looks like; ``"blocky"`` writes the video of one stretch of time and then its audio, a fifth
    tuple element being the stretch in seconds, which is what the bulk of a real file is;
    ``"scattered"`` writes one video run for the whole region and then all its audio.
    """

    def __init__(self, regions, *, v_bytes: int = V_BYTES, a_bytes: int = A_BYTES,
                 v_ts: int = VIDEO_TS, a_ts: int = AAC_TS, a_dt: int = PRIME,
                 a_prime: int = PRIME, v_prime: int = 0, v_group: int = 0, a_group: int = 0,
                 a_volume: int = 0, v_flags: int = 3, a_flags: int = 3, v_layer: int = 0,
                 a_layer: int = 0, tkhd_version: int = 0, elst_version: int = 0,
                 a_extra: bytes = b"", v_extra: bytes = b"", v_ctts: bool = False,
                 sixty_four: bool = False, index_pad: int = 0, traks: int = 2,
                 drop_elst: bool = False, a_tkhd_short: bool = False,
                 index_extra: bytes = b"", stbl_extra: bytes = b"",
                 a_stts: tuple[tuple[int, int], ...] | None = None) -> None:
        self.v_ts, self.a_ts, self.a_dt = v_ts, a_ts, a_dt
        self.v_bytes, self.a_bytes = v_bytes, a_bytes
        self.v_spc: list[int] = []
        self.a_spc: list[int] = []
        self.order: list[str] = []
        for seconds, v_spc, a_spc, mode, *_rest in regions:
            block = _rest[0] if _rest else 0
            v_total = max(1, int(round(seconds * v_ts))) // v_spc
            a_total = max(1, int(round(seconds * a_ts / a_dt))) // a_spc
            if mode == "blocky":
                step = max(1, block)
                # what a progressive muxer really leaves behind: the video of one stretch of
                # time, then the audio of that same stretch, and so on.  The distance at equal
                # presentation time is then about one video run, which is the 133-206 MiB the
                # aggregate indexes report for the bulk of a real file.
                per_v = max(1, step * v_ts // v_spc)
                per_a = max(1, step * a_ts // a_dt // a_spc)
                done_v = done_a = 0
                while done_v < v_total or done_a < a_total:
                    take_v, take_a = min(per_v, v_total - done_v), min(per_a, a_total - done_a)
                    self.order.extend(["v"] * take_v + ["a"] * take_a)
                    self.v_spc.extend([v_spc] * take_v)
                    self.a_spc.extend([a_spc] * take_a)
                    done_v += take_v
                    done_a += take_a
                continue
            v_chunks, a_chunks = v_total, a_total
            if mode == "interleaved":
                # A muxer writing a packed prologue emits chunks in presentation order, so the
                # two streams stay even in time and the bytes of one moment stay one chunk
                # apart.  Emitting one chunk of each track per step would instead let the track
                # with the finer timescale fall behind, and that is not a prologue.
                seen_v = seen_a = made_v = made_a = 0
                while made_v < v_chunks or made_a < a_chunks:
                    if made_a >= a_chunks or (made_v < v_chunks
                                              and seen_v * a_ts <= seen_a * a_dt * v_ts):
                        self.order.append("v")
                        self.v_spc.append(v_spc)
                        seen_v += v_spc
                        made_v += 1
                    else:
                        self.order.append("a")
                        self.a_spc.append(a_spc)
                        seen_a += a_spc
                        made_a += 1
            elif mode == "scattered":
                self.order.extend(["v"] * v_chunks)
                self.v_spc.extend([v_spc] * v_chunks)
                self.order.extend(["a"] * a_chunks)
                self.a_spc.extend([a_spc] * a_chunks)
            else:
                raise AssertionError(f"unknown region mode {mode!r}")
        self.v_samples = sum(self.v_spc)
        self.a_samples = sum(self.a_spc)
        self.v_prime, self.a_prime = v_prime, a_prime
        self.fields = {
            "group": {"v": v_group, "a": a_group},
            "flags": {"v": v_flags, "a": a_flags},
            "layer": {"v": v_layer, "a": a_layer},
            "volume": {"v": 0, "a": a_volume},
            "extra": {"v": v_extra, "a": a_extra},
            "short": {"v": False, "a": a_tkhd_short},
        }
        self.tkhd_version, self.elst_version = tkhd_version, elst_version
        self.v_ctts, self.sixty_four = v_ctts, sixty_four
        self.index_pad, self.traks, self.drop_elst = index_pad, traks, drop_elst
        self.index_extra, self.stbl_extra, self.a_stts = index_extra, stbl_extra, a_stts
        self.width = 8 if sixty_four else 4
        self.prefix = self.compose(0)
        self.head_len = len(self.prefix)
        self.prefix = self.compose(self.head_len)
        assert len(self.prefix) == self.head_len, "offset width must not depend on its value"
        self.file_size = self.head_len + self.payload_bytes()
        self.slots = self._find_tables()

    # -- plan ------------------------------------------------------------- #
    def payload_bytes(self) -> int:
        return self.v_samples * self.v_bytes + self.a_samples * self.a_bytes

    def chunk_sizes(self) -> tuple[list[int], list[int]]:
        return ([n * self.v_bytes for n in self.v_spc],
                [n * self.a_bytes for n in self.a_spc])

    def offsets(self, base: int) -> tuple[list[int], list[int]]:
        v_sizes, a_sizes = self.chunk_sizes()
        v_off: list[int] = []
        a_off: list[int] = []
        cursor = base
        for kind in self.order:
            if kind == "v":
                v_off.append(cursor)
                cursor += v_sizes[len(v_off) - 1]
            else:
                a_off.append(cursor)
                cursor += a_sizes[len(a_off) - 1]
        return v_off, a_off

    def keys(self) -> tuple[list[int], list[int]]:
        """Presentation start of every chunk in microseconds, edit shift applied."""
        v_key: list[int] = []
        a_key: list[int] = []
        seen_v = seen_a = 0
        for kind in self.order:
            if kind == "v":
                v_key.append((seen_v - self.v_prime) * US // self.v_ts)
                seen_v += self.v_spc[len(v_key) - 1]
            else:
                a_key.append((seen_a * self.a_dt - self.a_prime) * US // self.a_ts)
                seen_a += self.a_spc[len(a_key) - 1]
        return v_key, a_key

    def stats(self) -> dict:  # noqa: C901 - one interleaved pass over both tracks
        """The scattering of this file, measured before the parser is consulted."""
        v_off, a_off = self.offsets(self.head_len)
        v_key, a_key = self.keys()
        v_sizes, a_sizes = self.chunk_sizes()
        dists: list[int] = []
        near = total = 0

        def pair(dist: int, weight: int) -> None:
            nonlocal near, total
            dists.append(dist)
            total += weight
            if dist < FLOOR:
                near += weight

        i = j = 0
        live_v = live_a = -1
        while i < len(v_key) and j < len(a_key):
            if v_key[i] <= a_key[j]:
                if live_a >= 0:
                    pair(abs(v_off[i] - a_off[live_a]), v_sizes[i])
                live_v = i
                i += 1
            else:
                if live_v >= 0:
                    pair(abs(a_off[j] - v_off[live_v]), a_sizes[j])
                live_a = j
                j += 1
        while i < len(v_key):
            if live_a >= 0:
                pair(abs(v_off[i] - a_off[live_a]), v_sizes[i])
            live_v = i
            i += 1
        while j < len(a_key):
            if live_v >= 0:
                pair(abs(a_off[j] - v_off[live_v]), a_sizes[j])
            live_a = j
            j += 1
        if len(dists) < 16:
            raise AssertionError(f"the plan yields only {len(dists)} aligned pairs")
        dists.sort()
        return {"pairs": len(dists),
                "pairs_far": sum(1 for d in dists if d >= FLOOR) / len(dists),
                "bytes_far": 1.0 - near / total,
                "median": dists[len(dists) // 2],
                "p10": dists[len(dists) // 10]}

    # -- bytes ------------------------------------------------------------ #
    def _trak(self, kind: str, track_id: int, offsets: list[int]) -> bytes:
        handler = b"vide" if kind == "v" else b"soun"
        samples = self.v_samples if kind == "v" else self.a_samples
        per_chunk = self.v_spc if kind == "v" else self.a_spc
        timescale = self.v_ts if kind == "v" else self.a_ts
        delta = 1 if kind == "v" else self.a_dt
        prime = self.v_prime if kind == "v" else self.a_prime
        runs = [(samples, delta)]
        if kind == "a" and self.a_stts:
            # a count of 0 stands for "every sample the earlier runs did not cover"
            runs = [(samples - sum(c for c, _d in self.a_stts if c), d) if c == 0 else (c, d)
                    for c, d in self.a_stts]
        media_ticks = sum(count * step for count, step in runs)
        segment = -(-(media_ticks - prime) * MOVIE_TS // timescale)
        stbl = box(b"stbl", b"".join([
            stsd(b"avc1" if kind == "v" else b"mp4a"),
            stts(runs),
            ctts([(samples, 2)]) if (kind == "v" and self.v_ctts) else b"",
            stsc(stsc_of(per_chunk)),
            stsz(fixed=self.v_bytes if kind == "v" else self.a_bytes, count=samples),
            (co64 if self.sixty_four else stco)(offsets),
            stss([1 + n for n in range(0, samples, 240)]) if kind == "v" else b"",
            self.fields["extra"][kind], self.stbl_extra]))
        edts = b"" if self.drop_elst else box(
            b"edts", elst([(segment, prime)], version=self.elst_version))
        return box(b"trak", b"".join([
            tkhd(version=self.tkhd_version, flags=self.fields["flags"][kind],
                 track_id=track_id, duration=media_ticks, layer=self.fields["layer"][kind],
                 group=self.fields["group"][kind], volume=self.fields["volume"][kind],
                 short=self.fields["short"][kind]),
            edts,
            box(b"mdia", b"".join([mdhd(timescale, media_ticks), hdlr(handler),
                                   box(b"minf", mhdr(handler) + dref() + stbl)]))]))

    def moov(self, offset_base: int) -> bytes:
        v_off, a_off = self.offsets(offset_base)
        inner = [mvhd(MOVIE_TS, 10_000_000), self._trak("v", 1, v_off),
                 self._trak("a", 2, a_off)]
        if self.traks > 2:
            inner.append(self._trak("a", 3, a_off))
        if self.index_extra:
            inner.append(self.index_extra)
        if self.index_pad:
            inner.append(box(b"free", b"\0" * (self.index_pad - 8)))
        return box(b"moov", b"".join(inner))

    def compose(self, offset_base: int, *, trailer: bytes = b"") -> bytes:
        """ftyp, moov, an empty free, and the mdat header: the head of a faststart file."""
        payload = self.payload_bytes()
        head = FTYP + self.moov(offset_base) + box(b"free", b"") + trailer
        return head + u32(payload + 8) + b"mdat"

    def _find_tables(self) -> list[tuple[int, int, int]]:
        """Absolute position of each track's entry fields, located by their own contents."""
        v_off, a_off = self.offsets(self.head_len)
        slots = []
        where = 0
        for offsets in (v_off, a_off):
            blob = b"".join((o.to_bytes(self.width, "big") for o in offsets[:32]))
            at = self.prefix.find(blob, where)
            assert at > 0, "the offset table was not found in the head"
            assert self.prefix[at - 4:at] == u32(len(offsets)), "not the entry count"
            slots.append((at, self.width, len(offsets)))
            where = at + self.width * len(offsets)
        return slots

    def values(self, data: bytes) -> list[list[int]]:
        return [[int.from_bytes(data[at + width * k:at + width * k + width], "big")
                 for k in range(count)] for at, width, count in self.slots]

    def diagnose(self) -> dict:
        return mp4_layout.diagnose(self.prefix, self.file_size)

    def layout(self):
        return mp4_layout.build_layout(self.prefix, self.file_size)


class TailMedia:
    """The same plan stored as ``ftyp free mdat moov``, served by a fake ranged reader.

    ``fetch`` is the transport contract: exact ranges out of the headers only, and a counter
    that turns any reach into the payload into a failure rather than a statistic.
    """

    def __init__(self, media: Media) -> None:
        self.media = media
        self.pre = FTYP + box(b"free", b"\0" * 8)
        self.mdat_start = len(self.pre)
        self.mdat_head = u32(8 + media.payload_bytes()) + b"mdat"
        self.payload = self.mdat_start + len(self.mdat_head)
        self.index = media.moov(self.payload)
        self.mdat_end = self.payload + media.payload_bytes()
        self.moov_start = self.mdat_end
        self.file_size = self.moov_start + len(self.index)
        self.regions = [(0, self.pre), (self.mdat_start, self.mdat_head),
                        (self.moov_start, self.index)]
        self.reads: list[tuple[int, int]] = []
        self.media_reads = 0

    def fetch(self, start: int, length: int) -> bytes:
        stop = start + length
        if start < self.mdat_end and stop > self.payload:
            self.media_reads += 1
            raise AssertionError(f"read [{start}, {stop}) reaches the payload")
        for base, data in self.regions:
            if base <= start and stop <= base + len(data):
                self.reads.append((start, length))
                return data[start - base:stop - base]
        self.reads.append((start, length))
        raise AssertionError(f"no header region covers [{start}, {stop})")

    def diagnose(self) -> dict:
        return tail38.diagnose(self.fetch, self.file_size)

    def layout(self):
        return tail38.build_layout(self.fetch, self.file_size)


# The two aggregate geometries, in seconds, samples per chunk and run length.  File 1 stores the
# audio of the bulk in 4 sample chunks, file C in 26, which is the difference that decides the
# old rank gate: the audio chunk count per second of media multiplies the near pairs.
BULK = [(4, 1, 1, "interleaved"), (400, 2, 4, "blocky", 200), (4, 1, 1, "interleaved")]
FILE1_REGIONS = [(120, 1, 2, "interleaved"), (4125, 2, 4, "blocky", 400),
                 (30, 1, 2, "interleaved")]
FILEC_REGIONS = [(120, 2, 4, "interleaved"), (1769, 2, 26, "blocky", 800),
                 (30, 2, 4, "interleaved")]


def bulk_regions(a_spc: int, block: int = 400) -> list:
    """The faststart aggregate with one audio chunking knob, so a test can turn one thing."""
    return [(120, 1, 2, "interleaved"), (4125, 2, a_spc, "blocky", block),
            (30, 1, 2, "interleaved")]


def compact(**over) -> Media:
    """A small file that still has to clear every gate: 3 s packed, 120 s scattered, 3 s."""
    over.setdefault("regions", BULK)
    over.setdefault("a_group", 1)
    over.setdefault("a_volume", 0x0100)
    return Media(**over)


def file_one(**over) -> Media:
    """The aggregated faststart geometry: 4275 s, 2 and 4 samples per chunk, video ctts."""
    over.setdefault("regions", FILE1_REGIONS)
    over.setdefault("a_group", 1)
    over.setdefault("a_volume", 0x0100)
    over.setdefault("v_ctts", True)
    return Media(**over)


def file_c(**over) -> Media:
    """The aggregated tail geometry: 1919 s, timescale 24, priming edit and roll groups."""
    over.setdefault("regions", FILEC_REGIONS)
    over.setdefault("a_group", 1)
    over.setdefault("a_volume", 0x0100)
    over.setdefault("a_extra", ROLL + sbgp())
    return Media(**over)


class WriterLayoutTest(unittest.TestCase):
    """The builders here describe the reference layout, not the parser's idea of it."""

    def test_sgpd_version_zero_field_order(self):
        self.assertEqual(sgpd(b"roll", -1), ROLL)

    def test_sgpd_version_one_carries_a_structure_word(self):
        self.assertEqual(
            sgpd(b"roll", -1, version=1),
            b"\x00\x00\x00\x1e" + b"sgpd" + b"\x01\x00\x00\x00" + b"roll"
            + b"\x00\x00\x00\x00" + b"\x00\x00\x00\x02" + b"\x00\x00\x00\x01" + b"\xff\xff")

    def test_sbgp_version_zero_field_order(self):
        self.assertEqual(
            sbgp(b"roll", (1, 1)),
            b"\x00\x00\x00\x20" + b"sbgp" + b"\x00\x00\x00\x00" + b"roll" + b"all "
            + b"\x00\x00\x00\x02" + b"\x00\x00\x00\x01" + b"\x00\x00\x00\x01")

    def test_tkhd_group_and_volume_follow_the_version_lead(self):
        for version, lead in ((0, 28), (1, 40)):
            data = tkhd(version=version, group=1, volume=0x0100)
            at = 8 + 4 + lead
            self.assertEqual(data[at:at + 2], b"\x00\x00")        # layer
            self.assertEqual(int.from_bytes(data[at + 2:at + 4], "big", signed=True), 1)
            self.assertEqual(data[at + 4:at + 6], b"\x01\x00")    # volume 1.0

    def test_the_plan_and_the_written_head_agree(self):
        media = Media([(6, 2, 26, "scattered")])
        v_off, a_off = media.offsets(media.head_len)
        self.assertEqual(len(v_off), media.v_spc.count(2))
        self.assertEqual(max(v_off + a_off) + media.a_bytes * media.a_spc[-1],
                         media.file_size)
        self.assertEqual(media.payload_bytes(), media.file_size - media.head_len)
        self.assertEqual([count for _at, _w, count in media.slots],
                         [len(v_off), len(a_off)])


class AlternateGroupTest(unittest.TestCase):
    """B1: the one enabled audio track may label alternate_group 1; nothing else may."""

    def test_a_labelled_audio_track_is_accepted(self):
        media = compact()
        self.assertTrue(media.diagnose().get("accept"), media.diagnose())
        self.assertIsNotNone(media.layout())

    def test_an_unlabelled_audio_track_is_still_accepted(self):
        self.assertTrue(compact(a_group=0, a_volume=0).diagnose().get("accept"))

    def test_a_second_alternative_number_is_refused(self):
        for group in (2, 3, 32767):
            info = compact(a_group=group).diagnose()
            self.assertFalse(info.get("accept"), f"group {group} was accepted")
            self.assertEqual(info["code"], "not-default", info)

    def test_a_labelled_track_at_the_wrong_volume_was_never_meant_to_play(self):
        for volume in (0, 1, 0x00FF, 0x0200):
            info = compact(a_volume=volume).diagnose()
            self.assertFalse(info.get("accept"), f"volume {volume} was accepted")
            self.assertEqual(info["code"], "not-default", info)

    def test_a_disabled_labelled_track_is_refused(self):
        info = compact(a_flags=0, a_group=1).diagnose()      # neither track_enabled nor in_movie
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-default", info)

    def test_a_labelled_video_track_is_refused(self):
        info = compact(v_group=1).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-default", info)

    def test_a_negative_group_is_refused(self):
        info = compact(a_group=-1).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-default", info)

    def test_an_offset_layer_is_refused(self):
        info = compact(a_layer=1).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-default", info)

    def test_the_label_survives_a_version_one_track_header(self):
        """The gate must read the field where version 1 puts it, not where version 0 did."""
        self.assertTrue(compact(tkhd_version=1).diagnose().get("accept"))
        hidden = compact(tkhd_version=1, a_volume=0).diagnose()
        self.assertEqual(hidden["code"], "not-default", hidden)

    def test_the_label_survives_a_wide_edit_list(self):
        self.assertTrue(compact(tkhd_version=1, elst_version=1,
                                a_extra=ROLL + sbgp()).diagnose().get("accept"))

    def test_the_alternative_group_field_must_be_present(self):
        """A header cut before the volume cannot smuggle a group through."""
        info = compact(a_tkhd_short=True).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "tkhd", info)

    def test_two_audio_tracks_are_still_not_selectable_this_way(self):
        """Group 1 is not a licence to choose between alternatives."""
        info = compact(traks=3).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "track-count", info)


class RollGroupingTest(unittest.TestCase):
    """B2: sgpd and sbgp are read at their real offsets, and nothing uncertain passes."""

    def declared(self, extra: bytes, **over) -> dict:
        return compact(a_extra=extra, **over).diagnose()

    def test_a_well_formed_roll_group_is_accepted(self):
        self.assertTrue(self.declared(ROLL + sbgp()).get("accept"))

    def test_version_one_with_structure_zero_is_accepted(self):
        self.assertTrue(self.declared(sgpd(b"roll", -1, version=1)
                                      + sbgp(version=1)).get("accept"))

    def test_a_nonzero_grouping_type_structure_is_refused(self):
        info = self.declared(sgpd(b"roll", -1, version=1, structure=1) + sbgp())
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_the_count_is_not_a_length(self):
        """The misreading this fix removes: a count where default_length belongs."""
        lying = fullbox(b"sgpd", b"roll" + u32(1) + b"\xff\xff")
        info = self.declared(lying + sbgp())
        self.assertFalse(info.get("accept"), "the pre-fix field order still parses")
        self.assertIn(info["code"], {"grouping", "table", "box"}, info)

    def test_a_self_describing_sgpd_is_refused(self):
        """default_length 0 means nested boxes, a shape this parser does not claim."""
        body = b"roll" + u32(0) + u32(1) + box(b"roll", b"\xff\xff")
        info = self.declared(fullbox(b"sgpd", body) + sbgp())
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_a_roll_entry_of_the_wrong_width_is_refused(self):
        info = self.declared(sgpd(b"roll", -1, default_length=4, entry_width=4) + sbgp())
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_descriptions_that_do_not_fill_the_box_are_refused(self):
        for trailing in (b"\0", b"\0\0\0"):
            info = self.declared(sgpd(b"roll", -1, trailing=trailing) + sbgp())
            self.assertFalse(info.get("accept"), f"{len(trailing)} spare bytes accepted")
            self.assertEqual(info["code"], "grouping", info)

    def test_a_declared_count_beyond_the_box_is_refused(self):
        info = self.declared(sgpd(b"roll", -1, count=4) + sbgp())
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_a_zero_description_count_is_refused(self):
        info = self.declared(sgpd(b"roll", default_length=2, count=0) + sbgp())
        self.assertFalse(info.get("accept"))
        self.assertIn(info["code"], {"grouping", "table"}, info)

    def test_sgpd_version_two_is_refused(self):
        info = self.declared(fullbox(b"sgpd", b"roll" + u32(2) + u32(1) + b"\xff\xff",
                                      version=2) + sbgp())
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_sbgp_version_two_is_refused(self):
        info = self.declared(ROLL + fullbox(b"sbgp", b"roll" + u32(1) + u32(1), version=2))
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_two_sgpd_boxes_are_refused(self):
        info = self.declared(ROLL + sbgp() + ROLL)
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_sbgp_before_sgpd_is_the_same_file(self):
        """stbl box order is free, so a map must not have to follow its descriptions."""
        self.assertTrue(self.declared(sbgp() + ROLL).get("accept"))

    def test_a_group_map_without_its_descriptions_is_refused(self):
        info = self.declared(sbgp())
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_a_grouping_type_that_is_not_inert_is_refused(self):
        for kind in (b"seam", b"tsyN", b"frma"):
            info = self.declared(sgpd(kind, -1) + sbgp(kind))
            self.assertFalse(info.get("accept"), f"{kind!r} accepted")
            self.assertEqual(info["code"], "grouping", info)

    def test_only_the_all_purpose_is_understood(self):
        info = self.declared(ROLL + sbgp(purpose=b"ssgi"))
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_version_one_must_repeat_its_own_grouping_type(self):
        good = self.declared(sgpd(b"roll", -1, version=1) + sbgp(version=1))
        self.assertTrue(good.get("accept"), good)
        bad = self.declared(sgpd(b"roll", -1, version=1) + sbgp(version=1, repeat=b"alst"))
        self.assertFalse(bad.get("accept"))
        self.assertEqual(bad["code"], "grouping", bad)

    def test_an_sbgp_that_does_not_end_with_its_entries_is_refused(self):
        short = fullbox(b"sbgp", b"rollall " + u32(2) + u32(1))
        info = self.declared(ROLL + short)
        self.assertFalse(info.get("accept"))
        self.assertIn(info["code"], {"grouping", "table", "box"}, info)

    def test_a_group_index_beyond_the_descriptions_is_refused(self):
        info = self.declared(ROLL + sbgp(indices=(2,)))
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "grouping", info)

    def test_a_sample_in_no_group_is_allowed(self):
        self.assertTrue(self.declared(ROLL + sbgp(indices=(0, 1))).get("accept"))

    def test_the_largest_absolute_distance_is_the_preroll(self):
        """A negative roll_distance is what the decoder needs before the group."""
        info = self.declared(sgpd(b"roll", -1, -2) + sbgp(indices=(1, 2)))
        self.assertFalse(info.get("accept"), "two samples of preroll fit a one sample edit")
        self.assertEqual(info["code"], "priming-unexpressed", info)

    def test_a_positive_distance_is_not_a_preroll_but_is_treated_as_one(self):
        """Over-estimating costs a refusal; under-estimating would cost a broken seek."""
        info = self.declared(sgpd(b"roll", 1) + sbgp())
        self.assertTrue(info.get("accept"), info)

    def test_a_zero_distance_group_is_transparent(self):
        self.assertTrue(self.declared(sgpd(b"roll", 0) + sbgp()).get("accept"))

    def test_an_alst_group_needs_no_priming(self):
        self.assertTrue(self.declared(sgpd(b"alst", 0) + sbgp(b"alst")).get("accept"))

    def test_groups_on_the_video_track_need_a_video_edit(self):
        info = compact(v_extra=ROLL + sbgp()).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "priming-unexpressed", info)


class PrimingPrecisionTest(unittest.TestCase):
    """The declared preroll is compared in the unit the edit list speaks."""

    def test_a_primed_audio_track_at_44100_is_accepted(self):
        self.assertTrue(compact(a_extra=ROLL + sbgp()).diagnose().get("accept"))

    def test_a_microsecond_round_trip_loses_the_tick_coverage_rests_on(self):
        shift_us = PRIME * US // AAC_TS                  # 23219 us, what the edit is worth
        self.assertEqual(shift_us * AAC_TS, 1_023_957_900)
        self.assertLess(shift_us * AAC_TS, PRIME * US)   # the old comparison was short here

    def test_an_edit_one_tick_short_is_refused(self):
        info = compact(a_prime=PRIME - 1, a_extra=ROLL + sbgp()).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "priming-unexpressed", info)

    def test_a_two_sample_preroll_needs_a_two_sample_edit(self):
        tight = compact(a_extra=sgpd(b"roll", -2) + sbgp()).diagnose()
        self.assertFalse(tight.get("accept"))
        self.assertEqual(tight["code"], "priming-unexpressed", tight)
        room = compact(a_prime=2 * PRIME, a_extra=sgpd(b"roll", -2) + sbgp()).diagnose()
        self.assertTrue(room.get("accept"), room)

    def test_a_preroll_without_any_edit_list_is_refused(self):
        info = compact(drop_elst=True, a_extra=ROLL + sbgp()).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "priming-unexpressed", info)

    def test_a_one_frame_video_preroll_is_covered_by_one_media_tick(self):
        """24 fps: one tick is 41666.6 us, so a floored edit shift looked one tick short."""
        self.assertEqual(US // VIDEO_TS * VIDEO_TS, 999_984)
        self.assertTrue(compact(v_prime=1, v_extra=ROLL + sbgp()).diagnose().get("accept"))

    def test_a_video_preroll_beyond_its_edit_is_refused(self):
        info = compact(v_prime=1, v_extra=sgpd(b"roll", -2) + sbgp()).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "priming-unexpressed", info)

    def test_a_preroll_measured_over_uneven_sample_durations_is_exact(self):
        """stts with two runs: the covering edit has to add the first deltas, not scale a guess.

        One 2048 tick sample then 1024 tick samples: a two sample preroll is 3072 ticks, while a
        duration read off the wrong run, or an average, would call 2048 ticks enough.
        """
        media = Media(BULK, a_stts=((1, 2048), (0, 1024)), a_prime=3072, a_group=1,
                      a_volume=0x0100, a_extra=sgpd(b"roll", -2) + sbgp())
        self.assertTrue(media.diagnose().get("accept"), media.diagnose())
        short = Media(BULK, a_stts=((1, 2048), (0, 1024)), a_prime=2048, a_group=1, a_volume=0x0100,
                      a_extra=sgpd(b"roll", -2) + sbgp())
        self.assertEqual(short.diagnose()["code"], "priming-unexpressed")


class ScatterGateTest(unittest.TestCase):
    """The gate weighs the bytes a reader moves, so chunk granularity cannot pick the verdict."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.dense = Media(FILEC_REGIONS, a_group=1, a_volume=0x0100)
        cls.heavy = Media([(400, 2, 26, "blocky", 100), (200, 120, 216, "interleaved")],
                          a_group=1, a_volume=0x0100)

    def test_the_rank_statistic_flips_with_audio_chunk_granularity(self):
        """Same bytes, same reader cost, different verdict: the rank statistic is the problem.

        The review measured 90.38 % of the pairs of the real file beyond 8 MiB against a 90 %
        threshold, a margin of about half a percentage point.  Here the identical geometry with
        a different audio chunk count moves the pair share across that threshold while the byte
        share never moves by more than a couple of points.
        """
        readings = [Media(bulk_regions(spc), a_group=1, a_volume=0x0100).stats()
                    for spc in (2, 4, 13, 26)]
        for stats in readings:
            self.assertGreater(stats["bytes_far"], 0.93, stats)
        self.assertGreater(max(r["pairs_far"] for r in readings)
                           - min(r["pairs_far"] for r in readings), 0.05,
                           [round(r["pairs_far"], 4) for r in readings])
        p10 = [r["p10"] for r in readings]
        self.assertTrue(min(p10) < FLOOR < max(p10),
                        f"the rank floor must split the granularities: {p10}")

    def test_fine_interleaving_no_longer_decides_the_verdict(self):
        stats = self.dense.stats()
        self.assertLess(stats["pairs_far"], 0.90,
                        f"the fixture is not the fragile shape: {stats}")
        self.assertLess(stats["p10"], FLOOR, "the old rank gate would have refused it")
        self.assertGreater(stats["bytes_far"], 0.90, stats)
        self.assertGreaterEqual(stats["median"], MEDIAN, stats)
        info = self.dense.diagnose()
        self.assertTrue(info.get("accept"), info)
        self.assertGreater(info["separation_p10"], 0, "p10 stays observable in the metrics")
        self.assertLess(info["separation_near_bytes_share"], 0.10, info)

    def test_the_verdict_is_stable_under_audio_chunking(self):
        """Same bytes, different granularity: 4, 13, 26 and 52 samples per chunk all agree."""
        for a_spc in (4, 13, 26, 52):
            media = Media(bulk_regions(a_spc), a_group=1, a_volume=0x0100)
            info = media.diagnose()
            self.assertTrue(info.get("accept"), f"audio {a_spc} spc refused: {info}")

    def test_a_file_whose_bytes_are_interleaved_is_refused(self):
        """Many pairs far, most bytes near: the rank statistic let this shape through."""
        stats = self.heavy.stats()
        self.assertGreater(stats["pairs_far"], 0.90,
                           f"this must be the shape the rank gate accepted: {stats}")
        self.assertGreaterEqual(stats["p10"], FLOOR, stats)
        self.assertLess(stats["bytes_far"], 0.90, stats)
        info = self.heavy.diagnose()
        self.assertFalse(info.get("accept"), f"byte-heavy interleave accepted: {info}")
        self.assertEqual(info["code"], "not-scattered", info)
        self.assertIsNone(self.heavy.layout())

    def test_the_median_floor_still_holds(self):
        """No mechanical loosening: 32 MiB of median physical distance is still required."""
        media = Media([(3, 1, 1, "interleaved"), (40, 2, 26, "blocky", 20),
                       (3, 1, 1, "interleaved")], a_group=1, a_volume=0x0100)
        self.assertLess(media.stats()["median"], MEDIAN, media.stats())
        info = media.diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-scattered", info)

    def test_a_saving_has_to_be_absolute_not_only_proportional(self):
        """Chunks that already fill many blocks gain nothing from a permutation."""
        thin = Media([(1, 1, 1, "blocky", 1)], v_bytes=40 << 20, a_bytes=1 << 20,
                     a_group=1, a_volume=0x0100)
        self.assertGreaterEqual(thin.stats()["median"], MEDIAN, thin.stats())
        info = thin.diagnose()
        self.assertFalse(info.get("accept"), f"a token saving was accepted: {info}")
        self.assertEqual(info["code"], "no-gain", info)
        self.assertEqual(info.get("cut", 0), 0, info)
        self.assertGreaterEqual(compact().diagnose()["worst_saved_blocks"],
                                mp4_layout.MIN_SAVED_BLOCKS)

    def test_no_condition_keys_on_title_id_or_size(self):
        for banned in ("title", "file_name", "path", "url", "asset", "video_id", "sha256"):
            self.assertFalse([n for n in dir(mp4_layout) if banned in n.lower()], banned)


class GeometricEvidenceTest(unittest.TestCase):
    """The two aggregated shapes really do select the changed representation."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.one = file_one()
        cls.c = TailMedia(file_c())

    def test_the_faststart_replica_is_accepted_and_saves(self):
        info = self.one.diagnose()
        self.assertTrue(info.get("accept"), info)
        self.assertGreaterEqual(info["worst_saved_blocks"], mp4_layout.MIN_SAVED_BLOCKS)
        self.assertGreaterEqual(info["cut"], mp4_layout.MIN_CUT)
        self.assertGreater(info["separation_median"], 1 << 26, info)
        self.assertLess(info["separation_near_bytes_share"], 0.10, info)
        self.assertEqual(info["chunks"], len(self.one.v_spc) + len(self.one.a_spc))
        self.assertEqual(info["samples"], self.one.v_samples + self.one.a_samples)
        self.assertEqual(info["edits"], {"vide": "constant-shift", "soun": "constant-shift"})

    def test_the_tail_replica_is_accepted_without_reading_the_payload(self):
        info = self.c.diagnose()
        self.assertTrue(info.get("accept"), info)
        self.assertEqual(self.c.media_reads, 0)
        self.assertEqual(info["stored"], "tail-moov")
        self.assertEqual(info["shift"], len(self.c.index))
        self.assertLess(info["bytes_read"], tail38.BUDGET)
        for start, length in info["reads"]:
            self.assertFalse(start < self.c.mdat_end and start + length > self.c.payload,
                             f"read [{start}, {start + length}) is inside the payload")

    def test_the_tail_replica_carries_groups_and_a_labelled_track(self):
        self.assertIn(b"sgpd", self.c.index)
        self.assertIn(b"sbgp", self.c.index)
        self.assertTrue(self.c.diagnose().get("accept"))

    def test_a_sixty_four_bit_offset_table_is_accepted_in_the_tail(self):
        source = TailMedia(file_c(sixty_four=True))
        info = source.diagnose()
        self.assertTrue(info.get("accept"), info)
        self.assertEqual(source.media_reads, 0)


class SampleOrderTest(unittest.TestCase):
    """Only offset entry fields change; sizes, order and the samples themselves do not."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.media = compact(v_ctts=True, a_extra=ROLL + sbgp())
        cls.stored = cls.media.values(cls.media.prefix)
        cls.layout = cls.media.layout()
        assert cls.layout is not None, cls.media.diagnose()
        cls.virtual = cls.media.values(cls.layout.header)

    def test_the_slots_point_at_the_entries_they_claim(self):
        for (at, width, count), values in zip(self.media.slots, self.stored):
            self.assertEqual(self.media.prefix[at - 4:at], u32(count))
            self.assertEqual(len(values), count)
            self.assertGreater(count, 100, "a fixture this small proves nothing")

    def test_the_header_keeps_its_length(self):
        self.assertEqual(len(self.layout.header), len(self.media.prefix))
        self.assertEqual(self.layout.file_size, self.media.file_size)

    def test_only_offset_entry_fields_differ(self):
        changed = {i for i in range(len(self.media.prefix))
                   if self.media.prefix[i] != self.layout.header[i]}
        slots = set()
        for at, width, count in self.media.slots:
            slots.update(range(at, at + width * count))
        self.assertTrue(changed <= slots,
                        f"{len(changed)} bytes changed outside the offset entries")
        self.assertEqual(self.layout.metrics["changed_bytes"], len(changed))
        self.assertGreater(len(changed), 0)

    def test_every_track_keeps_its_chunk_order(self):
        """Chunks may interleave, never shuffle: each track's new offsets rise with its index."""
        for values, old in zip(self.virtual, self.stored):
            self.assertEqual(len(values), len(old))
            self.assertEqual(values, sorted(values), "chunks of one track were reordered")
            self.assertEqual(len(set(values)), len(values), "two chunks share a placement")

    def test_the_virtual_view_tiles_the_file(self):
        sizes = self.media.chunk_sizes()
        placed = sorted((offset, size) for values, each in zip(self.virtual, sizes)
                        for offset, size in zip(values, each))
        cursor = self.media.head_len
        for start, size in placed:
            self.assertEqual(start, cursor, "the virtual payload is not tiled")
            cursor = start + size
        self.assertEqual(cursor, self.media.file_size)

    def test_the_spans_are_runs_of_the_real_stored_chunks(self):
        """Rebuild the expected spans from the plan; the parser must produce exactly those."""
        sizes = self.media.chunk_sizes()
        items = sorted((virtual, size, source)
                       for values, sources, each in zip(self.virtual, self.stored, sizes)
                       for virtual, source, size in zip(values, sources, each))
        expected: list[list[int]] = []
        for _virtual, size, source in items:
            if expected and expected[-1][0] + expected[-1][1] == source:
                expected[-1][1] += size
            else:
                expected.append([source, size])
        spans = list(self.layout.iter_spans(self.media.head_len, self.media.file_size))
        self.assertEqual(spans, [tuple(row) for row in expected])
        self.assertGreater(len(spans), 1, "a scattered file must not collapse into one run")
        place = self.media.head_len
        for start, length in sorted(spans):
            self.assertEqual(start, place, "source coverage has a gap or an overlap")
            place = start + length
        self.assertEqual(place, self.media.file_size)

    def test_the_tail_spans_reach_the_real_bytes(self):
        source = TailMedia(compact())
        layout = source.layout()
        assert layout is not None, source.diagnose()
        media = source.media
        spans = list(layout.iter_spans(len(layout.header), layout.file_size))
        v_off, a_off = media.offsets(source.payload)
        v_sizes, a_sizes = media.chunk_sizes()
        starts = set(v_off) | set(a_off)
        self.assertEqual(sum(length for _start, length in spans), media.payload_bytes())
        self.assertEqual(min(start for start, _length in spans), source.payload)
        self.assertEqual(max(start + length for start, length in spans), source.mdat_end)
        for start, length in spans:
            self.assertIn(start, starts, "a span starts between two chunks")
            walked = 0
            cursor = start
            while walked < length:
                self.assertIn(cursor, starts, f"[{start}, {length}) is not a run of chunks")
                index = v_off.index(cursor) if cursor in v_off else None
                if index is None:
                    walked += a_sizes[a_off.index(cursor)]
                else:
                    walked += v_sizes[index]
                if walked >= length:
                    break
                cursor = min(o for o in starts if o > cursor)
            self.assertEqual(walked, length, "a span cuts a chunk in half")
        self.assertEqual(source.media_reads, 0)

    def test_the_tail_head_only_moves_offset_fields(self):
        source = TailMedia(compact())
        layout = source.layout()
        assert layout is not None, source.diagnose()
        index = source.media.moov(source.payload)
        base = len(source.pre)
        header = layout.header
        moved = {i for i in range(len(index))
                 if header[base + i] != index[i]}
        v_off, a_off = source.media.offsets(source.payload)
        entries = set()
        for offsets in (v_off, a_off):
            head = b"".join(o.to_bytes(source.media.width, "big") for o in offsets[:3])
            at = index.find(head)
            self.assertGreater(at, 0, "the entry fields of a table were not located")
            entries.update(range(at, at + source.media.width * len(offsets)))
        self.assertTrue(moved <= entries, f"{len(moved)} bytes changed outside the entries")


class UnchangedVerdictsTest(unittest.TestCase):
    """Ordinary files and the control size are decided exactly as they were before."""

    def test_a_packed_faststart_file_is_still_refused(self):
        media = Media([(120, 1, 1, "interleaved"), (600, 1, 1, "interleaved"),
                       (30, 1, 1, "interleaved")], a_group=1, a_volume=0x0100)
        info = media.diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-scattered", info)
        self.assertIsNone(media.layout())

    def test_a_packed_tail_file_is_still_refused(self):
        source = TailMedia(Media([(120, 1, 1, "interleaved"), (300, 1, 1, "interleaved")],
                                 a_group=1, a_volume=0x0100))
        info = source.diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "not-scattered", info)
        self.assertIsNone(source.layout())

    def test_control_size_f_is_still_refused_before_any_payload_read(self):
        """File F: a 4 730 159 B trailing index, over the 4 MiB header budget."""
        source = TailMedia(Media([(120, 1, 1, "interleaved"), (600, 2, 26, "blocky", 200),
                                  (30, 1, 1, "interleaved")], a_group=1, a_volume=0x0100,
                                 index_pad=4_730_159))
        info = source.diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "moov-too-large", info)
        self.assertEqual(source.media_reads, 0)
        self.assertTrue(all(start + length <= source.payload or start >= source.moov_start
                            for start, length in source.reads), source.reads)

    def test_the_faststart_head_budget_still_applies(self):
        media = Media([(120, 1, 1, "interleaved"), (600, 2, 26, "blocky", 200),
                       (30, 1, 1, "interleaved")], a_group=1, a_volume=0x0100,
                      index_pad=(12 << 20) + 4096)
        info = media.diagnose()
        self.assertFalse(info.get("accept"))
        self.assertIn(info["code"], {"moov-too-large", "input"}, info)

    def test_a_second_mdat_is_refused_as_before(self):
        media = compact()
        head = media.prefix[:-8] + u32(8) + b"mdat" + u32(8) + b"mdat"   # two payload boxes
        self.assertEqual(len(head), len(media.prefix) + 8)
        info = mp4_layout.diagnose(head, len(head))
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "unsupported-box", info)

    def test_fragmentation_is_refused_as_before(self):
        info = compact(index_extra=box(b"mvex", box(b"trex", b"\0" * 32))).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "fragmented", info)

    def test_a_table_that_claims_more_chunks_than_the_box_holds_is_refused(self):
        media = compact()
        data = bytearray(media.prefix)
        at, width, count = media.slots[1]
        data[at - 4:at] = u32(count + 1)               # one entry the box cannot supply
        info = mp4_layout.diagnose(bytes(data), media.file_size)
        self.assertFalse(info.get("accept"))
        self.assertIn(info["code"], {"offsets", "stsc-exhausted", "table"}, info)

    def test_a_sample_table_this_parser_does_not_know_is_refused(self):
        info = compact(stbl_extra=fullbox(b"stsh", u32(1) + u32(1) + u32(1))).diagnose()
        self.assertFalse(info.get("accept"))
        self.assertEqual(info["code"], "unknown-table", info)

    def test_an_mdat_that_outruns_the_file_is_refused(self):
        media = compact()
        self.assertIsNone(mp4_layout.build_layout(media.prefix, media.head_len))


class RefusalIsTotalTest(unittest.TestCase):
    """Anything the parser does not understand has to be a quiet refusal."""

    def test_random_field_corruptions_never_raise(self):
        rng = random.Random(0x38)
        base = bytearray(compact(a_extra=ROLL + sbgp()).prefix)
        declared = int.from_bytes(base[base.find(b"mdat") - 4:base.find(b"mdat")], "big")
        accepted = 0
        for _ in range(150):
            data = bytearray(base)
            for _ in range(rng.randint(1, 6)):
                data[rng.randrange(8, len(data))] = rng.randrange(256)
            prefix = bytes(data)
            size = len(prefix) + declared - 8
            info = mp4_layout.diagnose(prefix, size)
            self.assertIsInstance(info.get("code", ""), str)
            accepted += 1 if mp4_layout.build_layout(prefix, size) is not None else 0
        self.assertLess(accepted, 10, "a mutation storm found the gate too easy")

    def test_truncated_prefixes_are_refused(self):
        media = compact()
        for cut in (4, 20, 4096, len(media.prefix) - 100):
            info = mp4_layout.diagnose(media.prefix[:cut], media.file_size)
            self.assertFalse(info.get("accept"), f"cut to {cut} accepted")

    def test_chunks_of_no_bytes_are_refused(self):
        self.assertFalse(Media(BULK, a_bytes=0, a_group=1, a_volume=0x0100).diagnose()
                         .get("accept"))

    def test_a_file_size_smaller_than_the_head_is_refused(self):
        media = compact()
        self.assertFalse(mp4_layout.diagnose(media.prefix, media.head_len - 1).get("accept"))


if __name__ == "__main__":                                        # pragma: no cover
    unittest.main(verbosity=2)
