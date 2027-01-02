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
    from common import transfer_priority
    from resolver import playback_view
    from resolver.transfer_metrics import format_period_log_line, get_transfer_metrics
    from tools import mp4_view_canary as canary
except ImportError:  # testguard stages the reviewed files flat into /src, with no project package
    import mp4_view_canary as canary  # type: ignore[no-redef]
    import playback_view  # type: ignore[no-redef]
    import transfer_priority  # type: ignore[no-redef]
    from transfer_metrics import format_period_log_line, get_transfer_metrics  # type: ignore[no-redef]

HEAD_LEN = 64 * 1024
PIECE = 64 * 1024           # one span of the layout, as layout38 emits contiguous runs
BLOCK = 256 * 1024          # one virtual block: what a stream manager asks the assembler for
SHIFT = 1024 * 1024         # the view's payload sits a megabyte into the stored file
TOTAL = 4 * 1024 * 1024
QUALIFIED = HEAD_LEN + 2 * BLOCK   # > SMALL_PROBE_BYTES, so the read is tallied as a qualifier
REF = "telegram:-1002003004005:7777:rcapi843fictional"   # a fictional file, as every ref here is
FILE_KEY = "tg:chan:1:doc:57524"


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


class TestTheDecisionPaysItsOwnFaults(WindowCase):
    """The bookings :func:`transport_choice` makes are debts the *decision* has to settle as well.

    The class above covers the lazy window, which is the last thing a qualified read does.  Before it
    are two calls that can also end with nothing: ``transport_choice`` books the qualification and then
    runs the ledger and the registry, and ``select_view`` runs the whole decision machine -- a head
    read, a tail pump, a layout proof, a claim.  Both had clauses for the ways this file knows a read
    can fail (a fail-closed ledger refusing, a reader going away) and none for a fault it does not: an
    :exc:`OSError` from a mount that went away mid-``fsync``, an unexpected shape from a foreign layout
    module, a ``TypeError`` from a registry record this file cannot read.  Such a fault escapes with its
    ``qualifies`` unpaid, and an unpaid qualification is a served view as far as the log can tell -- the
    same defect, one call earlier than the window.

    The name is ``decision-exception``, not ``select-exception`` or ``layout-invalid``, for the reason
    the window's name was chosen the same way: those two book the *stored* file answering, and here
    nothing answered -- ``resolver/providers/telegram.py`` iterates what ``select_view`` returned and
    has no fallback of its own.  It is a SAFETY reason in the aggregator, because an exception this
    vocabulary has to catch generically is exactly the discovery an ON window is for.
    """

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {playback_view.FLAG_ENABLED: "true"})
        env.start()
        self.addCleanup(env.stop)

    @contextlib.contextmanager
    def watching(self, session: str = "sess-window"):
        """The provider's own context for one playback read of one session."""
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(session):
            yield

    def qualify(self) -> dict:
        record = self.metrics.mp4_view_record() or {}
        return dict(record.get("qualify") or {})

    def test_a_choice_that_faults_pays_the_qualification_it_booked(self):
        with self.watching(), patch.object(
                playback_view, "_bound_transport", side_effect=OSError("ledger mount went away")):
            with self.assertRaises(OSError):
                playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                               offset=HEAD_LEN, length=2 * BLOCK)
        self.assertEqual(self.qualify(), {"qualifies": 1}, "the read really did qualify")
        self.assertEqual(self.booked(), {"decision-exception": 1})

    async def test_a_decision_that_faults_pays_the_qualification_it_booked(self):
        with self.watching(), patch.object(
                playback_view, "_select_bound_view",
                side_effect=ConnectionResetError("provider dropped the head")):
            with self.assertRaises(ConnectionResetError):
                await playback_view.select_view(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                                offset=HEAD_LEN, length=2 * BLOCK,
                                                fetch=_Source(), manager=_Blocks(),
                                                stream_kwargs={"account_id": "acct-1"})
        self.assertEqual(self.booked(), {"decision-exception": 1})

    async def test_a_decision_that_was_never_qualified_books_no_debt(self):
        # A probe-sized read is booked as ``probe``, not ``qualifies``: it never entered the served-view
        # arithmetic, so paying a debt it does not owe would move a number that is already right.
        with self.watching(), patch.object(
                playback_view, "_select_bound_view", side_effect=ConnectionResetError("dropped")):
            with self.assertRaises(ConnectionResetError):
                await playback_view.select_view(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                                offset=HEAD_LEN, length=PIECE, fetch=_Source(),
                                                manager=_Blocks(),
                                                stream_kwargs={"account_id": "acct-1"})
        self.assertEqual(self.booked(), {})
        self.assertEqual(self.qualify(), {}, "the qualify side is booked by transport_choice, not here")

    async def test_a_refused_ledger_is_still_booked_as_the_ledger(self):
        # The new clause must not swallow the old one: which failure happened is the difference between
        # "this deployment cannot write its bindings" and "this file broke the model".
        with self.watching(), patch.object(
                playback_view, "_select_bound_view",
                side_effect=playback_view.ViewBindingError("durable binding unwritable")):
            with self.assertRaises(playback_view.ViewBindingError):
                await playback_view.select_view(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                                offset=HEAD_LEN, length=2 * BLOCK, fetch=_Source(),
                                                manager=_Blocks(),
                                                stream_kwargs={"account_id": "acct-1"})
        self.assertEqual(self.booked(), {"binding-error": 1})


