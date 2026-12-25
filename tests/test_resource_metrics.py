from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from common.resource_metrics import (
    ResourceSampler,
    cpu_utilization,
    memory_utilization,
    resource_delta,
)


def usage(utime=1.0, stime=0.5, maxrss=2048):
    return SimpleNamespace(ru_utime=utime, ru_stime=stime, ru_maxrss=maxrss)


class ResourceMetricsTests(unittest.TestCase):
    def test_cgroup_v2_cpu_memory_and_process_disk_are_measured(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc = root / "proc"
            cgroup = root / "cgroup"
            (proc / "self").mkdir(parents=True)
            cgroup.mkdir()
            (proc / "self/statm").write_text("100 25 0 0 0 0 0\n")
            (proc / "self/io").write_text("rchar: 100\nwchar: 50\nread_bytes: 20\nwrite_bytes: 10\n")
            (cgroup / "cpu.stat").write_text("usage_usec 1000000\n")
            (cgroup / "cpu.max").write_text("200000 100000\n")
            (cgroup / "memory.current").write_text("512\n")
            (cgroup / "memory.max").write_text("1024\n")
            clocks = iter((10.0, 10.0))
            sampler = ResourceSampler(
                proc_root=proc,
                cgroup_root=cgroup,
                clock=lambda: next(clocks),
                wall_clock=lambda: 100.0,
                cpu_count=2,
            )
            with patch("common.resource_metrics.resource.getrusage", side_effect=(usage(), usage(0.25, 0.25, 1024))):
                snapshot = sampler.sample()

            self.assertEqual(snapshot.cgroup_source, "cgroup-v2")
            self.assertEqual(snapshot.cgroup_cpu_seconds, 1.0)
            self.assertEqual(snapshot.cgroup_cpu_limit, 2.0)
            self.assertEqual(memory_utilization(snapshot), 0.5)
            self.assertEqual(snapshot.disk["read_bytes"], 20)
            later = replace(snapshot, captured_monotonic=11.0, cgroup_cpu_seconds=2.0)
            self.assertEqual(cpu_utilization(snapshot, later), (0.5, "container-shared"))
            delta = resource_delta(snapshot, later, cpu_count=2)
            self.assertEqual(delta["cpu_scope"], "container-shared")
            self.assertIn("lifetime high-water mark", delta["memory_scope"])

    def test_process_fallback_is_explicitly_shared_and_approximate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sampler = ResourceSampler(proc_root=root / "missing", cgroup_root=root / "missing", cpu_count=2)
            with patch("common.resource_metrics.resource.getrusage", side_effect=(usage(), usage(0.25, 0.25))):
                before = sampler.sample()
            with patch("common.resource_metrics.resource.getrusage", side_effect=(usage(1.5, 0.5), usage(0.375, 0.375))):
                after = replace(sampler.sample(), captured_monotonic=before.captured_monotonic + 1.0)
            value, scope = cpu_utilization(before, after, cpu_count=2)
            self.assertAlmostEqual(value, 0.375)
            self.assertEqual(scope, "process-and-reaped-children-shared-approximate")
            self.assertIsNone(memory_utilization(after))
            self.assertEqual(after.disk, {})

    def test_missing_cgroup_limit_is_not_reported_as_zero_load(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "cpu.stat").write_text("usage_usec 1000000\n")
            (root / "cpu.max").write_text("max 100000\n")
            (root / "memory.current").write_text("512\n")
            (root / "memory.max").write_text("max\n")
            sampler = ResourceSampler(proc_root=root / "none", cgroup_root=root)
            with patch("common.resource_metrics.resource.getrusage", side_effect=(usage(), usage())):
                snapshot = sampler.sample()
            self.assertIsNone(snapshot.cgroup_cpu_limit)
            self.assertIsNone(snapshot.cgroup_memory_limit_bytes)
            self.assertIsNone(memory_utilization(snapshot))
            later = replace(
                snapshot,
                captured_monotonic=snapshot.captured_monotonic + 1.0,
                process_cpu_seconds=snapshot.process_cpu_seconds + 0.5,
            )
            value, scope = cpu_utilization(snapshot, later, cpu_count=2)
            self.assertAlmostEqual(value, 0.25)
            self.assertEqual(
                scope,
                "process-and-reaped-children-shared-approximate-cgroup-limit-unavailable",
            )


if __name__ == "__main__":
    unittest.main()


def v2_fixture(root: Path, *, current: int, maximum: str, stat: dict[str, int] | None):
    (root / "cpu.stat").write_text("usage_usec 1000000\n")
    (root / "cpu.max").write_text("400000 100000\n")
    (root / "memory.current").write_text(f"{current}\n")
    (root / "memory.max").write_text(f"{maximum}\n")
    if stat is not None:
        (root / "memory.stat").write_text("".join(f"{k} {v}\n" for k, v in stat.items()))


def sample_v2(root: Path) -> object:
    sampler = ResourceSampler(proc_root=root / "proc", cgroup_root=root)
    with patch("common.resource_metrics.resource.getrusage", side_effect=(usage(), usage())):
        return sampler.sample()


class MemoryReclaimableTests(unittest.TestCase):
    """The resolver queue stalled because page cache counted as memory pressure."""

    def test_reclaimable_cache_and_slab_do_not_count_as_pressure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Live 2026-12-25 resolver readings: raw 0.7473 stuck inside the
            # 0.65..0.85 hysteresis band although anon alone was 0.640.
            v2_fixture(root, current=1_604_763_648, maximum="2147483648", stat={
                "anon": 1_375_305_728, "file": 118_489_088, "shmem": 0,
                "file_dirty": 0, "file_writeback": 0, "inactive_file": 96_000_000,
                "slab_reclaimable": 93_323_264, "slab_unreclaimable": 1_597_032,
                "slab": 94_920_296,
            })
            snapshot = sample_v2(root)
            # The ``slab`` total is the sum of the two halves: reading it would
            # count ``slab_reclaimable`` twice.
            self.assertEqual(snapshot.cgroup_memory_reclaimable_bytes, 118_489_088 + 93_323_264)
            value = memory_utilization(snapshot)
            self.assertAlmostEqual(value, (1_604_763_648 - 118_489_088 - 93_323_264) / 2_147_483_648)
            self.assertLess(value, 0.65)
            self.assertLess(value, 1_604_763_648 / 2_147_483_648)

    def test_active_clean_cache_counts_as_reclaimable_while_shmem_does_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Evicting active file cache costs a re-read, not an OOM, so it is
            # still counted as reclaimable; a container that fills its limit with
            # tmpfs must not be able to read 0.0 pressure out of the metric.
            v2_fixture(root, current=1_000, maximum="2000", stat={
                "anon": 400, "file": 500, "shmem": 400, "file_dirty": 0, "file_writeback": 0,
                "active_file": 400, "inactive_file": 100, "slab_reclaimable": 0,
            })
            snapshot = sample_v2(root)
            self.assertEqual(snapshot.cgroup_memory_reclaimable_bytes, 100)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.45)

    def test_dirty_and_writeback_pages_stay_part_of_pressure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Downloads make the sync container hold dirty cache: reclaiming it
            # means synchronous writeback, which is the stall being avoided.
            v2_fixture(root, current=1_000, maximum="1000", stat={
                "file": 800, "shmem": 0, "file_dirty": 400, "file_writeback": 100,
                "slab_reclaimable": 0,
            })
            snapshot = sample_v2(root)
            self.assertEqual(snapshot.cgroup_memory_reclaimable_bytes, 300)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.7)

    def test_absent_shmem_key_falls_back_to_the_raw_ratio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # A breakdown that cannot say how much of ``file`` is tmpfs must not
            # be treated as "no tmpfs".
            v2_fixture(root, current=900, maximum="1000", stat={
                "file": 800, "file_dirty": 0, "file_writeback": 0, "slab_reclaimable": 0,
            })
            snapshot = sample_v2(root)
            self.assertIsNone(snapshot.cgroup_memory_reclaimable_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.9)

    def test_absent_writeback_keys_fall_back_to_the_raw_ratio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_fixture(root, current=900, maximum="1000", stat={
                "file": 800, "shmem": 0, "slab_reclaimable": 0,
            })
            snapshot = sample_v2(root)
            self.assertIsNone(snapshot.cgroup_memory_reclaimable_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.9)

    def test_missing_memory_stat_falls_back_to_raw_ratio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_fixture(root, current=900, maximum="1000", stat=None)
            snapshot = sample_v2(root)
            self.assertIsNone(snapshot.cgroup_memory_reclaimable_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.9)

    def test_partial_memory_stat_keys_fall_back_to_raw_ratio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_fixture(root, current=900, maximum="1000", stat={"anon": 900})
            snapshot = sample_v2(root)
            self.assertIsNone(snapshot.cgroup_memory_reclaimable_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.9)

    def test_unparsable_memory_stat_value_falls_back_to_raw_ratio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_fixture(root, current=900, maximum="1000", stat={"file": 800, "shmem": 0})
            (root / "memory.stat").write_text(
                "file 800\nshmem 0\nfile_dirty 0\nfile_writeback 0\nslab_reclaimable -x\n")
            snapshot = sample_v2(root)
            self.assertIsNone(snapshot.cgroup_memory_reclaimable_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.9)

    def test_reclaimable_above_current_never_goes_negative(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Torn read between memory.current and memory.stat: keep the raw ratio.
            v2_fixture(root, current=512, maximum="1024", stat={
                "file": 600, "shmem": 0, "file_dirty": 0, "file_writeback": 0,
                "slab_reclaimable": 100,
            })
            snapshot = sample_v2(root)
            self.assertGreaterEqual(snapshot.cgroup_memory_reclaimable_bytes, snapshot.cgroup_memory_current_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.5)

    def test_cgroup_v1_keeps_the_legacy_raw_ratio(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "cpu").mkdir()
            (root / "memory").mkdir()
            (root / "cpu/cpuacct.usage").write_text("1000000000\n")
            (root / "cpu/cpu.cfs_quota_us").write_text("400000\n")
            (root / "cpu/cpu.cfs_period_us").write_text("100000\n")
            (root / "memory/memory.usage_in_bytes").write_text("900\n")
            (root / "memory/memory.limit_in_bytes").write_text("1000\n")
            (root / "memory/memory.stat").write_text("total_inactive_file 800\n")
            snapshot = sample_v2(root)
            self.assertEqual(snapshot.cgroup_source, "cgroup-v1")
            self.assertIsNone(snapshot.cgroup_memory_reclaimable_bytes)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.9)

    def test_snapshots_without_the_breakdown_field_keep_legacy_behavior(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_fixture(root, current=900, maximum="1000", stat={
                "anon": 100, "file": 700, "shmem": 0, "file_dirty": 0, "file_writeback": 0,
                "slab_reclaimable": 0,
            })
            snapshot = sample_v2(root)
            legacy = replace(snapshot, cgroup_memory_reclaimable_bytes=None)
            self.assertAlmostEqual(memory_utilization(legacy), 0.9)
            zeroed = replace(snapshot, cgroup_memory_reclaimable_bytes=0)
            self.assertAlmostEqual(memory_utilization(zeroed), 0.9)

    def test_resource_delta_and_to_dict_expose_the_pressure_view(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_fixture(root, current=1000, maximum="2000", stat={
                "anon": 300, "file": 600, "shmem": 0, "file_dirty": 0, "file_writeback": 0,
                "slab_reclaimable": 100,
            })
            snapshot = sample_v2(root)
            later = replace(snapshot, captured_monotonic=snapshot.captured_monotonic + 1.0)
            self.assertAlmostEqual(memory_utilization(snapshot), 0.15)
            self.assertAlmostEqual(resource_delta(snapshot, later)["memory_utilization"], 0.15)
            self.assertEqual(snapshot.to_dict()["cgroup"]["memory_reclaimable_bytes"], 700)
