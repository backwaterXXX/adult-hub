"""D50-D57: one settings truth for the panel, sync, supervisor and worker.

A person can switch the scheduled analysis on from the panel, which is a
database row. Before these tests the heartbeat and the worker read only the
environment, so the panel could claim a schedule that nothing was running, or
deny one that was. Every case here changes the row and the environment in
opposite directions and requires the database to win.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from pg_helper import PgTestCase


class ScheduleSettingsPropagationTest(PgTestCase):
    def _operator_schedule(self, enabled: bool) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO face_cast_settings"
                " (id, schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_by)"
                " VALUES (1, %s, false, 'off', 'ops@local')"
                " ON CONFLICT (id) DO UPDATE SET"
                " schedule_analysis_enabled = EXCLUDED.schedule_analysis_enabled,"
                " updated_by = EXCLUDED.updated_by",
                (bool(enabled),),
            )

    def _gate_env(self) -> dict[str, str]:
        return {"ADULT_HUB_BIOMETRIC_ENABLED": "true",
                "PHASH_FACE_SHADOW_ENABLED": "true"}

    def test_f09_the_sync_heartbeat_publishes_the_database_override(self):
        from sync import runner as sync_runner

        self._operator_schedule(True)
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "sync-status.json"
            with patch.dict(os.environ, {
                **self._gate_env(),
                "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "false",
                "SYNC_FACE_CAST_STATUS_PATH": str(status_path),
            }, clear=False), patch.object(sync_runner, "DB_URL", self.db_url), \
                    patch.object(sync_runner, "publish_worker_capabilities", lambda *_a, **_kw: None):
                sync_runner.publish_worker_heartbeat(running=True)

            status = json.loads(status_path.read_text(encoding="utf-8"))

        self.assertTrue(status["requested_schedule_enabled"],
                        "the row asks for the schedule even though the environment does not")
        self.assertTrue(status["active_schedule_enabled"],
                        "the panel must not report a schedule the pipeline does not run")
        self.assertEqual(status["settings_source"], "database")

    def test_f09_the_environment_cannot_claim_a_disabled_schedule(self):
        from sync import runner as sync_runner

        self._operator_schedule(False)
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "sync-status.json"
            with patch.dict(os.environ, {
                **self._gate_env(),
                "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
                "SYNC_FACE_CAST_STATUS_PATH": str(status_path),
            }, clear=False), patch.object(sync_runner, "DB_URL", self.db_url), \
                    patch.object(sync_runner, "publish_worker_capabilities", lambda *_a, **_kw: None):
                sync_runner.publish_worker_heartbeat(running=True)

            status = json.loads(status_path.read_text(encoding="utf-8"))

        self.assertFalse(status["active_schedule_enabled"])

    def test_f10_the_worker_starts_from_the_database_switch(self):
        from resolver import face_analysis_worker as worker

        self._operator_schedule(True)
        with patch.dict(os.environ, {
            **self._gate_env(), "PHASH_FACE_ANALYSIS_QUEUE": "false",
        }, clear=False), patch.object(worker, "DB_URL", self.db_url):
            self.assertTrue(worker._startup_queue_enabled(),
                            "a panel-switched schedule needs a worker to consume it")

        self._operator_schedule(False)
        with patch.dict(os.environ, {
            **self._gate_env(), "PHASH_FACE_ANALYSIS_QUEUE": "false",
        }, clear=False), patch.object(worker, "DB_URL", self.db_url):
            self.assertFalse(worker._startup_queue_enabled())

    def test_f10_the_worker_stays_off_when_the_database_is_unreadable(self):
        from resolver import face_analysis_worker as worker

        with patch.dict(os.environ, {
            **self._gate_env(), "PHASH_FACE_ANALYSIS_QUEUE": "false",
        }, clear=False), patch.object(worker, "DB_URL", "postgresql://127.0.0.1:1/none"):
            self.assertFalse(worker._startup_queue_enabled(),
                             "an unreadable database must not start a blind worker")

    def test_f10_the_supervisor_starts_the_worker_for_a_database_schedule(self):
        from resolver import supervisor

        self._operator_schedule(True)
        with patch.dict(os.environ, {
            **self._gate_env(),
            "PHASH_FACE_ANALYSIS_QUEUE": "false",
            "DATABASE_URL": self.db_url,
        }, clear=False):
            self.assertTrue(supervisor._face_analysis_worker_wanted())

        self._operator_schedule(False)
        with patch.dict(os.environ, {
            **self._gate_env(),
            "PHASH_FACE_ANALYSIS_QUEUE": "false",
            "DATABASE_URL": self.db_url,
        }, clear=False):
            self.assertFalse(supervisor._face_analysis_worker_wanted())


if __name__ == "__main__":
    unittest.main()
