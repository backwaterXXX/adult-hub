"""Daily due-gate for the scheduled StashDB catalogue import."""

from __future__ import annotations

from datetime import datetime
import os
import unittest
from unittest.mock import patch

from pg_helper import PgTestCase
from sync.performer_catalog_sync import (
    KEY_SYNCED_AT,
    PROJECT_TIMEZONE,
    is_catalog_due,
    sync_catalog_if_due,
)


class FakeConn:
    """Enough of the connection surface for a single ``meta`` lookup."""

    def __init__(self, value):
        self.value = value

    def execute(self, _query, _params=None):
        return self

    def fetchone(self):
        return None if self.value is None else (str(self.value),)


def _epoch(*args) -> int:
    return int(datetime(*args, tzinfo=PROJECT_TIMEZONE).timestamp())


def _due_after(last, now) -> bool:
    return is_catalog_due(FakeConn(last), now=now)


class CatalogDueGateTests(PgTestCase):
    def test_no_usable_previous_run_is_due(self):
        self.assertTrue(_due_after(None, 1_700_000_000))
        self.assertTrue(_due_after(0, 1_700_000_000))
        self.assertTrue(_due_after("not-a-timestamp", 1_700_000_000))

    def test_seconds_jitter_does_not_skip_the_following_day(self):
        # Measured on production: the last import finished 2026-12-24 02:30:10Z and
        # the next scheduled tick started 2026-12-25 02:30:04Z, six seconds inside
        # the previous interval. The raw-seconds gate reported "done" without
        # asking the provider anything and the catalogue stayed a day stale.
        last = _epoch(2026, 12, 24, 3, 30, 10)
        now = _epoch(2026, 12, 25, 3, 30, 4)
        self.assertLess(now - last, 86_400)
        self.assertEqual(86_400 - (now - last), 6)
        self.assertTrue(_due_after(last, now))

    def test_repeat_execution_on_the_same_calendar_day_is_prevented(self):
        last = _epoch(2026, 12, 24, 3, 30, 10)
        self.assertFalse(_due_after(last, last + 1))
        self.assertFalse(_due_after(last, _epoch(2026, 12, 24, 23, 0, 0)))

    def test_spring_transition_keeps_the_daily_tick(self):
        # 2026-03-29 is a 23-hour day in the project timezone: 02:00 jumps to 03:00.
        last = _epoch(2026, 3, 28, 3, 0, 0)
        now = _epoch(2026, 3, 29, 3, 0, 0)
        self.assertEqual(86_400 - (now - last), 3_600)
        self.assertLess(now - last, 86_400)
        self.assertTrue(_due_after(last, now))

    def test_autumn_transition_does_not_run_twice_on_one_day(self):
        # 2026-10-25 is a 25-hour day, so more than 86400 s can pass inside a
        # single local date without that being a new catalogue day.
        last = _epoch(2026, 10, 25, 0, 1, 0)
        now = _epoch(2026, 10, 25, 23, 59, 0)
        self.assertGreaterEqual(now - last, 86_400)
        self.assertFalse(_due_after(last, now))
        self.assertTrue(_due_after(last, _epoch(2026, 10, 26, 0, 5, 0)))

    def test_non_daily_intervals_keep_seconds_semantics(self):
        last = _epoch(2026, 12, 24, 3, 30, 10)
        self.assertFalse(is_catalog_due(FakeConn(last), now=last + 3_599,
                                        interval_seconds=3_600))
        self.assertTrue(is_catalog_due(FakeConn(last), now=last + 3_600,
                                       interval_seconds=3_600))
        self.assertFalse(is_catalog_due(FakeConn(last), now=last + 1, interval_seconds=10))
        self.assertTrue(is_catalog_due(FakeConn(last), now=last + 10, interval_seconds=10))
        # A two-hour gap inside one local date satisfies an hourly interval but is
        # not a new catalogue day, so the calendar rule stays on the daily gate only.
        self.assertTrue(is_catalog_due(FakeConn(last), now=last + 7_200,
                                       interval_seconds=3_600))
        self.assertFalse(is_catalog_due(FakeConn(last), now=last + 7_200))

    def test_gate_reads_only_the_timestamp_key(self):
        with self.conn:
            self.conn.execute("INSERT INTO meta (key, value) VALUES ('unrelated', %s)",
                              (str(_epoch(2026, 12, 24, 3, 30, 10)),))
        self.assertTrue(is_catalog_due(self.conn, now=_epoch(2026, 12, 24, 4, 0, 0)))


class SyncCatalogIfDueTests(PgTestCase):
    def setUp(self):
        super().setUp()
        self.now = _epoch(2026, 12, 24, 3, 30, 10)

    def _mark(self, value):
        with self.conn:
            self.conn.execute("INSERT INTO meta (key, value) VALUES (%s, %s) "
                              "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                              (KEY_SYNCED_AT, str(value)))

    def _timestamp(self):
        row = self.conn.execute("SELECT value FROM meta WHERE key=%s",
                                (KEY_SYNCED_AT,)).fetchone()
        return None if row is None else row[0]

    def test_missing_credentials_skip_before_the_database_gate(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(sync_catalog_if_due(self.conn))
        self.assertIsNone(self._timestamp())

    def test_not_due_does_not_import_or_move_the_timestamp(self):
        self._mark(self.now)
        with patch.dict(os.environ, {"STASHDB_API_KEY": "test-key"}), \
                patch("sync.performer_catalog_sync.sync_catalog") as imported:
            self.assertIsNone(sync_catalog_if_due(self.conn, now=self.now + 60))
        imported.assert_not_called()
        self.assertEqual(self._timestamp(), str(self.now))

    def test_due_run_imports_and_records_the_scheduled_time(self):
        with patch.dict(os.environ, {"STASHDB_API_KEY": "test-key"}), \
                patch("sync.performer_catalog_sync.sync_catalog", return_value=(7, 11)) as imported:
            self.assertEqual(sync_catalog_if_due(self.conn, now=self.now), (7, 11))
        imported.assert_called_once()
        self.assertEqual(self._timestamp(), str(self.now))

    def test_a_failed_import_leaves_the_previous_timestamp_alone(self):
        self._mark(self.now - 86_400)
        with patch.dict(os.environ, {"STASHDB_API_KEY": "test-key"}), \
                patch("sync.performer_catalog_sync.sync_catalog",
                      side_effect=RuntimeError("StashDB unavailable")):
            with self.assertRaises(RuntimeError):
                sync_catalog_if_due(self.conn, now=self.now)
        self.assertEqual(self._timestamp(), str(self.now - 86_400))

    def test_next_calendar_day_is_due_again(self):
        second = self.now + 86_394
        with patch.dict(os.environ, {"STASHDB_API_KEY": "test-key"}), \
                patch("sync.performer_catalog_sync.sync_catalog", return_value=(1, 1)):
            self.assertIsNotNone(sync_catalog_if_due(self.conn, now=self.now))
            self.assertIsNone(sync_catalog_if_due(self.conn, now=self.now + 60))
            self.assertIsNotNone(sync_catalog_if_due(self.conn, now=second))
        self.assertEqual(self._timestamp(), str(second))


if __name__ == "__main__":
    unittest.main()
