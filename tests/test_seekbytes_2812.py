"""SEEKBYTES-2812: the post-seek byte meter has to see every interrupted read.

``tests/test_jumps_2812.py`` (from ``seek-backend.patch``) proved supersession works and
split the *source-side* meter into delivered / cancelled / saved / cancelled-before-start.
Step 2 of that report names the remaining product hole: ``cancelled_post_seek_bytes`` grew
only when the cancellation landed on the result of ``fetch_task``.  A jump that interrupted
an attempt already abandoned by ``asyncio.wait``, or one that was relabelled a slot
preemption on its way out, moved ``provider_dropped`` and left the seek counter alone --
85 B credited out of 850 B really thrown away on a ten-jump burst.

This suite pins the counter to one source of truth: the provider's own per-attempt ledger.
``_account_cancelled_bytes`` is the only writer of both seek counters, its amount is the
attempt holder's byte count (never ``job.length``), and one attempt may be booked once --
so a block two readers share is counted once, while a resumed block that wastes a second
attempt is counted twice because two attempts died.

Nothing here adds traffic or keeps a cancelled read alive: the same burst is checked before
and after for provider bytes, delivered bytes, served bytes and the ticks the last position
waited, and those must not move by one.

Local source only: no network, no media, no wall-clock dependence except the two bounded
fetch timeouts, which are asserted by outcome rather than by elapsed time.
"""

from __future__ import annotations

import asyncio
import contextlib
import unittest

from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics

BLOCK = 1024
TOTAL_BLOCKS = 400
TOTAL = BLOCK * TOTAL_BLOCKS
KEY = "tg:chan:1:doc:seekbytes"
SLOTS = 6            # TELEGRAM_DOWNLOAD_GLOBAL_WORKERS default
AHEAD = 4            # read_ahead_bytes // block_size for these managers
BLOCK_TICKS = 3      # one block costs this many event-loop passes
SLOW_BLOCK_TICKS = 12                      # a block outlives one gap, so it is interruptible
POSITIONS = [0, 25, 60, 95, 130, 165, 200, 240, 290, 340]
IN_FLIGHT_GAP = 1    # the next jump lands while a read is mid-block

# Measured on the unpatched origin/main tree, same source and same clock.  The fix is
# bookkeeping, so every one of them has to survive it untouched.
BASE_PULLED_B = 32768
BASE_PAYLOAD_B = 33618
BASE_SERVED_B = 10240
BASE_PAID_BLK = 18
BASE_TICKS_TO_LAST = 18


def data(offset: int, length: int) -> bytes:
    return bytes(((offset + i) * 31 + 11) % 251 for i in range(length))