class TestTheDistinctionIsAtTheSeam(WindowCase):
    """The reserve's rule is about what a read *is*, so it is proved where the reads are made.

    :func:`playback_view._head_stream_kwargs` has one job: a read that collects evidence about a file
    must not be taken for a place inside it.  Four calls in the shipped tree reach
    ``ParallelTelegramStreamManager.stream`` -- the provider's own read, the window being served, the
    head block and the tail-index bridge -- and only the last two are technical.  This class pins the
    two seams no other case here drives, so the rule cannot be applied once and lost on the way to the
    fourth caller.
    """

    VIEWER = {"account_id": "acct-1", "job_key": "acct-1", "playback_session_id": "sess-window",
              "bitrate_bps": 7_000_000}

    async def test_a_served_window_still_says_where_the_viewer_is(self):
        """The view is the viewer's own bytes: taking the address away would blind the reserve."""
        manager = _Blocks()
        stream = playback_view._stream_view(
            self.view, offset=HEAD_LEN, length=BLOCK, total=TOTAL, fetch=_Source("ok"),
            manager=manager, file_key=FILE_KEY, stream_kwargs=dict(self.VIEWER), booked=True)
        self.assertTrue(await stream.__anext__())
        self.assertEqual(len(manager.calls), 1, "the window read through one stream")
        key, _offset, _length, kwargs = manager.calls[0]
        self.assertEqual(key, self.view.virtual_key(FILE_KEY),
                         "a view is read under its own key, which is why it may keep the address")
        self.assertEqual(kwargs.get("playback_session_id"), "sess-window")
        self.assertTrue(kwargs.get("track_position", True),
                        "and being a place inside the file, it is tracked like one")
        self.assertEqual(self.booked(), {}, "the first byte paid the qualification")

    async def test_the_tail_bridge_inherits_the_rule_from_the_caller_that_wraps_it(self):
        """The bridge is a third technical read, and it is the caller that makes it one."""
        seen: dict = {}

        async def bridge(**kwargs):
            seen.update(kwargs)
            return None, 0, "tail-refused"

        with patch.object(playback_view.tail_view, "tail_layout", bridge):
            outcome = await playback_view._resolve_layout(
                builder=None, buf=bytearray(b"h" * 4096), status="rejected", payload_start=0,
                total=TOTAL, budget=BLOCK, ref=REF, file_key=FILE_KEY, fetch=_Source("ok"),
                manager=_Blocks(), stream_kwargs=dict(self.VIEWER))
        self.assertEqual(outcome[0], "layout")
        kwargs = seen["stream_kwargs"]
        self.assertIs(kwargs.get("track_position"), False,
                      "an index read behind the payload says nothing about where anybody is")
        self.assertNotIn("playback_session_id", kwargs,
                         "and it is not this session's claim on the stored key either")
        self.assertEqual(kwargs.get("bitrate_bps"), 7_000_000, "what it does say is kept")
        self.assertEqual(seen.get("file_key"), FILE_KEY)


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

    @contextlib.contextmanager
    def _watching(self, session: str = "sess-window"):
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(session):
            yield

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

    async def test_a_decision_that_faulted_is_deducted_from_the_views_too(self):
        # The producer books it and the aggregator knows the name: it is neither an unknown reason (which
        # would land in ``stored`` by subtraction and read as a benign decline) nor a served view.  The
        # second read of the window is what makes the SAFETY clause visible -- a window whose only
        # qualified read faulted is refused by ``served`` before it ever reaches the safety list.
        log = Path(self._tmp.name) / "resolver.log"
        self.tick(log)
        playback_view._book_qualify("qualifies")
        with self._watching(), patch.object(playback_view, "_select_bound_view",
                                            side_effect=OSError("binding mount went away")):
            with self.assertRaises(OSError):
                await playback_view.select_view(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                                offset=HEAD_LEN, length=2 * BLOCK, fetch=_Source(),
                                                manager=_Blocks(),
                                                stream_kwargs={"account_id": "acct-1"})
        await self.drive("ok")
        self.tick(log)
        tally = self.tally(log)
        self.assertEqual((tally["qualified"], tally["stayed_stored"], tally["unserved"]), (2, 0, 1))
        self.assertEqual(tally["viewed"], 1, "the faulting read left the path with no bytes at all")
        self.assertEqual(tally["unknown_raw_reasons"], [])
        verdict = self.verdict(log)
        self.assertEqual(verdict["verdict"], "NO-GO")
        self.assertEqual(self.failed(verdict)["safety"]["observed"], "decision-exception=1")
        self.assertIn("decision-exception", verdict["refused"])

    async def test_a_retried_attempt_moves_the_counts_and_not_the_views(self):
        """he-mp65 P2, measured: one HTTP request whose first attempt faulted is two qualifications.

        ``retry_stream`` re-runs :meth:`TelegramBaseClient._download_range_once`, which is where the
        provider calls ``transport_choice``, so a request that failed before its first byte books
        ``qualifies`` again -- and the durable-binding pin it takes on the same path books its own raw
        reason again.  The absolute counts are therefore per *attempt*, not per request, which is the
        property this test pins: an attempt that ends stored pays for itself, so ``viewed`` -- the
        number a promotion is actually read from -- does not move.  What a retry-heavy window does
        distort is any floor set on ``--min-qualified``: it is reached with fewer real viewers, and an
        operator setting one should know the counters count transfers.
        """
        def decide(*args, **kwargs):
            playback_view._book_raw("pinned-identity")   # what the real path books on this answer
            return playback_view.TRANSPORT_IDENTITY

        log = Path(self._tmp.name) / "resolver.log"
        self.tick(log)
        with self._watching(), patch.object(playback_view, "_bound_transport", side_effect=decide):
            for _ in range(2):
                self.assertEqual(playback_view.transport_choice(
                    ref=REF, file_key=FILE_KEY, total=TOTAL, offset=HEAD_LEN, length=2 * BLOCK),
                    playback_view.TRANSPORT_IDENTITY)
        self.tick(log)
        tally = self.tally(log)
        self.assertEqual((tally["qualified"], tally["stayed_stored"], tally["unserved"]), (2, 2, 0))
        self.assertEqual(tally["viewed"], 0,
                         "two bookings of one request that never served a view are still no views")


if __name__ == "__main__":
    unittest.main()
