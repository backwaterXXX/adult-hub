"""Catalog audit as a scheduled system task."""

import json
import tempfile
from pathlib import Path

from pg_helper import PgTestCase

from common.system_schedules import (claim_due_system_schedule, ensure_system_schedules,
                                      finish_system_schedule, list_system_schedules,
                                      request_system_run)
from sync.catalog_audit_schedule import run_catalog_audit


class CatalogAuditScheduleCase(PgTestCase):
    def _performer(self, canonical_id, name, videos=1):
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats (canonical_id, canonical_name, search_names,"
                " video_count, has_photo) VALUES (%s,%s,'{}',%s,FALSE)",
                (canonical_id, name, videos))

    def _schedules(self):
        return {row["id"]: row for row in list_system_schedules(self.db_url)}


class TestCatalogAuditSchedule(CatalogAuditScheduleCase):
    def test_schedule_is_seeded_daily_before_the_sync(self):
        ensure_system_schedules(self.db_url)
        schedule = self._schedules()["catalog-audit"]
        self.assertEqual(schedule["name"], "Catalog integrity audit")
        self.assertEqual(schedule["cron_expression"], "0 5 * * *")
        self.assertTrue(schedule["enabled"])

    def test_manual_request_claims_and_records_the_result(self):
        ensure_system_schedules(self.db_url)
        self.assertEqual(request_system_run(self.db_url, "catalog-audit")["outcome"], "queued")
        self.assertTrue(claim_due_system_schedule(self.db_url, "catalog-audit"))
        finish_system_schedule(self.db_url, "catalog-audit", success=True)
        self.assertEqual(self._schedules()["catalog-audit"]["last_result"], "done")

    def test_unknown_schedule_id_is_rejected(self):
        ensure_system_schedules(self.db_url)
        self.assertEqual(request_system_run(self.db_url, "nope")["outcome"], "not_found")


class TestCatalogAuditReport(CatalogAuditScheduleCase):
    def test_report_is_written_where_the_worker_keeps_it(self):
        self._performer("fansdb:aaa", "Rhyheim Shabazz", 15)
        self._performer("stashdb:bbb", "Rhyheim Shabazz", 137)
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_stats_meta (id, config_fingerprint, refreshed_at, row_count)"
                " VALUES (TRUE,%s,now(),2)", ("test",))
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "nested" / "catalog-audit.json"
            report = run_catalog_audit(self.db_url, path=target)
            stored = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(stored["generated_at"], report["generated_at"])
        checks = {one["key"]: one for one in stored["checks"]}
        self.assertEqual(checks["duplicate_identities"]["count"], 1)
        self.assertEqual(report["failing"], 1)
        self.assertFalse(target.with_name("catalog-audit.json.tmp").exists())
