"""Independent audit of the next833 `cache3` change (n2912-cacheqa).

Own harness, own numbers: every fake source carries the owning account in the bytes, so a
served chunk proves whose fetch produced it - a count of calls cannot.

Shapes measured (brief): useful vs repeated bytes, disjoint ranges, partial overlap,
provider failure, cross-account isolation at attempt level and at cache level.

Synthetic async fetch only: no Telegram, no network, no DB, no flags touched.

Tests 1, 5, 6 state the intended contract and fail on the untouched v0.8.32 base - that is
the gap proof. Tests 7 and 8 pin current behaviour on both trees; test 8 documents a
cross-account property that predates cache3 (commit fe28c86f) and is a policy decision.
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
BLOCK = 32 * KiB
BLOCKS = 8
TOTAL = BLOCK * BLOCKS
KEY = "tg:-100:7:4242:900001:262144"
SOURCES = {1: bytes(((1 << 4) | (i // 16 & 0xF)) & 0xFF for i in range(TOTAL)),
           2: bytes(((2 << 4) | (i // 16 & 0xF)) & 0xFF for i in range(TOTAL))}


def chunk_tag(data: bytes) -> int:
    """Which account's fetch produced these bytes."""
    return data[0] >> 4


class CacheQaN2912Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.metrics = get_transfer_metrics()
        self.metrics.reset()
        self.calls: list[tuple[str, int, int]] = []
        self.release = asyncio.Event()
        self.fail_tags: set[int] = set()
        self.managers: list[ParallelTelegramStreamManager] = []

    async def asyncTearDown(self) -> None:
        self.release.set()
        for manager in self.managers:
            await manager.close()
        self.metrics.reset()

    def _fetch(self, tag: int):
        async def fetch(offset: int, length: int) -> bytes:
            self.calls.append((f"acc-{tag}", offset, length))
            await self.release.wait()
            if tag in self.fail_tags:
                raise ConnectionError(f"provider refused acc-{tag}@{offset}")
            self.metrics.add_provider_payload(length, "playback")
            return SOURCES[tag][offset:offset + length]
        return fetch

    def _manager(self, **overrides) -> ParallelTelegramStreamManager:
        defaults = {
            "workers": 4, "global_workers": 12, "block_size": BLOCK,
            "read_ahead_bytes": 0, "max_cache_bytes": 8 * BLOCK,
            "cache_ttl_seconds": 300.0, "download_timeout_seconds": 30.0,
            "timeout_retries": 0, "error_retries": 0,
        }
        defaults.update(overrides)
        manager = ParallelTelegramStreamManager(**defaults)
        self.managers.append(manager)
        return manager

    async def _read(self, manager, *, tag: int, job_key: str, offset: int,
                    length: int, background: bool = False) -> bytes:
        got = bytearray()
        async for chunk in manager.stream(
            KEY, offset, length, TOTAL, self._fetch(tag),
            job_key=job_key, account_id=f"acc-{tag}", background=background,
        ):
            got += chunk
        return bytes(got)

    async def _settle(self, predicate, *, yields: int = 600) -> bool:
        for _ in range(yields):
            if predicate():
                return True
            await asyncio.sleep(0)
        return predicate()

    def offset_counts(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for _acct, offset, _length in self.calls:
            counts[offset] = counts.get(offset, 0) + 1
        return counts

    def byte_ledger(self) -> dict[str, int]:
        per_offset: dict[int, int] = {}
        for _acct, offset, length in self.calls:
            per_offset.setdefault(offset, length)
        provider = sum(length for _a, _o, length in self.calls)
        unique = sum(per_offset.values())
        return {"provider_bytes": provider, "unique_bytes": unique,
                "repeated_bytes": provider - unique}

    def totals(self) -> dict[str, int]:
        return dict(self.metrics.snapshot()["totals"])

    # ---------------------------------------------------- 1. useful vs repeated

    async def test_three_job_keys_of_one_block_cost_the_provider_once(self) -> None:
        manager = self._manager()
        tasks = [asyncio.create_task(self._read(
            manager, tag=1, job_key=f"job-{i}", offset=0, length=BLOCK))
            for i in range(3)]
        ready = await self._settle(
            lambda: self.calls and sum(len(j.consumers) for j in manager._jobs.values()) == 3)
        self.assertTrue(ready, f"the readers never met on one block: {self.calls}")
        self.release.set()
        for data in await asyncio.gather(*tasks):
            self.assertEqual(data, SOURCES[1][:BLOCK])

        ledger = self.byte_ledger()
        self.assertEqual(ledger["unique_bytes"], BLOCK)
        self.assertEqual(ledger["repeated_bytes"], 0,
                         f"one block cost the provider {ledger['provider_bytes']} B")
        t = self.totals()
        self.assertEqual(t["client_bytes"], 3 * BLOCK)
        self.assertEqual(t["provider_payload_bytes"], BLOCK)
        self.assertEqual(t["cache_hit_bytes"], 0)

    # --------------------------------------------------------- 2. disjoint ranges

    async def test_disjoint_ranges_repeat_nothing(self) -> None:
        manager = self._manager()
        self.release.set()
        left, right = await asyncio.gather(
            self._read(manager, tag=1, job_key="job-left", offset=0, length=2 * BLOCK),
            self._read(manager, tag=1, job_key="job-right", offset=4 * BLOCK,
                       length=2 * BLOCK),
        )
        self.assertEqual(left, SOURCES[1][:2 * BLOCK])
        self.assertEqual(right, SOURCES[1][4 * BLOCK:6 * BLOCK])

        counts = self.offset_counts()
        self.assertEqual(sorted(counts), [0, BLOCK, 4 * BLOCK, 5 * BLOCK],
                         f"disjoint windows fetched odd offsets: {self.calls}")
        self.assertTrue(all(n == 1 for n in counts.values()),
                        f"disjoint ranges repeated a block: {self.calls}")
        self.assertEqual(self.byte_ledger()["repeated_bytes"], 0)
        t = self.totals()
        self.assertEqual(t["provider_payload_bytes"], 4 * BLOCK)
        self.assertEqual(t["client_bytes"], 4 * BLOCK)

    # ------------------------------------------------------- 3. partial overlap

    async def test_partial_overlap_repeats_stay_inside_the_intersection(self) -> None:
        manager = self._manager()
        self.release.set()
        a, b = await asyncio.gather(
            self._read(manager, tag=1, job_key="job-a", offset=0, length=4 * BLOCK),
            self._read(manager, tag=1, job_key="job-b", offset=2 * BLOCK,
                       length=4 * BLOCK),
        )
        self.assertEqual(a, SOURCES[1][:4 * BLOCK])
        self.assertEqual(b, SOURCES[1][2 * BLOCK:6 * BLOCK])

        counts = self.offset_counts()
        self.assertEqual(sorted(counts), [0, BLOCK, 2 * BLOCK, 3 * BLOCK,
                                          4 * BLOCK, 5 * BLOCK])
        for offset in (0, BLOCK, 4 * BLOCK, 5 * BLOCK):
            self.assertEqual(counts[offset], 1,
                             f"block outside the intersection fetched {counts[offset]}x")
        ledger = self.byte_ledger()
        self.assertEqual(ledger["unique_bytes"], 6 * BLOCK)
        intersection_repeats = sum((counts[o] - 1) * BLOCK
                                   for o in (2 * BLOCK, 3 * BLOCK) if o in counts)
        self.assertEqual(ledger["repeated_bytes"], intersection_repeats,
                         f"repeats escaped the intersection: {self.calls}")
        self.assertEqual(self.totals()["client_bytes"], 8 * BLOCK)

    # ------------------------------------------------------- 4. provider failure

    async def test_provider_error_reaches_every_reader_and_leaves_no_state(self) -> None:
        manager = self._manager()
        self.fail_tags.add(1)
        tasks = [asyncio.create_task(self._read(
            manager, tag=1, job_key=f"job-{i}", offset=0, length=BLOCK))
            for i in range(3)]
        await self._settle(lambda: bool(self.calls))
        self.release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertTrue(all(isinstance(r, ConnectionError) for r in results),
                        f"a reader did not see the provider failure: {results}")

        drained = await self._settle(lambda: not manager._jobs)
        self.assertTrue(drained, "failed jobs stayed in the queue")
        self.assertEqual(dict(getattr(manager, "_fetches_by_block", {})), {},
                         "failed attempts stayed in the shared index")
        self.assertTrue(all(v >= 0 for v in manager._running_jobs_by_account.values()),
                        f"account counter went negative: {manager._running_jobs_by_account}")
        self.assertEqual(self.totals()["provider_payload_bytes"], 0,
                         "undelivered bytes were metered as payload")

        self.fail_tags.clear()
        again = await self._read(manager, tag=1, job_key="job-after",
                                 offset=0, length=BLOCK)
        self.assertEqual(again, SOURCES[1][:BLOCK])
        self.assertEqual(chunk_tag(again), 1)

    # --------------------------------------- 5. budget pressure must not re-fetch

    async def test_budget_pressure_does_not_refetch_shared_blocks(self) -> None:
        manager = self._manager(max_cache_bytes=2 * BLOCK)
        self.release.set()
        data = await asyncio.gather(*[
            self._read(manager, tag=1, job_key=f"job-{i}", offset=0, length=4 * BLOCK)
            for i in range(3)])
        for index, chunk in enumerate(data):
            self.assertEqual(chunk, SOURCES[1][:4 * BLOCK], f"reader {index} lost bytes")

        ledger = self.byte_ledger()
        self.assertEqual(ledger["unique_bytes"], 4 * BLOCK)
        self.assertEqual(ledger["repeated_bytes"], 0,
                         f"pressure became re-fetches: {self.calls}")
        resident = sum(len(entry.data) for entry in manager._cache.values())
        self.assertEqual(resident, manager._current_cache_bytes)
        self.assertLessEqual(resident, 2 * BLOCK)

    # -------------------------------- 6. an in-flight prefetched block serves demand

    async def test_a_prefetched_block_is_not_fetched_again_by_a_viewer(self) -> None:
        manager = self._manager(read_ahead_bytes=4 * BLOCK)
        background_task = asyncio.create_task(self._read(
            manager, tag=1, job_key="bg-1", offset=0, length=5 * BLOCK, background=True))
        ready = await self._settle(
            lambda: any(j.block_index == 2 for j in manager._jobs.values()))
        self.assertTrue(ready, "the background reader never put block 2 on its way")
        viewer_task = asyncio.create_task(self._read(
            manager, tag=1, job_key="view-1", offset=2 * BLOCK, length=BLOCK))
        await self._settle(lambda: sum(len(j.consumers) for j in manager._jobs.values()
                                       if j.block_index == 2) >= 2)
        self.release.set()
        background, viewer = await asyncio.gather(background_task, viewer_task)
        self.assertEqual(background, SOURCES[1][:5 * BLOCK])
        self.assertEqual(viewer, SOURCES[1][2 * BLOCK:3 * BLOCK])

        counts = self.offset_counts()
        self.assertTrue(all(n == 1 for n in counts.values()),
                        f"a block on its way was fetched again: {self.calls}")
        self.assertEqual(self.byte_ledger()["repeated_bytes"], 0)

    # -------------------------------- 7. cross-account isolation of attempts (holds)

    async def test_each_account_keeps_its_own_attempt(self) -> None:
        manager = self._manager()
        tasks = [
            asyncio.create_task(self._read(manager, tag=1, job_key="job-a",
                                           offset=0, length=BLOCK)),
            asyncio.create_task(self._read(manager, tag=2, job_key="job-a",
                                           offset=0, length=BLOCK)),
            asyncio.create_task(self._read(manager, tag=1, job_key="job-b",
                                           offset=0, length=BLOCK)),
        ]
        await self._settle(
            lambda: sum(len(j.consumers) for j in manager._jobs.values()) == 3)
        attempts = {job.account_id: len(job.consumers) for job in manager._jobs.values()}
        self.assertEqual(attempts, {"acc-1": 2, "acc-2": 1},
                         f"attempts were not one per (account, block): {attempts}")
        self.release.set()
        await asyncio.gather(*tasks)

        per_account = {}
        for account, _o, _l in self.calls:
            per_account[account] = per_account.get(account, 0) + 1
        self.assertEqual(per_account, {"acc-1": 1, "acc-2": 1},
                         f"an attempt crossed accounts: {self.calls}")
        self.assertEqual(self.byte_ledger()["unique_bytes"], BLOCK)

    # ------------------------- 7b. one job_key must not fuse two accounts (gap fix)

    async def test_one_job_key_for_two_accounts_still_means_two_attempts(self) -> None:
        """The queue is keyed ``(job_key, block)`` and is consulted before the index.

        Without the account in the key, the second account joins the first account's
        attempt outright - the invariant cache3 states for its index but did not extend
        to the pre-existing lookup. Byte evidence, not a call count.
        """
        manager = self._manager()
        tasks = [
            asyncio.create_task(self._read(manager, tag=1, job_key="shared",
                                           offset=0, length=BLOCK)),
            asyncio.create_task(self._read(manager, tag=2, job_key="shared",
                                           offset=0, length=BLOCK)),
        ]
        ready = await self._settle(lambda: len(manager._jobs) == 2)
        self.assertTrue(ready, f"one job_key fused two accounts: "
                               f"{[(j.key, j.account_id) for j in manager._jobs.values()]}")
        self.assertEqual({j.account_id for j in manager._jobs.values()},
                         {"acc-1", "acc-2"})
        self.release.set()
        await asyncio.gather(*tasks)

        per_account: dict[str, int] = {}
        for account, _o, _l in self.calls:
            per_account[account] = per_account.get(account, 0) + 1
        self.assertEqual(per_account, {"acc-1": 1, "acc-2": 1},
                         f"an attempt was handed across accounts: {self.calls}")

    async def test_production_key_shape_is_unchanged(self) -> None:
        """The provider passes ``job_key == account_id``, and its key must stay as is."""
        manager = self._manager()
        task = asyncio.create_task(self._read(manager, tag=1, job_key="acc-1",
                                              offset=0, length=BLOCK))
        ready = await self._settle(lambda: bool(manager._jobs))
        self.assertTrue(ready, "no job was queued")
        self.assertEqual([j.key for j in manager._jobs.values()], [f"{KEY}::acc-1"])
        self.release.set()
        self.assertEqual(await task, SOURCES[1][:BLOCK])

    # ------------------------------- 8. cross-account serving (policy pin, pre-existing)

    async def test_block_cache_is_content_keyed_not_account_keyed(self) -> None:
        """Pinned current behaviour, NOT an approved contract.

        The block cache is keyed ``(canonical key, block)`` with no account component
        (resolver/telegram_stream.py, ``_store_fetched_block_locked`` "Preserve existing
        canonical bytes", added in fe28c86f "Add multi-account Telegram support"), so a
        reader of one account is served bytes another account fetched. cache3's index is
        gated on ``account_id`` and changes nothing here: measured identical with and
        without that patch. Content stays correct because the canonical key identifies one
        Telegram document; what is not true is the stronger claim that nothing crosses
        accounts. Consequences, both measured in this file:
          sequential - account 2 pays nothing and receives account 1's bytes;
          concurrent - account 2 pays its own fetch AND receives account 1's bytes, so
                       those bytes are metered and thrown away.
        Deciding this (account-scoped cache vs documented content sharing) belongs to the
        roadmap owner, not to a night review; it needs a load or a privacy trade-off.
        """
        manager = self._manager()
        self.release.set()
        first = await self._read(manager, tag=1, job_key="acc1-job", offset=0, length=BLOCK)
        self.assertEqual(chunk_tag(first), 1)
        before = len(self.calls)

        second = await self._read(manager, tag=2, job_key="acc2-job", offset=0, length=BLOCK)
        t = self.totals()
        self.assertEqual(chunk_tag(second), 1,
                         "account-scoped serving appeared; update this pin and the docs")
        self.assertEqual(second, SOURCES[1][:BLOCK])
        self.assertEqual(self.calls[before:], [],
                         "account 2 fetched after all: it is served from account 1's entry")
        self.assertEqual(t["cache_hit_bytes"], BLOCK)

    async def test_concurrent_second_account_pays_for_bytes_it_does_not_keep(self) -> None:
        manager = self._manager()
        tasks = [asyncio.create_task(self._read(
            manager, tag=tag, job_key=f"job-{tag}", offset=0, length=BLOCK))
            for tag in (1, 2)]
        await self._settle(lambda: len(self.calls) == 2)
        self.release.set()
        one, two = await asyncio.gather(*tasks)

        # Which account won the store is a scheduling matter; that both readers were
        # served that one copy is not - it is the cross-account surface of the cache.
        self.assertEqual(one, two, "the two accounts were served two different copies")
        self.assertEqual(self.byte_ledger()["repeated_bytes"], BLOCK,
                         f"expected one wasted block: {self.calls}")
        self.assertEqual(self.totals()["provider_payload_bytes"], 2 * BLOCK,
                         "the discarded copy was not metered as provider payload")
        loser = SOURCES[2][:BLOCK] if chunk_tag(one) == 1 else SOURCES[1][:BLOCK]
        self.assertNotEqual(two if chunk_tag(one) == 1 else one, loser,
                            "every account kept its own bytes; update this pin and the docs")


if __name__ == "__main__":
    unittest.main()
