from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common.adaptive_throttle import AdaptiveResourceGovernor, GovernorSettings
from common.config_loader import ConfigError, parse_and_validate_config


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeSampler:
    cpu_count = 1

    def __init__(self, clock, values):
        self.clock = clock
        self.values = values

    def sample(self):
        eligible = [value for value in self.values if value[0] <= self.clock()]
        _at, cpu, memory = eligible[-1]
        return SimpleNamespace(cpu=cpu, memory=memory, cgroup_source="fake-shared")


class GovernorTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.active = False
        self.cpu_patch = patch(
            "common.adaptive_throttle.cpu_utilization",
            side_effect=lambda _before, after, cpu_count: (after.cpu, "fake-shared"),
        )
        self.memory_patch = patch(
            "common.adaptive_throttle.memory_utilization",
            side_effect=lambda snapshot: snapshot.memory,
        )
        self.cpu_patch.start()
        self.memory_patch.start()
        self.addCleanup(self.cpu_patch.stop)
        self.addCleanup(self.memory_patch.stop)

    def governor(self, values, **overrides):
        settings = GovernorSettings(
            cpu_high=0.80,
            cpu_low=0.50,
            memory_high=0.80,
            memory_low=0.50,
            high_dwell_seconds=10.0,
            resume_stable_seconds=5.0,
            max_defer_seconds=100.0,
            sample_seconds=1.0,
        )
        for key, value in overrides.items():
            settings = type(settings)(**{**settings.__dict__, key: value})
        return AdaptiveResourceGovernor(
            playback_active=lambda: self.active,
            sampler=FakeSampler(self.clock, values),
            settings=settings,
            clock=self.clock,
        )

    def test_playback_defers_face_first_and_resumes_after_stable_window(self):
        self.active = True
        governor = self.governor([(0, 0.0, 0.1)])
        self.assertEqual(governor.background_limit(8), 4)
        self.assertEqual(governor.batch_size(100), 50)
        self.assertTrue(governor.should_defer("face"))
        self.assertFalse(governor.should_defer("phash"))
        self.assertFalse(governor.should_defer("sync"))

        self.active = False
        self.clock.advance(1)
        self.assertEqual(governor.background_limit(8), 4)
        self.clock.advance(4)
        self.assertEqual(governor.background_limit(8), 4)
        self.clock.advance(1)
        self.assertEqual(governor.background_limit(8), 8)
        self.assertFalse(governor.should_defer("face"))

    def test_short_cpu_spike_does_not_flap_and_resume_is_gradual(self):
        governor = self.governor([
            (0, 0.0, 0.1),
            (1, 0.90, 0.1),
            (5, 0.90, 0.1),
            (11, 0.90, 0.1),
            (12, 0.70, 0.1),
            (17, 0.70, 0.1),
            (18, 0.20, 0.1),
            (22, 0.20, 0.1),
            (23, 0.20, 0.1),
            (28, 0.20, 0.1),
        ])
        self.assertEqual(governor.background_limit(8), 8)
        self.clock.advance(1)
        self.assertEqual(governor.background_limit(8), 8)  # high dwell has just started
        self.clock.advance(4)
        self.assertEqual(governor.background_limit(8), 8)  # short spike is ignored
        self.clock.advance(6)
        self.assertEqual(governor.background_limit(8), 2)
        self.assertTrue(governor.should_defer("phash"))

        self.clock.advance(1)
        self.assertEqual(governor.snapshot()["level"], 2)  # between thresholds: hold
        self.clock.advance(5)
        self.assertEqual(governor.snapshot()["level"], 2)
        self.clock.advance(1)
        self.assertEqual(governor.snapshot()["level"], 2)  # low starts resume window
        self.clock.advance(4)
        self.assertEqual(governor.snapshot()["level"], 2)
        self.clock.advance(1)
        self.assertEqual(governor.snapshot()["level"], 1)  # one level at a time
        self.clock.advance(5)
        self.assertEqual(governor.snapshot()["level"], 0)

    def test_critical_memory_and_anti_starvation_allow_one_unit(self):
        governor = self.governor([(0, 0.0, 0.96)], max_defer_seconds=10.0)
        self.assertEqual(governor.background_limit(8), 1)
        self.assertTrue(governor.should_defer("sync"))
        self.clock.advance(11)
        self.assertFalse(governor.should_defer("sync"))
        self.assertTrue(governor.should_defer("sync"))  # allowance is one-shot without a claim
        governor.note_started("sync")
        self.assertTrue(governor.should_defer("sync"))

    def test_missing_and_expired_telemetry_does_not_hold_queue(self):
        governor = self.governor([(0, 0.0, 0.1)])
        self.assertFalse(governor.should_defer("face"))
        self.assertEqual(governor.snapshot()["playback_active_proxy"], False)

        def broken():
            raise OSError("ledger unavailable")

        governor._playback_active = broken
        self.clock.advance(1)
        self.assertTrue(governor.should_defer("face"))
        self.assertEqual(governor.snapshot()["playback_telemetry"], "error-conservative")

    def test_kill_switch_restores_previous_limits(self):
        self.active = True
        governor = self.governor([(0, 0.0, 0.1)], enabled=False)
        self.assertEqual(governor.background_limit(8), 8)
        self.assertEqual(governor.batch_size(100), 100)
        self.assertFalse(governor.should_defer("face"))

        enabled = self.governor([(0, 0.0, 0.1)])
        self.assertEqual(enabled.background_limit(8), 4)
        with patch.dict(os.environ, {"BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED": "false"}):
            self.assertEqual(enabled.background_limit(8), 8)
            self.assertFalse(enabled.should_defer("face"))
            snapshot = enabled.snapshot()
            self.assertFalse(snapshot["enabled"])
            self.assertEqual(snapshot["level"], 0)
            self.assertEqual(snapshot["reasons"], ["disabled"])

    def test_legacy_priority_switch_does_not_disable_adaptive_governor(self):
        self.active = True
        governor = self.governor([(0, 0.0, 0.1)])
        with patch.dict(os.environ, {"PLAYBACK_PRIORITY_ENABLED": "false"}):
            self.assertEqual(governor.background_limit(8), 4)
            self.assertTrue(governor.should_defer("face"))

    def test_parallel_calls_do_not_duplicate_transitions(self):
        self.active = True
        governor = self.governor([(0, 0.0, 0.1)])
        with ThreadPoolExecutor(max_workers=8) as executor:
            limits = list(executor.map(lambda _index: governor.background_limit(8), range(100)))
        self.assertEqual(limits, [4] * 100)
        snapshot = governor.snapshot()
        self.assertEqual(snapshot["level"], 1)
        self.assertEqual(snapshot["transitions"], 1)

    def test_restart_with_expired_playback_drains_without_old_state(self):
        governor = self.governor([(0, 0.0, 0.1)])
        self.assertFalse(governor.should_defer("face"))
        self.assertFalse(governor.should_defer("phash"))
        self.assertEqual(governor.snapshot()["transitions"], 0)


