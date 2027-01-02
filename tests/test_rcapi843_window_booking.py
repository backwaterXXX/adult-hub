"""rcapi843: a qualified read that handed over no byte may not be tallied as a view delivered.

``transport_choice`` books a read on the ``qualifies`` side of the tally and :func:`select_view` books
the ways a qualified read can leave the *decision* with nothing -- a refused binding, a reader that
went away while the layout was being proved.  Both of those are the moment the answer is still being
built.  After it, ``select_view`` returns an async generator and books nothing further: the bytes are
produced later, by the caller, and :func:`_virtual_window` could end without ever emitting a piece.
The route hands that generator straight to the response (``resolver/providers/telegram.py`` iterates
it with no fallback of its own), so a window that died before its first byte served neither the view
nor the stored file, while the tally still held a ``qualifies`` with nothing against it.  The canary
derives ``viewed = qualifies - stayed - unserved``, so every such read was counted as a view the
viewer watched -- and the SAFETY clause, whose whole purpose is to notice a file the model does not
yet understand, never saw the fault.

Two bookings close that gap, and the reason they are two is the reason the numbers land where they
belong:

* ``cancelled`` -- the reader is gone.  An existing name for exactly this, in ``UNSERVED_REASONS``.
* ``window-exception`` -- the window itself faulted: a source error, or spans that came back short
  or out of order (:exc:`LayoutRejected`).  Deliberately *not* ``select-exception`` or
  ``layout-invalid``: those names mean "the mechanism faulted and the stored file answered", and
  nothing here answers.  A new name was the only honest option, and the mirror test
  (``tests/test_p0view60_canary.py``) holds the producer's two lists and the aggregator's buckets
  together, so the addition is checked on both sides rather than assumed.

The first piece handed over clears the debt: a viewer that received view bytes and then lost them
mid-window did see a view, and booking that as unserved would move the error to the wrong side.  Two
exits are *not* covered, because they do not exist: :exc:`GeneratorExit` cannot arrive with the debt
unpaid (closing a generator whose first pull is in flight raises ``RuntimeError`` before the body is
reached, and closing one that never ran does not reach the body at all), and a window nobody ever
pulled cannot book anything from inside itself -- every caller in this tree iterates what it returns.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "")

try:  # repository layout: the shipped modules, inside their packages
    from resolver import playback_view
    from resolver.transfer_metrics import format_period_log_line, get_transfer_metrics
    from tools import mp4_view_canary as canary
except ImportError:  # testguard stages the reviewed files flat into /src, with no project package
    import mp4_view_canary as canary  # type: ignore[no-redef]
    import playback_view  # type: ignore[no-redef]
    from transfer_metrics import format_period_log_line, get_transfer_metrics  # type: ignore[no-redef]

HEAD_LEN = 64 * 1024
PIECE = 64 * 1024           # one span of the layout, as layout38 emits contiguous runs
BLOCK = 256 * 1024          # one virtual block: what a stream manager asks the assembler for
SHIFT = 1024 * 1024         # the view's payload sits a megabyte into the stored file
TOTAL = 4 * 1024 * 1024
QUALIFIED = HEAD_LEN + 2 * BLOCK   # > SMALL_PROBE_BYTES, so the read is tallied as a qualifier


class _Rotated:
    """A proved layout, and no more of one than :func:`_spans` reads: spans in presentation order.

    The window's virtual payload bytes come from a region shifted past the header, which keeps every
    physical extent inside EOF (``_span_item`` refuses a span that runs past the file) while still
    being a reordering the assembler has to join back into runs.
    """

    def __init__(self) -> None:
        self.shift = SHIFT
        self.piece = PIECE

    def iter_spans(self, start: int, end: int):
        cursor = start
        while cursor < end:
            count = min(self.piece, end - cursor)
            yield (cursor + self.shift, count)
            cursor += count


class _Blocks:
    """Where ``ParallelTelegramStreamManager.stream`` sits: one virtual block per assembler call."""

    def __init__(self) -> None:
        self.calls: list = []

    def stream(self, key, offset, length, total, assemble, **kwargs):
        self.calls.append((key, offset, length, kwargs))
        return self._run(offset, length, assemble)

    async def _run(self, offset: int, length: int, assemble):
        cursor, left = offset, length
        while left > 0:
            take = min(BLOCK, left)
            yield await assemble(cursor, take)
            cursor += take
            left -= take


class _Source:
    """The provider read behind the layout: intact, short, or throwing, on the caller's say-so."""

    def __init__(self, mode: str = "ok", stall: "asyncio.Event | None" = None) -> None:
        self.mode = mode
        self.stall = stall
        self.reads: list = []

    async def __call__(self, offset: int, length: int) -> bytes:
        self.reads.append((offset, length))
        if self.stall is not None:
            await self.stall.wait()
        if self.mode == "short":
            return b"\0" * (length - 1)
        if self.mode == "boom":
            raise ConnectionResetError("provider dropped the range")
        return b"\0" * length


