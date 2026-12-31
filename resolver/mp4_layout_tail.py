"""tail38: virtual faststart view for progressive files whose ``moov`` sits at the end.

The layout38 parser accepts ``ftyp? moov mdat`` and refuses anything whose ``moov`` is not
stored ahead of the ``mdat`` payload.  A progressive encoder writes the opposite order,
``ftyp free? mdat free? moov``, so nothing is accepted there and a deep seek pays the two
tracks at their physical distance.  This module normalises that second shape into the first
one and hands it to :mod:`resolver.mp4_layout` unchanged; it is the only layout38 caller
allowed to read from the source, and it reads technical headers only.

The virtual file keeps the original length, keeps every chunk size and every sample, and
moves the ``moov`` box in front of the ``mdat`` header.  Making room for ``m = len(moov)``
shifts the payload area by ``m``, so every ``stco``/``co64`` entry is raised by ``m`` before
the parse and every source offset coming back out is lowered by ``m`` again: the transport
still reads byte ranges where they really are, the ``free`` box that sat between ``mdat``
and ``moov`` keeps its bytes at the tail, and only the ``moov`` slot itself changes of owner
because the header now carries it from memory.

This is not a second parser.  Chunk tiling, table agreement, edit lists, composition order,
the scattering floors and the refusal of anything unfamiliar stay layout38's decisions, and
each of them is reached through ``build_layout``; no parser code is duplicated here.  A
refusal is the identity: ``None`` leaves the file served exactly as it is stored today.

Header reads are bounded by :data:`BUDGET` for the whole decision, never per box, and are
confined to one header word per top-level box, the region ahead of the ``mdat`` and the
trailing ``moov``: the payload is skipped by its declared size, no range is ever issued
inside it, no gap between boxes is read and the tail is never scanned for a magic string.
"""
from __future__ import annotations

import array
from dataclasses import dataclass
from typing import Callable, Sequence

from resolver import mp4_layout
from resolver.mp4_layout import Layout

CONTRACT = "tail38"
__all__ = ["CONTRACT", "BUDGET", "Headers", "read_headers", "build_layout", "diagnose"]

# One technical-header budget per decision rather than one per box: the window the transport
# already holds, the index that moves and every chain peek together stay inside it.
BUDGET = 4 << 20
BOX_HEAD = 8                                # size + type
BOX_HEAD64 = 16                             # the same with an extended 64-bit size
MAX_CHAIN = 8                               # a chain walk is transport round trips
MAX_PEEKS = 2 * MAX_CHAIN                   # each box can cost two header words
MAX_BOXES = 64                              # children of one container, as layout38 caps
MAX_PRE = 1 << 20                           # identity region ahead of the mdat
MAX_READS = MAX_PEEKS + 8                   # peeks, the head, the index, and slack
ENTRY_LIMIT = 262_144                       # above this the exact-cover audit is skipped

_PRE_ALLOWED = frozenset({b"ftyp", b"free", b"skip", b"wide", b"pdin", b"asco"})
_TAIL_ALLOWED = frozenset({b"free", b"skip"})

Fetch = Callable[[int, int], bytes]


