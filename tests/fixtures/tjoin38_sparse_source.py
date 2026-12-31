"""tjoin38: the reported 1080p file as a source that never exists as bytes.

The second irregular shape is 1.25 GiB with its index behind it, so a test that compares served bytes
against stored bytes cannot hold the file in RAM.  This fixture serves it *by rule* from the geometry a
``tests.test_mp4_layout_tail.Tail`` already computes: the head, the trailing index and any padding are
real MP4 bytes, and every payload byte is a function of its own physical offset.

That rule is what makes the proof independent of the modules under test.  A served payload byte at
virtual position ``v`` must equal ``(origin(v) + delta) & 0xFF``, and the chunk that starts at a chunk
boundary carries a 12-byte tag naming the track and the chunk index it came from.  So the tests can
recover, from the response body alone, where each byte was fetched from and which sample it belongs to,
without trusting ``resolver.mp4_layout`` or ``resolver.mp4_layout_tail`` to explain themselves.

Nothing here touches the network, a disk file, or a real media item.
"""
from __future__ import annotations

import bisect

#: One source block, matching the transport's own default so block alignment is the real one.
BLOCK = 512 * 1024
#: ``byte at physical offset o`` is ``PATTERN[o & 0xFF]``: origin recoverable, cheap to generate.
PATTERN = bytes(range(256))
#: Bytes overwritten at the start of every stored chunk, naming track and chunk index.
TAG_WIDTH = 11


def pattern(offset: int, length: int) -> bytes:
    """The bytes stored at a physical range: byte ``i`` identifies its own offset modulo 256."""
    tail = PATTERN[offset & 0xFF:]
    return (tail + PATTERN * (length // len(PATTERN) + 1))[:length]


def tag(kind: str, index: int) -> bytes:
    return f"<{kind}{index:08d}>".encode("ascii")


class SparseSource:
    """Ranged reads over a tail-shaped film, plus the accounting the cost tests need."""

    def __init__(self, fixture, *, block: int = BLOCK, tagged: bool = True):
        self.fx = fixture
        self.block = int(block)
        self.head_bytes = fixture.pre + fixture.mdat_header
        self.total = int(fixture.file_size)
        self.regions = self._regions(fixture)
        self.starts = sorted(set(fixture.offsets("v")) | set(fixture.offsets("a")))
        self.tags = ({off: tag(kind, index)
                     for kind in ("v", "a")
                     for index, off in enumerate(fixture.offsets(kind))} if tagged else {})
        self.requests: list[tuple[int, int]] = []
        self.gate = None
        self.gate_at: set[int] = set()
        self.fail_at: set[int] = set()

    @staticmethod
    def _regions(fixture) -> list[tuple[int, int, bytes]]:
        """The parts of the file that must be real MP4 bytes; everything else is payload."""
        out: list[tuple[int, int, bytes]] = [(0, fixture.head_len,
                                              fixture.pre + fixture.mdat_header)]
        out.append((fixture.moov_start, fixture.moov_start + len(fixture.moov), fixture.moov))
        if fixture.tail_free:
            out.append((fixture.mdat_end, fixture.moov_start, fixture.tail_free))
        extra = len(fixture.extra_tail)
        if extra:
            out.append((fixture.file_size - extra, fixture.file_size, fixture.extra_tail))
        return sorted(out)

    # ------------------------------------------------------------------ bytes

    def __call__(self, offset: int, length: int) -> bytes:
        """Synchronous read: the shape of the seam the tail38 adapter is written against."""
        offset, length = int(offset), int(length)
        if length <= 0 or offset < 0 or offset + length > self.total:
            raise AssertionError(f"read outside the file: {offset}+{length} of {self.total}")
        for start, stop in self.fail_at:
            if offset < stop and start < offset + length:
                raise TimeoutError("synthetic source failure")
        pos, left, out = offset, length, bytearray()
        while left:
            piece = self._piece(pos, left)
            out += piece
            pos += len(piece)
            left -= len(piece)
        return bytes(out)

    async def fetch(self, offset: int, length: int) -> bytes:
        """The provider seam: records the request, may be held, then serves the same bytes."""
        self.requests.append((int(offset), int(length)))
        if self.gate is not None and int(offset) in self.gate_at:
            await self.gate.wait()
        return self(offset, length)

    def _piece(self, pos: int, left: int) -> bytes:
        """Bytes from ``pos`` up to the next region or chunk boundary, so tags land correctly."""
        for start, stop, blob in self.regions:
            if start <= pos < stop:
                return blob[pos - start:pos - start + left]
        span = self._to_next_boundary(pos, left)
        return self._stamp(pattern(pos, span), pos)

    def _to_next_boundary(self, pos: int, left: int) -> int:
        stop = self.total
        for start, _stop, _blob in self.regions:
            if start > pos:
                stop = min(stop, start)
        index = bisect.bisect_right(self.starts, pos)
        if index < len(self.starts):
            stop = min(stop, self.starts[index])
        return max(1, min(left, stop - pos))

    def _stamp(self, piece: bytes, offset: int) -> bytes:
        """Overwrite the tag of every stored chunk that starts inside this payload range."""
        if not self.tags:
            return piece
        out = bytearray(piece)
        index = bisect.bisect_left(self.starts, offset)
        while index < len(self.starts) and self.starts[index] < offset + len(piece):
            mark = self.tags[self.starts[index]]
            at = self.starts[index] - offset
            if at + len(mark) <= len(out):
                out[at:at + len(mark)] = mark
            index += 1
        return bytes(out)

    # ------------------------------------------------------------------ accounting

    @property
    def bytes_read(self) -> int:
        return sum(length for _off, length in self.requests)

    @property
    def trips(self) -> int:
        return len(self.requests)

    def offsets_in(self, start: int, stop: int, *, since: int = 0) -> list[int]:
        return [off for off, length in self.requests[since:]
                if not (off + length <= start or off >= stop)]

    def payload_trips(self, *, since: int = 0) -> list[tuple[int, int]]:
        """Requests that reached inside the ``mdat`` payload, the head block excluded."""
        lo, hi = self.fx.payload, self.fx.mdat_end
        return [(off, length) for off, length in self.requests[since:]
                if off >= lo and off + length <= hi and off > self.fx.head_len]

    def blocks_touched(self, *, since: int = 0) -> int:
        spans = sorted([(off // self.block, (off + length + self.block - 1) // self.block)
                        for off, length in self.requests[since:]])
        out = 0
        for start, stop in spans:
            out += stop - start
        return out

    def mark(self) -> int:
        return len(self.requests)
