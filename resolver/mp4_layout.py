"""layout38: presentation-ordered virtual chunk layout for scattered MP4 playback.

Shared contract with the serve38 transport group::

    build_layout(prefix: bytes, file_size: int) -> Layout | None

``prefix`` is the file head read from offset 0 (up to 4 MiB); it must contain the
complete ``ftyp``/``moov`` plus the ``mdat`` header, and the ``mdat`` payload is never
needed.  The module therefore does no I/O and holds no media.  ``None`` means "keep the
original representation": every rejection path returns ``None`` and never raises, so
clipped, unusual or hostile metadata cannot break playback.

A returned :class:`Layout` describes a second, *virtual* addressing of the same bytes.
``header`` keeps the exact length of the original prefix up to the ``mdat`` payload and
differs from it only inside the chunk offset table fields.  The payload area is a
permutation of whole chunks ordered by presentation time, so a reader advancing through
virtual bytes meets both tracks at one moment of the programme instead of two moments
hundreds of megabytes apart.  ``iter_spans`` maps a virtual slice onto source ranges in
virtual order: same total length, no gaps, no padding, no gap fetching, no media byte
rewritten.
"""
from __future__ import annotations

import array
import sys
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Iterator, Sequence

CONTRACT = "layout38"
__all__ = ["CONTRACT", "Layout", "build_layout", "diagnose"]

# Hard cost ceilings.  Every count declared by the metadata is bounded against these
# before any allocation derived from it, so a hostile header cannot ask for memory.
MAX_PREFIX = 8 << 20
MAX_FILE = 1 << 44
MAX_MOOV = 12 << 20
MAX_BOXES = 64
MAX_SAMPLES = 4_000_000
MAX_CHUNKS = 1_000_000
MAX_RUNS = 1_000_000
MAX_STSC_RUNS = 65_536                       # strided read: keep the entry cap tight
MAX_TIMESCALE = 1 << 24
MAX_MEDIA_SECONDS = 86_400
MAX_REORDER_SECONDS = 10
MIN_ALIGNED_PAIRS = 16

VIDEO_CODECS = (b"avc1", b"avc3")
AUDIO_CODECS = (b"mp4a",)
_TOP_BEFORE_MDAT = frozenset({b"ftyp", b"moov", b"free", b"skip", b"wide", b"pdin", b"asco"})
_TOP_AFTER_MDAT = frozenset({b"free", b"skip"})
# stbl children whose meaning survives a whole-chunk permutation.  Anything else
# (stz2, stsh, sdtp, saio, senc, uuid, ...) is refused rather than guessed at.
_STBL_ALLOWED = frozenset({b"stsd", b"stts", b"ctts", b"stsc", b"stsz", b"stco", b"co64",
                           b"stss", b"sgpd", b"sbgp"})
# Grouping types carrying no byte position and no ordering claim.
_INERT_GROUPINGS = frozenset({b"roll", b"alst", b"prfo"})

US = 1_000_000                               # microseconds per second: the shared unit
GAP_SECONDS = 30.0                           # width of one sampled seek window
GAIN_WINDOWS = (0.30, 0.45, 0.60, 0.75)      # positions across the presentation span
BLOCK = 512 * 1024                           # resolver cache block, for the gain estimate
MIN_SEPARATION = 32 << 20                    # median physical A/V distance at equal time
MIN_SEPARATION_P10 = 8 << 20                 # and consistently so, not one isolated jump
MIN_ALIGNED_SHARE = 0.90                     # of the transferred bytes, not of the pair count
MIN_SAVED_BLOCKS = 16                        # blocks a window really stops fetching
FULL_VOLUME = 0x0100                         # tkhd volume 1.0 in 16.16 fixed point
MAX_AUDIO_ALTERNATE_GROUP = 1                # a lone audio track may label only this set
MIN_CUT = 0.10                               # block transfer cut, avverify's floor
MIN_IDENTITY_RANGES = 12                     # ranges a window costs as stored
MIN_IDENTITY_BLOCKS = 16                     # and the blocks those ranges move


