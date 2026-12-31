"""SEEK40: a cancelled shared attempt must not decide another reader's fate.

The shared transport lets one trip serve every reader of one block (cache3, SEEK839) and
a seek retires the window its session left behind (SEEK824).  Where those two meet there
is a third state neither suite covers: the attempt has been *told* to stop, but the
provider call is still unwinding, so the job is queued, its future is unresolved and its
bytes will never arrive.  Two contracts follow from that, and nothing else pins them:

* joining is only worth doing when the attempt can still deliver.  Demand that lands on
  an already-cancelled trip gets a trip of its own - a live playback session must never
  inherit the cancellation another session ordered;
* a reader already parked on such a trip stops or re-demands.  It never reports a bare
  ``CancelledError``, which would end its response with no bytes and no status.

Cancellation is made observable by holding the provider call in its death (``death``):
a real Telegram transfer unwinds over time too, and that overlap is exactly the window
these rules exist for.  Every request is gated on an explicit event: no network, no
media, no reliance on wall-clock timing.
"""

from __future__ import annotations

import asyncio
import unittest

from resolver.telegram_stream import ParallelTelegramStreamManager

BLOCK = 1024
READ_AHEAD_BLOCKS = 2
TOTAL_BLOCKS = 120
TOTAL = BLOCK * TOTAL_BLOCKS
KEY = "tg:chan:1:doc:122880"


def byte_at(position: int) -> int:
    return (position * 13 + 7) % 251


def data(offset: int, length: int) -> bytes:
    return bytes(byte_at(offset + i) for i in range(length))


