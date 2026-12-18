"""Backup freshness, integrity, restore-test and cleanup issues for Admin v2."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from resolver.admin_v2_issue_builder import _issue, _timestamp
from common import backup_state, db


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _iso_epoch(value):
    stamp = _parse_time(value)
    if stamp is None:
        return None
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _restore_overdue_seconds():
    try:
        value = int(os.getenv("ADMIN_V2_RESTORE_TEST_OVERDUE_SECONDS", str(8 * 86400)))
    except (TypeError, ValueError):
        value = 8 * 86400
    return max(86400, min(value, 60 * 86400))


def _history_count(rows, predicate):
    matched = [row for row in rows if isinstance(row, dict) and predicate(row)]
    if not matched:
        return 1, None, None
    first = min((_parse_time(row.get("verified_at") or row.get("finished_at"))
                 for row in matched), default=None)
    last = max((_parse_time(row.get("verified_at") or row.get("finished_at"))
                for row in matched), default=None)
    return len(matched), first, last


def _remember_issue(issue, count, first_seen, last_seen):
    if count > 1:
        issue["count"] = count
    if first_seen is not None:
        issue["first_seen"] = _iso_epoch(
            datetime.fromtimestamp(first_seen, timezone.utc).isoformat())
    if last_seen is not None:
        issue["last_seen"] = _iso_epoch(
            datetime.fromtimestamp(last_seen, timezone.utc).isoformat())
    return issue


def collect_backup_issues(admin, now, health, issues, *, monitor_freshness=True):  # noqa: C901 - issue rules
    health.setdefault("available", {})["backup_history"] = False
    try:
        backup_status = admin._backup_status()
        inventory_available = backup_status.get("inventory_available") is True
        health["available"]["backup_inventory"] = inventory_available
        latest = backup_status.get("latest") if inventory_available else None
        latest_at = _timestamp(latest.get("modified_at")) if isinstance(latest, dict) else None
        if inventory_available:
            health.setdefault("freshness", {})["backup_at"] = latest_at
        if monitor_freshness:
            if not inventory_available:
                issues.append(_issue(
                    "backup", "high", "Backup inventory unavailable",
                    "The configured backup directory could not be read. Check the directory and permissions.",
                    "backup", None, now, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
                ))
            elif latest is None:
                issues.append(_issue(
                    "backup", "high", "No database backup is available",
                    "No database backup file was found in the configured backup directory. Create a backup and verify it.",
                    "backup", None, now, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
                ))
            elif latest_at is None:
                health["available"]["backup_inventory"] = False
                issues.append(_issue(
                    "backup", "high", "Backup time is unavailable",
                    "The latest database backup has no usable modification time. Review the backup inventory.",
                    "backup", None, now, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
                ))
            elif now - latest_at >= health["thresholds"]["backup_warning_seconds"]:
                threshold = health["thresholds"]["backup_warning_seconds"]
                age_hours = max(0, now - latest_at) // 3600
                issues.append(_issue(
                    "backup", "high", "Database backup is overdue",
                    f"The latest database backup is {age_hours} hours old; the configured warning limit is "
                    f"{threshold // 3600} hours. Create and verify a fresh backup.",
                    "backup", None, latest_at, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
                ))
    except Exception:
        health["available"]["backup_inventory"] = False
        if monitor_freshness:
            issues.append(_issue(
                "backup", "high", "Backup inventory unavailable",
                "The backup inventory could not be loaded. Check the configured backup directory and try again.",
                "backup", None, now, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
            ))
        return

    if not inventory_available and not monitor_freshness:
        return
    history = backup_state.load_backup_state(getattr(admin, "HUB_DB_URL", None))
    if not history.get("available"):
        return
    health["available"]["backup_history"] = True
    latest_name = latest.get("name") if isinstance(latest, dict) else None
    verification_rows = history.get("verifications", [])
    restore_rows = history.get("restore_tests", [])
    latest_verifications = history.get("latest_verifications", {})
    latest_restores = history.get("latest_restore_tests", {})

    if latest_name and latest_name in latest_verifications:
        record = latest_verifications[latest_name]
        if not record.get("verified_ok"):
            cause = record.get("failure_code") or (
                "checksum_mismatch" if record.get("checksum_status") == "mismatch" else
                "archive_invalid" if record.get("archive_status") == "invalid" else
                "verification_failed")
            if cause in {"checksum_missing", "checksum_mismatch", "checksum_invalid"}:
                title = "Database backup checksum is invalid"
                message = "The newest database backup failed its SHA-256 checksum verification."
            elif cause == "file_changed":
                title = "Database backup changed during verification"
                message = "The newest database backup changed while it was being verified; verify it again."
            else:
                title = "Database backup archive is unreadable"
                message = "The newest database backup failed archive verification."
            count, first, last = _history_count(
                verification_rows,
                lambda row: row.get("filename") == latest_name and not row.get("verified_ok")
                and (row.get("failure_code") or "verification_failed") == cause)
            issue = _issue(
                "backup", "high", title, message, "backup", f"integrity:{latest_name}",
                first or now, last or now, "Review backups", "/admin/v2/#maintenance?tab=backups",
            )
            issue["operation_id"] = f"backup-integrity:{latest_name}"
            issues.append(_remember_issue(issue, count, first, last))

    for filename, record in latest_restores.items():
        if not isinstance(record, dict):
            continue
        cleanup_failed = bool(record.get("cleanup_failed"))
        if record.get("outcome") == "passed" and not cleanup_failed:
            continue
        cause = record.get("failure_code") or "restore_failed"
        if cause in {"target_shares_cluster", "target_unsafe", "target_role_unsafe",
                     "target_role_insufficient", "target_invalid", "target_is_primary",
                     "target_not_configured", "target_unavailable",
                     "cluster_identity_unavailable", "target_role_unverified"}:
            title = "Restore test target is not safe"
            message = ("The restore test could not verify a separate, dedicated target cluster. "
                       "No disposable database should be created or dropped there.")
            object_id = "restore-target"
            operation_id = "backup-restore-target"
            count, first, last = _history_count(
                restore_rows,
                lambda row: row.get("failure_code") in {
                    "target_shares_cluster", "target_unsafe", "target_role_unsafe",
                    "target_role_insufficient", "target_invalid", "target_is_primary",
                    "target_not_configured", "target_unavailable",
                    "cluster_identity_unavailable", "target_role_unverified"})
        elif cleanup_failed or cause in {"cleanup_failed", "ownership_unverified", "temp_cleanup_failed"}:
            title = "Restore test cleanup failed"
            message = ("A disposable restore-test database or temporary file could not be confirmed "
                       "as cleaned up. Check the restore-test cluster and temporary storage.")
            object_id = f"cleanup:{filename}"
            operation_id = f"backup-cleanup:{filename}"
            count, first, last = _history_count(
                restore_rows,
                lambda row, filename=filename: row.get("filename") == filename and row.get("cleanup_failed"))
        else:
            title = "Database restore test failed"
            message = f"The latest restore test for {filename} failed ({cause})."
            object_id = f"restore:{filename}"
            operation_id = f"backup-restore:{filename}"
            count, first, last = _history_count(
                restore_rows,
                lambda row, filename=filename: row.get("filename") == filename
                and (row.get("outcome") != "passed" or row.get("cleanup_failed")))
        issue = _issue(
            "backup", "high", title, message, "backup", object_id,
            first or now, last or now, "Review backups", "/admin/v2/#maintenance?tab=backups",
        )
        issue["operation_id"] = operation_id
        issues.append(_remember_issue(issue, count, first, last))

    schedule = history.get("restore_schedule")
    if isinstance(schedule, dict) and schedule.get("enabled") is True:
        overdue = _restore_overdue_seconds()
        successful = [
            record for record in latest_restores.values()
            if isinstance(record, dict) and record.get("outcome") == "passed"
            and not record.get("cleanup_failed")
        ]
        last_success = max((_parse_time(record.get("finished_at")) or 0 for record in successful),
                           default=None)
        since = last_success
        if since is None:
            since = _parse_time(schedule.get("updated_at"))
        if since is None:
            since = _parse_time(schedule.get("last_run_at"))
        if since is not None and now - since >= overdue:
            title = "Weekly backup restore test is overdue"
            message = (
                "The restore-test schedule is enabled, but no successful restore test has been "
                f"recorded within the last {overdue // 86400} day(s)."
            )
            issue = _issue(
                "backup", "high", title, message, "backup", "backup-restore-test",
                since, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
            )
            issue["operation_id"] = "backup-restore-test"
            issues.append(issue)
    if isinstance(schedule, dict) and schedule.get("enabled") is True:
        if not db.restore_test_target_available(
                getattr(admin, "BACKUP_RESTORE_DATABASE_URL", ""),
                getattr(admin, "HUB_DB_URL", "")):
            issue = _issue(
                "backup", "high", "Restore test target is not configured safely",
                "The weekly restore-test schedule is enabled, but its dedicated target connection is missing or unsafe.",
                "backup", "restore-target", now, now, "Review backups", "/admin/v2/#maintenance?tab=backups",
            )
            issue["operation_id"] = "backup-restore-target"
            issues.append(issue)
