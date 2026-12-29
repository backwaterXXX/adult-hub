"""Aggregate byte cap for the on-disk pHash range cache (diskcap, night 28/29.12).

Every case runs in its own temporary directory a few kilobytes wide, so the sum under
test can be stated exactly. "Pinned" means what the workers mean by it: a live client
holds an advisory lock on the entry, or wrote a block moments ago.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from common import phash_range_cache
from resolver import phash_worker, video_visual_worker
from sync import video_fingerprints

NOW = 1_000_000.0
IDLE = NOW - 4 * 3600          # untouched for hours
STALE = NOW - 2 * 3600
FRESH = NOW - 10               # a client that is still working


def identity(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def block_name(index: int) -> str:
    return f"{index * 1024}.range"


class CacheScaffold:
    """Builds cache entries in one isolated directory and reports their bytes."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def entry(self, name: str, sizes: list[int], *, mtime: float = IDLE,
              ledger_at: float | None = None, extra: dict[str, bytes] | None = None) -> Path:
        directory = self.root / identity(name)
        directory.mkdir()
        for index, size in enumerate(sizes):
            path = directory / block_name(index)
            path.write_bytes(bytes([(index + 7) % 251]) * size)
            os.utime(path, (mtime, mtime))
        for filename, payload in (extra or {}).items():
            (directory / filename).write_bytes(payload)
        if ledger_at is not None:
            self.ledger(directory, sum(sizes), ledger_at)
        os.utime(directory, (mtime, mtime))
        return directory

    def ledger(self, directory: Path, bytes_reserved: int, updated_at: float) -> None:
        (directory / "usage.json").write_text(json.dumps(
            {"bytes_reserved": bytes_reserved, "total_size": None, "updated_at": updated_at}))

    def age(self, directory: Path, mtime: float) -> None:
        for path in sorted(directory.iterdir()):
            os.utime(path, (mtime, mtime))
        os.utime(directory, (mtime, mtime))

    def surviving(self, name: str) -> list[str]:
        return self.blocks_of(self.root / identity(name))

    def blocks_of(self, directory: Path) -> list[str]:
        return sorted((path.name for path in directory.glob("*.range")),
                      key=lambda name: int(name.split(".")[0]))

    def retire(self, directory: Path, *, at: float = IDLE) -> None:
        """Make an entry look untouched since `at`, the way a finished job leaves it."""
        ledger = directory / "usage.json"
        if ledger.exists():
            self.ledger(directory, json.loads(ledger.read_text())["bytes_reserved"], at)
        self.age(directory, at)

    def bytes_used(self) -> int:
        return phash_range_cache.usage_bytes(str(self.root))


class ByteBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cache = CacheScaffold(self.root)

    def test_no_cap_is_configured_by_default(self) -> None:
        self.assertNotIn(phash_range_cache.ENV_MAX_TOTAL_BYTES, os.environ)
        self.assertEqual(phash_range_cache.configured_byte_cap(), 0)

    def test_the_setting_is_a_byte_count_and_floors_at_zero(self) -> None:
        for raw, expected in (("0", 0), ("-5", 0), ("", 0), ("not-a-number", 0),
                              ("1.5", 0), ("268435456", 268_435_456)):
            with self.subTest(raw=raw), mock.patch.dict(
                    os.environ, {phash_range_cache.ENV_MAX_TOTAL_BYTES: raw}):
                self.assertEqual(phash_range_cache.configured_byte_cap(), expected)

    def test_an_unset_cap_leaves_every_byte_alone(self) -> None:
        self.cache.entry("job-a", [512, 4096, 1024])
        self.cache.entry("job-b", [8192])
        before = self.cache.bytes_used()

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 0, now=NOW)

        self.assertEqual(outcome, phash_range_cache.NO_EVICTION)
        self.assertEqual(self.cache.bytes_used(), before)

    def test_a_cache_inside_the_cap_is_left_untouched(self) -> None:
        self.cache.entry("job-a", [512, 4096])
        used = self.cache.bytes_used()

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), used + 1, now=NOW)

        self.assertEqual((outcome.removed, outcome.bytes_used), (0, used))
        self.assertFalse(outcome.over_cap)
        self.assertEqual(self.cache.surviving("job-a"), [block_name(0), block_name(1)])

    def test_mixed_block_sizes_are_counted_by_their_sum(self) -> None:
        # 1 KiB + 512 B in one entry, 8 KiB + 4 KiB in another: 13 824 B in total.
        self.cache.entry("job-small", [1024, 512], mtime=STALE)
        self.cache.entry("job-big", [8192, 4096], mtime=IDLE)
        self.assertEqual(self.cache.bytes_used(), 13_824)

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 12_288, now=NOW)

        # One 8 KiB block was the oldest byte on disk; the sum falls under the low-water
        # mark and the mixed-size entry keeps both of its blocks.
        self.assertEqual((outcome.removed, outcome.bytes_used), (1, 5_632))
        self.assertEqual(self.cache.surviving("job-small"), [block_name(0), block_name(1)])
        self.assertEqual(self.cache.surviving("job-big"), [block_name(1)])

    def test_eviction_is_least_recently_used_and_stops_at_the_low_water_mark(self) -> None:
        self.cache.entry("oldest", [2048], mtime=IDLE)
        self.cache.entry("middle", [2048], mtime=STALE)
        self.cache.entry("newest", [2048], mtime=NOW - phash_range_cache.ACTIVE_FLOOR_SECONDS - 1)

        outcome = phash_range_cache.purge_over_byte_budget(
            str(self.root), 5_000, low_water_ratio=0.5, now=NOW)

        self.assertEqual((outcome.removed, outcome.bytes_used), (2, 2_048))
        self.assertEqual(self.cache.surviving("oldest"), [])
        self.assertEqual(self.cache.surviving("middle"), [])
        self.assertEqual(self.cache.surviving("newest"), [block_name(0)])

    def test_a_pinned_entry_survives_as_the_oldest_thing_on_disk(self) -> None:
        pinned = self.cache.entry("job-live", [4096, 4096], mtime=IDLE)
        self.cache.entry("job-idle", [4096], mtime=STALE)
        handle = phash_range_cache.acquire_pin(str(pinned))
        self.addCleanup(phash_range_cache.release_pin, handle)

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 8_192, now=NOW)

        self.assertEqual((outcome.removed, outcome.bytes_used), (1, 8_192))
        self.assertEqual(outcome.pinned_bytes, 8_192)
        self.assertFalse(outcome.over_cap)
        self.assertEqual(self.cache.surviving("job-live"), [block_name(0), block_name(1)])
        self.assertEqual(self.cache.surviving("job-idle"), [])

    def test_pins_are_shared_and_only_the_last_release_frees_the_entry(self) -> None:
        entry = self.cache.entry("job-live", [4096], mtime=IDLE)
        first = phash_range_cache.acquire_pin(str(entry))
        second = phash_range_cache.acquire_pin(str(entry))
        self.addCleanup(phash_range_cache.release_pin, second)

        for _ in range(2):
            outcome = phash_range_cache.purge_over_byte_budget(
                str(self.root), 1, active_floor_seconds=0.0, now=NOW)
            self.assertEqual((outcome.removed, outcome.bytes_used), (0, 4_096))
            self.assertTrue(outcome.over_cap)

        phash_range_cache.release_pin(first)
        self.assertEqual(phash_range_cache.purge_over_byte_budget(
            str(self.root), 1, active_floor_seconds=0.0, now=NOW).removed, 0)
        self.assertEqual(self.cache.surviving("job-live"), [block_name(0)])

    def test_a_block_written_now_is_pinned_without_a_lease(self) -> None:
        self.cache.entry("job-live", [4096], mtime=FRESH)
        self.cache.entry("job-idle", [4096], mtime=IDLE)

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 4_096, now=NOW)

        self.assertEqual((outcome.removed, outcome.bytes_used), (1, 4_096))
        self.assertEqual(self.cache.surviving("job-live"), [block_name(0)])
        self.assertEqual(self.cache.surviving("job-idle"), [])

    def test_the_ledger_age_of_an_entry_pins_its_blocks(self) -> None:
        # A block file may be old while its client is still writing the ledger:
        # the ledger's updated_at, not the file mtime, is what keeps the entry.
        self.cache.entry("job-live", [4096], mtime=IDLE, ledger_at=FRESH)
        self.cache.entry("job-idle", [4096], mtime=IDLE, ledger_at=IDLE)

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 4_096, now=NOW)

        self.assertEqual(outcome.removed, 1)
        self.assertEqual(self.cache.surviving("job-live"), [block_name(0)])
        self.assertEqual(self.cache.surviving("job-idle"), [])

    def test_when_everything_is_pinned_the_surplus_is_reported_not_evicted(self) -> None:
        self.cache.entry("job-a", [4096, 4096], mtime=FRESH)
        self.cache.entry("job-b", [4096, 4096], mtime=NOW - 6)

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 8_192, now=NOW)

        self.assertEqual(outcome.removed, 0)
        self.assertEqual(outcome.bytes_used, 16_384)
        self.assertEqual(outcome.pinned_bytes, 16_384)
        self.assertTrue(outcome.over_cap)

    def test_the_ledger_temp_files_strays_and_symlinks_are_never_blocks(self) -> None:
        entry = self.cache.entry("job-a", [4096], mtime=IDLE, ledger_at=IDLE,
                                 extra={"range-7f3a": b"x" * 64, "notes.txt": b"z" * 64})
        stray = self.cache.entry("job-stray", [4096], mtime=IDLE)
        stray.rename(self.root / "not-an-identity")
        outside = self.root / "outside-target"
        outside.mkdir()
        (outside / block_name(0)).write_bytes(b"v" * 4096)
        self.cache.age(outside, IDLE)
        link = self.root / identity("job-link")
        link.symlink_to(outside, target_is_directory=True)

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 1, now=NOW)

        self.assertEqual(outcome.removed, 1)
        self.assertEqual(self.cache.surviving("job-a"), [])
        self.assertTrue((entry / "range-7f3a").exists())
        self.assertTrue((entry / "notes.txt").exists())
        self.assertTrue((entry / "usage.json").exists())
        self.assertEqual(sorted(p.name for p in (self.root / "not-an-identity").iterdir()),
                         [block_name(0)])
        self.assertTrue((outside / block_name(0)).exists())
        self.assertTrue(link.is_symlink())

    def test_a_missing_cache_directory_is_not_an_error(self) -> None:
        outcome = phash_range_cache.purge_over_byte_budget(str(self.root / "absent"), 1, now=NOW)
        self.assertEqual((outcome.removed, outcome.bytes_used), (0, 0))
        self.assertEqual(self.cache.bytes_used(), 0)

    def test_an_unreadable_entry_is_kept_and_the_sweep_continues(self) -> None:
        sealed = self.cache.entry("job-sealed", [4096], mtime=IDLE)
        self.cache.entry("job-readable", [4096], mtime=IDLE)
        (sealed / "usage.json").write_text("not json")
        self.cache.age(sealed, IDLE)
        mode = sealed.stat().st_mode
        sealed.chmod(0o000)
        self.addCleanup(sealed.chmod, mode)
        if os.geteuid() == 0:
            self.skipTest("root reads anything; an unreadable entry cannot be simulated")

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 1, now=NOW)

        self.assertEqual(self.cache.surviving("job-readable"), [])
        self.assertEqual(outcome.removed, 1)
        sealed.chmod(mode)
        self.assertEqual(self.cache.surviving("job-sealed"), [block_name(0)])

    def test_expiry_skips_an_entry_a_client_is_still_using(self) -> None:
        entry = self.cache.entry("job-live", [4096], mtime=IDLE,
                                 ledger_at=NOW - phash_range_cache.DEFAULT_TTL_SECONDS)
        handle = phash_range_cache.acquire_pin(str(entry))

        self.assertEqual(phash_range_cache.purge_expired(str(self.root), now=NOW), 0)
        self.assertTrue(entry.exists())

        phash_range_cache.release_pin(handle)
        self.assertEqual(phash_range_cache.purge_expired(str(self.root), now=NOW), 1)
        self.assertFalse(entry.exists())
        self.assertFalse(Path(phash_range_cache._lease_file(str(entry))).exists())

    def test_a_second_pass_over_the_same_cache_removes_nothing_new(self) -> None:
        self.cache.entry("job-a", [4096, 2048], mtime=IDLE)
        self.cache.entry("job-b", [4096], mtime=STALE)

        first = phash_range_cache.purge_over_byte_budget(str(self.root), 8_192, now=NOW)
        second = phash_range_cache.purge_over_byte_budget(str(self.root), 8_192, now=NOW)

        self.assertEqual((first.removed, first.bytes_used), (1, 6_144))
        self.assertEqual(second.removed, 0)
        self.assertEqual(second.bytes_used, 6_144)

    def test_a_directory_that_cannot_be_listed_does_not_hide_the_rest(self) -> None:
        self.cache.entry("job-a", [4096], mtime=IDLE)
        hidden = self.cache.entry("job-b", [4096], mtime=STALE)
        mode = hidden.stat().st_mode
        hidden.chmod(0o000)
        self.addCleanup(hidden.chmod, mode)
        if os.geteuid() == 0:
            self.skipTest("root lists anything; an unreadable entry cannot be simulated")

        outcome = phash_range_cache.purge_over_byte_budget(str(self.root), 1, now=NOW)

        self.assertEqual(self.cache.surviving("job-a"), [])
        self.assertEqual(outcome.removed, 1)
        self.assertLessEqual(outcome.bytes_used, 8_192)


