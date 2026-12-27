"""How many bytes a persisted range block costs when only a window of it is wanted.

``_store_block`` persists one aligned block (1 MiB by default) while FFmpeg reads in tens
of kilobytes, so a reader that wanted 62 KiB of an already cached block used to pull the
whole megabyte off the disk - the 72 h RANGE_PROBE sample measured a 16.75x over-read
(62 KiB served per 1 MiB read). These tests pin the bounded read together with the checks
it must not weaken: the size tripwire for a block that outgrew its slot, the block size the
range probe reports, self-healing of a truncated entry, and one fetch per contended block.

Fictitious data only: no network, no database, no FFmpeg, no media.
"""

from __future__ import annotations

import builtins
import collections
import contextlib
import os
import threading
import unittest
from unittest import mock

from tests.test_video_fingerprints_concurrent_blocks import (
    ConcurrentRangeReaders,
    ContendedResolver,
    READERS,
)
from tests.test_video_fingerprints_serving import PREFETCH

FFMPEG_WINDOW = 62 * 1024
TAIL = 2 * PREFETCH + 4096
TAIL_SOURCE = b"tail-stand-in".ljust(TAIL, b"\x11")


class RangeFileReads:
    """Bytes the gateway pulls out of a ``*.range`` file, however it reads it.

    Both shapes are watched - the whole-file ``open().read()`` of the old gateway and the
    positional reads of the bounded one - so one counter measures the regression and the fix.
    """

    def __init__(self):
        self.bytes = 0
        self.calls = 0
        self.per_file: dict[str, int] = collections.defaultdict(int)
        self._lock = threading.Lock()
        self._stack = contextlib.ExitStack()

    def __enter__(self) -> "RangeFileReads":
        counter = self
        real_open = builtins.open
        real_pread = os.pread

        class CountedHandle:
            def __init__(self, handle, name):
                self._handle = handle
                self._name = name

            def read(self, *args, **kwargs):
                data = self._handle.read(*args, **kwargs)
                counter._add(self._name, len(data))
                return data

            def read1(self, *args, **kwargs):
                data = self._handle.read1(*args, **kwargs)
                counter._add(self._name, len(data))
                return data

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._handle.__exit__(*exc)

            def __getattr__(self, name):
                return getattr(self._handle, name)

        def counting_open(file, *args, **kwargs):
            handle = real_open(file, *args, **kwargs)
            name = str(file)
            return CountedHandle(handle, name) if name.endswith(".range") else handle

        def counting_pread(fd, count, offset):
            data = real_pread(fd, count, offset)
            counter._add(f"fd:{fd}", len(data))
            return data

        self._stack.enter_context(mock.patch.object(builtins, "open", counting_open))
        self._stack.enter_context(mock.patch.object(os, "pread", counting_pread))
        return self

    def __exit__(self, *_exc):
        self._stack.close()
        return None

    def _add(self, name, byte_count):
        # The concurrency tests count reads made from several reader threads at once.
        with self._lock:
            self.bytes += byte_count
            self.per_file[name] += byte_count
            self.calls += 1


class ClampedReadOS:
    """Real filesystem calls, except every pread hands back at most ``chunk`` bytes."""

    def __init__(self, chunk):
        self.chunk = chunk
        self.calls: list[tuple[int, int]] = []

    def __getattr__(self, name):
        return getattr(os, name)

    def pread(self, fd, count, offset):
        self.calls.append((count, offset))
        return os.pread(fd, min(count, self.chunk), offset)


class ProbeRecorder:
    """A range probe stand-in that keeps the local-read contract visible."""

    def __init__(self):
        self.hits: list[tuple] = []

    def note_local_read(self, origin, start, end_exclusive, served, block_bytes):
        self.hits.append((origin, start, end_exclusive, served, block_bytes))

    def note_reserve(self, start, byte_count):
        return None

    def note_refund(self, byte_count):
        return None

    def note_network(self, start, end_exclusive, received, attempt):
        return None

    def note_size(self, total_size):
        return None


class BoundedDiskReads(ConcurrentRangeReaders):
    """A block is already on disk: what does reading a slice of it cost?"""

    def setUp(self):
        super().setUp()
        # The contended resolver holds every arrival on a gate; a single-threaded read
        # of an already cached block would pay that wait for nothing.
        self.resolver.gate.set()

    def budget_with_block(self, start, budget=None):
        """Fetch one window so the aligned block lands in the cache directory."""
        budget = budget or self.cached_budget()
        budget.fetch(start, start + 15)
        self.assertTrue((self.cache_dir_for() / f"{start}.range").exists())
        return budget

    def source_slice(self, start, end_exclusive) -> bytes:
        return bytes(self.resolver.source[start:end_exclusive])


