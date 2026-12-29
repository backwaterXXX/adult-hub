"""Bounded HTTP range serving and MP4 faststart support for fingerprinting."""

from __future__ import annotations

import http.server
import os
import re
import socket
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from sync.video_fingerprints import FingerprintBudget


TELEGRAM_BLOCK_BYTES = 64 * 1024

# FFmpeg asks for a range that runs to the end of the file and treats the end of
# a 206 response as the end of the stream: it reports "Stream ends prematurely"
# and never asks for the bytes behind it.  Answering to EOF is not the way out
# either: the daemon then streams far ahead of the client into the socket
# buffers, and every block of that is charged to the transfer budget, which is
# how a single film came to cost hundreds of MiB for 25 frames.  Each response is
# sized to the media around its start instead: a pHash seek lands on a keyframe
# and FFmpeg decodes forward from there, so a few seconds of average bitrate
# cover the frame that is sampled next, and the remaining bytes of the file clip
# the window near the end.  ``PHASH_RANGE_WINDOW_BYTES`` stays as an operator
# override that replaces the adaptive window with a fixed cap.
MIN_RANGE_WINDOW_BYTES = 1 * 1024 * 1024
MAX_RANGE_WINDOW_BYTES = 64 * 1024 * 1024
ADAPTIVE_COVER_SECONDS = 4.0
MIN_ADAPTIVE_WINDOW_BYTES = 2 * 1024 * 1024
MAX_ADAPTIVE_WINDOW_BYTES = 24 * 1024 * 1024
FALLBACK_WINDOW_BYTES = 8 * 1024 * 1024

# Bytes the daemon may queue on one connection ahead of FFmpeg.  Without these
# bounds the kernel buffers several MiB of a response in front of a client that
# has already decoded its frame, and the gateway pays for all of it.
SOCKET_SEND_BUFFER_BYTES = 64 * 1024
SOCKET_UNSENT_LOWAT_BYTES = 16 * 1024


class IncompleteMediaRead(RuntimeError):
    """Bytes the declared file size promised never arrived.

    The film's structure is *unknown*, not wrong, so this belongs to the transfer
    side: a retry reads the window that is still missing, and the queue must not
    record a verdict on the film.
    """


class MediaAllowanceExhausted(RuntimeError):
    """The film's own transfer allowance is too small to reach its MP4 structure.

    Nothing was lost on the wire: the reader stopped because it had spent what it
    was given.  Retrying with the same allowance re-reads the same window, so this
    is terminal for the attempt while still being no claim about the film itself.
    """


class MediaLayoutUnreadable(ValueError):
    """The top-level MP4 boxes never led to an ``mdat``.

    This says something about the container, not about the wire: the walk is a
    function of the bytes in the file, so a second attempt with the same allowance
    reads the same boxes and stops at the same place. A ``ValueError`` subclass keeps
    every caller that already treats a bad container as an invalid film.
    """


def structure_read_error(budget: Optional[FingerprintBudget], purpose: str,
                         promised: int, received: int) -> RuntimeError:
    """The error for a structure read that came back short, named by its real cause."""
    detail = f"Could not read the complete MP4 {purpose} ({received} of {promised} bytes)"
    if budget is not None and budget.bytes_read >= budget.budget:
        return MediaAllowanceExhausted(f"{detail} at the film's {budget.budget}-byte allowance")
    return IncompleteMediaRead(detail)


def adaptive_window(total_size: int, duration: Optional[float],
                    scale: float = 1.0) -> int:
    """Bytes one range response may carry before FFmpeg is satisfied at its start.

    ``duration`` is the film length the caller knows; without it the window
    falls back to a fixed allowance.  ``scale`` widens the window for a frame
    FFmpeg could not finish reading within it.
    """
    if total_size <= 0:
        raise ValueError("Invalid video size for a range window")
    if duration and duration > 0:
        cover = total_size / float(duration) * ADAPTIVE_COVER_SECONDS
    else:
        cover = float(FALLBACK_WINDOW_BYTES)
    window = max(MIN_ADAPTIVE_WINDOW_BYTES, min(MAX_ADAPTIVE_WINDOW_BYTES, cover))
    window = max(window, window * max(1.0, float(scale)))
    return int(min(window, float(total_size)))


