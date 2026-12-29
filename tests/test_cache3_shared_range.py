"""Three consumers of one range arriving under three different ``job_key``.

Etap 3 counted the duplicates but never reproduced them on a demand path: the 72 h
RANGE_PROBE sample attributed 3.270 GB of repeated bytes, 92.1 % inside one task, and the
between-task residue was 75 resolver requests for 24 unique blocks. What is left is this
shape - one aligned block wanted at the same instant by readers the manager tracks under
different keys, because ``_jobs`` is keyed by ``(job_key, block)`` while the bytes live
under ``(key, block)``.

Fake async fetch only - no Telegram, no network, no database, no media, no flags touched.

Contract under test:
    three concurrent readers of one block under three job_key in one authorized account
        -> the provider is asked for that block once;
    cancelling one of them mid-flight
        -> the other two still receive every byte and no second fetch starts;
    the byte budget
        -> bounded by the bytes actually held, and a block a live reader pinned is never
           evicted to pay for another one;
    two different accounts
        -> the collapsing stops at the account boundary.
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

from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics

KiB = 1024
BLOCK = 64 * KiB
BLOCKS = 8
TOTAL = BLOCK * BLOCKS
KEY = "tg:-100:7:4242:900001:524288"
SOURCE = bytes((offset // KiB) % 251 for offset in range(TOTAL))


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


class SharedRangeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self.calls: list[tuple[int, int]] = []
        self.release = asyncio.Event()
        self.managers: list[ParallelTelegramStreamManager] = []

    async def asyncTearDown(self) -> None:
        self.release.set()
        for manager in self.managers:
            await manager.close()
        self.metrics.reset()

    def _fetch(self, role: str = "playback", *, gate: bool = True):
        """Stand-in for ``_make_metered_fetch``: counts arrivals, meters delivered bytes."""
        async def fetch(offset: int, length: int) -> bytes:
            self.calls.append((offset, length))
            if gate:
                await self.release.wait()
            self.metrics.add_provider_payload(length, role)
            return SOURCE[offset:offset + length]
        return fetch

    async def _read(self, manager, *, job_key: str, account_id: str | None = None,
                    offset: int = 0, length: int = BLOCK, role: str = "playback",
                    background: bool = False) -> bytes:
        received = bytearray()
        kwargs = {"job_key": job_key, "background": background}
        if account_id is not None:
            kwargs["account_id"] = account_id
        async for chunk in manager.stream(
            KEY, offset, length, TOTAL, self._fetch(role), **kwargs
        ):
            received += chunk
        return bytes(received)

    async def _settle(self, predicate, *, yields: int = 400) -> bool:
        """Spin the loop until ``predicate`` holds - no wall-clock waits, no sleeps."""
        for _ in range(yields):
            if predicate():
                return True
            await asyncio.sleep(0)
        return predicate()

    def _demand_members(self, manager) -> int:
        return sum(len(job.consumers) for job in manager._jobs.values())

    async def _three_readers_on_one_block(self, manager, accounts):
        tasks = [
            asyncio.create_task(self._read(
                manager, job_key=f"job-{index}", account_id=accounts[index]))
            for index in range(3)
        ]
        ready = await self._settle(
            lambda: self._demand_members(manager) == 3 and len(self.calls) >= 1)
        self.assertTrue(ready, "the three readers never reached the same block")
        return tasks

    # ----------------------------------------------------------------- sharing

    async def test_three_job_keys_of_one_block_cost_the_provider_once(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._three_readers_on_one_block(manager, ["acc-1"] * 3)

        self.assertEqual(self.calls, [(0, BLOCK)],
                         f"the provider delivered one block {len(self.calls)} times")

        self.release.set()
        for index, data in enumerate(await asyncio.gather(*tasks)):
            self.assertEqual(data, SOURCE[:BLOCK], f"reader {index} got wrong bytes")

        totals = self.metrics.snapshot()["totals"]
        self.assertEqual(totals["provider_payload_bytes"], BLOCK)
        self.assertEqual(totals["client_bytes"], 3 * BLOCK)
        self.assertEqual(totals["cache_hit_bytes"], 0)
        # The saved mass is the reason for the measurement: two readers received bytes
        # the provider paid for once.
        self.assertEqual(totals["client_bytes"] - totals["provider_payload_bytes"],
                         2 * BLOCK)

    async def test_readers_of_a_whole_window_share_every_block_in_it(self) -> None:
        manager = _manager(max_cache_bytes=16 * BLOCK)
        self.managers.append(manager)
        tasks = [
            asyncio.create_task(self._read(
                manager, job_key=f"job-{index}", account_id="acc-1",
                offset=0, length=4 * BLOCK))
            for index in range(3)
        ]
        self.release.set()
        for data in await asyncio.gather(*tasks):
            self.assertEqual(data, SOURCE[:4 * BLOCK])

        self.assertEqual(sorted(offset for offset, _ in self.calls),
                         [0, BLOCK, 2 * BLOCK, 3 * BLOCK],
                         f"a 4-block window cost {len(self.calls)} fetches")
        totals = self.metrics.snapshot()["totals"]
        self.assertEqual(totals["provider_payload_bytes"], 4 * BLOCK)
        self.assertEqual(totals["client_bytes"], 12 * BLOCK)

    async def test_a_prefetched_block_is_not_fetched_again_by_a_viewer(self) -> None:
        # Background read-ahead and viewer demand are separate job keys on the same
        # account; the block on its way must serve the viewer that arrives for it.
        manager = _manager(read_ahead_bytes=4 * BLOCK, workers=3, global_workers=9)
        self.managers.append(manager)
        self.release.set()
        background, viewer = await asyncio.gather(
            self._read(manager, job_key="bg-1", account_id="acc-1",
                       offset=0, length=4 * BLOCK, role="background", background=True),
            self._read(manager, job_key="view-1", account_id="acc-1",
                       offset=0, length=4 * BLOCK),
        )
        self.assertEqual(background, SOURCE[:4 * BLOCK])
        self.assertEqual(viewer, SOURCE[:4 * BLOCK])
        offsets = sorted(offset for offset, _ in self.calls)
        self.assertEqual(len(self.calls), len(set(offsets)),
                         f"block fetched twice: {self.calls}")
        self.assertLessEqual(self.metrics.snapshot()["totals"]["provider_payload_bytes"],
                             4 * BLOCK)

    # ------------------------------------------------------------ cancellation

    async def test_cancelling_one_reader_leaves_the_other_two_intact(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._three_readers_on_one_block(manager, ["acc-1"] * 3)
        self.assertEqual(len(self.calls), 1)
        job = next(iter(manager._jobs.values()))

        tasks[0].cancel()
        cancelled = await asyncio.gather(*tasks[:1], return_exceptions=True)
        self.assertIsInstance(cancelled[0], asyncio.CancelledError)

        # Walking away from one window must not interrupt the transfer others need.
        self.assertIsNotNone(job.fetch_task)
        self.assertFalse(job.fetch_task.cancelled(),
                         "cancelling one consumer cancelled the shared fetch")
        self.assertEqual(len(self.calls), 1, "a cancelled reader started a second fetch")
        self.assertTrue(job.consumers, "the remaining readers lost the job")

        self.release.set()
        for index, data in enumerate(await asyncio.gather(*tasks[1:]), start=1):
            self.assertEqual(data, SOURCE[:BLOCK], f"reader {index} lost bytes to a cancel")
        self.assertEqual(self.metrics.snapshot()["totals"]["provider_payload_bytes"],
                         BLOCK)

    async def test_the_last_reader_to_leave_does_stop_the_fetch(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._three_readers_on_one_block(manager, ["acc-1"] * 3)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        stopped = await self._settle(
            lambda: all(job.fetch_task is None or job.fetch_task.cancelled()
                        for job in manager._jobs.values()) and not manager._jobs)
        self.release.set()
        self.assertTrue(stopped, "nobody leaving left a fetch running")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.metrics.snapshot()["totals"]["provider_payload_bytes"], 0)

    # -------------------------------------------------------- actual byte budget

    async def test_the_byte_budget_bounds_bytes_actually_held(self) -> None:
        # Two blocks of budget, four blocks of window, three readers: the ceiling has to
        # hold against the bytes really stored, not against a nominal count.
        manager = _manager(max_cache_bytes=2 * BLOCK)
        self.managers.append(manager)
        self.release.set()
        for data in await asyncio.gather(*[
            self._read(manager, job_key=f"job-{index}", account_id="acc-1",
                       offset=0, length=4 * BLOCK)
            for index in range(3)
        ]):
            self.assertEqual(data, SOURCE[:4 * BLOCK])

        resident = sum(len(entry.data) for entry in manager._cache.values())
        self.assertEqual(resident, manager._current_cache_bytes,
                         "the ledger drifted from the bytes actually held")
        self.assertLessEqual(resident, 2 * BLOCK,
                             "the cache held more bytes than its budget allows")
        self.assertLessEqual(len(self.calls), 6,
                             f"pressure turned into re-fetches: {self.calls}")

    async def test_a_block_a_live_reader_pinned_is_never_evicted(self) -> None:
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
            self._read(manager, job_key=f"job-{index}", account_id="acc-1",
                       offset=BLOCK, length=3 * BLOCK)
            for index in range(1, 4)
        ])
        for data in others:
            self.assertEqual(data, SOURCE[BLOCK:4 * BLOCK])

        self.assertIn((KEY, 0), manager._cache,
                      "an entry pinned by a live reader was evicted")
        self.assertIs(manager._cache[(KEY, 0)], pinned)
        resident = sum(len(entry.data) for entry in manager._cache.values())
        self.assertLessEqual(resident, 2 * BLOCK)
        await held.aclose()

    # ---------------------------------------------------- account isolation (neg.)

    async def test_two_accounts_are_never_coalesced(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        tasks = await self._three_readers_on_one_block(
            manager, ["acc-1", "acc-2", "acc-1"])

        # One fetch per (account, block): the same account collapses, the other pays its
        # own way, and the two never share an attempt.
        self.assertEqual(len(self.calls), 2, f"a fetch crossed accounts: {self.calls}")
        self.assertEqual({job.account_id for job in manager._jobs.values()},
                         {"acc-1", "acc-2"})
        for account in ("acc-1", "acc-2"):
            held = [job for job in manager._jobs.values() if job.account_id == account]
            self.assertEqual(len(held), 1, f"{account} kept {len(held)} attempts")
            self.assertEqual(len(held[0].consumers), 2 if account == "acc-1" else 1)

        self.release.set()
        for data in await asyncio.gather(*tasks):
            self.assertEqual(data, SOURCE[:BLOCK])
        self.assertEqual(self.metrics.snapshot()["totals"]["provider_payload_bytes"],
                         2 * BLOCK)

    async def test_a_reader_without_its_own_account_joins_nothing(self) -> None:
        manager = _manager()
        self.managers.append(manager)
        # ``job_key`` is the account fallback inside stream(), so three job keys with no
        # account_id are three separate contexts and must stay three fetches.
        tasks = [
            asyncio.create_task(manager.stream(
                KEY, 0, BLOCK, TOTAL, self._fetch(), job_key=f"anon-{index}").__anext__())
            for index in range(3)
        ]
        ready = await self._settle(lambda: len(self.calls) == 3)
        self.assertTrue(ready, f"anonymous readers collapsed: {self.calls}")
        self.release.set()
        await asyncio.gather(*tasks)

    async def test_a_reader_with_a_different_total_joins_nothing(self) -> None:
        # The key carries the file size in production, but a join is only sound while both
        # readers would ask the provider for exactly the same bytes.
        manager = _manager()
        self.managers.append(manager)
        tail = BLOCK * 7

        async def read(job_key: str, total: int) -> bytes:
            got = bytearray()
            async for chunk in manager.stream(
                KEY, tail, BLOCK, total, self._fetch(),
                job_key=job_key, account_id="acc-1",
            ):
                got += chunk
            return bytes(got)

        tasks = [asyncio.create_task(read("job-narrow", tail + 100)),
                 asyncio.create_task(read("job-full", TOTAL))]
        joined = await self._settle(lambda: len(self.calls) == 2)
        self.assertTrue(joined, f"a partial and a full block were treated as one: "
                                f"{self.calls}")
        self.assertEqual(sorted(length for _offset, length in self.calls), [100, BLOCK])
        self.release.set()
        narrow, full = await asyncio.gather(*tasks)
        self.assertEqual(narrow, SOURCE[tail:tail + 100])
        self.assertTrue(full)
        self.assertEqual(full, SOURCE[tail:tail + len(full)])
        # The full reader's length is deliberately not pinned: one key carrying two totals
        # is a shape the canonical key cannot produce, and the cache keeps the bytes it
        # stored first. What the guard owes is the fetch above - a short attempt never
        # becomes the answer for a reader that wanted the whole block.


if __name__ == "__main__":
    unittest.main()
