"""A range cache on a failing disk: full, short, or holding a torn block.

The block cache is an optimisation, so a disk that cannot hold a block must not
cost the bytes that were already paid for, and must not be believed later.  Every
fault here is raised at one call the gateway makes; no test fills a volume.
"""

import errno
import json
import os
import tempfile
import unittest

from unittest.mock import patch

from tests.test_video_fingerprints_serving import (
    FingerprintHarness,
    PREFETCH,
    SIZE,
    SOURCE,
)


def enospc():
    return OSError(errno.ENOSPC, "No space left on device")


def eio():
    return OSError(errno.EIO, "Input/output error")


class FaultyDisk:
    """Real files in a real directory, with the failures a bad disk returns.

    Each bucket names an operation and maps it to an exception factory: ``block``
    covers the ``range-`` temporary, ``ledger`` the ``usage-`` one and ``read`` the
    published ``<start>.range``.  ``"<op>_after": n`` lets the first n calls of that
    kind through, so a fault can land on a chosen block instead of the first one.
    """

    _KINDS = {"range-": "block", "usage-": "ledger"}

    def __init__(self, *, block=None, ledger=None, read=None):
        self.buckets = {"block": dict(block or {}), "ledger": dict(ledger or {}),
                        "read": dict(read or {})}
        self.faults = []
        self.renames = []
        self._counts = {}
        self._fd_kind = {}

    def __getattr__(self, name):
        return getattr(os, name)

    def claim(self, kind, op):
        """Whether this call is the one that has to fail."""
        bucket = self.buckets[kind]
        if bucket.get(op) is None:
            return False
        self._counts[(kind, op)] = count = self._counts.get((kind, op), 0) + 1
        if count <= int(bucket.get(f"{op}_after", 0)):
            return False
        until = bucket.get(f"{op}_until")
        if until is not None and count > int(until):
            return False
        self.faults.append(f"{kind}.{op}")
        return True

    def fire(self, kind, op):
        if self.claim(kind, op):
            raise self.buckets[kind][op]()

    # -- writing ------------------------------------------------------------

    def mkstemp(self, suffix="", prefix="tmp", dir=None, text=False):
        fd, path = tempfile.mkstemp(suffix=suffix, prefix=prefix, dir=dir, text=text)
        kind = self._KINDS.get(prefix)
        if kind is not None:
            self._fd_kind[fd] = kind
        return fd, path

    def fdopen(self, fd, mode="r", buffering=-1, **kwargs):
        handle = os.fdopen(fd, mode, buffering, **kwargs)
        kind = self._fd_kind.get(fd)
        return _FaultyHandle(handle, self, kind) if kind else handle

    def fsync(self, fd):
        kind = self._fd_kind.get(fd)
        if kind:
            self.fire(kind, "fsync")
        return os.fsync(fd)

    def replace(self, src, dst):
        self.renames.append(dst)
        for prefix, kind in self._KINDS.items():
            if os.path.basename(src).startswith(prefix):
                self.fire(kind, "replace")
        return os.replace(src, dst)

    # -- reading ------------------------------------------------------------

    def open(self, path, flags, mode=0o777, *args, **kwargs):
        if str(path).endswith(".range"):
            self.fire("read", "open")
        fd = os.open(path, flags, mode, *args, **kwargs)
        if str(path).endswith(".range"):
            self._fd_kind[fd] = "read"
        return fd

    def pread(self, fd, count, offset):
        if self._fd_kind.get(fd) == "read":
            self.fire("read", "pread")
        return os.pread(fd, count, offset)

    def unlink(self, path):
        if str(path).endswith(".range"):
            self.fire("read", "unlink")
        return os.unlink(path)


class _FaultyHandle:
    """The file object the cache writes through, with the scripted faults on it."""

    def __init__(self, handle, disk, kind):
        self._handle = handle
        self._disk = disk
        self._kind = kind

    def write(self, data):
        self._disk.fire(self._kind, "write")
        short = self._disk.buckets[self._kind].get("short")
        if short is None or not self._disk.claim(self._kind, "short"):
            return self._handle.write(data)
        # The count a failing disk really returns: fewer bytes than it was handed.
        return self._handle.write(bytes(data)[:int(short)])

    def flush(self):
        self._disk.fire(self._kind, "flush")
        return self._handle.flush()

    def fileno(self):
        return self._handle.fileno()

    def close(self):
        return self._handle.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return None


