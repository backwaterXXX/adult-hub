"""Integration: the production runner entry points, on a real database.

The unit matrix in ``tests/test_automation_schedule_mode.py`` covers the
resolution itself. This module drives the code the worker actually runs --
``_initialize_runner_schedules`` for a start/restart and
``_dispatch_automation_schedule_due`` for every 30-second poll -- so a change in
either place shows up as a failing assertion here rather than as a silent gap in
production. The clock is virtual: poll gates and deadlines are asserted without
sleeping.
"""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock

from common import automation_schedule, db, schedule_stages, system_schedules
from tests.pg_helper import PgTestCase


class RunnerScheduleIntegration(PgTestCase):
    def setUp(self):
        super().setUp()
        from sync import runner, sync_settings
        self.runner = runner
        self.sync_settings = sync_settings
        self.now = 1_000.0
        self.addCleanup(system_schedules._ACTIVE_RUNS.clear)

    # -- helpers ---------------------------------------------------------
    def _patch_runner(self, *, enabled=True, independent=False, interval=30):
        stack = [
            mock.patch.object(self.runner, "DB_URL", self.db_url),
            mock.patch.object(self.runner, "time", SimpleNamespace(monotonic=lambda: self.now)),
            mock.patch.object(self.sync_settings, "CATALOG_AUTOMATION_ENABLED", enabled),
            mock.patch.object(self.sync_settings, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", independent),
            mock.patch.object(self.sync_settings, "CATALOG_AUTOMATION_INTERVAL_MINUTES", interval),
        ]
        for patcher in stack:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _initialize(self, **kwargs):
        self._patch_runner(**kwargs)
        self.runner._initialize_runner_schedules()

    def _dispatch(self, *, expected_calls=None, busy=None, raises=None, timers=None):
        """Run one dispatch with a stubbed automation body; return how often it ran."""
        seen = []

        def body():
            seen.append(1)
            if raises is not None:
                raise raises
            if busy:
                return False, True, None
            return True, False, 30 * 60

        with mock.patch.object(self.runner, "_run_independent_catalog_automation", side_effect=body):
            self.runner._dispatch_automation_schedule_due(timers or self.runner._WaitTimers())
        if expected_calls is not None:
            self.assertEqual(len(seen), expected_calls)
        return len(seen)

    def _row(self):
        return next(
            item for item in system_schedules.list_system_schedules(self.db_url)
            if item["id"] == "catalog-automation"
        )

    def _make_due(self):
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute(
                    "UPDATE system_schedules SET next_run_at = CURRENT_TIMESTAMP - interval '5 minutes' "
                    "WHERE id = 'catalog-automation'"
                )
        finally:
            conn.close()

    def _seconds_until_next_run(self):
        conn = db.connect(self.db_url)
        try:
            row = conn.execute(
                "SELECT EXTRACT(EPOCH FROM (next_run_at - CURRENT_TIMESTAMP))"
                " FROM system_schedules WHERE id = 'catalog-automation'"
            ).fetchone()
            return float(row[0]) if row and row[0] is not None else None
        finally:
            conn.close()

    # -- startup ---------------------------------------------------------
    def test_armed_configuration_seeds_an_enabled_row(self):
        self._initialize(independent=True, interval=30)
        row = self._row()
        self.assertTrue(row["enabled"])
        self.assertEqual(row["cron_expression"], "*/30 * * * *")
        mode = automation_schedule.resolve_mode_for_url(
            self.db_url, global_enabled=True, independent_flag=True,
        )
        self.assertTrue(mode.independent, mode)

    def test_default_configuration_keeps_the_work_in_the_library_sync(self):
        self._initialize(independent=False, interval=30)
        row = self._row()
        self.assertFalse(row["enabled"])
        mode = automation_schedule.resolve_mode_for_url(
            self.db_url, global_enabled=True, independent_flag=False,
        )
        self.assertTrue(mode.library_sync, mode)
        self.assertEqual(mode.reason, automation_schedule.REASON_DISABLED)

    def test_configuration_flag_does_not_override_an_admin_disable(self):
        """N1: seeded enabled, disabled in Admin, then a restart with the flag still true."""
        self._initialize(independent=True)
        first = self._row()
        system_schedules.set_system_schedule(
            self.db_url, "catalog-automation", expression="*/30 * * * *", enabled=False,
            revision=first["revision"],
        )
        self._initialize(independent=True)
        row = self._row()
        self.assertFalse(row["enabled"])
        self.assertEqual(row["revision"], 2)
        mode = automation_schedule.resolve_mode_for_url(
            self.db_url, global_enabled=True, independent_flag=True,
        )
        self.assertTrue(mode.library_sync, mode)
        self.assertEqual(mode.reason, automation_schedule.REASON_ADMIN_DISABLED)

    def test_restart_keeps_an_admin_edit(self):
        self._initialize(independent=True)
        system_schedules.set_system_schedule(
            self.db_url, "catalog-automation", expression="*/15 * * * *", enabled=True,
            revision=self._row()["revision"],
        )
        self._initialize(independent=False, interval=30)
        row = self._row()
        self.assertTrue(row["enabled"])
        self.assertEqual(row["cron_expression"], "*/15 * * * *")
        self.assertEqual(row["revision"], 2)

    # -- dispatch --------------------------------------------------------
    def test_a_busy_pass_retries_soon_without_touching_the_revision(self):
        """N2: the slot comes back after about two minutes, not after the cron interval."""
        self._initialize(independent=True)
        self._make_due()
        self._dispatch(busy=True, expected_calls=1)
        row = self._row()
        self.assertEqual(row["last_result"], "skipped_overlap")
        self.assertEqual(row["revision"], 1)
        remaining = self._seconds_until_next_run()
        self.assertIsNotNone(remaining)
        self.assertGreater(remaining, 60)
        self.assertLessEqual(remaining, 125)
        self.assertNotIn("catalog-automation", system_schedules._ACTIVE_RUNS)

    def test_a_successful_pass_advances_the_slot_to_the_adaptive_delay(self):
        self._initialize(independent=True)
        self._make_due()
        self._dispatch(expected_calls=1)
        row = self._row()
        self.assertEqual(row["last_result"], "done")
        remaining = self._seconds_until_next_run()
        self.assertGreater(remaining, 29 * 60)
        self.assertLessEqual(remaining, 30 * 60 + 5)

    def test_an_exception_is_recorded_and_the_lock_is_released(self):
        self._initialize(independent=True)
        self._make_due()
        self._dispatch(raises=RuntimeError("database is gone"), expected_calls=1)
        row = self._row()
        self.assertEqual(row["last_result"], "failed")
        self.assertNotIn("catalog-automation", system_schedules._ACTIVE_RUNS)
        # The advisory lock is gone, so a later pass can claim the row again.
        self.assertTrue(system_schedules.claim_due_system_schedule(self.db_url, "catalog-automation"))
        system_schedules.finish_system_schedule(self.db_url, "catalog-automation", success=True)

    def test_the_poll_gate_skips_a_pass_within_the_30_second_window(self):
        self._initialize(independent=True)
        self._make_due()
        self._patch_runner(independent=True)
        timers = self.runner._WaitTimers()
        timers.next_automation_check = self.now + 30.0
        self._dispatch(expected_calls=0, timers=timers)
        self.assertEqual(self._row()["last_result"], None)

    def test_no_concurrent_second_batch_while_a_pass_holds_the_lock(self):
        """The claim inside the dispatch is the only gate; a second poll must not win."""
        self._initialize(independent=True)
        self._make_due()
        self.assertTrue(system_schedules.claim_due_system_schedule(self.db_url, "catalog-automation"))
        try:
            self._dispatch(expected_calls=0)
            self.assertEqual(len(system_schedules._ACTIVE_RUNS), 1)
        finally:
            system_schedules.finish_system_schedule(self.db_url, "catalog-automation", success=True)

    def test_two_polls_in_parallel_run_the_pass_once(self):
        self._initialize(independent=True)
        self._make_due()
        calls = []

        def body():
            calls.append(1)
            return True, False, 30 * 60

        def one_poll():
            self.runner._dispatch_automation_schedule_due(self.runner._WaitTimers())

        with mock.patch.object(self.runner, "_run_independent_catalog_automation", side_effect=body):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda _n: one_poll(), range(2)))
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(self._row()["last_result"], "done")
        self.assertNotIn("catalog-automation", system_schedules._ACTIVE_RUNS)

    def test_a_disabled_row_does_not_consume_cyclic_slots(self):
        """The owner is the library-sync stage, so the daemon leaves the row alone."""
        self._initialize(independent=False)
        self._make_due()
        before = self._row()
        self._dispatch(expected_calls=0)
        after = self._row()
        self.assertEqual(after["last_result"], before["last_result"])
        self.assertEqual(after["next_run_at"], before["next_run_at"])

    def test_a_queued_manual_run_is_honoured_while_the_row_is_disabled(self):
        self._initialize(independent=False)
        self.assertEqual(
            system_schedules.request_system_run(self.db_url, "catalog-automation")["outcome"],
            "queued",
        )
        self._dispatch(expected_calls=1)
        self.assertEqual(self._row()["last_result"], "done")

    def test_global_switch_off_idles_the_daemon(self):
        self._initialize(independent=True, enabled=False)
        self._make_due()
        self._dispatch(expected_calls=0)
        self.assertEqual(self._row()["last_result"], None)

    # -- stage switch ----------------------------------------------------
    def test_stage_switch_off_without_a_schedule_is_visible_in_the_resolution(self):
        self._initialize(independent=False)
        schedule_stages.set_stage_enabled(
            self.db_url, "library-sync", "catalog-automation", enabled=False, revision=1,
        )
        via_url = automation_schedule.resolve_mode_for_url(
            self.db_url, global_enabled=True, independent_flag=False,
        )
        self.assertTrue(via_url.off, via_url)
        self.assertEqual(via_url.reason, automation_schedule.REASON_STAGE_OFF)
        self.assertTrue(via_url.describes_absence)
        # ... and the panel row reports it as a problem instead of a stale success.
        from resolver import admin_v2_schedules
        row, _running = _run(admin_v2_schedules._system_row(_Panel(self.db_url), self._row()))
        self.assertEqual(row["automation_mode"], automation_schedule.MODE_OFF)
        self.assertEqual(row["automation_mode_reason"], automation_schedule.REASON_STAGE_OFF)
        self.assertTrue(row["problem"])