class GatedFetch:
    """Fake provider: one gate per block, and a cancellation that takes time to land.

    ``holds_death`` keeps a cancelled attempt running until ``let_die`` - the part of a
    real transfer that does not vanish the instant it is cancelled.  That window is where
    a seek and a fresh reader of the same block genuinely overlap.
    """

    def __init__(self):
        self.requests: list[tuple[int, int]] = []
        self.gates: dict[int, asyncio.Event] = {}
        self.cancelled: list[int] = []
        self.death = asyncio.Event()
        self.holds_death = True

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        self.requests.append((offset, length))
        gate = self.gates.setdefault(blk, asyncio.Event())
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(blk)
            if self.holds_death:
                await self.death.wait()
            raise
        return data(offset, length)

    def release(self, *blks: int) -> None:
        for blk in blks:
            self.gates.setdefault(blk, asyncio.Event()).set()

    def release_all(self) -> None:
        """Let every provider call finish, so teardown can never wait on a gate."""
        self.death.set()
        for blk in range(TOTAL_BLOCKS + 8):
            self.gates.setdefault(blk, asyncio.Event()).set()

    def let_die(self) -> None:
        self.death.set()

    @property
    def blocks(self) -> list[int]:
        return [offset // BLOCK for offset, _ in self.requests]

    def count(self, blk: int) -> int:
        return self.blocks.count(blk)


def manager(**overrides) -> ParallelTelegramStreamManager:
    """Room above the dying attempts: this is about block ownership, not slot policy."""
    cfg = {
        "workers": 4,
        "global_workers": 8,
        "block_size": BLOCK,
        "read_ahead_bytes": BLOCK * READ_AHEAD_BLOCKS,
        "max_cache_bytes": BLOCK * 80,
        "cache_ttl_seconds": 120,
    }
    cfg.update(overrides)
    return ParallelTelegramStreamManager(**cfg)


async def settle(steps: int = 300) -> None:
    """Let every ready callback run; no wall-clock timers are involved."""
    for _ in range(steps):
        await asyncio.sleep(0)


async def drive(gen, out: list, count: int) -> str:
    """Pull ``count`` chunks, reporting how the stream ended instead of re-raising.

    ``cancelled`` can only mean a CancelledError the manager itself produced: the test
    never cancels a reader task, so a real client disconnect cannot hide in here.
    """
    target = len(out) + count
    while len(out) < target:
        try:
            out.append(await gen.__anext__())
        except StopAsyncIteration:
            return "ended"
        except asyncio.CancelledError:
            return "cancelled"
    return "ok"


class CancelledAttemptOwnershipTest(unittest.IsolatedAsyncioTestCase):
    maxDiff = None

    async def asyncSetUp(self):
        self.mgr = manager()
        self.fetch = GatedFetch()
        self.tasks: list[asyncio.Task] = []
        self.gens = []

    async def asyncTearDown(self):
        # Open every gate first, so teardown never waits on a call the test left gated.
        self.fetch.release_all()
        for _ in range(400):
            if all(t.done() for t in self.tasks):
                break
            await asyncio.sleep(0)
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for gen in self.gens:
            await gen.aclose()
        await self.mgr.close()

    def demand(self, offset: int, length, sid: str):
        gen = self.mgr.stream(KEY, offset, length, TOTAL, self.fetch, job_key="acc1",
                              account_id="acc1", playback_session_id=sid)
        self.gens.append(gen)
        return gen

    def parked(self, gen, out: list, count: int) -> asyncio.Task:
        """Drive a reader as its own task, so a leaked cancellation is an observation."""
        task = asyncio.create_task(drive(gen, out, count))
        self.tasks.append(task)
        return task

    async def outcomes(self, *tasks: asyncio.Task) -> dict:
        """Each reader's own ending, bounded: a hung reader is reported, not hidden."""
        done, pending = await asyncio.wait(set(tasks), timeout=5)
        self.assertEqual(set(), pending, "a reader never learned its block was gone")
        return {task: task.result() for task in done}

    async def test_a_cancelled_attempt_is_not_handed_to_a_new_reader(self):
        """A session that wants the block now must not inherit a retiring session's trip."""
        stale_out: list[bytes] = []
        stale = self.demand(0, None, "s1")
        self.fetch.release(0)
        self.assertEqual("ok", await drive(stale, stale_out, 1))   # block 0 delivered
        await settle()                                   # block 1 requested, still gated

        parked_stale = self.parked(stale, stale_out, 1)  # parked on that block
        self.assertEqual(1, self.fetch.count(1))

        seeker = self.demand(BLOCK * 50, BLOCK * 3, "s1")        # s1 jumps past block 1
        self.fetch.release(50)
        self.assertEqual("ok", await drive(seeker, [], 1))
        await settle()
        self.assertIn(1, self.fetch.cancelled, "the abandoned attempt was never cancelled")

        live_out: list[bytes] = []
        live = self.parked(self.demand(BLOCK, BLOCK, "s2"), live_out, 1)
        await settle()
        self.fetch.let_die()                             # the old attempt finishes dying
        self.fetch.release(1)
        results = await self.outcomes(parked_stale, live)

        self.assertEqual("ok", results[live],
                         "the live session died with the attempt it was handed")
        self.assertEqual(data(BLOCK, BLOCK), b"".join(live_out))
        self.assertEqual(2, self.fetch.count(1),
                         "the live session joined an attempt that was already cancelled")
        self.assertNotEqual("cancelled", results[parked_stale],
                            "the retired reader was killed instead of stopping")
        self.assertEqual(data(0, BLOCK), b"".join(stale_out),
                         "the retired reader delivered a block its session left behind")

    async def test_a_reader_parked_on_a_stolen_trip_survives_the_last_consumer_leaving(self):
        """Three readers of one block, then three supersessions: nobody may be cancelled."""
        self.fetch.release(0)
        readers = []
        for sid in ("s1", "s2", "s3"):
            out: list[bytes] = []
            gen = self.demand(0, BLOCK * 2, sid)
            self.assertEqual("ok", await drive(gen, out, 1))      # one shared block 0
            readers.append((sid, gen, out, self.parked(gen, out, 1)))
        await settle()

        self.assertEqual(1, self.fetch.count(1),
                         "three concurrent readers of one block paid for more than one trip")
        self.assertEqual(1, len([k for k in self.mgr._jobs if k[1] == 1]),
                         "one block grew more than one attempt")
        self.assertEqual([], self.fetch.cancelled)

        for sid, gen, out, task in readers[:2]:            # two sessions seek away
            away = self.demand(BLOCK * (70 if sid == "s1" else 75), BLOCK, sid)
            self.fetch.release(70, 75)
            self.assertEqual("ok", await drive(away, [], 1))
            await settle()
            self.assertEqual([], self.fetch.cancelled,
                             f"{sid} stopped a download other sessions still wanted")

        last_sid, _, _, last_task = readers[2]      # the last consumer of block 1 leaves
        away = self.demand(BLOCK * 80, BLOCK, last_sid)
        self.fetch.release(80)
        self.assertEqual("ok", await drive(away, [], 1))
        await settle()
        self.assertIn(1, self.fetch.cancelled,
                      "the shared attempt outlived the last reader that wanted it")

        late_out: list[bytes] = []
        late = self.parked(self.demand(BLOCK, BLOCK, "s4"), late_out, 1)
        self.fetch.release(1)
        self.fetch.let_die()
        results = await self.outcomes(last_task, *[task for _, _, _, task in readers[:2]],
                                      late)
        for sid, _, _, task in readers:
            self.assertEqual("ended", results[task],
                             f"reader {sid} was killed instead of stopping")
        self.assertEqual("ok", results[late], "the live session inherited the cancellation")
        self.assertEqual(data(BLOCK, BLOCK), b"".join(late_out))
        self.assertEqual(2, self.fetch.count(1),
                         "the reader arriving after the trip was stopped paid no fresh trip")
        self.assertEqual([], [k for k in self.mgr._jobs if k[1] == 1],
                         "the stopped attempt stayed in the queue")
        self.assertEqual([], [k for k in self.mgr._fetches_by_block if k[2] == 1],
                         "the stopped attempt stayed in the shared-fetch index")

    async def test_an_errored_attempt_leaves_the_queue_and_the_next_reader_pays_fresh(self):
        """A failed trip is dropped, not carried into whoever asks for the block next."""
        class ExplodingFetch(GatedFetch):
            def __init__(self):
                super().__init__()
                self.holds_death = False
                self.fail_first = True

            async def __call__(self, offset: int, length: int) -> bytes:
                if offset // BLOCK == 1 and self.fail_first:
                    self.fail_first = False
                    self.requests.append((offset, length))
                    raise RuntimeError("provider refused the block")
                return await super().__call__(offset, length)

        # No resume allowance: the failure ends that attempt at once.
        self.mgr = manager(error_retries=0, timeout_retries=0,
                           demand_wait_deadline_seconds=6.0,
                           block_resume_budget_seconds=5.0)
        self.fetch = ExplodingFetch()
        self.fetch.release(0, 2, 3, 4, 5)               # block 1 stays gated: it fails
        out: list[bytes] = []
        gen = self.demand(0, None, "s1")
        self.assertEqual("ok", await drive(gen, out, 1))
        await settle()
        self.assertEqual(1, self.fetch.count(1))
        self.assertEqual([], [k for k in self.mgr._jobs if k[1] == 1],
                         "a failed attempt stayed in the queue")
        self.assertEqual([], [k for k in self.mgr._fetches_by_block if k[2] == 1],
                         "a failed attempt stayed in the shared-fetch index")

        self.fetch.release(1)                           # the next trip may be served
        self.assertEqual("ok", await drive(gen, out, 1),
                         "the reader was killed by the failure of an earlier attempt")
        self.assertEqual(data(0, BLOCK * 2), b"".join(out))
        self.assertEqual(2, self.fetch.count(1),
                         "the failed attempt was reused instead of re-requested")


if __name__ == "__main__":
    unittest.main()