class _TempfileThrough:
    """``tempfile`` as the gateway sees it: only ``mkstemp`` is scripted."""

    def __init__(self, disk):
        self._disk = disk
        self._real = tempfile

    def mkstemp(self, suffix="", prefix="tmp", dir=None, text=False):
        return self._disk.mkstemp(suffix=suffix, prefix=prefix, dir=dir, text=text)

    def __getattr__(self, name):
        return getattr(self._real, name)


class DiskHarness(FingerprintHarness):
    """The serving harness plus the knobs every disk-failure test needs."""

    def setUp(self):
        super().setUp()
        # A released reservation goes to the shared daily ledger; keep it out of the
        # checkout, since only the per-block counter is stubbed here.
        ledger = self.root / "daily-usage.json"
        self.stack.enter_context(patch.dict(os.environ, {"TELEGRAM_FINGERPRINT_USAGE_PATH": str(ledger)}))

    def break_disk(self, **buckets):
        disk = FaultyDisk(**buckets)
        self.module.os = disk
        self.module.tempfile = _TempfileThrough(disk)
        return disk

    def mend_disk(self):
        self.module.os = os
        self.module.tempfile = tempfile

    def blocks(self, budget):
        return sorted(name for name in os.listdir(budget.cache_dir) if name.endswith(".range"))

    def strays(self, budget):
        return sorted(name for name in os.listdir(budget.cache_dir)
                      if name.startswith(("range-", "usage-")))

    def charged(self):
        return [charge[0] for charge in self.ledger.charges]

    def plant(self, budget, start, payload):
        with open(os.path.join(budget.cache_dir, f"{start}.range"), "wb") as handle:
            handle.write(payload)


class TestTornBlocks(DiskHarness):
    """A block the disk left shorter than its slot answers no read."""

    def test_a_truncated_block_is_not_a_cache_hit(self):
        budget = self.cached_budget()
        self.plant(budget, PREFETCH, SOURCE[PREFETCH:PREFETCH + PREFETCH - 4096])

        end, data = budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual((end, data), (PREFETCH + 31, SOURCE[PREFETCH:PREFETCH + 32]))
        self.assertIn((PREFETCH, PREFETCH + PREFETCH - 1), self.resolver.requested_ranges())

    def test_an_empty_block_is_not_a_cache_hit(self):
        budget = self.cached_budget()
        self.plant(budget, PREFETCH, b"")

        _end, data = budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual(data, SOURCE[PREFETCH:PREFETCH + 32])
        self.assertIn((PREFETCH, PREFETCH + PREFETCH - 1), self.resolver.requested_ranges())

    def test_a_truncated_block_is_replaced_by_a_full_one(self):
        budget = self.cached_budget()
        path = os.path.join(budget.cache_dir, f"{PREFETCH}.range")
        self.plant(budget, PREFETCH, SOURCE[PREFETCH:PREFETCH + 100])

        _end, data = budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual(data, SOURCE[PREFETCH:PREFETCH + 32])
        self.assertEqual(os.path.getsize(path), PREFETCH)
        self.assertEqual(budget.bytes_read, PREFETCH)

    def test_a_block_wider_than_its_slot_is_still_refused(self):
        budget = self.cached_budget()
        budget.total_size = PREFETCH + 1_000
        self.plant(budget, PREFETCH, bytes(PREFETCH + 16))

        with self.assertRaisesRegex(ValueError, "unexpected size"):
            budget.fetch(PREFETCH, PREFETCH + 31)

    def test_a_truncated_final_block_is_not_a_cache_hit(self):
        budget = self.cached_budget()
        tail = SOURCE[2 * PREFETCH:]
        self.plant(budget, 2 * PREFETCH, tail[:len(tail) - 7])

        _end, data = budget.fetch(2 * PREFETCH, SIZE - 1)

        self.assertEqual(data, tail)
        self.assertEqual(len(self.blocks(budget)), 1)
        self.assertEqual(os.path.getsize(os.path.join(budget.cache_dir, f"{2 * PREFETCH}.range")),
                         len(tail))

    def test_a_rejected_block_cannot_stall_the_reader(self):
        budget = self.cached_budget()
        budget.fetch(0, 31)
        self.break_disk(read={"pread": eio, "pread_until": 1, "unlink": eio})

        _end, data = budget.fetch(64, 95)

        self.assertEqual(data, SOURCE[64:96])
        self.assertEqual(self.resolver.requested_ranges().count((0, PREFETCH - 1)), 2)