class WindowCase(unittest.IsolatedAsyncioTestCase):
    """The lazy window on its own, with the tallies read back from the real counter producer."""

    def setUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()  # tests-only hook: the view counters are cumulative until process exit
        self.addCleanup(self.metrics.reset)
        view = playback_view.FileView("sess-window")
        view.state = "layout"
        view.digest = "v38-0000000000000001"
        view.header = b"h" * HEAD_LEN
        view.layout = _Rotated()
        self.view = view

    def booked(self) -> dict:
        record = self.metrics.mp4_view_record() or {}
        return dict(record.get("raw") or {})

    def open_window(self, *, offset: int, length: int, booked: bool = True, mode: str = "ok",
                    stall: "asyncio.Event | None" = None):
        source = _Source(mode, stall=stall)
        manager = _Blocks()
        stream = playback_view._virtual_window(
            self.view, offset=offset, length=length, total=TOTAL, fetch=source, manager=manager,
            file_key="tg:t:window", stream_kwargs={"account_id": "acct-1"}, booked=booked)
        return stream, source, manager


class TestDebtIsPaid(WindowCase):
    async def test_a_reader_that_went_away_before_the_first_byte_is_booked_as_unserved(self):
        self.assertTrue(playback_view._booked_as_qualified(HEAD_LEN, 2 * BLOCK, TOTAL))
        gone = asyncio.Event()
        self.addCleanup(gone.set)
        stream, source, _ = self.open_window(offset=HEAD_LEN, length=2 * BLOCK, stall=gone)
        pulling = asyncio.ensure_future(stream.__anext__())
        await asyncio.sleep(0.01)
        self.assertTrue(source.reads, "the read reached the provider, so the window had started")
        pulling.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pulling
        self.assertEqual(self.booked(), {"cancelled": 1},
                         "the read qualified and served no byte of either representation")

    async def test_a_source_that_throws_inside_the_window_is_not_a_stored_answer(self):
        stream, source, _ = self.open_window(offset=HEAD_LEN, length=2 * BLOCK, mode="boom")
        with self.assertRaises(ConnectionResetError):
            await stream.__anext__()
        self.assertEqual(self.booked(), {"window-exception": 1})
        self.assertTrue(source.reads, "the fault happened after the window asked for its bytes")

    async def test_spans_that_come_back_short_fault_the_window_the_same_way(self):
        # The real ``_gather``: a short read is a LayoutRejected, and it escaped the window before any
        # byte went out, so it is the same *outcome* as the throwing source even though the Python
        # type differs.  ``layout-invalid`` would have claimed the stored file answered this client.
        stream, source, _ = self.open_window(offset=HEAD_LEN, length=2 * BLOCK, mode="short")
        with self.assertRaises(playback_view.LayoutRejected):
            await stream.__anext__()
        self.assertEqual(self.booked(), {"window-exception": 1})
        self.assertEqual(len(source.reads), 1, "the joined run is one provider read per block")

    async def test_the_first_byte_paid_the_debt_even_when_the_next_block_faulted(self):
        stream, _, manager = self.open_window(offset=0, length=QUALIFIED, mode="short")
        pieces = [await stream.__anext__()]
        self.assertEqual(pieces, [self.view.header], "the stored head the window overlaps went out")
        with self.assertRaises(playback_view.LayoutRejected):
            await stream.__anext__()
        self.assertEqual(len(manager.calls), 1, "the rest of the window went to the block stream")
        self.assertEqual(self.booked(), {},
                         "this viewer was served view bytes; it is not an unserved read")

    async def test_a_window_that_was_served_books_nothing(self):
        stream, source, _ = self.open_window(offset=HEAD_LEN, length=2 * BLOCK)
        pieces = []
        async for piece in stream:
            pieces.append(piece)
        self.assertEqual([len(p) for p in pieces], [BLOCK, BLOCK])
        self.assertEqual(sum(len(p) for p in pieces), 2 * BLOCK,
                         "the assembled window is the whole request, not a stubbed stand-in")
        self.assertEqual(self.booked(), {})

    async def test_a_probe_that_faulted_books_no_qualification_it_never_earned(self):
        # A probe-sized seek is booked as ``probe`` on the qualify side, not ``qualifies``, so a read
        # that fails inside it must not be deducted from a qualification that never happened.
        self.assertFalse(playback_view._booked_as_qualified(HEAD_LEN, PIECE, TOTAL))
        stream, _, _ = self.open_window(offset=HEAD_LEN, length=PIECE, booked=False, mode="short")
        with self.assertRaises(playback_view.LayoutRejected):
            await stream.__anext__()
        self.assertEqual(self.booked(), {})


