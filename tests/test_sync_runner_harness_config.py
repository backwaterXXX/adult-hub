"""The runner harness must hand its module the real config objects.

``tests/test_sync_runner*.py`` execute the daemon with a patched ``load_config``.
That fake used to be a hand-built namespace, so every module the daemon imports
lazily (``sync.sync_settings``, which reads the whole ``sync`` section and asks the
config for the Telegram source) crashed - and only a running order in which some
earlier test had already imported them hid it. The suite passed while
``python -m unittest tests.test_sync_runner_loop`` failed 26 tests.
"""

from __future__ import annotations

import unittest

from common.config_loader import AppConfig, SyncConfig

try:
    from tests.test_sync_runner import RunnerHarness
except ImportError:  # the module is also imported top-level by sibling suites
    from test_sync_runner import RunnerHarness


class HarnessConfigContract(unittest.TestCase):
    def test_the_harness_serves_the_real_app_config(self):
        config = RunnerHarness.config(SyncConfig(interval_minutes=15))

        self.assertIsInstance(config, AppConfig)
        self.assertIsInstance(config.sync, SyncConfig)
        self.assertEqual(config.sync.interval_minutes, 15)
        self.assertEqual(config.managed_revision, 0)

    def test_the_config_answers_every_question_the_daemon_asks_it(self):
        config = RunnerHarness.config(SyncConfig(interval_minutes=15))

        self.assertIsNone(config.get_source("telegram"))
        self.assertEqual(config.get_enabled_sources(), [])
        self.assertFalse(config.is_telegram_channel_enabled("1"))
        # The settings module reads these two blocks at import time.
        self.assertEqual(config.sync.retention_days, 30)
        self.assertEqual(config.sync.catalog_automation_independent_enabled, False)
        self.assertIsNone(config.get_telegram_channel("1"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