class TestUnreadableBlocks(DiskHarness):
    """A block the disk refuses to hand back is a miss, not a dead job."""

    def test_a_block_that_cannot_be_opened_is_a_miss_not_a_failure(self):
        budget = self.cached_budget()
        budget.fetch(0, 31)
        self.break_disk(read={"open": eio, "open_until": 1})

        _end, data = budget.fetch(64, 95)

        self.assertEqual(data, SOURCE[64:96])
        self.assertEqual(self.resolver.requested_ranges().count((0, PREFETCH - 1)), 2)

    def test_a_block_that_fails_mid_read_is_a_miss_not_a_failure(self):
        budget = self.cached_budget()
        budget.fetch(0, 31)
        self.break_disk(read={"pread": eio, "pread_until": 1})

        _end, data = budget.fetch(64, 95)

        self.assertEqual(data, SOURCE[64:96])

    def test_a_directory_in_a_block_slot_is_a_miss_not_a_failure(self):
        budget = self.cached_budget()
        os.mkdir(os.path.join(budget.cache_dir, f"{PREFETCH}.range"))

        _end, data = budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual(data, SOURCE[PREFETCH:PREFETCH + 32])

    def test_one_bad_block_does_not_hide_a_good_neighbour(self):
        budget = self.cached_budget()
        budget.fetch(0, 31)
        self.plant(budget, PREFETCH, SOURCE[PREFETCH:PREFETCH + 10])

        first, _ = budget.fetch(0, 15)
        _end, second = budget.fetch(PREFETCH + 16, PREFETCH + 31)

        self.assertEqual((first, second), (15, SOURCE[PREFETCH + 16:PREFETCH + 32]))
        self.assertEqual(self.resolver.requested_ranges().count((0, PREFETCH - 1)), 1)


