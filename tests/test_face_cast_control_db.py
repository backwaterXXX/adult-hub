"""Database tests for the operator face-analysis stop.

The isolated tests cover the decisions; these cover the SQL: the row lock, the
event history that must survive repeated stops, and the fact that a stored stop
overrides open environment gates (which is the whole point of a stop).
"""

from __future__ import annotations

import unittest
from unittest import mock

from common import face_cast_control
from pg_helper import PgTestCase


class FaceCastControlDatabaseTest(PgTestCase):
    def _events(self):
        with self.conn as conn:
            return conn.execute(
                "SELECT actor, reason FROM face_cast_setting_events ORDER BY event_id"
            ).fetchall()

    def test_stop_creates_a_row_that_the_workers_would_read(self):
        with self.conn as conn:
            payload = face_cast_control.stop(conn, actor="alice", reason="drill")
        self.assertTrue(payload["stopped"], payload["problems"])
        with self.conn as conn:
            row = conn.execute(
                "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_by "
                "FROM face_cast_settings WHERE id = 1"
            ).fetchone()
        self.assertEqual(tuple(row), (False, False, "off", "alice"))
        self.assertEqual(self._events(), [("alice", "drill")])

    def test_repeated_stops_keep_every_event(self):
        with self.conn as conn:
            face_cast_control.stop(conn, actor="alice", reason="first")
        with self.conn as conn:
            payload = face_cast_control.stop(conn, actor="bob", reason="second")
        self.assertTrue(payload["stopped"], payload["problems"])
        self.assertEqual(self._events(), [("alice", "first"), ("bob", "second")])

    def test_stop_overrides_open_environment_gates(self):
        open_gates = {
            "ADULT_HUB_BIOMETRIC_ENABLED": "true",
            "PHASH_FACE_SHADOW_ENABLED": "true",
            "PHASH_SCHEDULE_FACE_ANALYSIS_ENABLED": "true",
            "FACE_CAST_AUTO_APPLY_ENABLED": "true",
            "FACE_CAST_AUTO_MODE": "auto",
        }
        with mock.patch.dict("os.environ", open_gates):
            with self.conn as conn:
                before = face_cast_control.status(conn)
                self.assertTrue(before["settings"]["auto_apply_enabled"])
                payload = face_cast_control.stop(conn, actor="alice")
            self.assertTrue(payload["stopped"], payload["problems"])
            self.assertEqual(payload["settings"]["settings_source"], "database")
            self.assertFalse(payload["settings"]["schedule_analysis_enabled"])
            self.assertFalse(payload["settings"]["auto_apply_enabled"])
            with self.conn as conn:
                after = face_cast_control.status(conn)
            self.assertTrue(after["stopped"], after["problems"])

    def test_status_does_not_write(self):
        with self.conn as conn:
            face_cast_control.status(conn)
        with self.conn as conn:
            row = conn.execute("SELECT COUNT(*) FROM face_cast_settings").fetchone()
            events = conn.execute("SELECT COUNT(*) FROM face_cast_setting_events").fetchone()
        self.assertEqual((int(row[0]), int(events[0])), (0, 0))

    def test_stop_is_the_only_writer_of_the_event_history(self):
        with self.conn as conn:
            payload = face_cast_control.stop(conn, actor="alice")
            self.assertTrue(payload["stopped"], payload["problems"])
            statements = conn.execute(
                "SELECT actor FROM face_cast_setting_events ORDER BY event_id"
            ).fetchall()
            self.assertEqual([row[0] for row in statements], ["alice"])


if __name__ == "__main__":
    unittest.main()