class GovernorConfigTests(unittest.TestCase):
    def test_defaults_and_kill_switch_are_validated(self):
        config = parse_and_validate_config({"sync": {}, "sources": []})
        self.assertTrue(config.sync.background_resource_optimization_enabled)
        self.assertEqual(config.sync.background_cpu_high, 0.85)
        self.assertEqual(config.sync.background_cpu_low, 0.60)
        self.assertEqual(config.sync.background_memory_high, 0.85)
        self.assertEqual(config.sync.background_memory_low, 0.65)
        self.assertEqual(config.sync.background_sample_seconds, 5.0)

        disabled = parse_and_validate_config({
            "sync": {"background_resource_optimization_enabled": False}, "sources": [],
        })
        self.assertFalse(disabled.sync.background_resource_optimization_enabled)

    def test_threshold_order_and_sample_interval_are_checked(self):
        with self.assertRaises(ConfigError):
            parse_and_validate_config({
                "sync": {"background_cpu_low": 0.9, "background_cpu_high": 0.8}, "sources": [],
            })
        with self.assertRaises(ConfigError):
            parse_and_validate_config({
                "sync": {"background_sample_seconds": 0}, "sources": [],
            })


if __name__ == "__main__":
    unittest.main()


class CgroupCachePressureIntegrationTests(unittest.TestCase):
    """End-to-end: ResourceSampler cgroup files -> real memory_utilization -> governor.

    No patches: this is the regression for the resolver queue latching level 2
    on reclaimable page cache while its hysteresis thresholds stay untouched.
    """

    def _governor(self, root, *, clock):
        from common.resource_metrics import ResourceSampler
        settings = GovernorSettings(  # production defaults on purpose
            high_dwell_seconds=5.0, resume_stable_seconds=15.0,
            max_defer_seconds=900.0, sample_seconds=0.0,
        )
        return AdaptiveResourceGovernor(
            playback_active=lambda: False,
            sampler=ResourceSampler(proc_root=root / "proc", cgroup_root=root),
            settings=settings,
            clock=clock,
        )

    def _write(self, root, current, stat):
        root.mkdir(parents=True, exist_ok=True)
        (root / "cpu.stat").write_text("usage_usec 1000000\nnr_throttled 0\n")
        (root / "cpu.max").write_text("400000 100000\n")
        (root / "memory.current").write_text(f"{current}\n")
        (root / "memory.max").write_text("2147483648\n")
        (root / "memory.stat").write_text("".join(f"{k} {v}\n" for k, v in stat.items()))

    def test_cache_filled_container_does_not_latch_the_phash_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "cgroup"
            # Raw ratio 0.8777 (>= memory_high) but 1.5 GiB of it is reclaimable
            # cache + slab; anonymous pressure alone is 0.342.
            self._write(root, 1_884_817_459, {
                "anon": 734_003_200, "file": 1_100_000_000, "shmem": 0,
                "file_dirty": 262_144, "file_writeback": 0,
                "slab_reclaimable": 50_814_259, "slab_unreclaimable": 1_597_032,
            })
            clock = Clock()
            governor = self._governor(root, clock=clock)
            self.assertGreaterEqual(1_884_817_459 / 2_147_483_648, 0.85)  # pre-fix: latch
            self.assertEqual(governor.background_limit(8), 8)
            clock.advance(6)
            self.assertEqual(governor.background_limit(8), 8)
            self.assertFalse(governor.should_defer("phash"))
            self.assertLess(governor.snapshot()["memory_utilization"], 0.65)

    def test_unreclaimable_memory_still_reaches_level_three(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "cgroup"
            # 99.4 % anonymous: the OOM-side protection must fire without dwell.
            self._write(root, 2_135_000_000, {
                "anon": 2_125_000_000, "file": 8_000_000, "shmem": 0,
                "file_dirty": 0, "file_writeback": 0,
                "slab_reclaimable": 2_000_000, "slab_unreclaimable": 0,
            })
            governor = self._governor(root, clock=Clock())
            self.assertEqual(governor.background_limit(8), 1)
            self.assertTrue(governor.should_defer("phash"))
            self.assertIn("critical", governor.snapshot()["reasons"])

    def test_hysteresis_still_holds_a_genuinely_full_container(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "cgroup"
            clock = Clock()
            governor = self._governor(root, clock=clock)
            # Real anonymous pressure above memory_high: the level has to latch.
            self._write(root, 1_955_000_000, {
                "anon": 1_900_000_000, "file": 50_000_000, "shmem": 0,
                "file_dirty": 0, "file_writeback": 0, "slab_reclaimable": 5_000_000,
                "slab_unreclaimable": 0,
            })
            governor.background_limit(8)
            clock.advance(6)
            self.assertEqual(governor.snapshot()["level"], 2)
            self.assertTrue(governor.should_defer("phash"))
            # 0.6985: inside the 0.65..0.85 band on unreclaimable bytes, so the
            # latch must hold rather than resume, exactly as before the fix.
            self._write(root, 1_800_000_000, {
                "anon": 1_450_000_000, "file": 300_000_000, "shmem": 0,
                "file_dirty": 0, "file_writeback": 0, "slab_reclaimable": 50_000_000,
                "slab_unreclaimable": 0,
            })
            snapshot = governor.snapshot()
            self.assertGreater(snapshot["memory_utilization"], 0.65)
            self.assertLess(snapshot["memory_utilization"], 0.85)
            clock.advance(40)
            self.assertEqual(governor.background_limit(8), 2)
            self.assertTrue(governor.should_defer("phash"))

    def test_cache_pressure_release_ends_the_phash_latch_without_waiting_for_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "cgroup"
            clock = Clock()
            governor = self._governor(root, clock=clock)
            self._write(root, 1_955_000_000, {
                "anon": 1_900_000_000, "file": 50_000_000, "shmem": 0,
                "file_dirty": 0, "file_writeback": 0, "slab_reclaimable": 5_000_000,
                "slab_unreclaimable": 0,
            })
            governor.background_limit(8)
            clock.advance(6)
            self.assertEqual(governor.snapshot()["level"], 2)
            # The cache fills back up while anonymous memory drops: raw 0.7963 is
            # still inside the dead band, which is what used to keep phash deferred
            # for the whole 900 s anti-starvation budget.
            self._write(root, 1_710_000_000, {
                "anon": 1_300_000_000, "file": 400_000_000, "shmem": 0,
                "file_dirty": 0, "file_writeback": 0, "slab_reclaimable": 10_000_000,
                "slab_unreclaimable": 0,
            })
            self.assertLess(governor.snapshot()["memory_utilization"], 0.65)
            clock.advance(16)
            self.assertLess(governor.background_limit(8), 8)
            clock.advance(16)
            self.assertFalse(governor.should_defer("phash"))