class TickedSource:
    """Local source: at most ``slots`` concurrent reads, one block slice per pass.

    Every transferred slice is booked with ``add_provider_payload``, exactly as
    ``resolver/providers/telegram_download.py`` does, so an interrupted read has a byte
    count the manager can see rather than a nominal block size.  ``hang_at`` stops the
    first read to reach that slice and never again, which is how a provider that answers
    too slowly -- and then dies on teardown -- is reproduced without a wall clock.  With
    ``stubborn`` that read also ignores cancellation, the case ``_detach_fetch`` exists
    for: the manager stops waiting, the read goes on wasting bytes until it lands.
    """

    def __init__(self, ticks: int = BLOCK_TICKS, slots: int = SLOTS,
                 hang_at: int | None = None, stubborn: bool = False):
        self.sem = asyncio.Semaphore(slots)
        self.ticks = ticks
        self.hang_at = hang_at
        self.stubborn = stubborn
        self.gate = asyncio.Event()
        self._waiter: asyncio.Future | None = None
        self.hung = False
        self.clock = 0
        self.requests: list[dict] = []

    async def __call__(self, offset: int, length: int) -> bytes:
        rec = {"blk": offset // BLOCK, "len": length, "start": None, "end": None,
               "pulled": 0, "cancelled_at": None}
        self.requests.append(rec)
        metrics = get_transfer_metrics()
        hang = self.hang_at is not None and not self.hung
        if hang:
            self.hung = True
        try:
            async with self.sem:
                rec["start"] = self.clock
                for step in range(1, self.ticks + 1):
                    await asyncio.sleep(0)
                    arrived = length * step // self.ticks
                    metrics.add_provider_payload(arrived - rec["pulled"], "playback")
                    rec["pulled"] = arrived
                    if hang and step >= self.hang_at:
                        if self._waiter is None:
                            self._waiter = asyncio.ensure_future(self.gate.wait())
                        while not self._waiter.done():
                            if self.stubborn:
                                # A provider that does not honour stream teardown: the
                                # read runs on and keeps transferring bytes the manager
                                # has already stopped waiting for.
                                with contextlib.suppress(asyncio.CancelledError):
                                    await asyncio.shield(self._waiter)
                            else:
                                await asyncio.shield(self._waiter)
                rec["end"] = self.clock
        except asyncio.CancelledError:
            rec["cancelled_at"] = self.clock
            rec["end"] = self.clock
            raise
        return data(offset, length)

    def cancellations(self) -> list[dict]:
        return [r for r in self.requests if r["cancelled_at"] is not None]

    @property
    def pulled_blocks(self) -> list[int]:
        return [r["blk"] for r in self.requests
                if r["cancelled_at"] is None and r["end"] is not None]

    @property
    def delivered_bytes(self) -> int:
        return sum(r["len"] for r in self.requests
                   if r["cancelled_at"] is None and r["end"] is not None)

    @property
    def cancelled_bytes(self) -> int:
        return sum(r["pulled"] for r in self.cancellations())

    @property
    def cancelled_saved_bytes(self) -> int:
        return sum(r["len"] - r["pulled"] for r in self.cancellations())

    @property
    def cancelled_reads(self) -> int:
        return len(self.cancellations())

    @property
    def cancelled_before_start(self) -> int:
        return sum(1 for r in self.cancellations() if r["start"] is None)