class _Refuse(Exception):
    """This file keeps its original representation; ``code`` names the reason."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class _Box:
    kind: bytes
    start: int
    payload: int
    end: int


@dataclass(frozen=True)
class Layout:
    """An accepted virtual layout: ``header`` and ``iter_spans`` are the contract."""

    header: bytes
    file_size: int
    metrics: dict = field(default_factory=dict, compare=False, hash=False)
    _virt: array.array = field(default_factory=lambda: array.array("Q"),
                               compare=False, hash=False)
    _phys: array.array = field(default_factory=lambda: array.array("Q"),
                               compare=False, hash=False)
    _run: array.array = field(default_factory=lambda: array.array("Q"),
                              compare=False, hash=False)

    @property
    def media_start(self) -> int:
        """First virtual byte of the payload area, i.e. the original mdat payload."""
        return len(self.header)

    @property
    def arrays_bytes(self) -> int:
        """Bytes the piece tables hold for as long as this layout is retained.

        The three tables carry one entry per piece and are the whole retained cost besides
        ``header``: ``metrics`` is scalar aggregates (counts, medians, four gain rows, one
        entry per track), so it stays in the same order as the piece count it reports and
        never grows with the payload.  Whoever budgets a view has to count these, because
        at the accepted span ceiling they cost more than the head they describe.
        """
        return sum(len(table) * table.itemsize
                   for table in (self._virt, self._phys, self._run))

    def iter_spans(self, start: int, end: int) -> Iterator[tuple[int, int]]:
        """Source ranges holding virtual bytes ``[start, end)``, in virtual order.

        Absolute file coordinates, zero-based exclusive end, with
        ``len(header) <= start`` and ``end <= file_size``.  The yielded lengths add up
        to ``end - start``: no gaps, no padding, no length change, and never a read that
        reaches across a hole in the source.
        """
        if isinstance(start, bool) or isinstance(end, bool) \
                or not isinstance(start, int) or not isinstance(end, int):
            raise TypeError("iter_spans needs integer byte offsets")
        if start < len(self.header) or end > self.file_size or start > end:
            raise ValueError(f"virtual range [{start}, {end}) is outside the payload area")
        if start == end:
            return iter(())
        return self._spans(start, end)

    def _spans(self, start: int, end: int) -> Iterator[tuple[int, int]]:
        virt, phys, run = self._virt, self._phys, self._run
        index = bisect_right(virt, start) - 1
        cursor = start
        held = -1
        held_len = 0
        while cursor < end:
            if index < 0 or index >= len(virt):
                raise ValueError("virtual range escapes the layout")
            tail = virt[index] + run[index]
            if cursor < virt[index] or cursor >= tail:
                raise ValueError("virtual hole in the layout")
            width = min(end, tail) - cursor
            source = phys[index] + (cursor - virt[index])
            if source + width > self.file_size:
                raise ValueError("source range escapes the file")
            if source == held + held_len:
                held_len += width
            else:
                if held_len:
                    yield held, held_len
                held, held_len = source, width
            cursor += width
            index += 1
        if held_len:
            yield held, held_len


@dataclass
class _Track:
    handler: str
    codec: bytes
    timescale: int
    src: array.array            # physical chunk offset, in stco order (== decode order)
    size: array.array           # chunk length in bytes
    lo: array.array             # presentation start, movie microseconds
    hi: array.array             # presentation end, movie microseconds
    key: array.array            # running-maximum presentation key, monotone
    table_pos: int              # first offset entry, prefix-absolute
    table_width: int
    samples: int
    shift_us: int
    edit_applied: str = "none"
    alternate_group: int = 0
    volume: int = 0

    def __len__(self) -> int:
        return len(self.src)


# --------------------------------------------------------------------------- #
# boxes and tables
def _u32(data: bytes, pos: int, end: int) -> int:
    if pos < 0 or pos + 4 > end:
        raise _Refuse("box", "truncated 32-bit field")
    return int.from_bytes(data[pos:pos + 4], "big")


def _children(data: bytes, start: int, end: int) -> list[_Box]:
    out: list[_Box] = []
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        head = 8
        if size == 1:
            if pos + 16 > end:
                raise _Refuse("box", "truncated extended header")
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            raise _Refuse("box", f"invalid {kind!r} size {size} at {pos}")
        out.append(_Box(kind, pos, pos + head, pos + size))
        if len(out) > MAX_BOXES:
            raise _Refuse("box", "container has too many children")
        pos += size
    if pos != end:
        raise _Refuse("box", "bytes left over inside a container")
    return out


def _child(boxes: Sequence[_Box], kind: bytes, required: bool = True) -> _Box | None:
    found = [box for box in boxes if box.kind == kind]
    if len(found) > 1 or (required and not found):
        raise _Refuse("box", f"expected one {kind.decode('ascii', 'replace')}")
    return found[0] if found else None


def _full(data: bytes, box: _Box) -> tuple[int, int]:
    """Version byte of a full box and the position just after version/flags."""
    if box.payload + 4 > box.end:
        raise _Refuse("box", f"truncated {box.kind!r} version/flags")
    return data[box.payload], box.payload + 4


def _flags(data: bytes, box: _Box) -> int:
    if box.payload + 4 > box.end:
        raise _Refuse("box", f"truncated {box.kind!r} version/flags")
    return int.from_bytes(data[box.payload + 1:box.payload + 4], "big")


def _count(data: bytes, pos: int, end: int, what: str, limit: int) -> int:
    entries = _u32(data, pos, end)
    if entries <= 0 or entries > limit:
        raise _Refuse("table", f"{what} declares {entries} entries")
    return entries


def _entries(data: bytes, box: _Box, what: str, limit: int) -> int:
    _version, pos = _full(data, box)
    return _count(data, pos, box.end, what, limit)


def _be_array(data: bytes, pos: int, count: int, width: int, what: str) -> array.array:
    """One big-endian table slice as a compact native array; caller checked the length."""
    typecode = {4: "I", 8: "Q"}[width]
    if array.array(typecode).itemsize != width:
        raise _Refuse("portable", f"{typecode} is not {width} bytes here")
    out = array.array(typecode)
    out.frombytes(data[pos:pos + count * width])
    if sys.byteorder == "little":
        out.byteswap()
    return out


def _pair_runs(data: bytes, box: _Box | None, what: str, signed: bool,
               limit: int) -> tuple[array.array, array.array] | None:
    if box is None:
        return None
    _version, pos = _full(data, box)
    count = _count(data, pos, box.end, what, limit)
    if pos + 4 + count * 8 != box.end:
        raise _Refuse("table", f"{what} length does not match {count} runs")
    flat = _be_array(data, pos + 4, count * 2, 4, what)
    counts = flat[0::2]
    values = flat[1::2]
    if signed:
        values = array.array("q", [v - (1 << 32) if v >= (1 << 31) else v for v in values])
    if any(c <= 0 for c in counts) or sum(counts) > MAX_SAMPLES:
        raise _Refuse("table", f"{what} run counts are unusable")
    return counts, values


def _table(data: bytes, pos: int, count: int, width: int, what: str, end: int) -> array.array:
    if count < 0 or pos < 0 or width * count > end - pos:
        raise _Refuse("table", f"{what} length does not match {count} entries")
    return _be_array(data, pos, count, width, what)


def _zeros(kind: str, count: int) -> array.array:
    return array.array(kind, [0]) * count


def _us(ticks: int, timescale: int) -> int:
    value = int(ticks * US // timescale)
    if abs(value) > (1 << 62):
        raise _Refuse("overflow", f"presentation time {value} us is out of range")
    return value


# --------------------------------------------------------------------------- #
# top level
def _box_at(prefix: bytes, pos: int, file_size: int) -> _Box:
    """One top-level box header at pos, resolved against the declared file size."""
    size = int.from_bytes(prefix[pos:pos + 4], "big")
    kind = prefix[pos + 4:pos + 8]
    head = 8
    if size == 1:
        if pos + 16 > len(prefix):
            raise _Refuse("probe", "truncated extended header")
        size = int.from_bytes(prefix[pos + 8:pos + 16], "big")
        head = 16
    elif size == 0:
        size = file_size - pos
    if size < head or pos + size > file_size:
        raise _Refuse("probe", f"invalid {kind!r} size {size} at {pos}")
    return _Box(kind, pos, pos + head, pos + size)


def _top_level(prefix: bytes, file_size: int) -> tuple[_Box, _Box]:
    boxes: list[_Box] = []
    pos = 0
    seen_mdat = False
    while pos + 8 <= len(prefix):
        box = _box_at(prefix, pos, file_size)
        allowed = _TOP_AFTER_MDAT if seen_mdat else _TOP_BEFORE_MDAT
        if box.kind == b"mdat" and seen_mdat:
            raise _Refuse("unsupported-box", f"second mdat at {pos}")
        if box.kind not in allowed and box.kind != b"mdat":
            raise _Refuse("unsupported-box", f"{box.kind!r} at {pos}")
        seen_mdat = seen_mdat or box.kind == b"mdat"
        boxes.append(box)
        pos = box.end
    if pos != file_size or len(boxes) > MAX_BOXES:
        raise _Refuse("probe", "the box chain does not account for the whole file")
    moov = _child(boxes, b"moov")
    mdat = _child(boxes, b"mdat")
    assert moov is not None and mdat is not None
    if moov.end > mdat.payload:
        raise _Refuse("not-faststart", "moov is not stored ahead of the mdat payload")
    if moov.end - moov.start > MAX_MOOV:
        raise _Refuse("moov-too-large", f"{moov.end - moov.start} B")
    return moov, mdat


def _moov_children(data: bytes, moov: _Box) -> tuple[list[_Box], int]:
    inner = _children(data, moov.payload, moov.end)
    if _child(inner, b"mvex", required=False) is not None:
        raise _Refuse("fragmented", "moov carries mvex")
    mvhd = _child(inner, b"mvhd")
    assert mvhd is not None
    version, pos = _full(data, mvhd)
    if version > 1:
        raise _Refuse("mvhd", f"unsupported version {version}")
    timescale = _u32(data, pos + (16 if version == 1 else 8), mvhd.end)
    if not 0 < timescale <= MAX_TIMESCALE:
        raise _Refuse("mvhd", f"timescale {timescale}")
    return inner, timescale


# --------------------------------------------------------------------------- #
# one track
def _media_box(data: bytes, trak: _Box, kind: bytes) -> _Box:
    mdia = _child(_children(data, trak.payload, trak.end), b"mdia")
    assert mdia is not None
    box = _child(_children(data, mdia.payload, mdia.end), kind)
    assert box is not None
    return box


def _timebase(data: bytes, trak: _Box) -> tuple[int, int, str]:
    mdhd = _media_box(data, trak, b"mdhd")
    hdlr = _media_box(data, trak, b"hdlr")
    version, pos = _full(data, mdhd)
    if version > 1:
        raise _Refuse("mdhd", f"unsupported version {version}")
    wide = 8 if version == 1 else 4
    timescale = _u32(data, pos + 2 * wide, mdhd.end)
    duration = _u32(data, pos + 2 * wide + (8 if version == 1 else 4), mdhd.end)
    if not 0 < timescale <= MAX_TIMESCALE or duration <= 0:
        raise _Refuse("mdhd", f"timescale {timescale} duration {duration}")
    if hdlr.payload + 12 > hdlr.end:
        raise _Refuse("hdlr", "truncated handler box")
    handler = data[hdlr.payload + 8:hdlr.payload + 12].decode("ascii", "replace")
    if handler not in ("vide", "soun"):
        raise _Refuse("handler", f"unsupported {handler!r}")
    return timescale, duration, handler


def _default_track(data: bytes, trak: _Box) -> tuple[int, int]:
    """Track header gate: returns the declared alternate_group and the volume field.

    A non-zero ``alternate_group`` is the muxer's way of saying "this track belongs to an
    alternative set".  It only threatens the presentation when the set has more than one
    member, and a file that reaches this point has already been pinned to exactly one
    video and one audio ``trak``, so the audio set here can hold only this track.  The
    group number is handed back to :func:`_gate_alternatives`, which keeps the claim
    narrow: the sole audio track may label group ``MAX_AUDIO_ALTERNATE_GROUP``, any other
    non-zero shape is refused, and a track that is muted or off the movie never was an
    alternative worth presenting.
    """
    tkhd = _child(_children(data, trak.payload, trak.end), b"tkhd", required=False)
    if tkhd is None:
        return 0, 0
    version, _pos = _full(data, tkhd)
    if version > 1:
        raise _Refuse("tkhd", f"unsupported version {version}")
    base = tkhd.payload + 4 + (40 if version == 1 else 28)   # two reserved words precede layer
    if base + 6 > tkhd.end:
        raise _Refuse("tkhd", "truncated track header")
    layer = int.from_bytes(data[base:base + 2], "big", signed=True)
    group = int.from_bytes(data[base + 2:base + 4], "big", signed=True)
    volume = int.from_bytes(data[base + 4:base + 6], "big")
    if not _flags(data, tkhd) & 3 or layer != 0 or group < 0:
        raise _Refuse("not-default", f"flags {_flags(data, tkhd)} layer {layer} group {group}")
    return group, volume


def _gate_alternatives(video: "_Track", audio: "_Track") -> None:
    """One presented track per handler: no alternative set to choose between."""
    if video.alternate_group:
        raise _Refuse("not-default", f"video labels alternate_group {video.alternate_group}")
    if audio.alternate_group > MAX_AUDIO_ALTERNATE_GROUP:
        raise _Refuse("not-default", f"audio labels alternate_group {audio.alternate_group}")
    if audio.alternate_group and audio.volume != FULL_VOLUME:
        raise _Refuse("not-default", f"audio of group {audio.alternate_group} is at volume "
                                     f"{audio.volume}, not the intended presentation")


def _check_dref(data: bytes, minf: _Box) -> None:
    """Refuse media that is not carried inside this file."""
    dinf = _child(_children(data, minf.payload, minf.end), b"dinf", required=False)
    if dinf is None:
        return
    dref = _child(_children(data, dinf.payload, dinf.end), b"dref")
    assert dref is not None
    if dref.payload + 16 > dref.end:
        raise _Refuse("box", "truncated dref")
    version = data[dref.payload]
    entries = _u32(data, dref.payload + 4, dref.end)
    size = _u32(data, dref.payload + 8, dref.end)
    kind = data[dref.payload + 12:dref.payload + 16]
    if version != 0 or _flags(data, dref) != 1 or entries != 1:
        raise _Refuse("external-media", f"dref version {version} entries {entries}")
    if kind not in (b"url ", b"urll") or size != 12:
        raise _Refuse("external-media", f"data reference {kind!r} size {size}")


def _sample_entry(data: bytes, stbl: Sequence[_Box], handler: str) -> bytes:
    stsd = _child(stbl, b"stsd")
    assert stsd is not None
    _version, pos = _full(data, stsd)
    entries = _u32(data, pos, stsd.end)
    if entries != 1:
        raise _Refuse("stsd", f"declares {entries} sample entries")
    size = _u32(data, stsd.payload + 8, stsd.end)
    codec = data[stsd.payload + 12:stsd.payload + 16]
    if size < 16 or stsd.payload + 8 + size > stsd.end:
        raise _Refuse("stsd", f"sample entry size {size} is out of range")
    allowed = VIDEO_CODECS if handler == "vide" else AUDIO_CODECS
    if codec not in allowed:
        raise _Refuse("codec", f"{handler} codec {codec!r} is not in {allowed}")
    return codec


def _offset_table(data: bytes, stbl: Sequence[_Box]) -> tuple[int, int, array.array]:
    stco = _child(stbl, b"stco", required=False)
    co64 = _child(stbl, b"co64", required=False)
    if (stco is None) == (co64 is None):
        raise _Refuse("offsets", "need exactly one of stco or co64")
    box = stco if stco is not None else co64
    assert box is not None
    width = 4 if stco is not None else 8
    name = box.kind.decode()
    count = _entries(data, box, name, MAX_CHUNKS)
    _version, pos = _full(data, box)
    offsets = _table(data, pos + 4, count, width, name, box.end)
    return pos + 4, width, array.array("Q", offsets)


def _stsc_runs(data: bytes, box: _Box) -> tuple[array.array, array.array, array.array]:
    """stsc entries are 12 bytes wide, so each column is read at a stride."""
    count = _entries(data, box, "stsc", MAX_STSC_RUNS)
    _version, pos = _full(data, box)
    pos += 4
    if count * 12 != box.end - pos:
        raise _Refuse("stsc", f"length does not match {count} runs")
    flat = _be_array(data, pos, count * 3, 4, "stsc")
    return flat[0::3], flat[1::3], flat[2::3]


def _chunk_plan(data: bytes, stbl: Sequence[_Box], n_chunks: int) -> array.array:
    stsc = _child(stbl, b"stsc")
    assert stsc is not None
    first, per, desc = _stsc_runs(data, stsc)
    count = len(first)
    if any(d != 1 for d in desc):
        raise _Refuse("stsc", "a sample description index other than 1")
    if first[0] != 1 or first[-1] > n_chunks or any(p <= 0 for p in per):
        raise _Refuse("stsc", "the first run must start at chunk 1 with a positive count")
    if count > 1 and any(first[i] >= first[i + 1] for i in range(count - 1)):
        raise _Refuse("stsc", "first_chunk values are not increasing")
    plan = _zeros("I", n_chunks)
    for run in range(count):
        stop = int(first[run + 1]) if run + 1 < count else n_chunks + 1
        for chunk in range(int(first[run]) - 1, stop - 1):
            plan[chunk] = int(per[run])
    return plan


def _fourcc(data: bytes, pos: int, end: int) -> bytes:
    if pos < 0 or pos + 4 > end:
        raise _Refuse("box", "truncated four-character code")
    return data[pos:pos + 4]


def _roll_descriptions(data: bytes, box: _Box) -> tuple[bytes, int, int]:
    """What a single ``sgpd`` declares: its grouping_type, its preroll, its entry count.

    The layout is version/flags, grouping_type, then at version 1 a
    grouping_type_structure, then default_length, then group_description_count and only
    after that the descriptions themselves.  Reading the count one field early turns
    ``default_length`` into an entry count and lands the walk inside the header, so the
    track can be measured as declaring a distance it never declared.  Only the fixed-width
    16-bit ``roll_distance`` is interpreted: with ``default_length`` 0 every description is
    a nested box of its own, a shape whose format is not settled here, so it is refused.

    A negative ``roll_distance`` is the samples a decoder needs before the group, a positive
    one the samples after it.  The absolute value is kept because it can only over-estimate
    what the edit list must cover, and over-estimating costs a refusal, never a broken seek.
    """
    version, pos = _full(data, box)
    if version > 1:
        raise _Refuse("grouping", f"sgpd version {version}")
    grouping = _fourcc(data, pos, box.end)
    if grouping not in _INERT_GROUPINGS:
        raise _Refuse("grouping", f"sgpd {grouping!r} is not inert")
    at = pos + 4
    if version == 1:
        if _u32(data, at, box.end) != 0:
            raise _Refuse("grouping", "sgpd carries a grouping_type_structure")
        at += 4
    width = _u32(data, at, box.end)                     # default_length
    at += 4
    count = _count(data, at, box.end, "sgpd", MAX_RUNS)
    at += 4
    if grouping != b"roll":
        return grouping, 0, count
    if width != 2:
        raise _Refuse("grouping", f"sgpd roll describes {width} B entries, not 2")
    if at + count * 2 != box.end:
        raise _Refuse("grouping", f"sgpd roll leaves {box.end - at - count * 2} B outside "
                                  f"{count} descriptions")
    roll = 0
    for entry in range(count):
        start = at + 2 * entry
        roll = max(roll, abs(int.from_bytes(data[start:start + 2], "big", signed=True)))
    return grouping, roll, count


def _sample_groups(data: bytes, box: _Box) -> tuple[bytes, int, int]:
    """Structural check of one ``sbgp``: version, purpose and exact length.

    Returns the grouping_type, where its entries start and how many there are.
    """
    version, pos = _full(data, box)
    grouping = _fourcc(data, pos, box.end)
    if grouping not in _INERT_GROUPINGS:
        raise _Refuse("grouping", f"sbgp {grouping!r} is not inert")
    at = pos + 4
    if version == 1:
        if _fourcc(data, at, box.end) != grouping:
            raise _Refuse("grouping", "sbgp version 1 repeats another grouping_type")
    elif version == 0:
        # version 0 carries a grouping_purpose instead; only 'all ' means one entry per
        # sample in order, which is the mapping this parser is allowed to lean on.
        if _fourcc(data, at, box.end) != b"all ":
            raise _Refuse("grouping", f"sbgp purpose {_fourcc(data, at, box.end)!r}")
    else:
        raise _Refuse("grouping", f"sbgp version {version}")
    at += 4
    count = _count(data, at, box.end, "sbgp", MAX_SAMPLES)
    at += 4
    if at + count * 4 != box.end:
        raise _Refuse("grouping", f"sbgp leaves {box.end - at - count * 4} B outside "
                                  f"{count} entries")
    return grouping, at, count


def _leading_ticks(counts: array.array, deltas: array.array, samples: int) -> int:
    """Media ticks the first ``samples`` of a track occupy, summed straight from stts.

    Exact rather than scaled: the same duration read back through microseconds loses up to
    a tick to the floor, which is precisely the margin an AAC priming edit list leaves.
    """
    remaining = samples
    ticks = 0
    for count, delta in zip(counts, deltas):
        if remaining <= 0:
            break
        take = int(count) if count < remaining else remaining
        ticks += take * int(delta)
        remaining -= take
    return ticks


def _priming_roll(data: bytes, stbl: Sequence[_Box]) -> int:
    """Declared decoder preroll of this track, in samples.

    An ``sbgp`` only claims anything when an ``sgpd`` of the same grouping_type backs it,
    and the order of boxes inside an ``stbl`` is free, so the descriptions are collected
    before any map is checked against them.
    """
    declared: dict[bytes, int] = {}
    roll = 0
    for box in stbl:
        if box.kind != b"sgpd":
            continue
        if declared:
            raise _Refuse("grouping", "a second sgpd in one stbl")
        grouping, distance, count = _roll_descriptions(data, box)
        declared[grouping] = count
        roll = max(roll, distance)
    for box in stbl:
        if box.kind != b"sbgp":
            continue
        grouping, at, count = _sample_groups(data, box)
        descriptions = declared.get(grouping, 0)
        if not descriptions:
            raise _Refuse("grouping", f"sbgp {grouping!r} has no sgpd of that grouping")
        for entry in range(count):
            index = _u32(data, at + 4 * entry, box.end)
            if index > descriptions:      # 0 is defined: this sample is in no group
                raise _Refuse("grouping", f"sbgp entry {index} has no description, "
                                          f"{descriptions} declared")
    return roll


def _edit_shift(data: bytes, trak: _Box, movie_timescale: int, media_timescale: int,
                media_ticks: int) -> tuple[int, str, int]:
    """Shift in microseconds, how it was obtained, and the media ticks the edit starts on.

    Permuting whole chunks can only ever apply one constant offset per track, so a
    single edit covering all the media is the only edit shape accepted here.  The raw tick
    count travels with the microsecond value: a preroll has to be compared against it in
    the unit the edit list speaks, because the microsecond form is floored and a floored
    comparison rejects the exact coverage AAC priming produces.
    """
    edts = _child(_children(data, trak.payload, trak.end), b"edts", required=False)
    if edts is None:
        return 0, "none", 0
    elst = _child(_children(data, edts.payload, edts.end), b"elst", required=False)
    if elst is None:
        return 0, "none", 0
    version, pos = _full(data, elst)
    count = _count(data, pos, elst.end, "elst", 4)
    step = 20 if version == 1 else 12
    if version > 1 or count != 1 or pos + 4 + step != elst.end:
        raise _Refuse("edit-shape", f"elst version {version} with {count} edits")
    pos += 4
    if version == 1:
        segment = int.from_bytes(data[pos:pos + 8], "big")
        media = int.from_bytes(data[pos + 8:pos + 16], "big", signed=True)
        rate = pos + 16
    else:
        segment = _u32(data, pos, elst.end)
        media = int.from_bytes(data[pos + 4:pos + 8], "big", signed=True)
        rate = pos + 8
    if int.from_bytes(data[rate:rate + 4], "big") != 0x00010000:
        raise _Refuse("edit-rate", "non-unit playback rate")
    if media < 0 or segment <= 0:
        raise _Refuse("edit-shape", f"media_time {media} segment_duration {segment}")
    mapped = media_ticks - media
    if mapped <= 0:
        raise _Refuse("edit-coverage", f"edit leaves {mapped} media ticks after {media}")
    # a muxer may round the segment down, so allow one movie tick of slack
    if (segment + 1) * media_timescale < mapped * movie_timescale:
        raise _Refuse("edit-coverage", f"edit maps {segment} movie ticks onto {mapped}")
    return -int(media * US // media_timescale), "constant-shift", media


def _sample_sizes(data: bytes, stbl: Sequence[_Box]) -> tuple[int, array.array, int]:
    stsz = _child(stbl, b"stsz")
    assert stsz is not None
    _version, pos = _full(data, stsz)
    fixed = _u32(data, pos, stsz.end)
    count = _u32(data, pos + 4, stsz.end)
    if count <= 0 or count > MAX_SAMPLES:
        raise _Refuse("stsz", f"declares {count} samples")
    pos += 8
    if fixed:
        if pos != stsz.end:
            raise _Refuse("stsz", "entries follow a fixed-size table")
        return fixed, array.array("I"), count
    sizes = _table(data, pos, count, 4, "stsz", stsz.end)
    return 0, sizes, count


@dataclass
class _Clock:
    """Sample cursor over stts and ctts runs: O(1) memory, one sample per step."""

    counts_v: array.array
    deltas_v: array.array
    counts_c: array.array | None
    offsets_c: array.array | None
    timescale: int
    dts: int = 0
    sample: int = 0
    run: int = 0
    left: int = 0
    delta: int = 0
    run_c: int = 0
    left_c: int = 0
    offset_c: int = 0

    def step(self) -> tuple[int, int]:
        """Presentation start and end of the current sample, in ticks."""
        if self.left == 0:
            self.run += 1
            if self.run >= len(self.counts_v):
                raise _Refuse("stts", f"runs end before sample {self.sample}")
            self.left = int(self.counts_v[self.run])
            self.delta = int(self.deltas_v[self.run])
            if self.delta <= 0:
                raise _Refuse("stts", "non-positive sample duration")
        if self.counts_c is not None and self.left_c == 0:
            self.run_c += 1
            if self.run_c >= len(self.counts_c):
                raise _Refuse("ctts", f"runs end before sample {self.sample}")
            self.left_c = int(self.counts_c[self.run_c])
            self.offset_c = int(self.offsets_c[self.run_c])
            if abs(self.offset_c) > MAX_REORDER_SECONDS * self.timescale:
                raise _Refuse("ctts", f"composition offset {self.offset_c} is absurd")
        pts = self.dts + self.offset_c
        self.dts += self.delta
        self.left -= 1
        self.sample += 1
        if self.counts_c is not None:
            self.left_c -= 1
        return pts, pts + self.delta


def _walk_samples(track: _Track, plan: array.array, fixed: int, sizes: array.array,
                  clock: _Clock, handler: str) -> None:
    """Per-chunk byte length and presentation bounds, from one pass over the samples."""
    n_samples = track.samples
    low = high = 0
    for chunk in range(len(plan)):
        per = int(plan[chunk])
        if per <= 0 or clock.sample + per > n_samples:
            raise _Refuse("chunk-plan", f"{handler} chunk {chunk} maps {per} at {clock.sample}")
        span = 0
        first = True
        for _ in range(per):
            pts, end = clock.step()
            span += fixed or int(sizes[clock.sample - 1])
            if first:
                low, high, first = pts, end, False
            else:
                low = pts if pts < low else low
                high = end if end > high else high
        track.size[chunk] = span
        track.lo[chunk] = _us(low, track.timescale) + track.shift_us
        track.hi[chunk] = _us(high, track.timescale) + track.shift_us
    if clock.sample != n_samples:
        raise _Refuse("stsc-exhausted", f"{handler} maps {clock.sample} of {n_samples} samples")


def _read_track(data: bytes, trak: _Box, movie_timescale: int) -> _Track:
    timescale, duration, handler = _timebase(data, trak)
    alternate_group, volume = _default_track(data, trak)
    minf = _media_box(data, trak, b"minf")
    _check_dref(data, minf)
    outer = _child(_children(data, minf.payload, minf.end), b"stbl")
    assert outer is not None
    tables = _children(data, outer.payload, outer.end)
    unknown = sorted({box.kind for box in tables} - _STBL_ALLOWED)
    if unknown:
        raise _Refuse("unknown-table", f"{handler} carries {[u.decode() for u in unknown]}")
    codec = _sample_entry(data, tables, handler)
    runs = _pair_runs(data, _child(tables, b"stts"), "stts", False, MAX_RUNS)
    if runs is None:
        raise _Refuse("stts", "the track has no sample duration table")
    counts_v, deltas_v = runs
    if any(d <= 0 for d in deltas_v):
        raise _Refuse("stts", "non-positive sample duration")
    media_ticks = sum(c * d for c, d in zip(counts_v, deltas_v))
    if media_ticks > MAX_MEDIA_SECONDS * timescale:
        raise _Refuse("stts", f"{media_ticks} ticks at {timescale} exceeds the bound")
    if abs(media_ticks - duration) * 1000 > US:
        raise _Refuse("duration", f"{handler} mdhd {duration} disagrees with stts {media_ticks}")
    ctts = _pair_runs(data, _child(tables, b"ctts", required=False), "ctts", True, MAX_RUNS)
    if ctts is not None and sum(ctts[0]) != sum(counts_v):
        raise _Refuse("ctts", "covers a different sample count than stts")
    pos, width, offsets = _offset_table(data, tables)
    plan = _chunk_plan(data, tables, len(offsets))
    fixed, sizes, count = _sample_sizes(data, tables)
    if count != sum(counts_v) or sum(plan) != count or len(offsets) > MAX_CHUNKS:
        raise _Refuse("stsc-exhausted",
                      f"{handler} tables disagree: {count} samples, {sum(plan)} mapped, "
                      f"{len(offsets)} chunks")
    shift_us, edit_applied, edit_ticks = _edit_shift(data, trak, movie_timescale, timescale,
                                                     media_ticks)
    roll = _priming_roll(data, tables)
    if edit_applied != "constant-shift" and roll:
        raise _Refuse("priming-unexpressed", f"{handler} declares preroll with no covering edit")
    if _leading_ticks(counts_v, deltas_v, roll) > edit_ticks:
        raise _Refuse("priming-unexpressed",
                      f"{handler} preroll of {roll} samples is not covered by the edit")
    track = _Track(handler, codec, timescale, offsets, _zeros("Q", len(offsets)),
                   _zeros("q", len(offsets)), _zeros("q", len(offsets)),
                   _zeros("q", len(offsets)), pos, width, count, shift_us)
    track.edit_applied = edit_applied
    track.alternate_group = alternate_group
    track.volume = volume
    clock = _Clock(counts_v, deltas_v, None if ctts is None else ctts[0],
                   None if ctts is None else ctts[1], timescale,
                   left=int(counts_v[0]), delta=int(deltas_v[0]),
                   left_c=0 if ctts is None else int(ctts[0][0]),
                   offset_c=0 if ctts is None else int(ctts[1][0]))
    _walk_samples(track, plan, fixed, sizes, clock, handler)
    _monotone_key(track, handler)
    return track


def _monotone_key(track: _Track, handler: str) -> None:
    """Running maximum of the presentation start: monotone, so decode order is kept.

    Sorting on raw PTS would reorder samples inside a track whenever ctts reordering is
    present, and that corrupts the stream.  A running maximum merges the two tracks on
    presentation time while leaving each track's byte order alone.
    """
    key = _zeros("q", len(track))
    running = -(1 << 62)
    for chunk in range(len(track)):
        value = int(track.lo[chunk])
        if value > running:
            running = value
        if abs(running) > (1 << 62):
            raise _Refuse("overflow", f"{handler} key {running} is out of range")
        key[chunk] = running
    track.key = key


# --------------------------------------------------------------------------- #
# layout geometry
def _combined(tracks: Sequence[_Track]) -> tuple[array.array, array.array,
                                                 array.array, array.array]:
    src, size, lo, hi = array.array("Q"), array.array("Q"), array.array("q"), array.array("q")
    for track in tracks:
        src.extend(track.src)
        size.extend(track.size)
        lo.extend(track.lo)
        hi.extend(track.hi)
    return src, size, lo, hi


def _tile(src: array.array, size: array.array, payload: int, mdat_end: int) -> tuple[int, int]:
    """Chunks must cover one contiguous region of the mdat payload exactly once."""
    order = sorted(range(len(src)), key=src.__getitem__)
    cursor = -1
    for index in order:
        start = int(src[index])
        if cursor >= 0 and start != cursor:
            raise _Refuse("layout-tiles", f"gap or overlap at {start}, expected {cursor}")
        cursor = start + int(size[index])
    first = int(src[order[0]])
    if first < payload:
        raise _Refuse("layout-region", f"chunk starts at {first}, payload starts {payload}")
    if cursor > mdat_end:
        raise _Refuse("layout-region", f"chunks end at {cursor}, mdat ends {mdat_end}")
    return first, cursor


def _merge_order(video: _Track, audio: _Track) -> array.array:
    """Two-way linear merge on the monotone key; no sort, no quadratic work.

    Because each key sequence is non-decreasing, the merge output keeps every track's
    chunks in stco order, which is what makes the permutation safe to demux.
    """
    n0 = len(video)
    order = _zeros("I", n0 + len(audio))
    i = j = out = 0
    while i < n0 and j < len(audio):
        if video.key[i] <= audio.key[j]:
            order[out] = i
            i += 1
        else:
            order[out] = n0 + j
            j += 1
        out += 1
    while i < n0:
        order[out] = i
        i += 1
        out += 1
    while j < len(audio):
        order[out] = n0 + j
        j += 1
        out += 1
    return order


def _assign_virtual(order: array.array, size: array.array, region_start: int) -> tuple[
        array.array, int]:
    virt = _zeros("Q", len(order))
    cursor = region_start
    for position, index in enumerate(order):
        virt[index] = cursor
        cursor += int(size[index])
        if cursor >= (1 << 63):
            raise _Refuse("overflow", f"virtual offset {cursor}")
    return virt, cursor


def _separation(order: array.array, src: array.array, size: array.array,
                n0: int) -> tuple[list[int], float]:
    """Physical byte distance between the two tracks at one moment of the programme.

    The share is weighted by the bytes a reader really moves to, not by the number of
    aligned pairs.  A dense prologue of small chunks produces many pairs and few bytes, so
    a rank statistic such as ``dists[len // 10]`` let the acceptance of a genuinely
    scattered file turn on how finely one track happened to be chunked; the byte share
    turns on what the scatter costs.  Distances at or under the floor still carry their
    full byte weight, so nothing is quietly re-weighted out of the denominator.
    """
    live_v = -1
    live_a = -1
    dists: list[int] = []
    moved = 0
    near = 0
    for index in order:
        if index < n0:
            if live_a >= 0:
                dists.append(abs(int(src[index]) - int(src[live_a])))
                weight = int(size[index])
                moved += weight
                if dists[-1] < MIN_SEPARATION_P10:
                    near += weight
            live_v = index
        else:
            if live_v >= 0:
                dists.append(abs(int(src[index]) - int(src[live_v])))
                weight = int(size[index])
                moved += weight
                if dists[-1] < MIN_SEPARATION_P10:
                    near += weight
            live_a = index
    if len(dists) < MIN_ALIGNED_PAIRS:
        raise _Refuse("no-overlap", f"only {len(dists)} aligned pairs")
    if moved <= 0:
        raise _Refuse("no-overlap", "aligned pairs carry no bytes")
    dists.sort()
    return dists, near / moved


def _walk_runs(sel: Sequence[int], pos: array.array, size: array.array) -> tuple[
        list[tuple[int, int]], int, int]:
    """Byte runs in presentation-walk order, plus the backward steps of that walk.

    A reader that advances through the programme touches the two tracks alternately.
    Every step that is not physically contiguous is one more range it must request, and
    the request storm measured on the reported case comes from exactly this, not from
    the union of the byte ranges.
    """
    runs: list[tuple[int, int]] = []
    back = 0
    previous = -1
    for index in sel:
        start = int(pos[index])
        end = start + int(size[index])
        if runs and start == runs[-1][1]:
            runs[-1] = (runs[-1][0], end)
        else:
            runs.append((start, end))
            if previous >= 0 and start < previous:
                back += 1
        previous = start
    return runs, len(runs), back


def _run_blocks(runs: list[tuple[int, int]]) -> int:
    """Whole cache blocks a walk costs: every range is one aligned read.

    Ranges are deliberately not de-duplicated across runs.  The transport reads a range
    rounded to its blocks and a second range sharing a block is fetched again — the
    measured 2.29x file volume for 32 s of playback is exactly this, so counting unique
    blocks would flatter the stored view and hide the case worth fixing.
    """
    return sum((end - 1) // BLOCK - start // BLOCK + 1 for start, end in runs)


def _window(order: array.array, src: array.array, size: array.array, lo: array.array,
            hi: array.array, virt: array.array, t0: int, t1: int) -> dict:
    """One presentation window as a reader walks it: stored view versus virtual view."""
    sel = [int(order[p]) for p in range(len(order))
           if hi[order[p]] > t0 and lo[order[p]] < t1]
    if len(sel) < 6:
        raise _Refuse("window", f"only {len(sel)} chunks cover [{t0}, {t1}) us")
    stored_runs, stored_ranges, stored_back = _walk_runs(sel, src, size)
    virtual_runs, virtual_ranges, _virtual_back = _walk_runs(sel, virt, size)
    stored = _run_blocks(stored_runs)
    virtual = _run_blocks(virtual_runs)
    return {"chunks": len(sel), "media_bytes": sum(int(size[i]) for i in sel),
            "stored_ranges": stored_ranges, "virtual_ranges": virtual_ranges,
            "stored_back": stored_back, "stored_blocks": stored, "virtual_blocks": virtual,
            "cut": 1 - virtual / max(1, stored)}


def _gain(order: array.array, src: array.array, size: array.array, lo: array.array,
          hi: array.array, virt: array.array) -> dict:
    """Sampled estimate of the transfer cut, from the index alone."""
    start = min(lo)
    end = max(hi)
    rows = []
    for fraction in GAIN_WINDOWS:
        t0 = start + int((end - start) * fraction)
        rows.append(_window(order, src, size, lo, hi, virt, t0,
                            t0 + int(GAP_SECONDS * US)))
    cut = min(row["cut"] for row in rows)
    ranges = min(row["stored_ranges"] for row in rows)
    blocks = min(row["stored_blocks"] for row in rows)
    saved = min(row["stored_blocks"] - row["virtual_blocks"] for row in rows)
    if ranges < MIN_IDENTITY_RANGES:
        raise _Refuse("no-gain", f"a window costs only {ranges} ranges as stored")
    if blocks < MIN_IDENTITY_BLOCKS:
        raise _Refuse("no-gain", f"a window costs only {blocks} stored blocks")
    if cut < MIN_CUT:
        raise _Refuse("no-gain", f"the block transfer cut is {cut:.3f}")
    # A ratio alone is not a saving: a window of a few blocks can cut in half and still
    # fetch nothing back.  Require whole blocks of payload to stop moving.
    if saved < MIN_SAVED_BLOCKS:
        raise _Refuse("no-gain", f"the worst window stops fetching only {saved} blocks")
    return {"windows": rows, "cut": round(cut, 4), "worst_stored_ranges": ranges,
            "worst_stored_blocks": blocks, "worst_saved_blocks": saved,
            "presentation_span_s": round((end - start) / US, 3)}


# --------------------------------------------------------------------------- #
# header rewrite and span table
def _patch_header(prefix: bytes, head_len: int, tracks: Sequence[_Track],
                  virt: array.array) -> tuple[bytes, int]:
    """Rewrite only the stco/co64 entry fields; the header length never changes."""
    header = bytearray(prefix[:head_len])
    base = 0
    changed = 0
    for track in tracks:
        width = track.table_width
        count = len(track)
        if track.table_pos + width * count > head_len:
            raise _Refuse("offsets", f"{track.handler} table reaches past the header")
        for k in range(count):
            value = int(virt[base + k])
            if value >= 1 << (width * 8):
                raise _Refuse("offset-overflow", f"{track.handler} chunk {k} at {value}")
            pos = track.table_pos + width * k
            encoded = value.to_bytes(width, "big")
            if header[pos:pos + width] != encoded:
                changed += sum(1 for a, b in zip(header[pos:pos + width], encoded) if a != b)
                header[pos:pos + width] = encoded
        base += count
    if len(header) != head_len:
        raise _Refuse("internal", "header length changed")
    return bytes(header), changed


def _validate_virtual(tracks: Sequence[_Track], virt: array.array, head_len: int,
                      region_end: int) -> None:
    """Each track's offsets must stay increasing and inside the payload area."""
    base = 0
    for track in tracks:
        previous = head_len - 1
        for k in range(len(track)):
            value = int(virt[base + k])
            if value <= previous or value + int(track.size[k]) > region_end:
                raise _Refuse("intra-track-reorder",
                              f"{track.handler} chunk {k} sits at {value} after {previous}")
            previous = value
        base += len(track)


def _pieces(head_len: int, file_size: int, region_start: int, region_end: int,
            order: array.array, virt: array.array, src: array.array,
            size: array.array) -> tuple[array.array, array.array, array.array]:
    """Virtual-order piece table: padding and tail identity, then the permuted chunks."""
    virt_p, phys_p, run_p = array.array("Q"), array.array("Q"), array.array("Q")
    if region_start > head_len:
        virt_p.append(head_len)
        phys_p.append(head_len)
        run_p.append(region_start - head_len)
    for index in order:
        virt_p.append(int(virt[index]))
        phys_p.append(int(src[index]))
        run_p.append(int(size[index]))
    if file_size > region_end:
        virt_p.append(region_end)
        phys_p.append(region_end)
        run_p.append(file_size - region_end)
    if sum(run_p) != file_size - head_len or virt_p[0] != head_len:
        raise _Refuse("layout-region", "pieces do not tile the payload area")
    return virt_p, phys_p, run_p


def _core(prefix: bytes, file_size: int) -> tuple[Layout | None, dict]:
    moov, mdat = _top_level(prefix, file_size)
    head_len = mdat.payload
    if head_len > len(prefix) or head_len > file_size:
        raise _Refuse("probe", "the mdat header is not inside the prefix")
    inner, movie_timescale = _moov_children(prefix, moov)
    traks = [box for box in inner if box.kind == b"trak"]
    if len(traks) != 2:
        raise _Refuse("track-count", f"{len(traks)} trak boxes")
    tracks = [_read_track(prefix, trak, movie_timescale) for trak in traks]
    tracks.sort(key=lambda track: 0 if track.handler == "vide" else 1)
    if [track.handler for track in tracks] != ["vide", "soun"]:
        raise _Refuse("track-mix", f"{[track.handler for track in tracks]}")
    video, audio = tracks
    _gate_alternatives(video, audio)
    src, size, lo, hi = _combined(tracks)
    region_start, region_end = _tile(src, size, head_len, mdat.end)
    order = _merge_order(video, audio)
    virt, tiled_end = _assign_virtual(order, size, region_start)
    if tiled_end != region_end:
        raise _Refuse("layout-tiles", f"placements end at {tiled_end}, region ends {region_end}")
    dists, near_share = _separation(order, src, size, len(video))
    if dists[len(dists) // 2] < MIN_SEPARATION or near_share > 1.0 - MIN_ALIGNED_SHARE:
        raise _Refuse("not-scattered",
                      f"aligned separation median {dists[len(dists) // 2]}, "
                      f"bytes within {MIN_SEPARATION_P10} B {(near_share * 100):.2f}%")
    _validate_virtual(tracks, virt, head_len, region_end)
    metrics = {"chunks": len(order), "samples": sum(track.samples for track in tracks),
               "separation_median": dists[len(dists) // 2],
               "separation_p10": dists[len(dists) // 10],
               "separation_max": dists[-1],
               "separation_near_bytes_share": round(near_share, 5),
               "edits": {track.handler: track.edit_applied for track in tracks}}
    metrics.update(_gain(order, src, size, lo, hi, virt))
    header, changed = _patch_header(prefix, head_len, tracks, virt)
    if changed == 0:
        return None, {"code": "already-ordered", "detail": "stored order is the layout"}
    virt_p, phys_p, run_p = _pieces(head_len, file_size, region_start, region_end,
                                    order, virt, src, size)
    metrics.update(header_len=head_len, region=[region_start, region_end],
                   changed_bytes=changed, pieces=len(virt_p))
    layout = Layout(header=header, file_size=file_size, metrics=metrics,
                    _virt=virt_p, _phys=phys_p, _run=run_p)
    return layout, dict(metrics, code="ok", accept=True)


def build_layout(prefix: bytes, file_size: int) -> Layout | None:
    """Return a virtual layout for this file head, or ``None`` to keep the original."""
    try:
        layout, _info = _guarded(prefix, file_size)
    except Exception:                        # contract: a refusal never breaks playback
        return None
    return layout


def diagnose(prefix: bytes, file_size: int) -> dict:
    """The same decision as :func:`build_layout`, with the reason and the measurements."""
    try:
        _layout, info = _guarded(prefix, file_size)
    except _Refuse as exc:
        return {"accept": False, "code": exc.code, "detail": exc.detail}
    except Exception as exc:                 # defensive: a bug must not look like a crash
        return {"accept": False, "code": "internal", "detail": f"{type(exc).__name__}: {exc}"}
    return dict(info)


def _guarded(prefix: bytes, file_size: int) -> tuple[Layout | None, dict]:
    if isinstance(prefix, bool) or not isinstance(prefix, (bytes, bytearray)) or not prefix:
        raise _Refuse("input", "prefix must be non-empty bytes")
    if len(prefix) > MAX_PREFIX:
        raise _Refuse("input", f"prefix is {len(prefix)} B, above the {MAX_PREFIX} B bound")
    if isinstance(file_size, bool) or not isinstance(file_size, int):
        raise _Refuse("input", "file_size must be an int")
    if not 16 <= file_size <= MAX_FILE:
        raise _Refuse("input", f"file_size {file_size} is out of range")
    if len(prefix) > file_size:
        raise _Refuse("input", "prefix is longer than the file")
    return _core(prefix, file_size)
