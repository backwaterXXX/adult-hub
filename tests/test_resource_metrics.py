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