class TestTheProducerLineCarriesIt(WindowCase):
    """The claim the fix exists for, checked through the aggregator's own reader.

    Every value in this window came from production code: the qualification from the same
    ``_book_qualify`` the gate calls, the bytes from the window, the record from
    ``period_log_record`` formatted by ``format_period_log_line``, and the numbers from
    ``mp4_view_canary`` reading that line out of a log file.
    """

    def setUp(self) -> None:
        super().setUp()
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.flag = patch.dict(os.environ, {playback_view.FLAG_ENABLED: "true"})
        self.flag.start()
        self.addCleanup(self.flag.stop)
        # The process's first tick has to publish a view block already: a null one beside a measured
        # one reads as "this window spans two releases", and the flag being on for a probe is the
        # ordinary shape of a canary window that started before its first qualified read.
        playback_view._book_qualify("probe")
        playback_view._book_raw("probe")

    def tick(self, path: Path) -> None:
        line = format_period_log_line(self.metrics.period_log_record())
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"resolver[1]: transfer_metrics {line}\n")

    def tally(self, path: Path) -> dict:
        records, stats = canary.iter_metric_lines([str(path)])
        self.assertEqual(stats["bad_lines"], 0, "the producer wrote a line this reader could not parse")
        return canary.tally(canary.fold_runs(records, None, None))

    def verdict(self, path: Path) -> dict:
        out = str(path.parent / "verdict.json")
        argv = ("--metrics-log", str(path), "--json", out, "--min-window-seconds", "0",
                "--min-qualified", "1", "--max-pressure-share", "1")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            canary.main(argv)
        return json.loads(Path(out).read_text(encoding="utf-8"))

    @staticmethod
    def failed(verdict: dict) -> dict:
        return {check["name"]: check for check in verdict["checks"] if check["ok"] is False}

    async def drive(self, mode: str) -> None:
        """One qualified read through the gate's own booking and the window's own bytes."""
        playback_view._book_qualify("qualifies")
        if mode == "cancelled":
            gone = asyncio.Event()
            self.addCleanup(gone.set)
            stream, _, _ = self.open_window(offset=HEAD_LEN, length=2 * BLOCK, stall=gone)
            pulling = asyncio.ensure_future(stream.__anext__())
            await asyncio.sleep(0.01)
            pulling.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pulling
            return
        stream, _, _ = self.open_window(offset=HEAD_LEN, length=2 * BLOCK, mode=mode)
        if mode == "boom":
            with self.assertRaises(ConnectionResetError):
                await stream.__anext__()
            return
        pieces = []
        async for piece in stream:
            pieces.append(piece)
        self.assertEqual(sum(len(p) for p in pieces), 2 * BLOCK)

    async def test_a_served_and_an_unserved_read_separate_in_the_verdict(self):
        log = Path(self._tmp.name) / "resolver.log"
        self.tick(log)
        await self.drive("cancelled")
        await self.drive("ok")
        self.tick(log)
        tally = self.tally(log)
        self.assertEqual((tally["qualified"], tally["stayed_stored"], tally["unserved"]), (2, 0, 1))
        self.assertEqual(tally["viewed"], 1,
                         "two reads qualified, one of them never delivered a byte")
        self.assertEqual(tally["unknown_raw_reasons"], [])
        verdict = self.verdict(log)
        self.assertNotIn("safety", self.failed(verdict),
                         "a viewer giving up is pressure, not a defect in the model")
        self.assertEqual(verdict["tally"]["viewed"], 1)

    async def test_a_window_that_faulted_is_a_safety_flag_and_still_not_a_view(self):
        log = Path(self._tmp.name) / "resolver.log"
        self.tick(log)
        await self.drive("boom")
        await self.drive("ok")
        self.tick(log)
        tally = self.tally(log)
        self.assertEqual((tally["qualified"], tally["stayed_stored"], tally["viewed"]), (2, 0, 1))
        self.assertEqual(tally["raw"].get("window-exception"), 1)
        verdict = self.verdict(log)
        self.assertEqual(verdict["verdict"], "NO-GO")
        # A safety reason is not one failed clause among others: the tool refuses the window, so the
        # operator cannot read a partial verdict as a pass.  ``viewed`` was still 1 before the refusal,
        # which is the number the fix moved out of the served column.
        self.assertEqual(self.failed(verdict)["safety"]["observed"], "window-exception=1")
        self.assertIn("window-exception", verdict["refused"])


if __name__ == "__main__":
    unittest.main()
