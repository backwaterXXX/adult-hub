"""serve38 test double of the layout38 contract.  NOT production code, never imported by the resolver.

``resolver/mp4_layout.py`` belongs to the layout38 task and does not exist in this checkout yet, so
the transport side of serve38 is exercised against this file.  It implements the published contract
exactly:

    build_layout(prefix: bytes, file_size: int) -> Layout | None

    Layout.header                 bytes -- the whole virtual prefix before the mdat payload, its
                                  length identical to the original prefix
    Layout.iter_spans(start, end) iterator of ``(physical offset, byte count)`` in VIRTUAL order, for
                                  any slice of the mdat payload area ``[start, end)``, absolute bytes

and nothing else: no downloads, no cache, no knowledge of HTTP.

:func:`build_file` makes the miniature file: a ``ftyp``/``moov``/``mdat`` head whose per-track chunk
tables are 4-byte arrays, and a payload holding a video run, an unrelated middle run and an audio run.
Presentation order interleaves video and audio, so each video chunk sits a whole run away from the
audio chunk that plays with it — the same distant-jump problem as the measured 163 MiB gap, at a size
a unit test can hold in RAM.  Tests assert on :func:`virtual_names` to show nothing was read from the
middle run, which is what "do not jump the gap" means here.
"""
from __future__ import annotations

from typing import Iterator, Optional

#: Every chunk in the miniature file is this many bytes; every table entry is 4 bytes.
CHUNK = 4096
_FTYP_BRAND = b"isom" + bytes(4) + b"isomiso2"
_HEAD_BOXES = (b"ftyp", b"moov", b"mdat")
#: Track order in the head, and the order the runs are laid out in the payload.
TRACKS = ("video", "audio", "middle")


# --------------------------------------------------------------------------- the fixture file


def _box(kind: bytes, payload: bytes) -> bytes:
    return _box_header(kind, len(payload)) + payload


def _box_header(kind: bytes, payload_len: int) -> bytes:
    return (payload_len + 8).to_bytes(4, "big") + kind


def _trak(offsets: list[int]) -> bytes:
    table = b"".join(off.to_bytes(4, "big") for off in offsets)
    return _box(b"trak", _box(b"stco", table) + _box(b"stsz", CHUNK.to_bytes(4, "big")))


def _moov(tables: list[list[int]]) -> bytes:
    return _box(b"moov", b"".join(_trak(table) for table in tables))


def build_file(video: int = 16, middle: int = 100, audio: int = 16, pad: int = 0) -> dict:
    """A synthetic faststart file whose payload is deliberately not in presentation order.

    ``{bytes, head_len, payload_start, runs}`` — ``head_len`` is where the mdat payload starts, which
    is the invariant the transport checks, and ``runs`` maps a run name to its physical extent.
    ``pad`` puts an ``free`` box of that size in front of ``moov``, which is how a real head large
    enough to need more than one source block looks.
    """
    counts = {"video": video, "audio": audio, "middle": middle}
    tables: dict[str, list[int]] = {}
    runs: dict[str, tuple[int, int]] = {}
    filler = _box(b"free", bytes(pad)) if pad else b""
    head_probe = _box(b"ftyp", _FTYP_BRAND) + filler + _moov(
        [[0] * counts[name] for name in TRACKS])
    payload_start = len(head_probe) + 8
    cursor = payload_start
    body = bytearray()
    for name in ("video", "middle", "audio"):
        runs[name] = (cursor, counts[name] * CHUNK)
        tables[name] = [cursor + slot * CHUNK for slot in range(counts[name])]
        body += b"".join(_filler(name, slot) for slot in range(counts[name]))
        cursor += counts[name] * CHUNK
    head = (_box(b"ftyp", _FTYP_BRAND) + filler
            + _moov([tables[name] for name in TRACKS])
            + _box_header(b"mdat", cursor - payload_start))
    assert len(head) == payload_start
    return {"bytes": bytes(head) + bytes(body), "head_len": payload_start,
            "payload_start": payload_start, "runs": runs}


def _filler(name: str, index: int) -> bytes:
    """Distinguishable non-zero bytes, so a wrongly ordered read cannot pass silently."""
    tag = {"video": 11, "middle": 37, "audio": 53}[name]
    return bytes((tag + index * 7 + i * 3) % 256 for i in range(CHUNK))


def run_of(runs: dict[str, tuple[int, int]], offset: int) -> str:
    """Which physical run a byte address falls in (``head`` for anything before the payload)."""
    for name, (start, size) in runs.items():
        if start <= offset < start + size:
            return name
    return "head"


def virtual_names(layout: "Layout", runs: dict[str, tuple[int, int]]) -> list[str]:
    """The run each virtual chunk was taken from, in the order the view serves them."""
    return [run_of(runs, off) for off, _length in layout.chunks]


def virtual_bytes(data: bytes, layout: "Layout") -> bytes:
    """The exact byte string the transformed representation must serve: header, then span by span."""
    out = bytearray(layout.header)
    for p_off, length in layout.chunks:
        out += data[p_off:p_off + length]
    return bytes(out)


# --------------------------------------------------------------------------- the contract double