def range_window_limit() -> Optional[int]:
    """Optional fixed cap for one range response; ``None`` (the default) means adaptive."""
    raw = os.environ.get("PHASH_RANGE_WINDOW_BYTES")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return max(MIN_RANGE_WINDOW_BYTES, min(MAX_RANGE_WINDOW_BYTES, value))


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        # Bound what the kernel queues in front of the client: bytes the client
        # never reads are still charged to the transfer gateway.
        for level, option, value in (
            (socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_SEND_BUFFER_BYTES),
            (socket.IPPROTO_TCP, getattr(socket, "TCP_NOTSENT_LOWAT", None),
             SOCKET_UNSENT_LOWAT_BYTES),
        ):
            if option is None:
                continue
            try:
                self.connection.setsockopt(level, option, value)
            except OSError:
                pass

    def log_message(self, _format, *_args):
        return

    @property
    def budget(self) -> FingerprintBudget:
        return self.server.fingerprint_budget  # type: ignore[attr-defined]

    def note_truncation(self, requested_end: int, served_end: int) -> None:
        """Count a response that ends before the request did.

        The fetcher reads the counter to decide whether a wider window can still
        save the frame FFmpeg stopped on, so a broken film is not read five times.
        """
        if served_end >= requested_end:
            return
        self.server.truncated_responses = (  # type: ignore[attr-defined]
            getattr(self.server, "truncated_responses", 0) + 1)

    def response_window(self, start: int, total_size: int) -> Optional[int]:
        """Bytes this one response may carry; ``None`` only for a widened retry."""
        explicit = range_window_limit()
        if explicit is not None:
            return explicit
        scale = getattr(self.server, "range_window_scale", 1.0)
        if scale is None:
            # A frame FFmpeg could not finish inside a wider window: let it read
            # as far as it wants rather than fail the film.
            return None
        window = adaptive_window(total_size, getattr(self.server, "video_duration", None), scale)
        if start == 0:
            # The first response also carries the MP4 header FFmpeg parses before
            # it seeks. A relocated moov is served from memory and never charged,
            # but it still has to arrive inside a single response.
            header = int(getattr(self.server.virtual_mp4, "header_bytes", 0) or 0)
            window = max(window, header + MIN_ADAPTIVE_WINDOW_BYTES)
        return window

    def do_HEAD(self):
        size = self.budget.load_size()
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_GET(self):
        header = self.headers.get("Range") or ""
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", header.strip())
        if not match:
            self.send_error(416)
            return
        start = int(match.group(1))
        requested_end = int(match.group(2)) if match.group(2) else (self.budget.total_size or start) - 1
        total_size = self.budget.total_size or self.budget.load_size()
        self.server.request_ranges.append((start, requested_end))  # type: ignore[attr-defined]
        if start < 0 or start >= total_size or requested_end < start:
            self.send_error(416)
            return
        requested_end = min(requested_end, total_size - 1)

        # FFmpeg commonly starts with an open-ended Range request and never asks
        # again for the bytes behind the end of the answer, so the response has
        # to cover everything it still needs for this frame - and no more, or the
        # daemon streams megabytes the client never reads.  Responses are
        # therefore sized to the media around `start`, and sent block by block so
        # a client that hangs up early stops the read.
        window = self.response_window(start, total_size)
        served_end = requested_end if window is None else min(requested_end, start + window - 1)
        self.note_truncation(requested_end, served_end)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{served_end}/{total_size}")
        self.send_header("Content-Length", str(served_end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        cursor = start
        try:
            while cursor <= served_end:
                chunk_end = min(served_end, cursor + TELEGRAM_BLOCK_BYTES - 1)
                actual_end, data = self.server.virtual_mp4.fetch(cursor, chunk_end)  # type: ignore[attr-defined]
                if not data:
                    budget = self.server.fingerprint_budget  # type: ignore[attr-defined]
                    if budget.bytes_read >= budget.budget:
                        self.server.transfer_error = "Video fingerprint byte budget exhausted"  # type: ignore[attr-defined]
                    break
                self.wfile.write(data)
                self.wfile.flush()
                cursor = actual_end + 1
                if actual_end < chunk_end:
                    budget = self.server.fingerprint_budget  # type: ignore[attr-defined]
                    if budget.bytes_read >= budget.budget:
                        self.server.transfer_error = "Video fingerprint byte budget exhausted"  # type: ignore[attr-defined]
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # FFmpeg has decoded the requested frame and closed its input.
            pass
        except Exception as exc:
            self.server.transfer_error = str(exc)  # type: ignore[attr-defined]



def _box_header(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset < 0 or offset + 8 > len(data):
        raise ValueError("Invalid MP4 atom header")
    size = int.from_bytes(data[offset:offset + 4], "big")
    kind = bytes(data[offset + 4:offset + 8])
    header_size = 8
    if size == 1:
        if offset + 16 > len(data):
            raise ValueError("Invalid extended MP4 atom header")
        size = int.from_bytes(data[offset + 8:offset + 16], "big")
        header_size = 16
    elif size == 0:
        size = len(data) - offset
    if size < header_size or offset + size > len(data):
        raise ValueError("Invalid MP4 atom size")
    return size, kind, header_size


def _window_at(budget: FingerprintBudget, offset: int, total_size: int,
               purpose: str = "probe") -> bytes:
    """One structure window, refused when it arrives short of the bytes the file promises."""
    limit = min(offset + 65535, total_size - 1)
    _end, buf = budget.fetch(offset, limit)
    promised = limit - offset + 1
    if len(buf) < promised:
        raise structure_read_error(budget, purpose, promised, len(buf))
    return buf


def _refetch_if_short(buf: bytes, buffer_offset: int, offset: int, need: int,
                      budget: Optional[FingerprintBudget], total_size: int) -> tuple[bytes, int, int]:
    """Refetch a window starting at offset when the buffered bytes are too short for `need` bytes."""
    rel = offset - buffer_offset
    if rel + need > len(buf) and budget is not None:
        buf = _window_at(budget, offset, total_size, "atom header")
        buffer_offset = offset
        rel = 0
    return buf, buffer_offset, rel


def _moov_front_size(buf: bytes, buffer_offset: int, offset: int, size: int,
                     budget: Optional[FingerprintBudget], total_size: int) -> int:
    if size == 1:
        buf, buffer_offset, rel = _refetch_if_short(buf, buffer_offset, offset, 16, budget, total_size)
        if rel + 16 <= len(buf):
            size = int.from_bytes(buf[rel + 8:rel + 16], "big")
    return size


def _top_level_layout(header: bytes, budget: Optional[FingerprintBudget] = None) -> tuple[int, Optional[tuple[int, int]]]:
    offset = 0
    buffer_offset = 0
    buf = header
    total_size = budget.total_size if (budget and budget.total_size is not None) else len(header)
    front_moov = None
    while offset + 8 <= total_size:
        rel = offset - buffer_offset
        if rel + 8 > len(buf):
            if budget is None:
                break
            buf = _window_at(budget, offset, total_size, "media data header")
            buffer_offset = offset
            rel = 0
        size = int.from_bytes(buf[rel:rel + 4], "big")
        kind = buf[rel + 4:rel + 8]
        if kind == b"moov":
            size = _moov_front_size(buf, buffer_offset, offset, size, budget, total_size)
            front_moov = (offset, size)
            # We only need to know whether moov precedes mdat. A front-loaded
            # moov can be passed through unchanged, even when the 64 KiB
            # probe ends in the middle of that (often much larger) atom.
            return offset, front_moov
        if kind == b"mdat":
            return offset, front_moov
        header_size = 8
        if size == 1:
            buf, buffer_offset, rel = _refetch_if_short(buf, buffer_offset, offset, 16, budget, total_size)
            if rel + 16 > len(buf):
                break
            size = int.from_bytes(buf[rel + 8:rel + 16], "big")
            header_size = 16
        elif size == 0:
            break
        if size < header_size or offset + size > total_size:
            break
        offset += size
    raise MediaLayoutUnreadable("Could not find MP4 media data header")


_RELOCATION_CONTAINER_BOXES = frozenset({b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"mvex"})


def _shift_chunk_offset_table(output: bytearray, payload: int, box_end: int, kind: bytes, shift: int) -> None:
    if payload + 8 > box_end:
        raise ValueError("Invalid MP4 chunk offset table")
    count = int.from_bytes(output[payload + 4:payload + 8], "big")
    width = 4 if kind == b"stco" else 8
    entries = payload + 8
    if entries + count * width > box_end:
        raise ValueError("Truncated MP4 chunk offset table")
    for index in range(count):
        position = entries + index * width
        value = int.from_bytes(output[position:position + width], "big") + shift
        if value >= 1 << (width * 8):
            raise ValueError("MP4 chunk offset overflow")
        output[position:position + width] = value.to_bytes(width, "big")


def _walk_relocated_boxes(output: bytearray, start: int, end: int, shift: int) -> None:
    offset = start
    while offset + 8 <= end:
        size, kind, header_size = _box_header(output, offset)
        box_end = offset + size
        if box_end > end:
            raise ValueError("Invalid nested MP4 atom")
        payload = offset + header_size
        if kind in _RELOCATION_CONTAINER_BOXES:
            _walk_relocated_boxes(output, payload, box_end, shift)
        elif kind in {b"stco", b"co64"}:
            _shift_chunk_offset_table(output, payload, box_end, kind, shift)
        offset = box_end


def _relocated_moov(data: bytes, shift: int) -> bytes:
    """Patch chunk offsets for a moov atom moved in front of mdat."""
    output = bytearray(data)

    size, kind, header_size = _box_header(data, 0)
    if kind != b"moov" or size != len(data):
        raise ValueError("Invalid MP4 moov atom")
    _walk_relocated_boxes(output, header_size, len(data), shift)
    return bytes(output)



class _FaststartMP4:
    """Expose a tail-moov MP4 as a virtual faststart file using sparse ranges."""

    def __init__(self, budget: FingerprintBudget):
        self.budget = budget
        self.total_size = budget.total_size
        assert self.total_size is not None
        header = _window_at(budget, 0, self.total_size, "file header")
        self.mdat_start, front_moov = _top_level_layout(header, budget)
        if front_moov:
            moov_start, moov_size = front_moov
            if (moov_size < 8 or moov_start + moov_size >= self.total_size):
                raise ValueError("Invalid front-loaded MP4 moov atom")
            self.passthrough = True
            self.moov = b""
            self.moov_size = 0
            # The front moov still has to reach FFmpeg inside one response.
            self.header_bytes = moov_size
            self.moov_virtual_start = self.mdat_start
            self.data_virtual_start = self.mdat_start
            return
        self.passthrough = False
        # Locate the moov atom from EOF inward; this is bounded by the remaining
        # Telegram byte budget and uses ranges, so media payload is not downloaded.
        scan_start = max(0, self.total_size - TELEGRAM_BLOCK_BYTES)
        moov_location = None
        min_start = max(0, self.total_size - (budget.budget - budget.bytes_read))
        while scan_start >= min_start:
            chunk = _window_at(budget, scan_start, self.total_size, "moov scan")
            pos = chunk.find(b"moov")
            while pos >= 4:
                atom_start = scan_start + pos - 4
                atom_size = int.from_bytes(chunk[pos - 4:pos], "big")
                if atom_size >= 8 and atom_start + atom_size <= self.total_size:
                    moov_location = (atom_start, atom_size)
                    break
                pos = chunk.find(b"moov", pos + 4)
            if moov_location or scan_start == 0:
                break
            scan_start = max(0, scan_start - TELEGRAM_BLOCK_BYTES + 7)
        if not moov_location:
            raise MediaAllowanceExhausted(
                "Could not locate MP4 moov atom within the byte budget")
        self.moov_start, self.moov_size = moov_location
        if self.moov_start < self.mdat_start:
            raise ValueError("MP4 already has a front-loaded moov atom")
        _end, raw_moov = budget.fetch(self.moov_start, self.moov_start + self.moov_size - 1)
        if len(raw_moov) != self.moov_size:
            raise structure_read_error(budget, "moov atom", self.moov_size, len(raw_moov))
        self.moov = _relocated_moov(raw_moov, self.moov_size)
        self.header_bytes = self.moov_size
        self.moov_virtual_start = self.mdat_start
        self.data_virtual_start = self.mdat_start + self.moov_size

    def fetch(self, start: int, requested_end: int) -> tuple[int, bytes]:
        if self.passthrough:
            return self.budget.fetch(start, requested_end)
        if start < 0 or start >= self.total_size:
            raise ValueError("Invalid virtual MP4 byte range")
        requested_end = min(requested_end, self.total_size - 1)
        output = bytearray()
        cursor = start
        while cursor <= requested_end:
            if cursor < self.mdat_start:
                boundary = self.mdat_start
                original_start = cursor
                segment = "source"
            elif cursor < self.data_virtual_start:
                boundary = self.data_virtual_start
                original_start = None
                segment = "moov"
            else:
                boundary = self.total_size
                original_start = cursor - self.moov_size
                segment = "source"
            part_end = min(requested_end, boundary - 1)
            if segment == "moov":
                offset = cursor - self.moov_virtual_start
                output.extend(self.moov[offset:offset + part_end - cursor + 1])
                cursor = part_end + 1
                continue
            original_end = original_start + (part_end - cursor)
            _actual_end, data = self.budget.fetch(original_start, original_end)
            output.extend(data)
            cursor += len(data)
            if not data:
                break
        return start + len(output) - 1, bytes(output)
