"""Concurrent readers of one background budget: how often a block reaches the resolver.

``_start_range_server`` serves a film over a ``ThreadingHTTPServer`` and FFmpeg keeps
several connections open on one ``FingerprintBudget``, so N threads can ask for the same
aligned block at the same instant. The 72 h RANGE_PROBE sample attributed 2.93 GB of its
3.01 GB within-task repeats to exactly that shape: copies of one block arriving with a
median 1 ms gap and ``a=1`` (not the retry ladder, not grid rounding, not cache re-reads).

These tests reproduce the shape offline against a byte-counting fake resolver: no network,
no database, no media, no FFmpeg.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import unittest

from common import transfer_priority
from tests.test_video_fingerprints_serving import (
    FingerprintHarness,
    FakeResolver,
    FakeResponse,
    PREFETCH,
    SIZE,
    SOURCE,
    VIDEO_ID,
)

READERS = 4


class ContendedResolver(FakeResolver):
    """FakeResolver plus byte counters and a gate that holds racing requests in flight."""

    def __init__(self, source=SOURCE):
        super().__init__(source)
        self.state_lock = threading.Lock()
        self.payload_bytes = 0
        self.per_block: dict[int, int] = {}
        self.inflight = 0
        self.max_inflight = 0
        self.arrivals = 0
        self.gate = threading.Event()
        self.gate_seconds = 5.0
        self.defer_gets = 0
        self.fail_gets = 0
        self.on_arrive = None

    def stream(self, method, url, headers=None, timeout=None):
        if method == "HEAD":
            return super().stream(method, url, headers=headers, timeout=timeout)
        start, _end = self.ranged(headers)
        with self.state_lock:
            self.per_block[start] = self.per_block.get(start, 0) + 1
            self.arrivals += 1
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            defer = self.defer_gets > 0
            fail = (not defer) and self.fail_gets > 0
            self.defer_gets -= 1 if defer else 0
            self.fail_gets -= 1 if fail else 0
        observer = self.on_arrive
        if observer is not None:
            observer()
        self.gate.wait(self.gate_seconds)
        with self.state_lock:
            self.inflight -= 1
        if defer:
            return FakeResponse(425, transfer_priority.deferred_http_headers("playback"), [])
        if fail:
            raise OSError("resolver dropped the connection")
        response = super().stream(method, url, headers=headers, timeout=timeout)
        with self.state_lock:
            self.payload_bytes += sum(len(chunk) for chunk in response.chunks)
        return response


class ConcurrentRangeReaders(FingerprintHarness):
    """Several FFmpeg connections reading one budget at the same time."""

    def setUp(self):
        super().setUp()
        self.resolver = ContendedResolver()
        self.module.httpx = self.resolver
        self.module.block_attempts = lambda: 2
        self.refunds = []
        self.module.refund_telegram_fingerprint_bytes = (
            lambda byte_count, **kwargs: self.refunds.append(byte_count))

    def race(self, budget, start, end, readers=READERS, window=0.25):
        """Release ``readers`` threads into ``budget.fetch(start, end)`` at one instant."""
        # Production always knows the size before FFmpeg connects: _FaststartMP4
        # probes it while the range server is bound but not yet serving.
        budget.load_size()
        results: dict[int, tuple] = {}
        errors: dict[int, BaseException] = {}
        release = threading.Barrier(readers)

        def run(index: int) -> None:
            try:
                release.wait(5.0)
                results[index] = budget.fetch(start, end)
            except BaseException as exc:
                errors[index] = exc

        threads = [threading.Thread(target=run, args=(index,), daemon=True)
                   for index in range(readers)]
        for thread in threads:
            thread.start()
        # Give every racing thread the gate's worth of time to pile up on the resolver;
        # a correct single-flight leaves the follower threads parked, never arriving.
        deadline = time.monotonic() + window
        while time.monotonic() < deadline and self.resolver.arrivals < readers:
            time.sleep(0.005)
        self.resolver.gate.set()
        for thread in threads:
            thread.join(10.0)
        self.assertEqual([thread for thread in threads if thread.is_alive()], [],
                         "a reader was left waiting forever")
        return results, errors

    def assert_same_bytes(self, results, start, end) -> None:
        expected = SOURCE[start:end + 1]
        for index, (actual_end, data) in results.items():
            self.assertEqual((actual_end, data), (end, expected), f"reader {index}")

    def registry(self, budget):
        return getattr(budget, "_inflight_blocks", None)


class TestInFlightGate(ConcurrentRangeReaders):
    def test_racing_readers_of_one_block_reach_the_resolver_once(self):
        budget = self.budget()

        results, errors = self.race(budget, 0, 31)

        self.assertEqual(errors, {})
        self.assert_same_bytes(results, 0, 31)
        self.assertEqual(self.resolver.per_block, {0: 1},
                         "one aligned block was fetched over the wire more than once")
        self.assertEqual(budget.bytes_read, PREFETCH)
        self.assertEqual([charge[0] for charge in self.ledger.charges], [PREFETCH])

    def test_racing_readers_share_one_persisted_block(self):
        budget = self.cached_budget()

        results, errors = self.race(budget, PREFETCH, PREFETCH + 63)

        self.assertEqual(errors, {})
        self.assert_same_bytes(results, PREFETCH, PREFETCH + 63)
        self.assertEqual(self.resolver.per_block, {PREFETCH: 1})
        self.assertEqual({path.name for path in self.cache_dir_for().iterdir()},
                         {"usage.json", f"{PREFETCH}.range"})
        with (self.cache_dir_for() / f"{PREFETCH}.range").open("rb") as handle:
            self.assertEqual(handle.read(), SOURCE[PREFETCH:PREFETCH + PREFETCH])

    def test_the_gate_is_per_block_not_global(self):
        budget = self.budget()
        half = READERS // 2
        results = {}
        errors = {}

        def run(index: int, start: int) -> None:
            try:
                results[index] = budget.fetch(start, start + 31)
            except BaseException as exc:
                errors[index] = exc

        # Two readers on block 0 and two on block 1, all released together: distinct
        # blocks must stay concurrent, or the gate would serialise whole seeks.
        threads = [threading.Thread(target=run, args=(index, (index % 2) * PREFETCH))
                   for index in range(READERS)]
        for thread in threads:
            thread.start()
        while len(results) + len(errors) < READERS:
            time.sleep(0.005)
        self.resolver.gate.set()
        for thread in threads:
            thread.join(10.0)

        self.assertEqual(errors, {})
        self.assertEqual(self.resolver.per_block, {0: 1, PREFETCH: 1})
        self.assert_same_bytes({i: r for i, r in results.items() if i % 2 == 0}, 0, 31)
        self.assert_same_bytes({i: r for i, r in results.items() if i % 2}, PREFETCH,
                               PREFETCH + 31)
        self.assertGreater(half, 0)

    def test_no_in_flight_bookkeeping_survives_the_readers(self):
        budget = self.budget()
        peak = []
        self.resolver.on_arrive = lambda: peak.append(len(self.registry(budget)))

        self.race(budget, 0, 31)

        self.assertIsInstance(self.registry(budget), dict)
        self.assertLessEqual(max(peak, default=0), 1,
                             "one block claimed more than one in-flight slot")
        self.assertEqual(self.registry(budget), {}, "an in-flight slot leaked")

    def test_a_reader_asking_for_more_bytes_than_one_block_shares_them(self):
        budget = self.budget()

        results, errors = self.race(budget, 0, PREFETCH + 1023)

        self.assertEqual(errors, {})
        self.assert_same_bytes(results, 0, PREFETCH + 1023)
        self.assertEqual(sorted(self.resolver.per_block), [0, PREFETCH])
        self.assertEqual(sum(self.resolver.per_block.values()), 2)


class TestFailurePaths(ConcurrentRangeReaders):
    def test_a_deferred_leader_does_not_strand_the_other_readers(self):
        self.resolver.defer_gets = 1
        budget = self.budget()

        results, errors = self.race(budget, 0, 31)

        self.assertEqual(len(errors), 1, "the deferred reader should be the only failure")
        self.assertIsInstance(next(iter(errors.values())), self.module.PlaybackDeferred)
        self.assert_same_bytes(results, 0, 31)
        self.assertEqual(self.resolver.per_block, {0: 2})
        self.assertEqual(budget.bytes_read, PREFETCH, "a deferred block was charged twice")
        self.assertEqual(self.refunds, [PREFETCH])

    def test_a_failed_leader_leaves_the_others_to_finish_the_block(self):
        self.module.block_attempts = lambda: 1
        self.resolver.fail_gets = 1
        budget = self.budget()

        results, errors = self.race(budget, 0, 31)

        self.assertEqual(len(results), READERS - 1)
        self.assert_same_bytes(results, 0, 31)
        self.assertIsInstance(next(iter(errors.values())), RuntimeError)
        self.assertEqual(self.resolver.per_block, {0: 2})
        self.assertEqual(self.registry(budget), {}, "a failed fetch kept its slot")
        # A dropped connection is not refundable: the bytes were reserved for it.
        self.assertEqual([charge[0] for charge in self.ledger.charges], [PREFETCH, PREFETCH])

    def test_a_wedged_leader_does_not_hold_a_follower_forever(self):
        self.module.block_timeout_seconds = lambda: 0.05
        self.resolver.gate_seconds = 0.6
        budget = self.budget()
        started = time.monotonic()
        leader = threading.Thread(target=lambda: budget.fetch(0, 31), daemon=True)
        leader.start()
        while self.resolver.arrivals < 1:
            time.sleep(0.005)
        results, errors = {}, {}

        def follower(index: int) -> None:
            try:
                results[index] = budget.fetch(0, 31)
            except BaseException as exc:
                errors[index] = exc

        waiter = threading.Thread(target=follower, args=(0,), daemon=True)
        waiter.start()
        waiter.join(5.0)
        self.resolver.gate.set()
        leader.join(5.0)

        self.assertFalse(waiter.is_alive(), "the follower waited on a wedged leader forever")
        self.assertEqual(errors, {})
        self.assert_same_bytes(results, 0, 31)
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(self.resolver.per_block, {0: 2})

    def test_an_exhausted_budget_still_refuses_and_wakes_nobody_slowly(self):
        budget = self.budget(budget=PREFETCH)

        results, errors = self.race(budget, 0, PREFETCH + 1023)

        self.assertLessEqual(len(results), READERS)
        for index, (end, data) in results.items():
            self.assertEqual(data, SOURCE[:len(data)])
        self.assertEqual(self.resolver.per_block.get(0), 1)
        self.assertEqual(budget.bytes_read, PREFETCH)


class TestCacheCompatibility(ConcurrentRangeReaders):
    def test_the_ledger_keeps_the_keys_the_other_readers_expect(self):
        budget = self.cached_budget()

        self.race(budget, 0, 31)

        with (self.cache_dir_for() / "usage.json").open(encoding="utf-8") as handle:
            ledger = json.load(handle)
        self.assertEqual(set(ledger), {"bytes_reserved", "total_size", "updated_at"})
        self.assertIs(type(ledger["bytes_reserved"]), int)
        self.assertEqual(ledger["bytes_reserved"], PREFETCH)
        self.assertEqual(ledger["total_size"], SIZE)
        self.assertIsInstance(ledger["updated_at"], float)

    def test_a_directory_written_without_the_gate_is_still_read(self):
        cache_dir = self.root / "legacy"
        cache_dir.mkdir()
        directory = cache_dir / hashlib.sha256(
            f"legacy-job\0{VIDEO_ID}".encode("utf-8")).hexdigest()
        directory.mkdir()
        (directory / f"{PREFETCH}.range").write_bytes(SOURCE[PREFETCH:PREFETCH + PREFETCH])
        (directory / "usage.json").write_text(json.dumps(
            {"bytes_reserved": PREFETCH, "total_size": SIZE, "updated_at": 1.0}),
            encoding="utf-8")
        os.chmod(cache_dir, 0o700)

        budget = self.budget(cache_dir=str(cache_dir), cache_id="legacy-job")
        results, errors = self.race(budget, PREFETCH, PREFETCH + 31)

        self.assertEqual(errors, {})
        self.assert_same_bytes(results, PREFETCH, PREFETCH + 31)
        self.assertEqual(self.resolver.per_block, {},
                         "a persisted block was fetched from the network again")
        self.assertEqual(budget.bytes_read, PREFETCH)

    def test_a_second_reader_after_the_first_finished_still_costs_nothing(self):
        budget = self.budget()

        first, _ = budget.fetch(0, 31)
        results, errors = self.race(budget, 0, 31)

        self.assertEqual(errors, {})
        self.assertEqual(first, 31)
        self.assert_same_bytes(results, 0, 31)
        self.assertEqual(self.resolver.per_block, {0: 1})


if __name__ == "__main__":
    unittest.main()
