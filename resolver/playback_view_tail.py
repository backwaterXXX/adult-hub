"""tjoin38: the tail38 header adapter as an active caller on the serve38 Range path.

serve38 judges a file from its head bytes, which is exactly right for a faststart file and exactly
wrong for the second reported shape: ``ftyp free? mdat free? moov`` stores its index *behind* more
than a gigabyte of payload, so no head read can settle it and the head scan stops at ``head-shape``.
tail38 already knows how to reach that index — one header word per top-level box, the region ahead of
the ``mdat`` and the trailing ``moov``, inside a single budget, with the payload walled off — but a
parser nobody calls decides nothing.  This module is the caller, and the only place the two meet is
:func:`tail_layout`, which the selector reaches for when its own scan cannot decide.

Nothing here parses MP4.  The classification of a file, the offset tables, the scattering floors and
every refusal stay in :mod:`resolver.mp4_layout_tail` and :mod:`resolver.mp4_layout`; this module only

* decides whether the head bytes are worth a tail read at all (:func:`shape`, read-free, so a file
  that does not announce ``mdat`` ahead of ``moov`` costs no provider request),
* gives the adapter a transport: :class:`_Pump` runs its synchronous, data-dependent reads as
  ordinary ``manager.stream`` calls on the stored key, in the request's own context, so the decision
  rides the same blocks, dedup, pins and metering as the viewer's reads and stays inside one budget,
* proves what comes back against the head it read (:func:`_verify`) before the selector tiles it.

The second representation is selected under the same conditions as the first one and no others:
``MP4_VIEW_ENABLED`` on, role ``playback``, a verified session id, a verified source identity, and a
request that starts at offset 0 with a window large enough to need an index.  Flag off, or any of those
missing, and this module is never reached.  A refusal — ordinary interleaved file, index over budget,
a source fault, a cancelled read — is the stored file, exactly as 0.8.37 serves it.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import threading
from typing import Any, Awaitable, Callable, Optional

_LOGGER = logging.getLogger(__name__)

#: Returned as the reason when the head bytes do not describe a tail-indexed file at all: the
#: selector keeps its own ``head-shape`` verdict instead of inventing one here.
NO_OPINION = ""
#: Tail decisions in flight per process.  Each one holds a worker thread, a pump task and at most one
#: budget of header bytes; beyond the second a file simply keeps its stored representation.
MAX_DECISIONS = 2
#: Ceiling on one bridged read, whatever the manager's own retry policy allows: a decision that cannot
#: get an index block this quickly is not worth delaying the viewer for.
READ_CEILING_SECONDS = 60.0
#: Top-level boxes walked in the read-free gate.  The adapter enforces its own, tighter, chain bound.
_TOP_LIMIT = 16
_BOX_HEAD = 8
_BOX_HEAD64 = 16
_PRE_BOXES = frozenset({b"ftyp", b"free", b"skip", b"wide", b"pdin", b"asco"})
#: A head carrying any of these is not a plain progressive file; the tail read would be a guess.
_REJECT_BOXES = frozenset({b"moof", b"uuid", b"meta", b"styp", b"sidx", b"traf", b"frma"})

_state: dict[str, Any] = {"tried": False, "module": None}
_slots = threading.BoundedSemaphore(MAX_DECISIONS)


class _Aborted(Exception):
    """This read is not happening; the file keeps its stored representation."""


def adapter() -> Any:
    """:mod:`resolver.mp4_layout_tail`, or None: no adapter means no second variant, no failure."""
    if not _state["tried"]:
        _state["tried"] = True
        try:
            from resolver import mp4_layout_tail
        except Exception:
            _LOGGER.info("mp4_layout_tail unavailable; tail-indexed files keep their stored order")
            _state["module"] = None
        else:
            _state["module"] = (mp4_layout_tail
                                if callable(getattr(mp4_layout_tail, "build_layout", None))
                                else None)
    return _state["module"]


def reset_state() -> None:
    """Test seam for the cached adapter import. Production never calls it."""
    _state["tried"] = False
    _state["module"] = None


# --------------------------------------------------------------------------- the read-free gate


def shape(head: bytes, total: int, budget: int) -> tuple[str, int]:
    """``("tail", payload_start)`` when the head announces an index behind the payload, else no.

    Only headers inside bytes the head scan already holds are looked at, and every length is bounded
    before it is used, so this costs the source nothing: a faststart, fragmented, or unclassifiable
    head is refused here rather than at the far end of a read.
    """
    pos = 0
    saw_ftyp = False
    for _ in range(_TOP_LIMIT):
        if pos + _BOX_HEAD > len(head):
            return ("no", 0)
        size = int.from_bytes(head[pos:pos + 4], "big")
        kind = head[pos + 4:pos + _BOX_HEAD]
        if kind in _REJECT_BOXES or size == 0:
            return ("no", 0)
        width = _BOX_HEAD
        if size == 1:
            if pos + _BOX_HEAD64 > len(head):
                return ("no", 0)
            size = int.from_bytes(head[pos + 8:pos + _BOX_HEAD64], "big")
            width = _BOX_HEAD64
        if size < width or pos + size > int(total):
            return ("no", 0)
        if kind == b"moov":
            # The index is already ahead of the payload: that is the first variant's decision to make.
            return ("no", 0)
        if kind == b"mdat":
            return _mdat_shape(pos + width, pos + size, int(total), int(budget), saw_ftyp,
                               len(head))
        if kind not in _PRE_BOXES:
            return ("no", 0)
        saw_ftyp = saw_ftyp or kind == b"ftyp"
        pos += size
    return ("no", 0)


def _mdat_shape(payload: int, mdat_end: int, total: int, budget: int, saw_ftyp: bool,
                held: int) -> tuple[str, int]:
    if not saw_ftyp or payload <= 0 or payload >= min(total, budget):
        return ("no", 0)
    if mdat_end <= held:
        # Whatever follows the payload is already in the bytes the head scan holds, so that scan could
        # have judged this file itself.  Asking the far end of the film for an index the head can see
        # would be a read bought for nothing.
        return ("no", 0)
    if mdat_end >= total:
        # No room behind the payload for a trailing index, so there is nothing to move forward.
        return ("no", 0)
    return ("tail", payload)


# --------------------------------------------------------------------------- the bridged transport


def _read_timeout(manager: Any) -> float:
    """How long one bridged read may take, read off the manager that performs it."""
    base = getattr(manager, "download_timeout_seconds", 0.0)
    try:
        base = float(base)
    except (TypeError, ValueError):
        base = 0.0
    if base <= 0:
        base = 30.0
    retries = _natural(getattr(manager, "timeout_retries", 0)) + _natural(
        getattr(manager, "error_retries", 0))
    return min(READ_CEILING_SECONDS, base * (1 + retries))


def _natural(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


class _Pump:
    """The adapter's synchronous reads, executed as ordinary block streams on the request's loop.

    The adapter is a pure function of ``fetch(offset, length)`` and every read depends on the box
    header before it, so it runs in a worker thread that posts each read to :meth:`run` — an asyncio
    task created inside the request coroutine, which keeps the request's contextvars, uses the stored
    cache key, and charges the touched blocks against the one head budget.
    """

    def __init__(self, *, manager: Any, file_key: str, total: int,
                 fetch: Callable[[int, int], Awaitable[bytes]],
                 stream_kwargs: Optional[dict], budget: int) -> None:
        self._manager = manager
        self._key = file_key
        self._total = int(total)
        self._fetch = fetch
        self._kwargs = dict(stream_kwargs or {})
        self._budget = int(budget)
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue = asyncio.Queue()
        self._dead = threading.Event()
        self._lock = threading.Lock()
        self._union: list[list[int]] = []
        self.reason = ""
        self.reads: list[tuple[int, int]] = []
        self.bytes = 0
        self.block_bytes = 0

    # -- worker thread -------------------------------------------------------- #
    def read(self, offset: int, length: int) -> bytes:
        """Exactly ``length`` bytes at ``offset``, or an exception the adapter turns into a refusal."""
        if self._dead.is_set():
            raise self._failure("tail-aborted")
        off, size = int(offset), int(length)
        self._charge(off, size)
        future: "concurrent.futures.Future[bytes]" = concurrent.futures.Future()
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, (off, size, future))
        except RuntimeError:
            raise self._failure("tail-loop-closed") from None
        try:
            data = future.result(timeout=_read_timeout(self._manager))
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError):
            future.cancel()
            raise self._failure("tail-timeout") from None
        except _Aborted as exc:
            raise self._failure(str(exc) or "tail-aborted") from None
        except Exception:
            raise self._failure("tail-read") from None
        with self._lock:
            self.reads.append((off, size))
            self.bytes += size
        return data

    def _charge(self, offset: int, length: int) -> None:
        """Hold the manager blocks this read will touch to the same budget the head scan had."""
        block = max(1, int(getattr(self._manager, "block_size", 0) or 1))
        first = offset // block * block
        last = min(self._total, ((offset + length - 1) // block + 1) * block)
        with self._lock:
            spans = sorted(self._union + [[first, last]])
            union: list[list[int]] = []
            for start, stop in spans:
                if union and start <= union[-1][1]:
                    union[-1][1] = max(union[-1][1], stop)
                else:
                    union.append([start, stop])
            moved = sum(stop - start for start, stop in union)
            if moved > self._budget:
                raise self._failure("tail-budget")
            self._union = union
            self.block_bytes = moved

    def _failure(self, reason: str) -> _Aborted:
        if not self.reason:
            self.reason = reason
        return _Aborted(reason)

    def abort(self) -> None:
        """Stop serving reads: the thread's next wait ends and the file stays stored."""
        self._dead.set()
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)

    # -- event loop ----------------------------------------------------------- #
    async def run(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            offset, length, future = item
            if future.done():
                continue
            if self._dead.is_set():
                future.set_exception(_Aborted("tail-aborted"))
                continue
            try:
                future.set_result(await self._read(offset, length))
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception as exc:  # a source fault is a refusal, never a broken response
                future.set_exception(exc)

    async def _read(self, offset: int, length: int) -> bytes:
        out = bytearray()
        stream = self._manager.stream(self._key, offset, length, self._total, self._fetch,
                                      **self._kwargs)
        try:
            async for chunk in stream:
                out.extend(chunk)
                if len(out) > length:
                    raise _Aborted("tail stream overshot the requested window")
                if self._dead.is_set():
                    raise _Aborted("tail-aborted")
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    _LOGGER.debug("Ignored an exception closing a header stream", exc_info=True)
        if len(out) != length:
            raise _Aborted(f"window at {offset} yielded {len(out)} of {length} B")
        return bytes(out)


# --------------------------------------------------------------------------- the decision


async def tail_layout(*, head: bytes, total: int, budget: int,
                      fetch: Callable[[int, int], Awaitable[bytes]], manager: Any,
                      file_key: str, stream_kwargs: Optional[dict],
                      ref: str) -> tuple[Any, int, str]:
    """``(layout, source_start, reason)`` for a file whose index sits behind its payload.

    ``source_start`` is where the source ranges of the returned view begin: the physical first media
    byte, which is ``len(layout.header) - len(moov)`` because the moved index made room for itself.
    ``reason`` is :data:`NO_OPINION` when the head is not a tail file at all, so the selector keeps its
    own verdict instead of a bogus one; every other reason names what was tried and declined.
    """
    module = adapter()
    if module is None:
        return None, 0, NO_OPINION
    verdict, payload = shape(head, total, budget)
    if verdict != "tail":
        return None, 0, NO_OPINION
    if not _slots.acquire(blocking=False):
        _LOGGER.info("tail38 decision skipped for %s: %d decisions already in flight",
                     ref, MAX_DECISIONS)
        return None, 0, "tail-busy"
    pump = _Pump(manager=manager, file_key=file_key, total=total, fetch=fetch,
                 stream_kwargs=stream_kwargs, budget=budget)
    task = asyncio.create_task(pump.run())
    try:
        layout = await asyncio.to_thread(module.build_layout, pump.read, total,
                                         window=head, budget=budget)
    except asyncio.CancelledError:
        pump.abort()
        raise
    except Exception as exc:  # pragma: no cover - build_layout refuses rather than raising
        _LOGGER.info("tail38 layout failed for %s: %s", ref, type(exc).__name__)
        return None, 0, "tail-error"
    finally:
        pump.abort()
        if not task.done():
            task.cancel()
        task.add_done_callback(_reap)
        _slots.release()
    if layout is None:
        return None, 0, pump.reason or "tail-refused"
    anchor, reason = _verify(layout, module=module, total=total, budget=budget, payload=payload,
                             pump=pump, ref=ref)
    if anchor <= 0:
        return None, 0, reason
    return layout, anchor, ""


def _reap(task: "asyncio.Task") -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:  # pragma: no cover - the pump swallows what it can report
        _LOGGER.debug("tail38 pump ended with %s", type(error).__name__)


def _verify(layout: Any, *, module: Any, total: int, budget: int, payload: int, pump: _Pump,
            ref: str) -> tuple[int, str]:
    """Prove the returned view against the head bytes, before a single payload byte is planned.

    The adapter reports the index length, the shift it applied and the source window it expects.
    Those are cross-checked against the head this module actually holds and against the file length,
    so a view whose head moved, grew past the budget, or claims a window the head does not describe is
    refused rather than served.
    """
    header = getattr(layout, "header", None)
    metrics = getattr(layout, "metrics", None)
    if not isinstance(header, (bytes, memoryview)) or not isinstance(metrics, dict):
        return 0, "tail-unverified"
    head_len = len(header)
    move = metrics.get("index_bytes")
    if metrics.get("accept") is not True or metrics.get("stored") != "tail-moov":
        return 0, "tail-unverified"
    if metrics.get("contract") != getattr(module, "CONTRACT", None):
        return 0, "tail-unverified"
    if not _positive(move) or not _positive(head_len) or metrics.get("shift") != move:
        return 0, "tail-unverified"
    if metrics.get("header_len") != head_len or head_len != payload + int(move):
        # The virtual head is the region ahead of the payload plus exactly the room the moved index
        # needed.  Anything else would shift every sample offset the viewer has been promised.
        _LOGGER.info("tail38 head length %d is not %d + %d for %s", head_len, payload, move, ref)
        return 0, "tail-head-drift"
    if head_len > budget or head_len >= total:
        return 0, "tail-head-drift"
    cover = metrics.get("source_cover")
    if not isinstance(cover, (list, tuple)) or len(cover) != 2 \
            or not all(_positive(int(edge)) or edge == 0 for edge in cover):
        return 0, "tail-unverified"
    if int(cover[0]) != payload or int(cover[1]) != total - int(move):
        return 0, "tail-unverified"
    metrics["view_reads"] = len(pump.reads)
    metrics["view_read_bytes"] = pump.bytes
    metrics["view_block_bytes"] = pump.block_bytes
    return payload, ""


def _positive(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