class _Refuse(Exception):
    """This file keeps its original representation; ``code`` names the reason."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class _Top:
    kind: bytes
    start: int
    head: int
    end: int


@dataclass(frozen=True)
class Headers:
    """The technical headers of a progressive file, and a full account of their reads."""

    file_size: int
    chain: tuple[_Top, ...]
    pre: bytes
    mdat: _Top
    tail: tuple[_Top, ...]
    moov: _Top
    index: bytes
    tables: tuple[tuple[int, int, int], ...]
    reads: tuple[tuple[int, int], ...]
    bytes_read: int
    bytes_supplied: int
    blocks: int

    @property
    def payload(self) -> int:
        """Physical first media byte, i.e. where the stored payload area starts."""
        return self.mdat.start + self.mdat.head

    @property
    def move(self) -> int:
        """Bytes the payload area shifts by once the index is placed at the front."""
        return len(self.index)


# --------------------------------------------------------------------------- #
# ranged reads
class _Reader:
    """Ranges from the transport, with the media area walled off and the bytes accounted."""

    def __init__(self, fetch: Fetch, file_size: int, window: bytes | None,
                 budget: int) -> None:
        if not callable(fetch):
            raise _Refuse("input", "fetch must be callable")
        if isinstance(file_size, bool) or not isinstance(file_size, int) or file_size <= 0:
            raise _Refuse("input", "file_size must be a positive int")
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < BOX_HEAD64:
            raise _Refuse("input", "budget must be an int above a long box header")
        if budget > mp4_layout.MAX_PREFIX:
            raise _Refuse("input", f"budget {budget} exceeds what layout38 can parse")
        if window is not None:
            if isinstance(window, bool) or not isinstance(window, (bytes, bytearray)):
                raise _Refuse("input", "window must be bytes or None")
            if len(window) > budget:
                raise _Refuse("budget", f"a {len(window)} B window exceeds {budget} B")
        self._fetch = fetch
        self.budget = budget
        self.total = file_size
        self._window = bytes(window) if window is not None else None
        self._budget = budget
        self.reads: list[tuple[int, int]] = []
        self.supplied = 0
        self.blocks = 0
        self.bytes_read = 0
        self._union: list[tuple[int, int]] = []
        self._media: tuple[int, int] | None = None

    def wall_off(self, start: int, end: int) -> None:
        """From now on no range that overlaps ``[start, end)`` may be read."""
        if self._media is not None:
            raise _Refuse("chain", "a second mdat leaves no single payload area")
        self._media = (start, end)

    def read(self, pos: int, length: int, peek: bool = False) -> bytes:  # noqa: C901 - byte-source guards
        if isinstance(pos, bool) or isinstance(length, bool) \
                or not isinstance(pos, int) or not isinstance(length, int):
            raise _Refuse("input", "reads need integer offsets and lengths")
        if length < BOX_HEAD or length > self._budget:
            raise _Refuse("read", f"a {length} B read is outside the read bounds")
        if pos < 0 or pos + length > self.total:
            raise _Refuse("read", f"[{pos}, {pos + length}) escapes the file")
        if self._window is None:
            limit = MAX_PEEKS if peek else MAX_READS
            if len(self.reads) >= limit:
                raise _Refuse("read", f"more than {limit} header reads")
        if self._media is not None and pos < self._media[1] and pos + length > self._media[0]:
            raise _Refuse("media-read", f"[{pos}, {pos + length}) reaches the mdat payload")
        if self._window is not None and pos + length <= len(self._window):
            self.supplied += length
            return self._window[pos:pos + length]
        blob = self._fetch(pos, length)
        if isinstance(blob, (bytearray, memoryview)):
            blob = bytes(blob)
        if not isinstance(blob, bytes):
            raise _Refuse("fetch", f"a read returned {type(blob).__name__}")
        if len(blob) != length:
            raise _Refuse("fetch", f"a read at {pos} returned {len(blob)} of {length} B")
        self.reads.append((pos, length))
        self.blocks += (pos + length - 1) // mp4_layout.BLOCK - pos // mp4_layout.BLOCK + 1
        self._charge(pos, length)
        return blob

    def _charge(self, pos: int, length: int) -> None:
        """Charge the union of what was read, so an overlapping peek is never counted twice."""
        end = pos + length
        merged: list[tuple[int, int]] = []
        joined = False
        for start, stop in self._union:
            if stop < pos or start > end:
                merged.append((start, stop))
                continue
            joined = True
            pos, end = min(pos, start), max(end, stop)
        merged.append((pos, end))
        self._union = merged if joined else sorted(merged)
        self.bytes_read = sum(stop - start for start, stop in self._union)
        if self.bytes_read > self._budget:
            raise _Refuse("budget", f"header reads reached {self.bytes_read} B "
                                    f"of {self._budget} B")


# --------------------------------------------------------------------------- #
# the top level chain, followed forward from offset 0
def _peek(reader: _Reader, pos: int) -> _Top:
    """Type, header width and end of the box at ``pos``, from header bytes alone."""
    word = reader.read(pos, BOX_HEAD, peek=True)
    size = int.from_bytes(word[:4], "big")
    kind = word[4:8]
    head = BOX_HEAD
    if size == 1:
        size = int.from_bytes(reader.read(pos + BOX_HEAD, BOX_HEAD, peek=True), "big")
        head = BOX_HEAD64
    elif size == 0:
        size = reader.total - pos
    if size < head or pos + size > reader.total:
        raise _Refuse("chain", f"invalid {kind!r} size {size} at {pos}")
    return _Top(kind, pos, head, pos + size)


def _chain(reader: _Reader) -> list[_Top]:
    boxes: list[_Top] = []
    pos = 0
    while pos + BOX_HEAD <= reader.total:
        box = _peek(reader, pos)
        if box.kind == b"mdat":
            reader.wall_off(box.start + box.head, box.end)
        boxes.append(box)
        if len(boxes) > MAX_CHAIN:
            raise _Refuse("chain", f"more than {MAX_CHAIN} top level boxes")
        pos = box.end
    if pos != reader.total:
        raise _Refuse("chain", f"the chain stops at {pos} of {reader.total} B")
    return boxes


def _classify(boxes: Sequence[_Top]) -> tuple[str, _Top, _Top, tuple[_Top, ...]]:  # noqa: C901 - box-chain shapes
    """``("faststart" | "tail", mdat, moov, boxes between them)`` for one progressive file."""
    mdats = [box for box in boxes if box.kind == b"mdat"]
    moovs = [box for box in boxes if box.kind == b"moov"]
    if len(mdats) != 1:
        raise _Refuse("mdat-count", f"{len(mdats)} mdat boxes")
    if len(moovs) != 1:
        raise _Refuse("moov-count", f"{len(moovs)} moov boxes")
    mdat, moov = mdats[0], moovs[0]
    for box in boxes:
        if box.kind == b"mdat":
            continue
        if box.end <= mdat.start:
            allowed = _PRE_ALLOWED | {b"moov"}
        elif box.start >= mdat.end:
            allowed = _TAIL_ALLOWED | {b"moov"}
        else:
            allowed = frozenset()
        if box.kind not in allowed:
            raise _Refuse("unsupported-box", f"{box.kind!r} at {box.start}")
    if moov.end <= mdat.start:
        return "faststart", mdat, moov, ()
    if boxes[-1].start != moov.start:
        raise _Refuse("moov-not-last", f"the file ends with {boxes[-1].kind!r}")
    if moov.end - moov.start <= BOX_HEAD:
        raise _Refuse("moov-size", f"{moov.end - moov.start} B index")
    if not any(box.kind == b"ftyp" for box in boxes if box.end <= mdat.start):
        raise _Refuse("no-ftyp", "nothing identifies the file before the mdat")
    return "tail", mdat, moov, tuple(box for box in boxes if mdat.end <= box.start < moov.start)


# --------------------------------------------------------------------------- #
# the index that moves
def _children(data: bytes, start: int, end: int) -> list[_Top]:
    out: list[_Top] = []
    pos = start
    while pos + BOX_HEAD <= end:
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        head = BOX_HEAD
        if size == 1:
            if pos + BOX_HEAD64 > end:
                raise _Refuse("box", "truncated extended header")
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            head = BOX_HEAD64
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            raise _Refuse("box", f"invalid {kind!r} size {size} at {pos}")
        out.append(_Top(kind, pos, head, pos + size))
        if len(out) > MAX_BOXES:
            raise _Refuse("box", f"more than {MAX_BOXES} children at {pos}")
        pos += size
    if pos != end:
        raise _Refuse("box", "bytes left over inside a container")
    return out


def _one(boxes: Sequence[_Top], kind: bytes) -> _Top:
    found = [box for box in boxes if box.kind == kind]
    if len(found) != 1:
        raise _Refuse("box", f"expected one {kind.decode('ascii', 'replace')}, "
                             f"found {len(found)}")
    return found[0]


def _offset_tables(index: bytes, moov: _Top) -> list[tuple[int, int, int]]:
    """Every chunk offset table as (first entry, entry width, entries), in moov order."""
    traks = [box for box in _children(index, moov.head, len(index)) if box.kind == b"trak"]
    if len(traks) != 2:
        raise _Refuse("track-count", f"{len(traks)} trak boxes")
    out: list[tuple[int, int, int]] = []
    for trak in traks:
        mdia = _one(_children(index, trak.start + trak.head, trak.end), b"mdia")
        minf = _one(_children(index, mdia.start + mdia.head, mdia.end), b"minf")
        stbl = _one(_children(index, minf.start + minf.head, minf.end), b"stbl")
        tables = [box for box in _children(index, stbl.start + stbl.head, stbl.end)
                  if box.kind in (b"stco", b"co64")]
        if len(tables) != 1:
            raise _Refuse("offsets", f"{len(tables)} offset tables in one trak")
        box = tables[0]
        width = 4 if box.kind == b"stco" else 8
        count_at = box.start + box.head + 4
        first = count_at + 4
        entries = int.from_bytes(index[count_at:first], "big")
        if entries <= 0 or first + entries * width != box.end:
            raise _Refuse("offsets", f"{box.kind.decode()} declares {entries} entries "
                                     f"in {box.end - first} B")
        out.append((first, width, entries))
    return sorted(out)


def _shift_tables(index: bytearray, tables: Sequence[tuple[int, int, int]], delta: int,
                  payload: int, last: int) -> int:
    """Raise every chunk offset by the room the index needs at the front, or refuse."""
    moved = 0
    for first, width, entries in tables:
        ceiling = (1 << (width * 8)) - 1
        for k in range(entries):
            pos = first + width * k
            value = int.from_bytes(index[pos:pos + width], "big")
            if value < payload or value + BOX_HEAD > last:
                raise _Refuse("offset-range", f"chunk offset {value} is outside "
                                              f"[{payload}, {last})")
            raised = value + delta
            if raised > ceiling:
                raise _Refuse("offset-overflow",
                              f"{value} + {delta} does not fit a {width}-byte entry")
            index[pos:pos + width] = raised.to_bytes(width, "big")
            moved += 1
    return moved


def _normalize(headers: Headers) -> tuple[bytes, int]:
    """A layout38-shaped head for a tail file, plus the shift that relates the two views."""
    move = headers.move
    index = bytearray(headers.index)
    _shift_tables(index, headers.tables, move, headers.payload, headers.mdat.end)
    mdat = headers.mdat
    size = headers.file_size - (mdat.start + move)
    if size <= mdat.head:
        raise _Refuse("mdat-size", f"a virtual mdat of {size} B holds no payload")
    if mdat.head == BOX_HEAD:
        if size > 0xFFFFFFFF:
            raise _Refuse("mdat-size", f"{size} B needs a 64-bit mdat header")
        header = size.to_bytes(4, "big") + b"mdat"
    else:
        header = b"\x00\x00\x00\x01mdat" + size.to_bytes(8, "big")
    prefix = headers.pre + bytes(index) + header
    delta = len(prefix) - headers.payload
    if delta != move:
        raise _Refuse("internal", f"the head grew by {delta} B, not by {move} B")
    if len(prefix) > BUDGET:
        raise _Refuse("budget", f"the assembled head is {len(prefix)} B")
    return prefix, delta


# --------------------------------------------------------------------------- #
# from the parsed layout back to the offsets the source really has
def _relocate(layout: Layout, headers: Headers, delta: int) -> tuple[array.array,
                                                                    array.array,
                                                                    array.array]:
    """Lower every source offset by the shift and prove the source is covered exactly once."""
    virt, phys, run = array.array("Q"), array.array("Q"), array.array("Q")
    cursor = len(layout.header)
    limit = headers.file_size - headers.move
    for source, length in layout.iter_spans(len(layout.header), layout.file_size):
        start = source - delta
        if length <= 0 or start < headers.payload or start + length > limit:
            raise _Refuse("internal", f"a span at {source} + {length} escapes "
                                      f"[{headers.payload}, {limit})")
        virt.append(cursor)
        phys.append(start)
        run.append(length)
        cursor += length
    if cursor != layout.file_size:
        raise _Refuse("internal", "the virtual area is not tiled to the end of the file")
    if len(virt) <= ENTRY_LIMIT:
        place = headers.payload
        for start, length in sorted(zip(phys, run)):
            if start != place:
                raise _Refuse("internal", f"the source is covered with a gap or twice "
                                          f"at {start}, expected {place}")
            place = start + length
        if place != limit:
            raise _Refuse("internal", f"the source coverage ends at {place}, not {limit}")
    return virt, phys, run


def _reported(headers: Headers, base: dict, delta: int, prefix: bytes) -> dict:
    region = base.get("region")
    out = dict(base)
    out.update({"accept": True, "code": "ok", "contract": CONTRACT,
                "parser": mp4_layout.CONTRACT, "stored": "tail-moov",
                "header_len": len(prefix), "shift": delta,
                "index_bytes": headers.move, "offset_tables": len(headers.tables),
                "offset_entries": sum(entries for _, _, entries in headers.tables),
                "source_cover": [headers.payload, headers.file_size - headers.move],
                "top_chain": [box.kind.decode("ascii", "replace") for box in headers.chain],
                "reads": list(headers.reads), "bytes_read": headers.bytes_read,
                "bytes_supplied": headers.bytes_supplied, "blocks": headers.blocks,
                "pieces": 0})
    if isinstance(region, list) and len(region) == 2:
        out["header_region"] = list(region)
        out["region"] = [value - delta for value in region]
    return out


# --------------------------------------------------------------------------- #
# entry points
def _parsed(prefix: bytes, file_size: int, reason: bool) -> tuple[Layout | None, dict]:
    """One layout38 decision on a normalised head, with its reason when one was asked for."""
    info: dict = {}
    if reason:
        info = mp4_layout.diagnose(prefix, file_size)
        if not info.get("accept"):
            return None, info
    layout = mp4_layout.build_layout(prefix, file_size)
    if layout is None:
        return None, info or {"accept": False, "code": "refused",
                              "detail": "layout38 kept the original representation"}
    metrics = dict(layout.metrics)
    metrics["accept"] = True
    metrics["code"] = "ok"
    return layout, metrics


def _core(fetch: Fetch, file_size: int, window: bytes | None, budget: int,
          reason: bool) -> tuple[Layout | None, dict]:
    reader = _Reader(fetch, file_size, window, budget)
    chain = _chain(reader)
    shape, mdat, moov, tail = _classify(chain)
    if shape == "faststart":
        head = reader.read(0, mdat.start + mdat.head)
        layout, base = _parsed(head, file_size, reason)
        info = dict(base, stored="faststart", contract=CONTRACT, reads=list(reader.reads),
                    bytes_read=reader.bytes_read, bytes_supplied=reader.supplied,
                    blocks=reader.blocks)
        return layout, info
    headers = _tail_headers(reader, chain, mdat, moov, tail)
    prefix, delta = _normalize(headers)
    layout, base = _parsed(prefix, file_size, reason)
    if layout is None:
        return None, dict(base, stored="tail-moov", contract=CONTRACT, shift=delta,
                          index_bytes=headers.move, top_chain=[
                              box.kind.decode("ascii", "replace") for box in headers.chain],
                          reads=list(headers.reads), bytes_read=headers.bytes_read,
                          bytes_supplied=headers.bytes_supplied, blocks=headers.blocks)
    virt, phys, run = _relocate(layout, headers, delta)
    moved = Layout(header=layout.header, file_size=layout.file_size,
                   metrics=_reported(headers, layout.metrics, delta, prefix),
                   _virt=virt, _phys=phys, _run=run)
    moved.metrics["pieces"] = len(virt)
    return moved, moved.metrics


def _tail_headers(reader: _Reader, chain: Sequence[_Top], mdat: _Top, moov: _Top,
                  tail: tuple[_Top, ...]) -> Headers:
    if mdat.start > MAX_PRE:
        raise _Refuse("pre-too-large", f"{mdat.start} B of padding ahead of the mdat")
    if moov.end - moov.start > reader.budget:
        raise _Refuse("moov-too-large", f"{moov.end - moov.start} B index does not fit")
    pre = reader.read(0, mdat.start) if mdat.start else b""
    index = reader.read(moov.start, moov.end - moov.start)
    return Headers(file_size=reader.total, chain=tuple(chain), pre=pre, mdat=mdat, tail=tail,
                   moov=moov, index=index, tables=tuple(_offset_tables(index, moov)),
                   reads=tuple(reader.reads), bytes_read=reader.bytes_read,
                   bytes_supplied=reader.supplied, blocks=reader.blocks)


def read_headers(fetch: Fetch, file_size: int, *, window: bytes | None = None,
                 budget: int = BUDGET) -> Headers:
    """The technical header read of a progressive file, as an explicit and checkable contract.

    ``fetch(offset, length)`` must return exactly ``length`` bytes of the file or raise.  The
    read set is one 8- or 16-byte header word per top-level box, the whole region ahead of the
    ``mdat``, and the whole trailing ``moov``: never a byte of the payload, never a gap between
    boxes, never a scan backwards from the end of the file.  ``bytes_read`` is the union of what
    had to be fetched (a ``window`` the transport already holds is reported separately as
    ``bytes_supplied``), ``reads`` is the range list itself, and :meth:`_Reader.wall_off` makes
    any payload read an error rather than a policy.  Raises :class:`_Refuse` for anything that
    is not a plain progressive file with a trailing index.
    """
    reader = _Reader(fetch, file_size, window, budget)
    chain = _chain(reader)
    shape, mdat, moov, tail = _classify(chain)
    if shape != "tail":
        raise _Refuse("not-tail", "this file stores its moov ahead of the mdat already")
    return _tail_headers(reader, chain, mdat, moov, tail)


def build_layout(fetch: Fetch, file_size: int, *, window: bytes | None = None,
                 budget: int = BUDGET) -> Layout | None:
    """A virtual faststart layout for this file, or ``None`` to keep it exactly as stored.

    Files that already carry their index ahead of the payload are passed to layout38 with the
    head read it expects; tail-indexed files are normalised first.  Either way the returned
    object is a layout38 :class:`~resolver.mp4_layout.Layout`: ``header`` is the whole virtual
    head, ``file_size`` is unchanged and ``iter_spans`` yields real source offsets in virtual
    order.
    """
    try:
        layout, _info = _core(fetch, file_size, window, budget, False)
    except Exception:                        # contract: a refusal never breaks playback
        return None
    return layout


def diagnose(fetch: Fetch, file_size: int, *, window: bytes | None = None,
             budget: int = BUDGET) -> dict:
    """The same decision as :func:`build_layout`, with the reason and the read account."""
    try:
        _layout, info = _core(fetch, file_size, window, budget, True)
    except _Refuse as exc:
        return {"accept": False, "code": exc.code, "detail": exc.detail, "contract": CONTRACT}
    except Exception as exc:                 # defensive: a bug must not look like a crash
        return {"accept": False, "code": "internal", "contract": CONTRACT,
                "detail": f"{type(exc).__name__}: {exc}"}
    return dict(info)
