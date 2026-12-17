"""Regression tests for A22 (DB-only schedule) and A23 (orchestration errors)."""

from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from common import system_schedules
from pg_helper import PgTestCase
from sync import runner, sync, sync_orchestration


class _RowConn:
    """A connection stub that answers the one schedule-row lookup the mode reads."""

    def __init__(self, row):
        self._row = row

    def execute(self, sql, params=()):
        row = self._row

        class _Cursor:
            def fetchone(self_inner):
                return row

        return _Cursor()


class OrchestrationErrorVisibilityTests(unittest.TestCase):
    def _sp(self, row=None):
        return SimpleNamespace(conn=object() if row is None else _RowConn(row))

    def test_batch_exception_is_recorded_in_stage_problems(self):
        problems = []
        with patch.object(sync, "CATALOG_AUTOMATION_ENABLED", True), \
             patch.object(sync, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False), \
             patch.object(sync, "run_catalog_automation", side_effect=RuntimeError("db_boom")):
            sync_orchestration._run_catalog_automation(self._sp(), problems)
        self.assertEqual(len(problems), 1)
        self.assertIn("batch failed", problems[0])

    def test_item_failures_are_recorded_in_stage_problems(self):
        problems = []
        with patch.object(sync, "CATALOG_AUTOMATION_ENABLED", True), \
             patch.object(sync, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False), \
             patch.object(sync, "run_catalog_automation", return_value={"failed": 2, "considered": 5}):
            sync_orchestration._run_catalog_automation(self._sp(), problems)
        self.assertEqual(problems, ["2 item(s) failed"])

    def test_an_enabled_schedule_keeps_the_sync_stage_idle(self):
        problems = []
        with patch.object(sync, "CATALOG_AUTOMATION_ENABLED", True), \
             patch.object(sync, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False), \
             patch("common.schedule_stages.stage_enabled", return_value=True), \
             patch.object(sync, "run_catalog_automation") as mock_run:
            sync_orchestration._run_catalog_automation(self._sp(row=(True, 1)), problems)
        mock_run.assert_not_called()
        self.assertEqual(problems, [])

    def test_the_flag_alone_does_not_silence_both_owners(self):
        """N1 regression: the flag used to disable the stage without enabling the schedule."""
        problems = []
        with patch.object(sync, "CATALOG_AUTOMATION_ENABLED", True), \
             patch.object(sync, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", True), \
             patch("common.schedule_stages.stage_enabled", return_value=True), \
             patch.object(sync, "run_catalog_automation", return_value={"considered": 3}) as mock_run:
            sync_orchestration._run_catalog_automation(self._sp(row=(False, 1)), problems)
        mock_run.assert_called_once()
        self.assertEqual(problems, [])

    def test_busy_lock_skips_without_error(self):
        problems = []
        with patch.object(sync, "CATALOG_AUTOMATION_ENABLED", True), \
             patch.object(sync, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False), \
             patch.object(sync, "run_catalog_automation", return_value={"busy": True, "considered": 0}):
            sync_orchestration._run_catalog_automation(self._sp(), problems)
        self.assertEqual(problems, [])


class AdaptiveIntervalTests(unittest.TestCase):
    def test_adaptive_delay_scales_with_backlog_empty_and_failures(self):
        self.assertEqual(
            runner._next_automation_delay_seconds({"truncated": True, "considered": 200}, success=True, consecutive_empty=0, consecutive_failures=0),
            900,
        )
        self.assertEqual(
            runner._next_automation_delay_seconds({"truncated": False, "considered": 10}, success=True, consecutive_empty=0, consecutive_failures=0),
            1800,
        )
        self.assertEqual(
            runner._next_automation_delay_seconds({"truncated": False, "considered": 0}, success=True, consecutive_empty=1, consecutive_failures=0),
            3600,
        )
        self.assertEqual(
            runner._next_automation_delay_seconds({"truncated": False, "considered": 0}, success=True, consecutive_empty=2, consecutive_failures=0),
            7200,
        )
        self.assertEqual(
            runner._next_automation_delay_seconds({}, success=False, consecutive_empty=0, consecutive_failures=2),
            7200,
        )


class IndependentScheduleSeedTests(PgTestCase):
    def test_catalog_automation_schedule_is_disabled_by_default(self):
        system_schedules.ensure_system_schedules(self.db_url)
        rows = {row["id"]: row for row in system_schedules.list_system_schedules(self.db_url)}
        self.assertIn("catalog-automation", rows)
        self.assertFalse(rows["catalog-automation"]["enabled"])


if __name__ == "__main__":
    unittest.main()