class TestFailedWrites(DiskHarness):
    """Nothing reaches the published name unless the whole block is on disk."""

    def assert_cached_nothing_but_served(self, budget, disk, fault):
        self.assertEqual(budget.fetch(0, 31), (31, SOURCE[:32]))
        self.assertEqual(self.blocks(budget), [])
        self.assertEqual(self.strays(budget), [])
        self.assertEqual(budget.bytes_read, PREFETCH)
        self.assertEqual(self.charged(), [PREFETCH])
        self.assertEqual(disk.faults, [fault])

    def test_a_short_block_write_is_not_published(self):
        budget = self.cached_budget()
        disk = self.break_disk(block={"short": 1000})

        self.assert_cached_nothing_but_served(budget, disk, "block.short")

    def test_a_full_disk_while_writing_a_block_costs_no_extra_bytes(self):
        budget = self.cached_budget()
        disk = self.break_disk(block={"write": enospc})

        self.assert_cached_nothing_but_served(budget, disk, "block.write")

    def test_a_full_disk_while_flushing_a_block_costs_no_extra_bytes(self):
        budget = self.cached_budget()
        disk = self.break_disk(block={"flush": enospc})

        self.assert_cached_nothing_but_served(budget, disk, "block.flush")

    def test_a_full_disk_while_fsyncing_a_block_costs_no_extra_bytes(self):
        budget = self.cached_budget()
        disk = self.break_disk(block={"fsync": enospc})

        self.assert_cached_nothing_but_served(budget, disk, "block.fsync")

    def test_a_full_disk_while_renaming_a_block_leaves_no_temp_and_no_hit(self):
        budget = self.cached_budget()
        disk = self.break_disk(block={"replace": enospc})

        self.assertEqual(budget.fetch(0, 31), (31, SOURCE[:32]))

        self.assertEqual(os.listdir(budget.cache_dir), ["usage.json"])
        self.assertEqual([name for name in disk.renames if name.endswith(".range")],
                         [os.path.join(budget.cache_dir, "0.range")])

    def test_a_failed_write_is_served_from_memory_not_downloaded_twice(self):
        budget = self.cached_budget()
        self.break_disk(block={"write": enospc})

        budget.fetch(0, 31)
        _end, data = budget.fetch(1_024, 1_055)

        self.assertEqual(data, SOURCE[1_024:1_056])
        self.assertEqual(self.resolver.requested_ranges(), [(0, PREFETCH - 1)])

    def test_a_full_disk_costs_one_charge_per_block(self):
        budget = self.cached_budget()
        self.break_disk(block={"write": enospc})

        budget.fetch(0, 31)
        budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual(self.resolver.requested_ranges(),
                         [(0, PREFETCH - 1), (PREFETCH, 2 * PREFETCH - 1)])
        self.assertEqual(budget.bytes_read, 2 * PREFETCH)

    def test_the_cache_recovers_when_the_disk_does(self):
        budget = self.cached_budget()
        self.break_disk(block={"write": enospc, "write_until": 1})

        budget.fetch(0, 31)
        budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual(self.blocks(budget), [f"{PREFETCH}.range"])
        self.assertEqual(budget.bytes_read, 2 * PREFETCH)

    def test_a_short_write_leaves_nothing_for_the_next_attempt_to_believe(self):
        first = self.cached_budget()
        disk = self.break_disk(block={"short": 1000})
        self.assertEqual(first.fetch(0, 31), (31, SOURCE[:32]))

        self.mend_disk()
        self.assertEqual(disk.faults, ["block.short"])
        resumed = self.cached_budget()
        _end, data = resumed.fetch(0, 31)

        self.assertEqual(data, SOURCE[:32])
        self.assertEqual(self.blocks(resumed), [f"{0}.range"])
        self.assertEqual(os.path.getsize(os.path.join(resumed.cache_dir, "0.range")), PREFETCH)


class TestLedgerUnderFullDisk(DiskHarness):
    """A charge the disk cannot record must not be counted as spent."""

    def ledger_bytes(self, budget):
        with open(budget.usage_path, encoding="utf-8") as handle:
            return json.load(handle)["bytes_reserved"]

    def test_a_full_disk_on_the_ledger_refunds_the_unrecorded_charge(self):
        budget = self.cached_budget()
        self.break_disk(ledger={"write": enospc, "write_after": 1})

        with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
            budget.fetch(0, 31)

        self.assertEqual(budget.bytes_read, 0)
        self.assertEqual(self.ledger_bytes(budget), 0)
        self.assertEqual(self.strays(budget), [])
        self.assertEqual(self.charged(), [PREFETCH])

    def test_a_charge_the_disk_refused_is_available_to_the_next_attempt(self):
        budget = self.cached_budget()
        self.break_disk(ledger={"write": enospc, "write_after": 1})
        with self.assertRaises(RuntimeError):
            budget.fetch(0, 31)

        self.mend_disk()
        resumed = self.cached_budget()
        end, data = resumed.fetch(0, 31)

        self.assertEqual((end, data), (31, SOURCE[:32]))
        self.assertEqual(resumed.bytes_read, PREFETCH)
        self.assertEqual(self.ledger_bytes(resumed), PREFETCH)

    def test_a_ledger_write_that_never_lands_never_publishes_a_block(self):
        budget = self.cached_budget()
        self.break_disk(ledger={"write": enospc, "write_after": 1}, block={"write": enospc})

        with self.assertRaises(RuntimeError):
            budget.fetch(0, 31)

        self.assertEqual(self.blocks(budget), [])
        self.assertEqual(self.strays(budget), [])
        self.assertEqual(self.resolver.requested_ranges(), [])


if __name__ == "__main__":
    unittest.main()
