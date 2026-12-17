"""One owner of catalog automation: the shared mode resolution, N1 and N2.

N1 was a real scheduling bug: ``sync_orchestration`` trusted the configuration
flag on its own, so disabling the ``catalog-automation`` row in Admin while the
flag stayed true made the library-sync stage skip *and* the schedule refuse to
claim, which produced zero runs. N2 was the opposite: a pass that found a sync
pass holding the lock wrote ``skipped_overlap`` and lost the slot for a whole
cron interval.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from common import automation_schedule, db, schedule_stages, system_schedules
from tests.pg_helper import PgTestCase


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _StubConn:
    """Just enough of a connection for the resolver: one SELECT, one row."""

    def __init__(self, row=None):
        self.row = row

    def execute(self, sql, params=()):
        return _Cursor(self.row)


class TestModeMatrix(unittest.TestCase):
    """The precedence table from CONFIGURATION.md section 2.7, without a database."""

    def _resolve(self, row, *, global_enabled=True, flag=False, stage=True):
        with mock.patch.object(schedule_stages, "stage_enabled", return_value=stage):
            return automation_schedule.resolve_mode(
                _StubConn(row), global_enabled=global_enabled, independent_flag=flag
            )

    def test_global_switch_wins_over_every_row_state(self):
        for row in (None, (True, 1), (False, 1), (False, 4)):
            mode = self._resolve(row, global_enabled=False, flag=True)
            self.assertTrue(mode.off, row)
            self.assertEqual(mode.reason, automation_schedule.REASON_GLOBAL_OFF)
            # The global switch is a configuration choice, not a broken schedule.
            self.assertFalse(mode.describes_absence, row)

    def test_enabled_row_owns_the_work_even_when_the_stage_is_off(self):
        mode = self._resolve((True, 3), stage=False)
        self.assertTrue(mode.independent)
        self.assertEqual(mode.reason, automation_schedule.REASON_INDEPENDENT)
        self.assertFalse(mode.stage_enabled)

    def test_missing_row_falls_back_to_the_library_sync_stage(self):
        mode = self._resolve(None)
        self.assertTrue(mode.library_sync)
        self.assertEqual(mode.reason, automation_schedule.REASON_ROW_MISSING)
        self.assertIsNone(mode.row_enabled)

    def test_missing_row_with_the_stage_off_reports_no_active_path(self):
        mode = self._resolve(None, stage=False)
        self.assertTrue(mode.off)
        self.assertEqual(mode.reason, automation_schedule.REASON_STAGE_OFF)
        self.assertTrue(mode.describes_absence)

    def test_flag_true_with_a_disabled_initial_row_still_runs_in_library_sync(self):
        """N1: the flag alone must never silence both owners."""
        mode = self._resolve((False, 1), flag=True)
        self.assertTrue(mode.library_sync)
        self.assertEqual(mode.reason, automation_schedule.REASON_CONFIG_UNARMED)
        self.assertEqual(mode.row_revision, 1)

    def test_flag_false_with_a_disabled_initial_row_runs_in_library_sync(self):
        mode = self._resolve((False, 1), flag=False)
        self.assertTrue(mode.library_sync)
        self.assertEqual(mode.reason, automation_schedule.REASON_DISABLED)

    def test_row_disabled_after_an_admin_edit_runs_in_library_sync(self):
        mode = self._resolve((False, 2), flag=True)
        self.assertTrue(mode.library_sync)
        self.assertEqual(mode.reason, automation_schedule.REASON_ADMIN_DISABLED)

    def test_admin_disabled_row_with_the_stage_off_reports_no_active_path(self):
        mode = self._resolve((False, 2), flag=True, stage=False)
        self.assertTrue(mode.off)
        self.assertEqual(mode.reason, automation_schedule.REASON_STAGE_OFF)

    def test_every_reason_has_operator_text(self):
        for reason in automation_schedule.REASON_TEXT:
            self.assertTrue(automation_schedule.REASON_TEXT[reason].strip(), reason)

    def test_as_dict_is_json_ready(self):
        payload = self._resolve((True, 2)).as_dict()
        self.assertEqual(payload["mode"], automation_schedule.MODE_INDEPENDENT)
        self.assertEqual(payload["row_revision"], 2)
        self.assertIsInstance(payload["reason_text"], str)


class TestModeAgainstDatabase(PgTestCase):
    def _row(self):
        return next(
            item for item in system_schedules.list_system_schedules(self.db_url)
            if item["id"] == "catalog-automation"
        )

    def _resolve(self, *, global_enabled=True, flag=False):
        return automation_schedule.resolve_mode_for_url(
            self.db_url, global_enabled=global_enabled, independent_flag=flag
        )

    def _enable_row(self, enabled=True):
        system_schedules.set_system_schedule(
            self.db_url, "catalog-automation", expression="*/30 * * * *", enabled=enabled,
            revision=self._row()["revision"],
        )

    def test_fresh_installation_resolves_from_the_seeded_row(self):
        system_schedules.ensure_system_schedules(self.db_url, automation_enabled=False)
        mode = self._resolve()
        self.assertTrue(mode.library_sync)
        self.assertFalse(mode.row_enabled)
        self.assertEqual(mode.reason, automation_schedule.REASON_DISABLED)

    def test_armed_row_is_owned_by_the_independent_schedule(self):
        system_schedules.ensure_system_schedules(self.db_url, automation_enabled=True)
        mode = self._resolve()
        self.assertTrue(mode.independent)
        self.assertEqual(mode.reason, automation_schedule.REASON_INDEPENDENT)

    def test_admin_disable_returns_the_work_to_the_library_sync(self):
        system_schedules.ensure_system_schedules(self.db_url, automation_enabled=True)
        self._enable_row(False)
        mode = self._resolve(flag=True)
        self.assertTrue(mode.library_sync)
        self.assertEqual(mode.reason, automation_schedule.REASON_ADMIN_DISABLED)
        self.assertGreater(mode.row_revision, 1)

    def test_stage_switch_off_is_visible_and_only_matters_without_a_schedule(self):
        system_schedules.ensure_system_schedules(self.db_url, automation_enabled=False)
        schedule_stages.set_stage_enabled(
            self.db_url, "library-sync", "catalog-automation", enabled=False, revision=1,
        )
        mode = self._resolve(flag=True)
        self.assertTrue(mode.off)
        self.assertEqual(mode.reason, automation_schedule.REASON_STAGE_OFF)

        self._enable_row(True)
        mode = self._resolve(flag=True)
        self.assertTrue(mode.independent)

    def test_a_broken_lookup_is_treated_as_a_missing_row(self):
        class _Broken:
            def execute(self, *_args, **_kwargs):
                raise RuntimeError("relation does not exist")

        mode = automation_schedule.resolve_mode(
            _Broken(), global_enabled=True, independent_flag=False,
        )
        self.assertTrue(mode.library_sync)
        self.assertEqual(mode.reason, automation_schedule.REASON_ROW_MISSING)


class TestLibrarySyncStageHonoursTheMode(PgTestCase):
    """N1 at the call site: the stage runs unless the schedule actually owns it."""

    def _run(self, *, flags, row_enabled):
        from sync import sync as core
        from sync import sync_orchestration

        system_schedules.ensure_system_schedules(
            self.db_url, automation_enabled=row_enabled,
        )
        conn = db.connect(self.db_url)
        self.addCleanup(conn.close)
        called = []
        with mock.patch.object(core, "CATALOG_AUTOMATION_ENABLED", flags[0]), \
             mock.patch.object(core, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", flags[1]), \
             mock.patch.object(core, "run_catalog_automation", side_effect=lambda *_a, **_k: called.append(1) or {}):
            sync_orchestration._run_catalog_automation(SimpleNamespace(conn=conn))
        return bool(called)

    def test_flag_true_and_row_disabled_now_runs_the_stage(self):
        """N1 regression: this combination used to run nothing at all."""
        self.assertTrue(self._run(flags=(True, True), row_enabled=False))

    def test_enabled_schedule_keeps_the_stage_idle(self):
        self.assertFalse(self._run(flags=(True, False), row_enabled=True))

    def test_global_switch_off_stops_the_stage(self):
        self.assertFalse(self._run(flags=(False, False), row_enabled=False))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