class TestBoundedWindow(BoundedDiskReads):
    def test_a_slice_of_a_cached_block_no_longer_costs_the_whole_block(self):
        budget = self.budget_with_block(PREFETCH)

        with RangeFileReads() as reads:
            end, data = budget.fetch(PREFETCH, PREFETCH + FFMPEG_WINDOW - 1)

        self.assertEqual((end, data), (PREFETCH + FFMPEG_WINDOW - 1,
                                       self.source_slice(PREFETCH, PREFETCH + FFMPEG_WINDOW)))
        self.assertLessEqual(reads.bytes, FFMPEG_WINDOW,
                             "a bounded window read more from disk than it handed over")
        self.assertEqual(self.resolver.per_block, {PREFETCH: 1})

    def test_the_reader_gets_the_bytes_of_every_offset_in_the_block(self):
        budget = self.budget_with_block(0)
        requests_before = len(self.resolver.requests)

        for offset in (0, 1, 4096, PREFETCH - 512, PREFETCH - 4096):
            with self.subTest(offset=offset):
                end, data = budget.fetch(offset, offset + 511)

                self.assertEqual(end, offset + 511)
                self.assertEqual(data, self.source_slice(offset, offset + 512))
        self.assertEqual(len(self.resolver.requests), requests_before,
                         "a cached block reached the resolver again")

    def test_a_read_spanning_two_blocks_costs_only_its_two_windows(self):
        budget = self.budget_with_block(0)
        budget.fetch(PREFETCH, PREFETCH + 15)
        window = 1024

        with RangeFileReads() as reads:
            end, data = budget.fetch(PREFETCH - window, PREFETCH + window - 1)

        self.assertEqual((end, data), (PREFETCH + window - 1,
                                       self.source_slice(PREFETCH - window, PREFETCH + window)))
        self.assertLessEqual(reads.bytes, 2 * window,
                             "crossing a block boundary read both full blocks")
        self.assertEqual(budget.bytes_read, 2 * PREFETCH)

    def test_a_short_read_still_delivers_the_requested_window(self):
        budget = self.budget_with_block(0)
        clamp = ClampedReadOS(4096)
        self.module.os = clamp

        with RangeFileReads() as reads:
            _end, data = budget.fetch(1024, 1024 + FFMPEG_WINDOW - 1)

        self.assertEqual(data, self.source_slice(1024, 1024 + FFMPEG_WINDOW))
        self.assertGreater(len(clamp.calls), 1, "a short read was taken as the end of the block")
        self.assertEqual(reads.bytes, FFMPEG_WINDOW, "the short-read loop over-fetched")

    def test_a_bounded_read_leaves_no_descriptor_behind(self):
        budget = self.budget_with_block(0)
        descriptors = len(os.listdir("/proc/self/fd"))

        for offset in range(0, PREFETCH - 4096, 4096):
            budget.fetch(offset, offset + 1023)

        self.assertEqual(len(os.listdir("/proc/self/fd")), descriptors)


class TestIntegrityAndCorruption(BoundedDiskReads):
    def test_a_block_bigger_than_its_own_slot_is_refused_without_reading_it(self):
        budget = self.budget_with_block(0)
        (self.cache_dir_for() / f"{PREFETCH}.range").write_bytes(bytes(PREFETCH + 4096))

        with RangeFileReads() as reads:
            with self.assertRaisesRegex(ValueError, "unexpected size"):
                budget.fetch(PREFETCH, PREFETCH + 127)

        self.assertLessEqual(reads.bytes, 128,
                             "the size tripwire only fired after reading the whole file")
        self.assertIsNone(self.resolver.per_block.get(PREFETCH),
                          "a refused block was fetched instead of failing the read")

    def test_a_truncated_block_is_served_then_reloaded_whole(self):
        budget = self.budget_with_block(0)
        truncated = PREFETCH // 3
        stored = self.cache_dir_for() / "0.range"
        stored.write_bytes(self.source_slice(0, truncated))
        start = truncated - 4096

        end, data = budget.fetch(start, start + 8191)

        self.assertEqual((end, data), (start + 8191, self.source_slice(start, start + 8192)))
        self.assertEqual(self.resolver.per_block, {0: 2},
                         "a truncated block was not reloaded once")
        self.assertEqual(stored.stat().st_size, PREFETCH, "the reloaded block stayed short")
        self.assertEqual(budget.bytes_read, 2 * PREFETCH)

    def test_an_empty_block_never_serves_bytes_and_never_loops(self):
        budget = self.budget_with_block(0)
        (self.cache_dir_for() / "0.range").write_bytes(b"")

        end, data = budget.fetch(PREFETCH - 4096, PREFETCH - 1)

        self.assertEqual((end, data), (PREFETCH - 1, self.source_slice(PREFETCH - 4096, PREFETCH)))
        self.assertEqual(self.resolver.per_block, {0: 2})

    def test_a_missing_block_is_still_a_cache_miss_not_an_error(self):
        budget = self.cached_budget()

        with RangeFileReads() as reads:
            end, data = budget.fetch(0, 15)

        self.assertEqual((end, data), (15, self.source_slice(0, 16)))
        self.assertEqual(reads.bytes, 16,
                         "the block a cold fetch just wrote was read back in full")
        self.assertEqual(self.resolver.per_block, {0: 1})

    def test_the_probe_still_reports_the_whole_block_for_a_bounded_read(self):
        budget = self.budget_with_block(0)
        budget._probe = ProbeRecorder()

        budget.fetch(PREFETCH - 8192, PREFETCH - 1)

        self.assertEqual(budget._probe.hits,
                         [("disk", PREFETCH - 8192, PREFETCH, 8192, PREFETCH)],
                         "the hit record lost the block size the offline report groups on")

    def test_a_memory_only_budget_never_touches_the_disk(self):
        budget = self.budget()

        with RangeFileReads() as reads:
            first = budget.fetch(0, 15)
            second = budget.fetch(0, 15)

        self.assertEqual(first, second)
        self.assertEqual(second[1], self.source_slice(0, 16))
        self.assertEqual(self.resolver.per_block, {0: 1})
        self.assertEqual(reads.bytes, 0)