class ActiveTransferTests(unittest.TestCase):
    """The gateway that fills the cache must keep working while the cap is enforced."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cache = CacheScaffold(self.root)

    def budget(self, cache_id: str, video_id: str = "vid-1") -> video_fingerprints.FingerprintBudget:
        budget = video_fingerprints.FingerprintBudget(
            video_id, budget=video_fingerprints.DEFAULT_BYTE_BUDGET,
            cache_dir=str(self.root), cache_id=cache_id)
        self.addCleanup(budget.release_cache_pin)
        return budget

    def fill(self, budget, blocks: int, size: int = 4096, payload: bytes = b"k") -> None:
        for index in range(blocks):
            budget._store_block(index * 1024, payload * size)

    def test_the_budget_pins_the_entry_it_works_in(self) -> None:
        budget = self.budget("job-live")
        self.fill(budget, 1)
        entry = Path(budget.cache_dir)

        self.assertFalse([path.name for path in entry.iterdir() if path.name.startswith(".")])
        self.assertTrue(Path(phash_range_cache._lease_file(str(entry))).exists())
        self.assertEqual(phash_range_cache.purge_over_byte_budget(
            str(self.root), 1, active_floor_seconds=0.0, now=NOW).removed, 0)

        budget.release_cache_pin()
        self.assertEqual(phash_range_cache.purge_over_byte_budget(
            str(self.root), 1, active_floor_seconds=0.0, now=None).removed, 1)

    def test_blocks_of_a_live_transfer_are_never_victims(self) -> None:
        budget = self.budget("job-live")
        self.fill(budget, 3)
        idle = self.budget("job-idle")
        self.fill(idle, 1, payload=b"i")
        idle.release_cache_pin()
        self.cache.retire(Path(idle.cache_dir))

        outcome = phash_range_cache.purge_over_byte_budget(
            str(self.root), 12_288, active_floor_seconds=0.0, now=NOW)

        self.assertEqual(outcome.removed, 1)
        self.assertEqual(self.cache.blocks_of(Path(budget.cache_dir)),
                         [block_name(0), block_name(1), block_name(2)])
        self.assertEqual(idle._cached_block(0, 0, 4096), None)

    def test_a_cap_that_cannot_evict_stops_new_fetches_and_keeps_cached_bytes(self) -> None:
        budget = self.budget("job-live")
        self.fill(budget, 2, payload=b"m")

        with mock.patch.dict(os.environ, {phash_range_cache.ENV_MAX_TOTAL_BYTES: "1"}):
            self.assertTrue(budget._cache_cap_blocks_fetch())

        self.assertEqual(budget._cached_block(0, 0, 4096), (b"m" * 4096, 4096))
        self.assertEqual(self.cache.blocks_of(Path(budget.cache_dir)),
                         [block_name(0), block_name(1)])

    def test_a_cap_with_room_to_evict_lets_the_transfer_continue(self) -> None:
        budget = self.budget("job-live")
        self.fill(budget, 2, payload=b"m")
        idle = self.budget("job-idle")
        self.fill(idle, 2, payload=b"i")
        idle.release_cache_pin()
        self.cache.retire(Path(idle.cache_dir))
        with mock.patch.dict(os.environ, {phash_range_cache.ENV_MAX_TOTAL_BYTES: "12288"}):
            self.assertFalse(budget._cache_cap_blocks_fetch())
        self.assertEqual(self.cache.blocks_of(Path(idle.cache_dir)), [])
        self.assertEqual(self.cache.blocks_of(Path(budget.cache_dir)),
                         [block_name(0), block_name(1)])

    def test_without_a_cap_the_transfer_is_never_asked_about_one(self) -> None:
        budget = self.budget("job-live")
        self.fill(budget, 1)
        with mock.patch.object(phash_range_cache, "purge_over_byte_budget") as passes:
            self.assertFalse(budget._cache_cap_blocks_fetch())
        self.assertEqual(passes.call_count, 0)

    def test_the_cap_decision_is_throttled_between_scans(self) -> None:
        budget = self.budget("job-live")
        self.fill(budget, 1)
        with mock.patch.dict(os.environ, {phash_range_cache.ENV_MAX_TOTAL_BYTES: "1"}):
            self.assertTrue(budget._cache_cap_blocks_fetch())
            with mock.patch.object(phash_range_cache, "purge_over_byte_budget") as passes:
                self.assertTrue(budget._cache_cap_blocks_fetch())
                self.assertEqual(passes.call_count, 0)
            budget._next_cap_check = 0.0
            self.assertTrue(budget._cache_cap_blocks_fetch())
        self.assertFalse(budget._cache_cap_blocks_fetch())
        self.assertFalse(budget._cache_over_cap)

    def test_a_transfer_without_a_cache_directory_has_no_opinion_about_the_cap(self) -> None:
        budget = video_fingerprints.FingerprintBudget("vid-1", budget=1024)
        self.assertIsNone(budget.cache_root)
        self.assertFalse(budget._cache_cap_blocks_fetch())

    def test_concurrent_readers_never_see_a_half_evicted_block(self) -> None:
        live = self.budget("job-live", "vid-1")
        self.fill(live, 8, payload=b"k")
        victim = self.budget("job-victim", "vid-2")
        self.fill(victim, 8, payload=b"v")
        victim.release_cache_pin()
        self.cache.retire(Path(victim.cache_dir))
        for start in (0, 7 * 1024):
            self.assertEqual(victim._cached_block(start, 0, 4096), (b"v" * 4096, 4096))

        stop = threading.Event()
        reads: list = []
        failures: list[BaseException] = []

        def reader(budget, starts: list[int], expected: bytes) -> None:
            try:
                while not stop.is_set():
                    for start in starts:
                        reads.append(budget._cached_block(start, 0, 4096))
            except BaseException as exc:
                failures.append(exc)

        threads = [
            threading.Thread(target=reader, args=(live, list(range(0, 8 * 1024, 1024)), b"k")),
            threading.Thread(target=reader, args=(live, list(range(0, 8 * 1024, 1024)), b"k")),
            threading.Thread(target=reader, args=(victim, list(range(0, 8 * 1024, 1024)), b"v")),
        ]
        for thread in threads:
            thread.start()
        try:
            for _ in range(10):
                phash_range_cache.purge_over_byte_budget(
                    str(self.root), 12_288, active_floor_seconds=0.0, now=None)
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=15)

        self.assertEqual(failures, [])
        self.assertGreater(len(reads), 24)
        for window, stored in (read for read in reads if read is not None):
            self.assertEqual(len(window), 4096, "a read was truncated by a concurrent eviction")
            self.assertEqual(stored, 4096)
        self.assertEqual(len(live._cached_block(0, 0, 4096)[0]), 4096)
        self.assertEqual(self.cache.blocks_of(Path(victim.cache_dir)), [])


class WorkerWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cache = CacheScaffold(self.root)

    def test_the_phash_worker_sweeps_its_cache_to_the_cap(self) -> None:
        self.cache.entry("job-a", [4096], mtime=IDLE, ledger_at=IDLE)
        with mock.patch.object(phash_worker, "PHASH_RANGE_CACHE_DIR", str(self.root)), \
                mock.patch.dict(os.environ, {phash_range_cache.ENV_MAX_TOTAL_BYTES: "1"}):
            self.assertEqual(phash_worker._enforce_range_cache_byte_cap(now=NOW), 1)
        self.assertEqual(self.cache.surviving("job-a"), [])

    def test_the_phash_worker_without_a_cap_touches_nothing(self) -> None:
        self.cache.entry("job-a", [4096], mtime=IDLE, ledger_at=IDLE)
        with mock.patch.object(phash_worker, "PHASH_RANGE_CACHE_DIR", str(self.root)), \
                mock.patch.dict(os.environ, {phash_range_cache.ENV_MAX_TOTAL_BYTES: "0"}):
            self.assertEqual(phash_worker._enforce_range_cache_byte_cap(now=NOW), 0)
        self.assertEqual(self.cache.surviving("job-a"), [block_name(0)])

    def test_the_logged_purge_runs_expiry_and_then_the_byte_cap(self) -> None:
        with mock.patch.object(phash_worker, "_purge_expired_range_caches",
                               return_value=2) as expired, \
                mock.patch.object(phash_worker, "_enforce_range_cache_byte_cap",
                                  return_value=3) as capped:
            phash_worker._purge_range_caches_logged()
        self.assertEqual((expired.call_count, capped.call_count), (1, 1))

    def test_a_failing_expiry_still_runs_the_byte_cap(self) -> None:
        with mock.patch.object(phash_worker, "_purge_expired_range_caches",
                               side_effect=OSError("disk")), \
                mock.patch.object(phash_worker, "_enforce_range_cache_byte_cap",
                                  return_value=0) as capped:
            phash_worker._purge_range_caches_logged()
        self.assertEqual(capped.call_count, 1)

    def test_a_failing_byte_cap_does_not_reach_the_worker_loop(self) -> None:
        with mock.patch.object(phash_worker, "_purge_expired_range_caches", return_value=0), \
                mock.patch.object(phash_worker, "_enforce_range_cache_byte_cap",
                                  side_effect=OSError("disk")):
            phash_worker._purge_range_caches_logged()

    def test_the_visual_worker_sweeps_only_on_its_hourly_slot(self) -> None:
        with mock.patch.object(video_visual_worker, "_purge_range_caches", return_value=0), \
                mock.patch.object(video_visual_worker, "_enforce_range_cache_byte_cap",
                                  return_value=0) as capped:
            video_visual_worker._last_range_purge = -1_000_000.0
            self.addCleanup(setattr, video_visual_worker, "_last_range_purge", 0.0)
            video_visual_worker._purge_range_caches_due(clock=lambda: 100.0)
            video_visual_worker._purge_range_caches_due(clock=lambda: 200.0)
            self.assertEqual(capped.call_count, 1)

    def test_the_visual_worker_cap_reaches_the_shared_cache(self) -> None:
        self.cache.entry("job-a", [4096, 1024], mtime=IDLE, ledger_at=IDLE)
        with mock.patch.dict(os.environ, {"PHASH_RANGE_CACHE_DIR": str(self.root),
                                          phash_range_cache.ENV_MAX_TOTAL_BYTES: "1"}):
            self.assertEqual(video_visual_worker._enforce_range_cache_byte_cap(now=NOW), 2)
        self.assertEqual(self.cache.surviving("job-a"), [])


if __name__ == "__main__":
    unittest.main()