class Layout:
    """The contract's return value: a virtual prefix and the chunk list behind it."""

    __slots__ = ("header", "chunks")

    def __init__(self, header: bytes, chunks: list[tuple[int, int]]) -> None:
        self.header = header
        self.chunks = chunks  # [(physical offset, length)] in virtual order

    def iter_spans(self, start: int, end: int) -> Iterator[tuple[int, int]]:
        cursor = len(self.header)
        for p_off, length in self.chunks:
            stop = cursor + length
            if cursor >= end:
                return
            if stop > start:
                begin = max(cursor, start)
                yield p_off + (begin - cursor), min(stop, end) - begin
            cursor = stop


def build_layout(prefix: bytes, file_size: int) -> Optional[Layout]:
    """Reorder the miniature file, or ``None`` when this head is not one the view may serve."""
    parsed = _parse_head(prefix, file_size)
    if parsed is None:
        return None
    chunks, tables, payload_start = parsed
    header = _rewrite(prefix, chunks, tables, payload_start)
    if header is None or len(header) != len(prefix):
        return None
    return Layout(header, chunks)


def _top_level(prefix: bytes) -> Iterator[tuple[bytes, int, int]]:
    """``(kind, body_start, body_end)`` for the head's top-level boxes.

    The last one may be an mdat whose payload is not in the prefix, so its declared end is reported
    as the end of what we hold rather than treated as a broken box.
    """
    pos = 0
    while pos + 8 <= len(prefix):
        size = int.from_bytes(prefix[pos:pos + 4], "big")
        kind = prefix[pos + 4:pos + 8]
        if size < 8:
            return
        yield kind, pos + 8, min(pos + size, len(prefix))
        if pos + size > len(prefix):
            return
        pos += size


def _boxes(buf: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """``(kind, body_start, body_end)`` for sibling boxes in ``buf[start:end]``."""
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(buf[pos:pos + 4], "big")
        kind = buf[pos + 4:pos + 8]
        if size < 8 or pos + size > end:
            return
        yield kind, pos + 8, pos + size
        pos += size


def _parse_head(prefix: bytes, file_size: int):
    """``(virtual chunk list, per-track tables, payload start)``, or None for a head we refuse."""
    tables: list[list[int]] = []
    chunk = None
    payload_start = None
    for kind, body, end in _top_level(prefix):
        if kind == b"moov":
            if payload_start is not None:
                return None  # the payload had started before the table we need
            parsed = _tracks(prefix, body, end)
            if parsed is None:
                return None
            tables, chunk = parsed
        elif kind == b"mdat":
            if payload_start is not None or not tables:
                return None  # mdat first is a non-faststart file: no head to rewrite
            payload_start = body
        elif kind not in (b"ftyp", b"free", b"skip", b"pnot"):
            return None
    if payload_start is None or chunk is None or len(tables) < 2:
        return None
    chunks = _presentation_order(tables, chunk, payload_start, file_size)
    if chunks is None:
        return None
    return chunks, tables, payload_start


def _tracks(prefix: bytes, body: int, end: int):
    tables: list[list[int]] = []
    chunk = None
    for kind, trak, trak_end in _boxes(prefix, body, end):
        if kind != b"trak":
            return None
        offsets = None
        size = None
        for inner, inner_body, _inner_end in _boxes(prefix, trak, trak_end):
            if inner == b"stco":
                offsets = [int.from_bytes(prefix[i:i + 4], "big")
                           for i in range(inner_body, _inner_end, 4)]
            elif inner == b"stsz":
                size = int.from_bytes(prefix[inner_body:inner_body + 4], "big")
        if not offsets or size is None:
            return None
        tables.append(offsets)
        chunk = size
    return (tables, chunk) if tables and chunk else None


def _presentation_order(tables: list[list[int]], chunk: int, payload_start: int, file_size: int):
    """Video and audio chunk by chunk, then any track that plays after them."""
    pairs = len(tables[0])
    if not pairs or len(tables[1]) != pairs:
        return None
    chunks: list[tuple[int, int]] = []
    for index in range(pairs):
        chunks.append((tables[0][index], chunk))
        chunks.append((tables[1][index], chunk))
    for table in tables[2:]:
        chunks.extend((off, chunk) for off in table)
    if payload_start + sum(length for _off, length in chunks) != file_size:
        return None
    if any(off + length > file_size or off < payload_start for off, length in chunks):
        return None
    return chunks


def _rewrite(prefix: bytes, chunks: list[tuple[int, int]], tables: list[list[int]],
             payload_start: int) -> Optional[bytes]:
    """Point every table entry at where its chunk lands in the virtual file, changing no lengths."""
    virtual_at = {}
    cursor = payload_start
    for p_off, length in chunks:
        if p_off in virtual_at:
            return None
        virtual_at[p_off] = cursor
        cursor += length
    out = bytearray(prefix)
    placed = 0
    for kind, body, end in _top_level(prefix):
        if kind != b"moov":
            continue
        for _kind, trak, trak_end in _boxes(prefix, body, end):
            for inner, inner_body, inner_end in _boxes(prefix, trak, trak_end):
                if inner != b"stco":
                    continue
                placed += _rewrite_table(out, inner_body, inner_end, virtual_at)
    if placed != sum(len(table) for table in tables):
        return None
    return bytes(out)


def _rewrite_table(out: bytearray, body: int, end: int, virtual_at: dict[int, int]) -> int:
    written = 0
    for pos in range(body, end, 4):
        physical = int.from_bytes(out[pos:pos + 4], "big")
        if physical not in virtual_at:
            return written
        out[pos:pos + 4] = virtual_at[physical].to_bytes(4, "big")
        written += 1
    return written
