"""Reproducing tests for A29 and A30 findings before fixes."""

from pathlib import Path
from unittest import mock

from pg_helper import PgTestCase

from common import automation, automation_attention, db, system_schedules


class A29A30ReproPostgresTest(PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        system_schedules._ACTIVE_RUNS.pop("catalog-automation", None)

    def tearDown(self) -> None:
        active = system_schedules._ACTIVE_RUNS.pop("catalog-automation", None)
        if active is not None:
            try:
                active[0].close()
            except Exception:
                pass

    def test_a29_sync_module_exports_independent_enabled(self) -> None:
        from sync import sync as sync_core
        from sync import sync_settings

        with mock.patch.object(sync_settings, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", True):
            import importlib
            importlib.reload(sync_core)
            try:
                self.assertTrue(hasattr(sync_core, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED"))
                self.assertTrue(sync_core.CATALOG_AUTOMATION_INDEPENDENT_ENABLED)
            finally:
                pass
        importlib.reload(sync_core)

    def test_a29_ensure_system_schedules_syncs_config_until_admin_override(self) -> None:
        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=False,
        )
        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertFalse(row["enabled"])
        self.assertEqual(row["revision"], 1)

        # Operator enables via config.yaml and restarts before any Admin UI edit.
        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=True,
        )
        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertTrue(row["enabled"])

        # Operator disables via config.yaml and restarts.
        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=False,
        )
        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertFalse(row["enabled"])

        # Admin manually enables in panel (revision -> 2); restart must NOT overwrite it.
        res = system_schedules.set_system_schedule(
            self.db_url, "catalog-automation", expression="*/15 * * * *", enabled=True, revision=1,
        )
        self.assertEqual(res["outcome"], "updated")
        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=False,
        )
        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertTrue(row["enabled"])
        self.assertEqual(row["revision"], 2)

    def test_a29_library_sync_skips_when_db_schedule_enabled_by_admin(self) -> None:
        from sync import sync as sync_core
        from sync import sync_orchestration

        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=False,
        )
        system_schedules.set_system_schedule(
            self.db_url, "catalog-automation", expression="*/30 * * * *", enabled=True, revision=1,
        )
        conn = db.connect(self.db_url)
        try:
            sp = mock.MagicMock()
            sp.conn = conn
            with mock.patch.object(sync_core, "CATALOG_AUTOMATION_ENABLED", True), \
                 mock.patch.object(sync_core, "run_catalog_automation") as run_mock:
                sync_orchestration._run_catalog_automation(sp, [])
                run_mock.assert_not_called()
        finally:
            conn.close()

    def test_a30_dispatch_exception_releases_lock_and_marks_failed(self) -> None:
        from sync import runner
        from sync.runner_helpers import _WaitTimers

        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=True,
        )
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute(
                    "UPDATE system_schedules SET next_run_at = CURRENT_TIMESTAMP - interval '5 minutes' "
                    "WHERE id = 'catalog-automation'"
                )
        finally:
            conn.close()

        timers = _WaitTimers()
        with mock.patch.object(runner, "DB_URL", self.db_url), \
             mock.patch.object(runner, "_run_independent_catalog_automation", side_effect=RuntimeError("db down")):
            runner._dispatch_automation_schedule_due(timers)

        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertEqual(row["last_result"], "failed")
        self.assertNotIn("catalog-automation", system_schedules._ACTIVE_RUNS)

    def test_a30_busy_is_not_reported_as_done(self) -> None:
        from sync import runner
        from sync.runner_helpers import _WaitTimers

        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=True,
        )
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute(
                    "UPDATE system_schedules SET next_run_at = CURRENT_TIMESTAMP - interval '5 minutes' "
                    "WHERE id = 'catalog-automation'"
                )
        finally:
            conn.close()

        timers = _WaitTimers()
        with mock.patch.object(runner, "DB_URL", self.db_url), \
             mock.patch.object(automation, "run_with_advisory_lock", return_value={"busy": True}):
            runner._dispatch_automation_schedule_due(timers)

        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertEqual(row["last_result"], "skipped_overlap")

    def test_a30_recover_system_schedules_recovers_catalog_automation(self) -> None:
        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=False,
        )
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute(
                    "UPDATE system_schedules SET last_result = 'processing' WHERE id = 'catalog-automation'"
                )
        finally:
            conn.close()

        system_schedules.recover_system_schedules(self.db_url)
        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertEqual(row["last_result"], "failed")

    def test_a30_advisory_lock_across_two_connections(self) -> None:
        conn1 = db.connect(self.db_url)
        conn2 = db.connect(self.db_url)
        try:
            conn1.execute("BEGIN")
            conn2.execute("BEGIN")
            r1 = automation.run_with_advisory_lock(conn1, limit=5)
            r2 = automation.run_with_advisory_lock(conn2, limit=5)
            self.assertFalse(r1["busy"])
            self.assertTrue(r2["busy"])
            conn1.rollback()
            conn2.rollback()
        finally:
            conn1.close()
            conn2.close()

    def test_a29_manual_run_when_disabled_does_not_rearm_next_run_at(self) -> None:
        from sync import runner
        from sync.runner_helpers import _WaitTimers

        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=False,
        )
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute("UPDATE system_schedules SET next_run_at = NULL WHERE id = 'catalog-automation'")
        finally:
            conn.close()

        req = system_schedules.request_system_run(self.db_url, "catalog-automation")
        self.assertEqual(req["outcome"], "queued")

        timers = _WaitTimers()
        with mock.patch.object(runner, "DB_URL", self.db_url), \
             mock.patch.object(automation, "run_with_advisory_lock", return_value={
                 "busy": False, "considered": 0, "failed": 0, "auto_applied": 0, "closed": 0, "deferred": 0, "review": 0,
             }):
            runner._dispatch_automation_schedule_due(timers)

        row = next(r for r in system_schedules.list_system_schedules(self.db_url) if r["id"] == "catalog-automation")
        self.assertEqual(row["last_result"], "done")
        self.assertFalse(row["enabled"])
        self.assertIsNone(row["next_run_at"])

    def test_a30_request_system_run_conflict_while_processing(self) -> None:
        system_schedules.ensure_system_schedules(
            self.db_url, automation_interval_minutes=30, automation_enabled=True,
        )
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
        try:
            req = system_schedules.request_system_run(self.db_url, "catalog-automation")
            self.assertEqual(req["outcome"], "conflict")
        finally:
            system_schedules.finish_system_schedule(self.db_url, "catalog-automation", success=True)

    def test_a30_repeated_failures_count_distinct_proposals(self) -> None:
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute("INSERT INTO videos (id, title, duration) VALUES ('v1', 'Film 1', 600)")
                conn.execute(
                    "INSERT INTO video_proposals (proposal_id, video_id, kind, source, status, payload, dedupe_key) "
                    "VALUES ('p1', 'v1', 'performer_name', 'caption', 'pending', '{}'::jsonb, 'k1')"
                )
                for idx in range(1, 4):
                    conn.execute(
                        "INSERT INTO automation_decisions "
                        "(proposal_id, video_id, kind, rule_id, rule_version, decision, outcome, reason, actor, at) "
                        "VALUES ('p1', 'v1', 'performer_name', 'review.identity_assignment', 1, 'review', 'failed', 'err', 'automation', to_timestamp(%s))",
                        (1000 + idx,),
                    )
            rep = automation_attention.report(conn)
            failed_groups = [g for g in rep["required"]["groups"] if g["key"].startswith("failed:")]
            self.assertEqual(len(failed_groups), 1)
            self.assertEqual(failed_groups[0]["count"], 1)
            self.assertEqual(rep["unseen"]["total"], 1)
        finally:
            conn.close()

    def test_a30_old_failed_cleared_on_retry_success_and_manual_close(self) -> None:
        conn = db.connect(self.db_url)
        try:
            with conn:
                conn.execute("INSERT INTO videos (id, title, duration) VALUES ('v1', 'Film 1', 600), ('v2', 'Film 2', 600)")
                conn.execute(
                    "INSERT INTO video_proposals (proposal_id, video_id, kind, source, status, payload, dedupe_key) "
                    "VALUES ('p1', 'v1', 'performer_name', 'caption', 'pending', '{}'::jsonb, 'k1'),"
                    "       ('p2', 'v2', 'performer_name', 'caption', 'approved', '{}'::jsonb, 'k2')"
                )
                conn.execute(
                    "INSERT INTO automation_decisions "
                    "(proposal_id, video_id, kind, rule_id, rule_version, decision, outcome, reason, actor, at) "
                    "VALUES ('p1', 'v1', 'performer_name', 'review.identity_assignment', 1, 'review', 'failed', 'err', 'automation', to_timestamp(1000)),"
                    "       ('p1', 'v1', 'performer_name', 'review.identity_assignment', 1, 'review', 'queued_for_review', 'ok', 'automation', to_timestamp(2000)),"
                    "       ('p2', 'v2', 'performer_name', 'review.identity_assignment', 1, 'review', 'failed', 'err', 'automation', to_timestamp(1000))"
                )
            rep = automation_attention.report(conn)
            failed_groups = [g for g in rep["required"]["groups"] if g["key"].startswith("failed:")]
            self.assertEqual(failed_groups, [])
        finally:
            conn.close()

    def test_a30_schema_baseline_includes_catalog_automation(self) -> None:
        baseline = Path(__file__).resolve().parents[1] / "common" / "migrations" / "schema_baseline.sql"
        text = baseline.read_text(encoding="utf-8")
        self.assertIn("'catalog-automation'::text", text)