class _Panel:
    """The handful of attributes the schedule row builder reads."""

    def __init__(self, db_url):
        self.HUB_DB_URL = db_url
        self.CONFIG_PATH = None
        self.asyncio = SimpleNamespace(to_thread=_to_thread)


async def _to_thread(func, *args, **kwargs):
    return func(*args, **kwargs)


def _run(coro):
    import asyncio
    return asyncio.run(coro)


class TestScheduleRevisionGuard(PgTestCase):
    """N2: a follow-up adjustment must not overwrite an Admin edit."""

    def _claim_and_finish(self, *, skipped_overlap):
        system_schedules.ensure_system_schedules(self.db_url, automation_enabled=True)
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute(
                    "UPDATE system_schedules SET next_run_at = CURRENT_TIMESTAMP - interval '5 minutes' "
                    "WHERE id = 'catalog-automation'"
                )
        finally:
            conn.close()
        self.assertTrue(system_schedules.claim_due_system_schedule(self.db_url, "catalog-automation"))
        return system_schedules.finish_system_schedule(
            self.db_url, "catalog-automation", success=not skipped_overlap,
            skipped_overlap=skipped_overlap,
        )

    def test_finish_returns_the_claimed_revision(self):
        revision = self._claim_and_finish(skipped_overlap=False)
        self.assertEqual(revision, 1)

    def test_finish_without_a_claim_returns_none(self):
        self.assertIsNone(
            system_schedules.finish_system_schedule(self.db_url, "catalog-automation", success=True)
        )

    def test_reschedule_applies_at_the_observed_revision(self):
        revision = self._claim_and_finish(skipped_overlap=True)
        self.assertTrue(system_schedules.reschedule_system_schedule(
            self.db_url, "catalog-automation", delay_seconds=120, expected_revision=revision,
        ))
        row = self._row()
        self.assertIsNotNone(row["next_run_at"])

    def test_reschedule_is_dropped_after_an_admin_edit(self):
        revision = self._claim_and_finish(skipped_overlap=True)
        system_schedules.set_system_schedule(
            self.db_url, "catalog-automation", expression="*/45 * * * *", enabled=True,
            revision=self._row()["revision"],
        )
        before = self._row()
        self.assertFalse(system_schedules.reschedule_system_schedule(
            self.db_url, "catalog-automation", delay_seconds=120, expected_revision=revision,
        ))
        after = self._row()
        self.assertEqual(before["next_run_at"], after["next_run_at"])
        self.assertEqual(after["cron_expression"], "*/45 * * * *")

    def test_reschedule_keeps_a_queued_manual_request(self):
        system_schedules.ensure_system_schedules(self.db_url, automation_enabled=True)
        self.assertEqual(
            system_schedules.request_system_run(self.db_url, "catalog-automation")["outcome"],
            "queued",
        )
        self.assertTrue(system_schedules.system_run_pending(self.db_url, "catalog-automation"))
        self.assertFalse(system_schedules.reschedule_system_schedule(
            self.db_url, "catalog-automation", delay_seconds=120,
        ))
        self.assertEqual(self._row()["last_result"], "queued")

    def _row(self):
        return next(
            item for item in system_schedules.list_system_schedules(self.db_url)
            if item["id"] == "catalog-automation"
        )




if __name__ == "__main__":  # pragma: no cover
    unittest.main()