class TestEndOfFile(BoundedDiskReads):
    def setUp(self):
        super().setUp()
        self.resolver = ContendedResolver(TAIL_SOURCE)
        self.resolver.gate.set()
        self.module.httpx = self.resolver

    def test_the_final_partial_block_is_bounded_by_the_end_of_the_file(self):
        budget = self.budget_with_block(2 * PREFETCH)

        with RangeFileReads() as reads:
            end, data = budget.fetch(2 * PREFETCH + 1024, TAIL - 1)

        self.assertEqual((end, len(data)), (TAIL - 1, 3072))
        self.assertEqual(data, self.source_slice(2 * PREFETCH + 1024, TAIL))
        self.assertLessEqual(reads.bytes, 4096, "the tail block was read past its own end")
        self.assertEqual(self.resolver.per_block, {2 * PREFETCH: 1})

    def test_a_window_reaching_the_last_byte_of_the_file_is_complete(self):
        budget = self.budget_with_block(0)
        budget.fetch(PREFETCH, PREFETCH + 15)
        budget.fetch(2 * PREFETCH, TAIL - 1)

        with RangeFileReads() as reads:
            end, data = budget.fetch(TAIL - 4096, TAIL - 1)

        self.assertEqual((end, len(data)), (TAIL - 1, 4096))
        self.assertEqual(data, self.source_slice(TAIL - 4096, TAIL))
        self.assertLessEqual(reads.bytes, 4096)
        self.assertEqual(budget.bytes_read, TAIL)

    def test_a_request_past_the_end_of_the_file_is_refused_before_any_read(self):
        budget = self.budget_with_block(0)

        with RangeFileReads() as reads:
            with self.assertRaisesRegex(ValueError, "Invalid Telegram byte range"):
                budget.fetch(TAIL, TAIL + 511)

        self.assertEqual(reads.bytes, 0)
        self.assertEqual(self.resolver.per_block, {0: 1})


class TestConcurrentDiskReads(BoundedDiskReads):
    def test_readers_of_one_persisted_block_never_touch_the_resolver(self):
        self.budget_with_block(PREFETCH)
        budget = self.cached_budget()
        results, errors = self.race(budget, PREFETCH, PREFETCH + FFMPEG_WINDOW - 1)

        self.assertEqual(errors, {})
        self.assertEqual(self.resolver.per_block, {PREFETCH: 1},
                         "a block already on disk was fetched over the wire")
        self.assert_same_bytes(results, PREFETCH, PREFETCH + FFMPEG_WINDOW - 1)

    def test_concurrent_slices_of_one_cached_block_stay_bounded(self):
        budget = self.budget_with_block(0)
        windows = [(0, 1024), (512, 2048), (PREFETCH - 4096, 4096), (16384, 65536)]
        served = sum(length for _start, length in windows)
        results: dict[int, bytes] = {}
        errors: dict[int, BaseException] = {}

        def read(index, start, length):
            try:
                results[index] = budget.fetch(start, start + length - 1)[1]
            except BaseException as exc:
                errors[index] = exc

        with RangeFileReads() as reads:
            threads = [threading.Thread(target=read, args=(index, start, length))
                       for index, (start, length) in enumerate(windows)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)

        self.assertEqual(errors, {})
        self.assertEqual([thread for thread in threads if thread.is_alive()], [])
        for index, (start, length) in enumerate(windows):
            self.assertEqual(results[index], self.source_slice(start, start + length))
        self.assertLessEqual(reads.bytes, served,
                             "concurrent readers pulled more from disk than they were given")

    def test_a_cold_race_still_fetches_once_and_the_followers_read_the_published_block(self):
        self.resolver.gate.clear()
        budget = self.cached_budget()

        with RangeFileReads() as reads:
            results, errors = self.race(budget, 0, 31)

        self.assertEqual(errors, {})
        self.assertEqual(self.resolver.per_block, {0: 1})
        self.assert_same_bytes(results, 0, 31)
        self.assertEqual(self.registry(budget), {})
        self.assertLessEqual(reads.bytes, READERS * 32,
                             "every reader paid for the whole published block again")


if __name__ == "__main__":
    unittest.main()