class SeekBytesCase(unittest.IsolatedAsyncioTestCase):
    def new_manager(self, **kw) -> ParallelTelegramStreamManager:
        args = {"workers": 3, "global_workers": SLOTS, "block_size": BLOCK,
                "read_ahead_bytes": BLOCK * AHEAD, "max_cache_bytes": BLOCK * 200,
                "cache_ttl_seconds": 120}
        args.update(kw)
        return ParallelTelegramStreamManager(**args)

    async def asyncSetUp(self):
        self.source = TickedSource()
        self.mgr = self.new_manager()
        self.metrics = get_transfer_metrics()
        self.ticker = asyncio.create_task(self._tick())

    async def asyncTearDown(self):
        self.ticker.cancel()
        await asyncio.gather(self.ticker, return_exceptions=True)
        await self.mgr.close()

    async def _tick(self, source=None):
        # Resolved every pass, so a case that swaps its source keeps a running clock:
        # a stopped clock turns "in flight" into "landed instantly" and hides the bug.
        while True:
            (source or self.source).clock += 1
            await asyncio.sleep(0)

    async def settle(self, steps: int = 400) -> None:
        for _ in range(steps):
            await asyncio.sleep(0)

    async def take(self, gen, out: list, count: int, timeout: float = 60) -> None:
        for _ in range(count):
            try:
                out.append(await asyncio.wait_for(gen.__anext__(), timeout=timeout))
            except (StopAsyncIteration, asyncio.TimeoutError):
                return
            except Exception:
                return

    def window(self, blk: int, length=None, session="s1", source=None, mgr=None):
        out: list[bytes] = []
        gen = (mgr or self.mgr).stream(
            KEY, BLOCK * blk, length, TOTAL, source or self.source,
            job_key="acc1", account_id="acc1", playback_session_id=session,
        )
        return gen, out

    async def burst(self, session: str | None, gap: int, ticks: int = SLOW_BLOCK_TICKS) -> dict:
        """One ten-jump burst on a manager of its own; every number read before teardown.

        Snapshot before ``close()``/``aclose()``: both cancel what a reader left running,
        and charging shutdown traffic to supersession is one of the errors this file exists
        to catch.
        """
        source = TickedSource(ticks=ticks)
        mgr = self.new_manager()
        ticker = asyncio.create_task(self._tick(source))
        before = self.metrics.snapshot()["totals"]
        gens, waits, served_B = [], [], 0
        try:
            for blk in POSITIONS:
                out: list[bytes] = []
                gen = mgr.stream(
                    KEY, BLOCK * blk, None, TOTAL, source,
                    job_key="acc1", account_id="acc1", playback_session_id=session,
                )
                gens.append(gen)
                t0 = source.clock
                await self.take(gen, out, 1)
                served_B += sum(len(b) for b in out)
                waits.append(source.clock - t0)
                await self.settle(gap)
            await self.settle()
            advice = mgr.get_adaptive_advice(playback_session_id=session or "s1")
            totals = self.metrics.snapshot()["totals"]
            needed = set(POSITIONS) | set(range(POSITIONS[-1], POSITIONS[-1] + AHEAD + 1))
            return {
                "calls": len(source.requests),
                "cancel_reads": source.cancelled_reads,
                "cancel_B": source.cancelled_bytes,
                "saved_B": source.cancelled_saved_bytes,
                "queued_cancel": source.cancelled_before_start,
                "pulled_B": source.delivered_bytes,
                "pulled_blk": len(source.pulled_blocks),
                "paid_blk": len([b for b in source.pulled_blocks if b not in needed]),
                "post_seek_jobs": advice["cancelled_post_seek_jobs"],
                "post_seek_bytes": advice["cancelled_post_seek_bytes"],
                "abandoned_bytes": advice["abandoned_cancel_bytes"],
                "ticks_to_last": waits[-1],
                "waits": waits,
                "served_B": served_B,
                "payload_B": totals["provider_payload_bytes"] - before["provider_payload_bytes"],
                "dropped_B": totals["provider_dropped_bytes"] - before["provider_dropped_bytes"],
            }
        finally:
            for gen in gens:
                await gen.aclose()
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
            await mgr.close()

    # -- the two holes, pinned in isolation -------------------------------------------

    async def test_cancel_landing_on_the_wait_is_booked_to_the_seek(self):
        """A jump that arrives after ``asyncio.wait`` gave up still saved those bytes.

        The attempt timed out and the provider ignored the teardown, so the manager
        detached it and no ``fetch_task`` is reachable any more: retiring the window used
        to find nothing to attribute, and the orphan's bytes went to ``provider_dropped``
        only.  This is the shape the day report named as step 2, pinned with one read and
        one jump.
        """
        source = TickedSource(ticks=60, slots=1, hang_at=2, stubborn=True)
        mgr = self.new_manager(workers=1, global_workers=1, download_timeout_seconds=0.02,
                               block_resume_budget_seconds=60, timeout_retries=2)
        before = self.metrics.snapshot()["totals"]
        held, held_out = self.window(0, session="s1", source=source, mgr=mgr)
        jump = None
        try:
            waiter = asyncio.create_task(self.take(held, held_out, 1))
            # The wait times out, the read is detached, and the worker parks in its
            # backoff -- which is exactly the window a real seek lands in.
            await asyncio.sleep(0.2)
            self.assertIsNone(source.requests[0]["end"], "the abandoned read already landed")
            self.assertIsNone(source.requests[0]["cancelled_at"],
                              "the provider honoured teardown, so nothing was orphaned")
            self.assertEqual(1, len(mgr._orphan_fetches), "the wait did not abandon a read")
            jump, jump_out = self.window(25, session="s1", source=source, mgr=mgr)
            jumper = asyncio.create_task(self.take(jump, jump_out, 1))
            await self.settle(4)
            source.gate.set()                 # the provider finishes dying
            await self.settle(30)
            await asyncio.gather(waiter, jumper, return_exceptions=True)
            advice = mgr.get_adaptive_advice(playback_session_id="s1")
            totals = self.metrics.snapshot()["totals"]
            dropped = totals["provider_dropped_bytes"] - before["provider_dropped_bytes"]
            wasted = source.requests[0]["pulled"]
            self.assertGreater(wasted, 0, "the hung read transferred no bytes to attribute")
            self.assertEqual(wasted, advice["cancelled_post_seek_bytes"],
                             "bytes the provider sent for a retired window were not credited "
                             "to the seek that retired it")
            self.assertEqual(0, advice["abandoned_cancel_bytes"],
                             "a seek-caused cancel was booked as unattributed abandonment")
            self.assertEqual(dropped, advice["cancelled_post_seek_bytes"],
                             "the seek counter and the provider ledger disagree")
            self.assertEqual([], held_out, "the retired reader was still served")
        finally:
            await held.aclose()
            if jump is not None:
                await jump.aclose()
            await mgr.close()

    async def test_preemption_does_not_erase_the_seek_that_came_first(self):
        """A steal of the worker slot is not a new cause for a read the jump already killed.

        ``_preempt_prefetch_locked`` runs after the retire, on a fetch task whose
        cancellation has not been observed yet, so the same attempt carried
        ``cancel_reason='seek'`` and ``preempted=True`` at once and the loop left through
        the preempt branch -- which booked nothing.  Every byte of this burst was
        interrupted by a jump, so all of them belong to the seek counter.
        """
        bound = await self.burst("s1", IN_FLIGHT_GAP, ticks=SLOW_BLOCK_TICKS)
        self.assertGreater(bound["cancel_reads"], 0, "no live read was interrupted")
        self.assertEqual(bound["cancel_B"], bound["post_seek_bytes"],
                         f"only {bound['post_seek_bytes']} of {bound['cancel_B']} interrupted "
                         "bytes were credited to the seek")
        self.assertEqual(0, bound["abandoned_bytes"],
                         "interrupted reads were booked as unattributed abandonment")

    # -- single source of truth, and no double counting --------------------------------

    async def test_one_attempt_is_booked_once_however_many_readers_retire_it(self):
        """The ledger object is the counter's identity: one attempt, one booking.

        Two parallel Ranges of two sessions share one provider read for block 0 (Media3
        opens parallel connections), and each session jumps away in its own turn.  The
        first retirement must not interrupt the read the other session still waits on, and
        the second must book its slices once -- a meter that asked each release "what did
        this consumer lose", or priced ``job.length``, would report bytes the provider
        never sent.

        Not every interrupted read here is a seek: the jump for s1 also steals the worker
        slot of a prefetch nobody had retired yet, and that one is abandonment by
        definition.  What must hold is that the two cause counters together are exactly
        what the provider threw away, and that the shared read is inside the seek counter
        once and only once.
        """
        mgr = self.new_manager()
        source = TickedSource(ticks=SLOW_BLOCK_TICKS * 5)
        ticker = asyncio.create_task(self._tick(source))
        holder = sharer = jump = jump2 = None
        a = b = c = d = None
        try:
            holder, holder_out = self.window(0, BLOCK * 2, session="s2", source=source, mgr=mgr)
            sharer, sharer_out = self.window(0, BLOCK, session="s1", source=source, mgr=mgr)
            a = asyncio.create_task(self.take(holder, holder_out, 1))
            b = asyncio.create_task(self.take(sharer, sharer_out, 1))
            await self.settle(6)
            shared = [r for r in source.requests if r["blk"] == 0]
            self.assertEqual(1, len(shared), "the two ranges did not share one provider read")
            self.assertIsNone(shared[0]["end"], "the shared read already landed")
            jobs0 = [j for j in mgr._jobs.values() if j.block_index == 0]
            self.assertEqual(1, len(jobs0), "block 0 was registered more than once")
            self.assertEqual(2, len(jobs0[0].consumers), "block 0 is not held by both readers")

            jump, jump_out = self.window(25, session="s1", source=source, mgr=mgr)   # s1 leaves block 0
            c = asyncio.create_task(self.take(jump, jump_out, 1))
            await self.settle(6)
            self.assertEqual([], [r for r in source.cancellations() if r["blk"] == 0],
                             "the first retirement interrupted a read the other session "
                             "is still downloading")
            self.assertEqual(0, mgr._cancelled_post_seek_bytes,
                             "the retirement that left a second reader on the block "
                             "interrupted nothing and still booked bytes")

            jump2, jump2_out = self.window(60, session="s2", source=source, mgr=mgr)  # s2 follows
            d = asyncio.create_task(self.take(jump2, jump2_out, 1))
            await self.settle(6)
            advice = mgr.get_adaptive_advice(playback_session_id="s2")
            shared_read = next(r for r in source.cancellations() if r["blk"] == 0)
            credited = advice["cancelled_post_seek_bytes"]
            self.assertGreaterEqual(credited, shared_read["pulled"],
                                    "the shared read the last seek retired was not booked")
            self.assertLess(credited, shared_read["pulled"] * 2,
                            "one shared provider attempt was booked once per retiring reader")
            self.assertEqual(source.cancelled_bytes,
                             credited + advice["abandoned_cancel_bytes"],
                             "the cause counters did not partition what the provider dropped")
            self.assertLessEqual(credited, BLOCK * source.cancelled_reads,
                                 "bytes the provider never sent were credited to the seek")
            for task in (c, d):
                await asyncio.wait_for(task, timeout=60)
            self.assertEqual(data(BLOCK * 25, BLOCK), b"".join(jump_out)[:BLOCK])
            self.assertEqual(data(BLOCK * 60, BLOCK), b"".join(jump2_out)[:BLOCK])
            # Both readers walked away from block 0, so the two windows that were waiting
            # on it are the ones that die -- the abandoned read must not be paid for twice
            # by a retry nobody asked for.
            await asyncio.gather(a, b, return_exceptions=True)
            self.assertEqual(1, len([r for r in source.requests if r["blk"] == 0]),
                             "the retired shared block was downloaded again for nobody")
        finally:
            for task in (a, b, c, d):
                if task is not None:
                    task.cancel()
            await asyncio.gather(*[t for t in (a, b, c, d) if t is not None],
                                 return_exceptions=True)
            for gen in (holder, sharer, jump, jump2):
                if gen is not None:
                    await gen.aclose()
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
            await mgr.close()

    async def test_the_counter_follows_the_attempt_not_the_block_size(self):
        mgr = self.new_manager()
        try:
            job = _make_job(mgr, length=BLOCK, reason="seek")
            first = _Holder(400)
            self.assertIsNone(job.cause_booked_attempt)
            mgr._account_cancelled_bytes(job, 400, first)
            self.assertEqual(BLOCK * 0 + 400, mgr._cancelled_post_seek_bytes,
                             "the first booking of an attempt was not counted")
            mgr._account_cancelled_bytes(job, 400, first)
            self.assertEqual(400, mgr._cancelled_post_seek_bytes,
                             "the same attempt was booked twice")
            mgr._account_cancelled_bytes(job, 90, first)
            self.assertEqual(400, mgr._cancelled_post_seek_bytes,
                             "a repeat booking used a different number than the ledger's")
            mgr._account_cancelled_bytes(job, 90, _Holder(90))
            self.assertEqual(490, mgr._cancelled_post_seek_bytes,
                             "a second interrupted attempt of the same job was not counted")
            untaken = _make_job(mgr, length=BLOCK, reason="seek")
            mgr._account_cancelled_bytes(untaken, 0, _Holder(0))
            self.assertEqual(490, mgr._cancelled_post_seek_bytes,
                             "a read that transferred nothing was priced at its block size")
            job2 = _make_job(mgr, length=BLOCK)
            mgr._account_cancelled_bytes(job2, 55, _Holder(55))
            self.assertEqual(490, mgr._cancelled_post_seek_bytes)
            self.assertEqual(55, mgr._abandoned_cancel_bytes,
                             "a cancel with no seek cause did not reach the other counter")
        finally:
            await mgr.close()

    # -- regressions: ten jumps, a disconnect, a timeout -------------------------------

    async def test_ten_jump_burst_closes_the_meter_and_moves_no_other_number(self):
        """Ten seeks: the counter equals the interrupted transfer, and nothing else changed.

        The right-hand half of this case is the demand that the measurement be fixed
        without buying it back: same provider bytes, same delivered bytes, same served
        bytes, same ticks until the last position is served.  They are pinned against the
        values the unpatched tree produces, so a fix that cancelled reads eagerly or
        re-fetched a block would fail here while still printing a bigger number.
        """
        bound = await self.burst("s1", IN_FLIGHT_GAP, ticks=SLOW_BLOCK_TICKS)
        unbound = await self.burst(None, IN_FLIGHT_GAP, ticks=SLOW_BLOCK_TICKS)

        # The meter is now complete: what the provider sent for reads that died is exactly
        # what the seeks are credited with, and it is a subset of the dropped total.
        self.assertEqual(bound["cancel_B"], bound["post_seek_bytes"])
        self.assertLessEqual(bound["post_seek_bytes"], bound["dropped_B"])
        self.assertEqual(bound["dropped_B"], bound["cancel_B"],
                         "provider bytes were dropped without reaching any cause counter")
        # The partition itself is intact: every cancelled read pays its slices, keeps the
        # rest, and none of them is a read that never started.
        self.assertEqual(BLOCK * bound["cancel_reads"], bound["cancel_B"] + bound["saved_B"])
        self.assertEqual(0, bound["queued_cancel"])
        self.assertGreater(bound["cancel_reads"], 0)
        self.assertEqual(0, unbound["post_seek_jobs"], "a burst with no session superseded a window")
        self.assertEqual(0, unbound["post_seek_bytes"])
        self.assertEqual(unbound["cancel_B"], unbound["abandoned_bytes"],
                         "an unattributed interrupt left the meter without a cause")

        # Nothing was paid for the better measurement.
        self.assertEqual(BASE_PULLED_B, bound["pulled_B"], "the burst fetched more bytes")
        self.assertEqual(BASE_PAYLOAD_B, bound["payload_B"], "the provider sent more bytes")
        self.assertEqual(BASE_SERVED_B, bound["served_B"], "the viewer received less")
        self.assertEqual(BASE_PAID_BLK, bound["paid_blk"], "more abandoned blocks were pulled")
        self.assertEqual(bound["pulled_B"] + bound["cancel_B"], bound["payload_B"],
                         "the provider ledger and the source disagree about what was sent")
        # ... and no cancellation was delayed: the last position waits as long as before,
        # and the burst still does not accumulate latency across ten jumps.
        self.assertEqual(BASE_TICKS_TO_LAST, bound["ticks_to_last"],
                         "the last position waited longer once the meter saw the cancels")
        self.assertLessEqual(max(bound["waits"]), min(bound["waits"]) + 1)
        self.assertLessEqual(bound["ticks_to_last"], unbound["ticks_to_last"])

    async def test_disconnect_credits_no_seek_and_loses_no_bytes(self):
        """A viewer that hangs up mid-block: the traffic is real, the cause is not a seek."""
        source = TickedSource(ticks=SLOW_BLOCK_TICKS * 6)
        mgr = self.new_manager()
        ticker = asyncio.create_task(self._tick(source))
        before = self.metrics.snapshot()["totals"]
        gen, out = self.window(0, BLOCK * 3, source=source, mgr=mgr)
        getter = asyncio.create_task(self.take(gen, out, 1))
        try:
            await self.settle(SLOW_BLOCK_TICKS * 3)
            live = [r for r in source.requests if r["end"] is None]
            self.assertGreater(len(live), 0, "nothing was in flight to interrupt")
            # What a browser hang-up looks like to the server: the task awaiting the next
            # chunk dies, the generator's ``finally`` releases its blocks.  The meter is
            # read before any explicit ``aclose()``, so shutdown traffic cannot be charged
            # to the interrupted read.
            getter.cancel()
            await asyncio.gather(getter, return_exceptions=True)
            await self.settle()
            advice = mgr.get_adaptive_advice(playback_session_id="s1")
            totals = self.metrics.snapshot()["totals"]
            dropped = totals["provider_dropped_bytes"] - before["provider_dropped_bytes"]
            self.assertEqual(0, advice["cancelled_post_seek_bytes"],
                             "a disconnect was credited to a seek")
            self.assertEqual(source.cancelled_bytes, advice["abandoned_cancel_bytes"],
                             "a disconnected reader's interrupted transfer reached no counter")
            self.assertEqual(dropped, source.cancelled_bytes)
            self.assertGreater(dropped, 0)
        finally:
            await gen.aclose()
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
            await mgr.close()

    async def test_timed_out_attempt_is_wasted_once_and_the_block_still_arrives(self):
        """A provider that stalls, then a resumed attempt that delivers: one wasted read.

        The detached attempt must be booked by whatever ends it and must not make the
        block cost two transfers, so the reader's bytes stay exact and the ledger's
        partition (delivered + dropped == payload) holds with one dropped read in it.
        """
        source = TickedSource(ticks=SLOW_BLOCK_TICKS, slots=1, hang_at=1)
        mgr = self.new_manager(workers=1, global_workers=1, download_timeout_seconds=0.02,
                               block_resume_budget_seconds=60, timeout_retries=2)
        ticker = asyncio.create_task(self._tick(source))
        before = self.metrics.snapshot()["totals"]
        gen, out = self.window(0, BLOCK, source=source, mgr=mgr)
        try:
            got = asyncio.create_task(self.take(gen, out, 1))
            await asyncio.sleep(0.2)              # attempt 1 times out and detaches
            source.gate.set()                     # the stalled read dies
            await asyncio.wait_for(got, timeout=60)
            await self.settle()
            self.assertEqual(data(0, BLOCK), b"".join(out), "the block did not arrive intact")
            stalled = [r for r in source.requests if r["cancelled_at"] is not None]
            self.assertEqual(1, len(stalled), "exactly one read should have been abandoned")
            advice = mgr.get_adaptive_advice(playback_session_id="s1")
            totals = self.metrics.snapshot()["totals"]
            payload = totals["provider_payload_bytes"] - before["provider_payload_bytes"]
            dropped = totals["provider_dropped_bytes"] - before["provider_dropped_bytes"]
            self.assertEqual(stalled[0]["pulled"], dropped,
                             "the abandoned read was not booked as dropped traffic")
            self.assertEqual(dropped, advice["abandoned_cancel_bytes"],
                             "a stalled read died without a cause on the meter")
            self.assertEqual(0, advice["cancelled_post_seek_bytes"],
                             "a timeout was credited to a seek")
            self.assertEqual(BLOCK + dropped, payload,
                             "the resumed attempt made the block cost a second transfer")
            self.assertEqual(2, len(source.requests))
        finally:
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)
            await mgr.close()

    async def test_the_meter_is_not_a_copy_of_the_advice_dict(self):
        """Advice reports the counters; it does not recompute them from block sizes.

        ``cancelled_post_seek_bytes`` must be a whole number of provider slices, not a
        multiple of ``block_size`` for a burst whose reads all died part-way, and the two
        counters must stay disjoint: no byte in both, none in neither.
        """
        bound = await self.burst("s1", IN_FLIGHT_GAP, ticks=SLOW_BLOCK_TICKS)
        self.assertGreater(bound["post_seek_bytes"], 0)
        self.assertNotEqual(0, bound["post_seek_bytes"] % BLOCK,
                            "the seek counter looks like a block count, not a byte count")
        self.assertEqual(0, (bound["cancel_B"] + bound["saved_B"]) % BLOCK)
        self.assertEqual(bound["cancel_B"],
                         bound["post_seek_bytes"] + bound["abandoned_bytes"],
                         "interrupted traffic is not fully attributed to a cause")
        self.assertLessEqual(bound["post_seek_jobs"], bound["calls"])


class _Holder:
    """Stand-in for ``_AttemptPayload``: identity plus a byte count, nothing else."""

    __slots__ = ("bytes",)

    def __init__(self, n: int) -> None:
        self.bytes = n


def _make_job(mgr: ParallelTelegramStreamManager, *, length: int, reason=None):
    from resolver.telegram_stream import _Job

    job = _Job(key=KEY, block_index=0, offset=0, length=length,
               fetch_fn=_noop_fetch, priority=0, cache_key=KEY, account_id="acc1")
    job.cancel_reason = reason
    return job


async def _noop_fetch(offset: int, length: int) -> bytes:
    return b""


if __name__ == "__main__":
    unittest.main()
