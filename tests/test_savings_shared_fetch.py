"""Savings counter for fetch sharing, measured on the delivered ``.37`` path.

ROADMAP "Następnie 3" asks for transfer savings in GB and per cent for readers that share
one provider fetch. Before this series the only trace was the inequality
``provider_payload_bytes < client_bytes``, which the module docstring itself calls a bound
rather than an attribution: a task re-reading its own block, a task's own read-ahead and a
join across tasks all widen it the same way, and ``cache_hit_bytes`` sits inside
``client_bytes`` on top of that.

The ledger therefore books a saving at the one moment it is provable -- a reader was
*delivered* a block whose provider trip another reader's delivery already paid for -- and
not at the join, because a join is also what a failed fetch, an abandoned fetch, a
read-ahead block nobody reached and a retry after eviction look like from the outside.
``revsave-result.md`` P1-1..P1-3 are the three ways the attach-time version got that wrong,
and each has a test here.

Fake async fetch only - no Telegram, no network, no database, no media, no user data, no
flags touched, nothing activated.

Contract under test:
    one trip serving N readers
        -> N-1 joins booked, one block length each, on delivery;
    a shared fetch that fails, or that every reader abandons
        -> nothing booked: no byte was delivered, so nothing was saved;
    the reader whose request paid for the trip cancelling mid-fetch
        -> one saving for two served readers, not two;
    a read-ahead join the reader later needs as demand
        -> booked once; a read-ahead join it never reaches is not booked at all;
    production kwargs (``job_key == account_id``)
        -> a second playback session or a second transfer role proves the between-task
           subset; with neither, the bytes stay unattributed instead of reporting 0 %;
    two accounts, a pinned entry, an eviction-retry loop, a resident block
        -> the counter is untouched by all of them;
    the periodic record
        -> carries the fields in ``totals``, ``cumulative`` and ``delta``, once.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)
os.environ.setdefault("DATABASE_URL", "")

from resolver.telegram_stream import ParallelTelegramStreamManager, _Job
from resolver.transfer_metrics import get_transfer_metrics

KiB = 1024
BLOCK = 64 * KiB
BLOCKS = 8
TOTAL = BLOCK * BLOCKS
KEY = "tg:-100:7:4242:900001:524288"
SOURCE = bytes((offset // KiB) % 251 for offset in range(TOTAL))
SAVINGS_FIELDS = ("shared_fetch_joins", "shared_fetch_saved_bytes",
                  "shared_fetch_cross_task_bytes")


def _manager(**overrides) -> ParallelTelegramStreamManager:
    defaults = {
        "workers": 3,
        "global_workers": 9,
        "block_size": BLOCK,
        "read_ahead_bytes": 0,          # demand only: one block per reader per step
        "max_cache_bytes": 8 * BLOCK,
        "cache_ttl_seconds": 300.0,
        "download_timeout_seconds": 30.0,
        "timeout_retries": 0,
        "error_retries": 0,
    }
    defaults.update(overrides)
    return ParallelTelegramStreamManager(**defaults)


class SharedFetchSavingsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self.calls: list[tuple[int, int]] = []
        self.tasks: list[asyncio.Task] = []
        self.release = asyncio.Event()
        self.managers: list[ParallelTelegramStreamManager] = []

    async def asyncTearDown(self) -> None:
        self.release.set()
        for manager in self.managers:
            await manager.close()
        self.metrics.reset()

    def _totals(self) -> dict:
        return self.metrics.snapshot()["totals"]

    def _savings(self) -> tuple[int, int, int]:
        totals = self._totals()
        return tuple(totals[field] for field in SAVINGS_FIELDS)

    def _fetch(self, role: str = "playback", *, release=None, fail: bool = False):
        async def fetch(offset: int, length: int) -> bytes:
            self.calls.append((offset, length))
            await (release if release is not None else self.release).wait()
            if fail:
                raise RuntimeError("provider boom")
            self.metrics.add_provider_payload(length, role)
            return SOURCE[offset:offset + length]
        return fetch

    def _stream(self, manager, *, job_key: str, account_id: str = "acc-1",
                offset: int = 0, length: int = BLOCK, role: str = "playback",
                background: bool = False, release=None, fail: bool = False,
                session: str | None = None):
        kwargs = {"job_key": job_key, "account_id": account_id, "background": background}
        if session is not None:
            kwargs["playback_session_id"] = session
        return manager.stream(KEY, offset, length, TOTAL,
                             self._fetch(role, release=release, fail=fail), **kwargs)

    async def _read(self, manager, **kwargs) -> bytes:
        received = bytearray()
        async for chunk in self._stream(manager, **kwargs):
            received += chunk
        return bytes(received)

    def _open(self, manager, **kwargs) -> asyncio.Task:
        task = asyncio.create_task(self._read(manager, **kwargs))
        self.tasks.append(task)
        return task

    async def _settle(self, predicate, *, yields: int = 4000) -> bool:
        for _ in range(yields):
            if predicate():
                return True
            await asyncio.sleep(0)
        return predicate()

    @staticmethod
    def _job(manager, job_key: str, block: int):
        """The live trip for ``block`` under ``job_key``; the queue identity is not a task id."""
        for identity, blk in manager._jobs:
            if blk == block and identity.endswith(f"::{job_key}"):
                return manager._jobs[(identity, blk)]
        return None

    def _demand_members(self, manager) -> int:
        return sum(len(job.consumers) for job in manager._jobs.values())

    async def _readers_on_one_block(self, manager, keys, accounts=None,
                                    background: bool = False, role: str = "playback",
                                    sessions=None, **overrides):
        tasks = [
            self._open(
                manager, job_key=key,
                account_id=(accounts[index] if accounts else "acc-1"),
                background=background, role=role,
                session=(sessions[index] if sessions else None), **overrides)
            for index, key in enumerate(keys)
        ]
        ready = await self._settle(
            lambda: self._demand_members(manager) == len(keys) and len(self.calls) >= 1)
        self.assertTrue(ready, "the readers never reached the same block")
        return tasks

    # ------------------------------------------------------------------ one trip, N readers

    async def test_three_task_keys_book_two_cross_task_joins(self) -> None:
        # Three readers, one provider trip: two of them never made a request. A saving
        # is an avoided request, never traffic, so the traffic totals stay untouched.
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])

        self.assertEqual(len(self.calls), 1, "the provider was asked more than once")
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a trip that has delivered nothing yet booked a saving")
        self.assertEqual(self._totals()["provider_payload_bytes"], 0)
        self.assertEqual(self._totals()["client_bytes"], 0)

        self.release.set()
        for data in await asyncio.gather(*tasks):
            self.assertEqual(data, SOURCE[:BLOCK])
        self.assertEqual(self._savings(), (2, 2 * BLOCK, 2 * BLOCK),
                         "the booking moved when the bytes actually landed")

    async def test_savings_share_is_computed_against_would_be_traffic(self) -> None:
        # Three tasks, one trip: 2 of the 3 requests a non-sharing manager would have
        # made never happened. The denominator has to include the avoided bytes; against
        # ``client_bytes`` the same event reads as 66.7 % of traffic "saved", which
        # double-counts the serve the provider did pay.
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        self.release.set()
        await asyncio.gather(*tasks)

        totals = self._totals()
        saved = totals["shared_fetch_saved_bytes"]
        paid = totals["provider_payload_bytes"]
        self.assertEqual((paid, saved), (BLOCK, 2 * BLOCK))
        self.assertAlmostEqual(100 * saved / (paid + saved), 66.6667, places=4)

    # ------------------------------------------------ P1-1: a join that delivered nothing

    async def test_a_failed_shared_fetch_books_no_saving(self) -> None:
        """revsave P1-1: an attach-time ledger called a failed fetch a saving."""
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1"], fail=True)
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a join was booked before the fetch it depends on had an outcome")
        self.release.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(all(isinstance(outcome, RuntimeError) for outcome in outcomes),
                        f"the readers did not see the provider error: {outcomes}")
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a fetch that delivered nothing was booked as a saving")
        self.assertEqual(self._totals()["provider_payload_bytes"], 0)
        self.assertEqual(self._totals()["client_bytes"], 0)

    async def test_an_abandoned_shared_fetch_books_no_saving(self) -> None:
        """revsave P1-1: cancellation is not a byte the provider did not have to pay."""
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(manager, ["job-0", "job-1"])
        self.assertEqual(self._savings(), (0, 0, 0))
        for task in tasks:
            task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(all(isinstance(outcome, asyncio.CancelledError)
                            for outcome in outcomes), f"{outcomes}")
        self.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a trip nobody received was booked as a saving")
        self.assertEqual(self._totals()["client_bytes"], 0)

    async def test_cancelling_the_reader_that_paid_books_one_saving_not_two(self) -> None:
        """revsave P1-1: two readers served by the owner's paid trip saved one block."""
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        job = next(iter(manager._jobs.values()))
        self.assertEqual(self._savings(), (0, 0, 0),
                         "the join was booked at attach time, not on delivery")

        tasks[0].cancel()                        # the reader whose request paid for it
        await asyncio.gather(tasks[0], return_exceptions=True)
        self.assertFalse(job.fetch_task is None or job.fetch_task.cancelled(),
                         "cancelling the owner cancelled the shared fetch")
        self.release.set()
        served = await asyncio.gather(*tasks[1:], return_exceptions=True)
        for data in served:
            self.assertEqual(data, SOURCE[:BLOCK])

        # One trip paid one block and served two readers: without the trip those two
        # would have paid two, so exactly one request is proven avoided. Booking two
        # would credit the cancelled owner with a fetch that never happened.
        self.assertEqual(self._savings(), (1, BLOCK, BLOCK))
        totals = self._totals()
        self.assertEqual(totals["provider_payload_bytes"], BLOCK)
        self.assertEqual(totals["client_bytes"], 2 * BLOCK)

    async def test_cancelling_one_reader_neither_adds_nor_loses_the_saving(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        job = next(iter(manager._jobs.values()))

        tasks[0].cancel()                        # a joiner, not the one that opened it
        cancelled = await asyncio.gather(*tasks[:1], return_exceptions=True)
        self.assertIsInstance(cancelled[0], asyncio.CancelledError)
        self.assertFalse(job.fetch_task.cancelled(),
                         "cancelling one consumer cancelled the shared fetch")
        self.assertEqual(self._savings(), (0, 0, 0), "a cancel booked anything at all")
        self.assertEqual(len(self.calls), 1, "a cancelled reader started a second fetch")

        self.release.set()
        for index, data in enumerate(await asyncio.gather(*tasks[1:]), start=1):
            self.assertEqual(data, SOURCE[:BLOCK], f"reader {index} lost bytes to a cancel")
        # The owner plus one surviving joiner: one avoided request.
        self.assertEqual(self._savings(), (1, BLOCK, BLOCK))

    # ------------------------------------------ P1-2: read-ahead joins and the retry loop

    async def test_a_read_ahead_join_the_reader_reaches_is_booked_once(self) -> None:
        """revsave P1-2: sharing first entered in read-ahead vanished from the ledger."""
        manager = _manager(read_ahead_bytes=4 * BLOCK)
        self.managers.append(manager)
        gated, open_now = asyncio.Event(), asyncio.Event()
        open_now.set()
        owner = self._open(manager, job_key="job-b", offset=BLOCK, release=gated)
        await self._settle(lambda: len(self.calls) == 1)
        ahead = self._open(manager, job_key="job-a", offset=0, length=2 * BLOCK,
                           release=open_now)
        # A's read-ahead joins B's in-flight trip, then A's own demand pass finds it.
        joined = await self._settle(lambda: any(
            len(job.demand_consumers) == 2 for job in manager._jobs.values()))
        self.assertTrue(joined, "A never attached to B's trip as demand")
        gated.set()
        self.assertEqual(await asyncio.gather(ahead, owner),
                         [SOURCE[0:2 * BLOCK], SOURCE[BLOCK:2 * BLOCK]])

        # Three block reads over two trips: one request never happened, and the gap
        # between client and payload is now attributed instead of left dangling.
        totals = self._totals()
        self.assertEqual(self._savings(), (1, BLOCK, BLOCK))
        self.assertEqual(totals["provider_payload_bytes"], 2 * BLOCK)
        self.assertEqual(totals["client_bytes"], 3 * BLOCK)
        self.assertEqual(totals["client_bytes"] - totals["provider_payload_bytes"],
                         totals["shared_fetch_saved_bytes"])

    async def test_a_read_ahead_join_the_reader_never_reaches_books_nothing(self) -> None:
        """revsave P1-1 on the read-ahead path: an ahead join that is abandoned saves nothing.

        A's window pulls four ahead trips into the queue, B's demand pass joins one of
        them, and B walks away before a single byte of that trip is delivered.  The trip
        still costs the provider the same one block for A, so no request was avoided and
        the ledger must stay at zero - which is exactly where the attach-time version
        booked a join.
        """
        manager = _manager(read_ahead_bytes=4 * BLOCK)
        self.managers.append(manager)
        owner = self._open(manager, job_key="job-a", account_id="acc-1", length=5 * BLOCK)
        scheduled = await self._settle(lambda: self._job(manager, "job-a", 2) is not None)
        self.assertTrue(scheduled, "the read-ahead never scheduled an ahead block")

        joined = self._open(manager, job_key="job-b", account_id="acc-1",
                            offset=2 * BLOCK, length=BLOCK)
        attached = await self._settle(
            lambda: bool(self._job(manager, "job-a", 2).demand_consumers))
        self.assertTrue(attached, "B never joined A's read-ahead trip for its block")

        joined.cancel()
        outcome = await asyncio.gather(joined, return_exceptions=True)
        self.assertEqual(type(outcome[0]).__name__, "CancelledError")
        self.assertEqual(self._savings(), (0, 0, 0),
                         "an abandoned read-ahead join booked a saving")

        self.release.set()
        self.assertEqual(await owner, SOURCE[0:5 * BLOCK])
        self.assertIn((2 * BLOCK, BLOCK), self.calls,
                      "the ahead block B joined was never fetched, so nothing was proven")
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a trip that only A was served booked a join once it landed")

    async def test_a_resident_block_is_a_cache_hit_not_a_sharing_saving(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        self.release.set()
        first = await self._read(manager, job_key="job-0")
        self.assertEqual(first, SOURCE[:BLOCK])
        self.assertEqual(self._savings(), (0, 0, 0),
                         "the first reader created the fetch, it saved nothing")

        second = await self._read(manager, job_key="job-1")
        self.assertEqual(second, SOURCE[:BLOCK])

        self.assertEqual(self._savings(), (0, 0, 0),
                         "a repeat read of resident bytes was booked as sharing")
        self.assertGreater(self._totals()["cache_hit_bytes"], 0,
                           "the repeat read did not land where the cache fields say it should")
        self.assertEqual(len(self.calls), 1)

    async def test_a_second_pass_over_the_same_job_books_one_saving_per_reader(self) -> None:
        # The eviction-retry loop can hand ``stream`` the same job twice for one reader
        # (and one reader can be served by two different trips). The ledger keys itself
        # on the delivered reader, so neither path can book a reader twice for one trip.
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        job = next(iter(manager._jobs.values()))
        self.release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(self._savings(), (2, 2 * BLOCK, 2 * BLOCK))

        before = self._savings()
        for token in list(job.shared_served):            # replay every delivery
            manager._book_shared_serve(job, token, False, ("acc-1", "playback", "job-0", None))
        self.assertEqual(self._savings(), before, "a re-delivered reader was booked twice")

    # ---------------------------------------------------------------- account isolation

    async def test_a_second_account_pays_its_way_and_books_nothing_extra(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"],
            accounts=["acc-1", "acc-2", "acc-1"])

        self.assertEqual(len(self.calls), 2, "a fetch crossed accounts")
        self.assertEqual(self._savings(), (0, 0, 0),
                         f"nothing is booked before a byte lands: {self._totals()}")

        self.release.set()
        for data in await asyncio.gather(*tasks):
            self.assertEqual(data, SOURCE[:BLOCK])
        self.assertEqual(self._savings(), (1, BLOCK, BLOCK),
                         "only the acc-1 rejoin skipped a fetch")
        self.assertEqual(self._totals()["provider_payload_bytes"], 2 * BLOCK)

    # --------------------------------------- P1-3: task identity under production kwargs

    async def test_production_kwargs_still_book_nothing_that_was_not_delivered(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["acc-1", "acc-1"], fail=True)
        self.assertEqual(self._savings(), (0, 0, 0))
        self.release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(self._savings(), (0, 0, 0),
                         "the production shape booked a failed trip")

    async def test_production_kwargs_two_sessions_book_cross_task(self) -> None:
        """revsave P1-3: with ``job_key == account_id`` the old key test was always false."""
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["acc-1", "acc-1"], sessions=["sess-1", "sess-2"])
        self.assertEqual(self._savings(), (0, 0, 0), "booked before delivery again")
        self.release.set()
        for data in await asyncio.gather(*tasks):
            self.assertEqual(data, SOURCE[:BLOCK])

        self.assertEqual(len(self.calls), 1, "the two viewers did not share one trip")
        self.assertEqual(self._savings(), (1, BLOCK, BLOCK),
                         "two named sessions are provable between-task sharing")

    async def test_production_kwargs_viewer_and_background_book_cross_task(self) -> None:
        # The transfer task fills a window the viewer is asking for too: one trip, two
        # different roles, so the between-task claim needs no new identifier anywhere.
        manager = _manager()
        self.managers.append(manager)
        back = self._open(manager, job_key="acc-1", background=True, role="background")
        await self._settle(lambda: len(self.calls) == 1)
        viewer = self._open(manager, job_key="acc-1", session="sess-1")
        joined = await self._settle(lambda: any(
            len(job.consumers) == 2 for job in manager._jobs.values()))
        self.assertTrue(joined, "the viewer never joined the transfer task's trip")
        self.assertEqual(self._savings(), (0, 0, 0))
        self.release.set()
        await asyncio.gather(back, viewer)

        joins, saved, cross = self._savings()
        self.assertEqual((joins, saved), (1, BLOCK))
        self.assertEqual(cross, BLOCK,
                         "a viewer and a transfer task on one trip are different tasks")
        totals = self._totals()
        self.assertEqual(totals["provider_payload_bytes"], BLOCK)
        self.assertEqual(totals["client_bytes"], 2 * BLOCK)

    async def test_unprovable_task_identity_stays_unattributed_not_zero(self) -> None:
        # One job_key, no session: sharing happened, but nothing in the manager proves a
        # second task. Those bytes must remain outside the cross-task figure so the
        # report can call the between-task share "not measured" rather than 0 %.
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["acc-1", "acc-1", "acc-1"], sessions=[None, None, None])
        self.release.set()
        await asyncio.gather(*tasks)

        joins, saved, cross = self._savings()
        self.assertEqual((joins, saved), (2, 2 * BLOCK))
        self.assertEqual(cross, 0)
        self.assertEqual(saved - cross, 2 * BLOCK,
                         "the unattributed remainder must be reportable as such")

    # ------------------------------------------------------- pinned entry and byte budget

    async def test_pinned_entries_and_byte_pressure_do_not_move_the_counter(self) -> None:
        manager = _manager(max_cache_bytes=2 * BLOCK)
        self.managers.append(manager)
        self.release.set()
        held = manager.stream(KEY, 0, BLOCK, TOTAL, self._fetch(),
                              job_key="job-holder", account_id="acc-1")
        first = await held.__anext__()          # suspended at the yield, holding its pin
        self.assertEqual(first, SOURCE[:BLOCK])
        pinned = manager._cache.get((KEY, 0))
        self.assertIsNotNone(pinned)
        self.assertGreaterEqual(pinned.pinned_count, 1)

        others = await asyncio.gather(*[
            self._read(manager, job_key=f"job-{index}", offset=BLOCK, length=3 * BLOCK)
            for index in range(1, 4)
        ])
        for data in others:
            self.assertEqual(data, SOURCE[BLOCK:4 * BLOCK])

        # Four blocks, three concurrent readers, a 2-block ceiling: every booked byte is
        # one whole delivered block, never a chunk of the hot loop.
        joins, saved, cross = self._savings()
        self.assertGreater(joins, 0)
        self.assertEqual(saved, joins * BLOCK,
                         "a join was booked for something other than one whole block")
        self.assertEqual(cross, saved, "distinct job_keys are cross-task by definition")
        self.assertIn((KEY, 0), manager._cache,
                      "an entry pinned by a live reader was evicted")
        resident = sum(len(entry.data) for entry in manager._cache.values())
        self.assertLessEqual(resident, 2 * BLOCK)
        await held.aclose()

    # ----------------------------------------------------------------------- role buckets

    async def test_background_and_playback_savings_stay_in_their_own_buckets(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"], sessions=["s-0", "s-1", "s-2"])
        self.release.set()
        await asyncio.gather(*tasks)

        snap = self.metrics.snapshot()
        self.assertEqual(snap["background"]["shared_fetch_joins"], 0)
        self.assertEqual(snap["playback"]["shared_fetch_saved_bytes"], 2 * BLOCK)
        self.assertEqual(snap["playback"]["shared_fetch_cross_task_bytes"], 2 * BLOCK)

        background = _manager()
        self.managers.append(background)
        tasks = await self._readers_on_one_block(
            background, ["bg-0", "bg-1", "bg-2"], background=True, role="background")
        self.release.set()
        await asyncio.gather(*tasks)

        snap = self.metrics.snapshot()
        self.assertEqual(snap["background"]["shared_fetch_joins"], 2)
        self.assertEqual(snap["background"]["shared_fetch_saved_bytes"], 2 * BLOCK)
        self.assertEqual(snap["background"]["shared_fetch_cross_task_bytes"], 2 * BLOCK)
        self.assertEqual(snap["totals"]["shared_fetch_saved_bytes"], 4 * BLOCK)

    # --------------------------------------------------------------------- report shape

    async def test_periodic_record_exposes_the_savings_fields(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        self.release.set()
        await asyncio.gather(*tasks)

        record = self.metrics.period_log_record()
        for key in SAVINGS_FIELDS:
            self.assertIn(key, record["cumulative"])
            self.assertIn(key, record["delta"])
            self.assertIn(key, record["playback"])
            self.assertEqual(record["delta"][key], record["cumulative"][key])
        self.assertEqual(record["cumulative"]["shared_fetch_saved_bytes"], 2 * BLOCK)

        # The next window must not repeat an old saving: these are cumulative counters,
        # so the delta is the only additive view, and ``cumulative`` must never be summed.
        record = self.metrics.period_log_record()
        self.assertEqual(record["delta"]["shared_fetch_saved_bytes"], 0)
        self.assertEqual(record["cumulative"]["shared_fetch_saved_bytes"], 2 * BLOCK)

    async def test_reset_clears_the_savings_counters(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        self.release.set()
        await asyncio.gather(*tasks)
        self.assertGreater(self._totals()["shared_fetch_saved_bytes"], 0)
        self.metrics.reset()
        self.assertEqual(self._totals()["shared_fetch_saved_bytes"], 0)
        self.assertEqual(self._totals()["shared_fetch_joins"], 0)

    async def test_savings_never_appear_in_the_traffic_fields(self) -> None:
        # Guard the invariant the module docstring promises: booked savings are absent
        # from payload and client totals, so summing categories cannot overlap.
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._readers_on_one_block(
            manager, ["job-0", "job-1", "job-2"])
        self.release.set()
        await asyncio.gather(*tasks)

        totals = self._totals()
        joins, saved, cross = self._savings()
        self.assertEqual((joins, saved, cross), (2, 2 * BLOCK, 2 * BLOCK))
        # One trip paid, three readers served: this is the ``payload < client`` gap that
        # used to be the only trace of sharing. It stays untouched - the new fields count
        # the avoided requests themselves, so no category is double-booked.
        self.assertEqual(totals["provider_payload_bytes"], BLOCK)
        self.assertEqual(totals["client_bytes"], 3 * BLOCK)
        self.assertEqual(totals["client_bytes"] - totals["provider_payload_bytes"], saved)
        self.assertLessEqual(totals["provider_dropped_bytes"],
                             totals["provider_payload_bytes"])
        self.assertLessEqual(cross, saved)
        self.assertLessEqual(totals["cache_hit_bytes"], totals["client_bytes"])

    async def test_the_ledger_books_a_delivered_block_not_a_chunk(self) -> None:
        # The counter sits on the block boundary, off the chunk loop: five readers of one
        # trip book four block-length savings no matter how the bytes were sliced, a
        # repeat pass over the same reader books nothing, and a cache-path delivery is
        # never a sharing saving.
        manager = _manager()
        self.managers.append(manager)

        async def fetch(offset: int, length: int) -> bytes:
            return SOURCE[offset:offset + length]

        job = _Job("acc-1", 0, 0, BLOCK, fetch, priority=0, cache_key=KEY,
                   account_id="acc-1")
        tokens = [object() for _ in range(5)]
        signatures = [("acc-1", "playback", f"job-{index}", f"sess-{index}")
                      for index in range(5)]
        for token, signature in zip(tokens, signatures):
            manager._book_shared_serve(job, token, False, signature)
        self.assertEqual(self._savings(), (4, 4 * BLOCK, 4 * BLOCK))
        self.assertEqual(job.length, BLOCK, "a job must be one block for the unit to hold")

        for token, signature in zip(tokens, signatures):        # replayed deliveries
            manager._book_shared_serve(job, token, False, signature)
            manager._book_shared_serve(job, token, True, signature)   # cache path
        self.assertEqual(self._savings(), (4, 4 * BLOCK, 4 * BLOCK),
                         "a re-delivery or a cache-path serve widened the ledger")
        self.metrics.reset()
        lone = _Job("acc-1", 1, BLOCK, BLOCK, fetch, priority=0, cache_key=KEY,
                    account_id="acc-1")
        manager._book_shared_serve(lone, object(), False, ("acc-1", "playback", "job-0", None))
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a trip serving one reader saved a request nobody skipped")


class PrefetchJoinLandedInTheCacheTest(unittest.IsolatedAsyncioTestCase):
    """verifyfix P1-2: a read-ahead join whose block landed before the demand pass.

    The ledger books on delivery, and here the delivery reached the joiner through the
    cached branch of ``_acquire_block``: its own job had already finished, so the branch
    handed back ``job=None`` and ``_book_shared_serve`` refused a ``from_cache`` serve.
    The avoided request disappeared from the ledger while every traffic field stayed
    correct, so the report published a measured ``0`` for a trip that provably served two
    readers.  One 1 KiB block size keeps every number below exact:

        two readers, three 1 KiB reads, two provider requests
            -> one join of 1024 B booked, 1024 / (2048 + 1024) = 33.3333 %;
        a third reader that meets the same resident block
            -> still a cache hit and nothing on the ledger;
        a trip that fails after the join
            -> nothing booked, the joiner pays for its own request;
        a joiner cancelled before its demand pass
            -> nothing booked for a block nobody was served.

    Fake async fetch only - no Telegram, no network, no database, no media, no user data.
    """

    BLOCK = KiB
    BLOCKS = 8
    TOTAL = BLOCK * BLOCKS
    KEY = f"tg:-100:7:4242:900001:{BLOCK * BLOCKS}"
    SRC = bytes(index % 251 for index in range(BLOCK * BLOCKS))

    async def asyncSetUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self.calls: list[tuple[int, int]] = []
        self.managers: list[ParallelTelegramStreamManager] = []

    async def asyncTearDown(self) -> None:
        for manager in self.managers:
            await manager.close()
        self.metrics.reset()

    def _totals(self) -> dict:
        return self.metrics.snapshot()["totals"]

    def _savings(self) -> tuple[int, int, int]:
        totals = self._totals()
        return tuple(totals[field] for field in SAVINGS_FIELDS)

    def _manager(self) -> ParallelTelegramStreamManager:
        manager = ParallelTelegramStreamManager(
            workers=3,
            global_workers=9,
            block_size=self.BLOCK,
            read_ahead_bytes=4 * self.BLOCK,
            max_cache_bytes=self.BLOCKS * self.BLOCK,
            cache_ttl_seconds=300.0,
            download_timeout_seconds=10.0,
            timeout_retries=0,
            error_retries=0,
        )
        self.managers.append(manager)
        return manager

    def _fetch(self, gate: asyncio.Event, *, fail: bool = False):
        async def fetch(offset: int, length: int) -> bytes:
            self.calls.append((offset, length))
            await gate.wait()
            if fail:
                raise RuntimeError("provider boom")
            self.metrics.add_provider_payload(length, "playback")
            return self.SRC[offset:offset + length]
        return fetch

    def _stream(self, manager, session: str, *, offset: int, length: int, fetch):
        # The production shape: one account is one job key, the viewer sessions differ.
        return manager.stream(self.KEY, offset, length, self.TOTAL, fetch,
                              job_key="acc-1", account_id="acc-1", background=False,
                              playback_session_id=session)

    async def _settle(self, predicate, *, yields: int = 4000) -> bool:
        for _ in range(yields):
            if predicate():
                return True
            await asyncio.sleep(0)
        return predicate()

    async def _drain(self, stream) -> bytes:
        data = bytearray()
        async for chunk in stream:
            data += chunk
        return bytes(data)

    async def _payer_joins_then_lands(self, manager, gate, payer):
        """Reader A attaches to B's in-flight trip, B finishes first, A's demand is a hit."""
        open_now = asyncio.Event()
        open_now.set()
        joiner = self._stream(manager, "sess-aaa1111", offset=0,
                              length=2 * self.BLOCK, fetch=self._fetch(open_now))
        self.assertEqual(await anext(joiner), self.SRC[0:self.BLOCK])
        joined = await self._settle(lambda: any(
            len(job.consumers) == 2 and len(job.demand_consumers) == 1
            for job in manager._jobs.values()))
        self.assertTrue(joined, "A's read-ahead never attached to B's trip")
        gate.set()
        self.assertEqual(await payer, self.SRC[self.BLOCK:2 * self.BLOCK])
        landed = await self._settle(lambda: not manager._jobs)
        self.assertTrue(landed, "the finished trip stayed registered")
        return joiner

    async def test_a_landed_prefetch_join_is_booked_once(self) -> None:
        manager = self._manager()
        gate = asyncio.Event()
        payer = asyncio.create_task(self._drain(
            self._stream(manager, "sess-bbb2222", offset=self.BLOCK,
                         length=self.BLOCK, fetch=self._fetch(gate))))
        self.assertTrue(await self._settle(lambda: len(self.calls) == 1),
                        "B's trip never started")
        joiner = await self._payer_joins_then_lands(manager, gate, payer)

        self.assertEqual(await anext(joiner), self.SRC[self.BLOCK:2 * self.BLOCK])
        with self.assertRaises(StopAsyncIteration):
            await anext(joiner)

        # Three block reads served out of two provider requests: the third request never
        # happened, so exactly one join of one block length is what was saved.
        self.assertEqual(self.calls, [(self.BLOCK, self.BLOCK), (0, self.BLOCK)])
        totals = self._totals()
        joins, saved, cross = self._savings()
        self.assertEqual((joins, saved, cross), (1, self.BLOCK, self.BLOCK))
        self.assertEqual(totals["provider_payload_bytes"], 2 * self.BLOCK)
        self.assertEqual(totals["client_bytes"], 3 * self.BLOCK)
        self.assertEqual(totals["client_bytes"] - totals["provider_payload_bytes"], saved)
        # The report denominator is would-be traffic, so 1024 B of 3072 B is the honest
        # share for this window - the number the cached branch used to publish as 0.
        self.assertAlmostEqual(100 * saved / (totals["provider_payload_bytes"] + saved),
                               33.3333, places=4)
        self.assertLessEqual(cross, saved)
        self.assertLessEqual(totals["cache_hit_bytes"], totals["client_bytes"])

    async def test_a_later_reader_of_the_same_resident_block_books_nothing(self) -> None:
        manager = self._manager()
        gate = asyncio.Event()
        payer = asyncio.create_task(self._drain(
            self._stream(manager, "sess-bbb2222", offset=self.BLOCK,
                         length=self.BLOCK, fetch=self._fetch(gate))))
        self.assertTrue(await self._settle(lambda: len(self.calls) == 1))
        joiner = await self._payer_joins_then_lands(manager, gate, payer)
        await anext(joiner)
        before = self._savings()
        self.assertEqual(before, (1, self.BLOCK, self.BLOCK))

        # A reader that never attached to the trip finds the same resident bytes: reuse,
        # not a second saving for a request that was already avoided.
        open_now = asyncio.Event()
        open_now.set()
        late = await self._drain(self._stream(
            manager, "sess-ccc3333", offset=self.BLOCK, length=self.BLOCK,
            fetch=self._fetch(open_now)))
        self.assertEqual(late, self.SRC[self.BLOCK:2 * self.BLOCK])
        self.assertEqual(self._savings(), before,
                         "an ordinary cache hit was booked as sharing")
        self.assertEqual(len(self.calls), 2, "the cached reader asked the provider again")
        self.assertEqual(self._totals()["client_bytes"], 4 * self.BLOCK)

    async def test_a_trip_that_fails_after_the_join_books_nothing(self) -> None:
        manager = self._manager()
        gate = asyncio.Event()
        payer = asyncio.create_task(self._drain(
            self._stream(manager, "sess-bbb2222", offset=self.BLOCK,
                         length=self.BLOCK, fetch=self._fetch(gate, fail=True))))
        self.assertTrue(await self._settle(lambda: len(self.calls) == 1))
        open_now = asyncio.Event()
        open_now.set()
        joiner = self._stream(manager, "sess-aaa1111", offset=0,
                              length=2 * self.BLOCK, fetch=self._fetch(open_now))
        self.assertEqual(await anext(joiner), self.SRC[0:self.BLOCK])
        joined = await self._settle(lambda: any(
            len(job.consumers) == 2 for job in manager._jobs.values()))
        self.assertTrue(joined, "A's read-ahead never attached to B's trip")

        gate.set()
        with self.assertRaises(RuntimeError):
            await payer
        # No byte of that trip was ever delivered, so A's demand has to pay its own
        # request and the ledger stays empty instead of crediting a phantom join.
        self.assertEqual(await self._drain(joiner), self.SRC[self.BLOCK:2 * self.BLOCK])
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a failed trip that A refetched booked a saving")
        self.assertEqual(self.calls, [(self.BLOCK, self.BLOCK), (0, self.BLOCK),
                                      (self.BLOCK, self.BLOCK)])

    async def test_a_joiner_cancelled_before_its_demand_books_nothing(self) -> None:
        manager = self._manager()
        gate = asyncio.Event()
        payer = asyncio.create_task(self._drain(
            self._stream(manager, "sess-bbb2222", offset=self.BLOCK,
                         length=self.BLOCK, fetch=self._fetch(gate))))
        self.assertTrue(await self._settle(lambda: len(self.calls) == 1))
        open_now = asyncio.Event()
        open_now.set()
        joiner_task = asyncio.create_task(self._drain(
            self._stream(manager, "sess-aaa1111", offset=0,
                         length=2 * self.BLOCK, fetch=self._fetch(open_now))))
        served = await self._settle(
            lambda: self._totals()["client_bytes"] == self.BLOCK and len(self.calls) == 2)
        self.assertTrue(served, "A was never served its own first block")
        # A's demand pass now waits on B's in-flight trip; the gate is still shut, so no
        # byte of that trip can have reached A before the cancellation below.
        joined = await self._settle(lambda: any(
            len(job.consumers) == 2 for job in manager._jobs.values()))
        self.assertTrue(joined, "A never attached to B's in-flight trip")

        # A walks away while the block it joined is still in flight: nothing of that trip
        # was delivered to A, so B's completion is one reader served, not a saving.
        joiner_task.cancel()
        outcome = await asyncio.gather(joiner_task, return_exceptions=True)
        self.assertEqual(type(outcome[0]).__name__, "CancelledError")
        self.assertEqual(self._savings(), (0, 0, 0),
                         "a join nobody reached booked a saving")
        gate.set()
        self.assertEqual(await payer, self.SRC[self.BLOCK:2 * self.BLOCK])
        self.assertEqual(self._savings(), (0, 0, 0),
                         "the surviving single-reader trip booked a join")
        self.assertEqual(len(self.calls), 2, "cancelling A changed what the provider paid")

if __name__ == "__main__":
    unittest.main()
