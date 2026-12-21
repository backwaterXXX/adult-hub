from concurrent.futures import ThreadPoolExecutor
import os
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
