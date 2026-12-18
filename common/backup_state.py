"""Persistent backup verification and restore-test history.

Everything here is deliberately free of connection strings and archive
contents: callers record safe status codes, hashes, timestamps and small
validation summaries. A cheap ``version_token`` ties a verification result to
one exact archive+sidecar version (size, mtime/ctime, inode and sidecar stat)
so replacing a file never inherits an earlier success.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from common import db

logger = logging.getLogger(__name__)

VERIFICATION_COLUMNS = (
    "id", "filename", "version_token", "archive_size_bytes", "archive_sha256",
    "checksum_status", "archive_status", "verified_ok", "failure_code",
    "trigger_source", "verified_at",
)
RESTORE_COLUMNS = (
    "id", "job_id", "filename", "version_token", "archive_sha256", "outcome",
    "failure_code", "cleanup_failed", "duration_ms", "catalog_rows",
    "schema_version", "validation", "trigger_source", "started_at", "finished_at",
)


def archive_version(path: Path | str) -> dict:
    """Return a cheap stat-based version descriptor for an archive and sidecar."""
    target = Path(path)
    stat = target.stat()
    sidecar = target.with_name(target.name + ".sha256")
    sidecar_info = None
    if sidecar.is_file() and not sidecar.is_symlink():
        side = sidecar.stat()
        sidecar_info = {
            "size": side.st_size,
            "mtime_ns": side.st_mtime_ns,
            "ctime_ns": side.st_ctime_ns,
            "ino": side.st_ino,
            "dev": side.st_dev,
        }
    payload = {
        "filename": target.name,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "ctime_ns": stat.st_ctime_ns,
        "ino": stat.st_ino,
        "dev": stat.st_dev,
        "sidecar": sidecar_info,
    }
    token = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "filename": target.name,
        "size_bytes": stat.st_size,
        "modified_at": stat.st_mtime,
        "mtime_ns": stat.st_mtime_ns,
        "sidecar_recorded": sidecar_info is not None,
        "version_token": f"v1:{token}",
    }


def try_archive_version(path: Path | str) -> dict | None:
    try:
        return archive_version(path)
    except OSError:
        return None


def _iso(value):
    """Render a stored timestamp as ISO text for the panel and the age checks.

    ``common.db`` converts every ``timestamptz`` column to epoch seconds on the
    way out, so history rows arrive as ``int`` (or ``float``) here, not as
    ``datetime``. Everything downstream — ``verification_is_valid`` behind the
    restore-test button, the issue grouping and the panel — compares ISO text,
    so both shapes are normalised in one place.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (datetime.fromtimestamp(float(value), timezone.utc)
                .isoformat().replace("+00:00", "Z"))
    return value


def _row_dict(row, columns):
    values = tuple(row)
    result = dict(zip(columns, values))
    for key in ("verified_at", "started_at", "finished_at"):
        if key in result:
            result[key] = _iso(result[key])
    if "validation" in result and isinstance(result["validation"], str):
        try:
            result["validation"] = json.loads(result["validation"])
        except (TypeError, ValueError):
            result["validation"] = {}
    return result


def _connect(db_url):
    if isinstance(db_url, db.Connection):
        return db_url, False
    return db.connect(db_url, connect_timeout=1), True


def record_verification(db_url, *, filename: str, version_token: str, archive_size_bytes: int,
                        archive_sha256: str, checksum_status: str, archive_status: str,
                        verified_ok: bool, failure_code: str | None = None,
                        trigger_source: str = "manual", verified_at=None) -> int:
    conn, owned = _connect(db_url)
    try:
        with conn:
            row = conn.execute(
                "INSERT INTO backup_verification_history "
                "(filename,version_token,archive_size_bytes,archive_sha256,checksum_status,"
                "archive_status,verified_ok,failure_code,trigger_source,verified_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,"
                "COALESCE(to_timestamp(%s), CURRENT_TIMESTAMP)) RETURNING id",
                (filename[:255], version_token[:128], max(0, int(archive_size_bytes)),
                 str(archive_sha256)[:64], str(checksum_status)[:32], str(archive_status)[:32],
                 bool(verified_ok), (str(failure_code)[:48] if failure_code else None),
                 str(trigger_source)[:32], verified_at),
            ).fetchone()
        return int(row[0]) if row else 0
    finally:
        if owned:
            conn.close()


def record_restore_test(conn, *, job_id: str, filename: str, version_token: str,
                        archive_sha256: str | None, outcome: str, failure_code: str | None = None,
                        cleanup_failed: bool = False, duration_ms: int = 0,
                        catalog_rows: int | None = None, schema_version: int | None = None,
                        validation: dict | None = None, trigger_source: str = "manual",
                        started_at: int | None = None, finished_at: int | None = None) -> None:
    """Insert/update one restore-test attempt; safe codes and summary only."""
    started = int(started_at if started_at is not None else (finished_at or 0))
    finished = int(finished_at if finished_at is not None else started)
    safe_validation = {}
    if isinstance(validation, dict):
        for key in ("schema_version", "tables_checked", "catalog_rows", "video_sources_rows",
                    "checksum_ok", "write_test", "sequences_ok", "orphan_counts", "core_tables_ok"):
            if key in validation:
                safe_validation[key] = validation[key]
    with conn:
        conn.execute(
            "INSERT INTO backup_restore_test_history "
            "(job_id,filename,version_token,archive_sha256,outcome,failure_code,cleanup_failed,"
            "duration_ms,catalog_rows,schema_version,validation,trigger_source,started_at,finished_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,to_timestamp(%s),to_timestamp(%s)) "
            "ON CONFLICT (job_id) DO UPDATE SET "
            "filename=EXCLUDED.filename, version_token=EXCLUDED.version_token, "
            "archive_sha256=EXCLUDED.archive_sha256, outcome=EXCLUDED.outcome, "
            "failure_code=EXCLUDED.failure_code, cleanup_failed=EXCLUDED.cleanup_failed, "
            "duration_ms=EXCLUDED.duration_ms, catalog_rows=EXCLUDED.catalog_rows, "
            "schema_version=EXCLUDED.schema_version, validation=EXCLUDED.validation, "
            "trigger_source=EXCLUDED.trigger_source, started_at=EXCLUDED.started_at, "
            "finished_at=EXCLUDED.finished_at",
            (str(job_id)[:64], filename[:255], (version_token or "")[:128],
             (str(archive_sha256)[:64] if archive_sha256 else None),
             str(outcome)[:16], (str(failure_code)[:48] if failure_code else None),
             bool(cleanup_failed), max(0, int(duration_ms)),
             (int(catalog_rows) if catalog_rows is not None else None),
             (int(schema_version) if schema_version is not None else None),
             json.dumps(safe_validation, ensure_ascii=False),
             str(trigger_source)[:32], started, finished),
        )


def _select(conn, sql, params):
    rows = conn.execute(sql, params).fetchall()
    return rows


def load_backup_state(db_url, *, history_limit: int = 30) -> dict:
    """Read verification/restore history and the optional weekly-test schedule."""
    empty = {
        "available": False,
        "latest_verifications": {},
        "latest_restore_tests": {},
        "verifications": [],
        "restore_tests": [],
        "restore_schedule": None,
    }
    if not db_url:
        return empty
    try:
        conn = db.connect(db_url, connect_timeout=1)
    except Exception:
        return empty
    try:
        verification_cols = ",".join(VERIFICATION_COLUMNS)
        restore_cols = ",".join(RESTORE_COLUMNS)
        latest_verifications = {}
        for row in _select(
            conn,
            f"SELECT DISTINCT ON (filename) {verification_cols} "
            "FROM backup_verification_history "
            "ORDER BY filename, verified_at DESC, id DESC", (),
        ):
            item = _row_dict(row, VERIFICATION_COLUMNS)
            latest_verifications[item["filename"]] = item
        latest_restore_tests = {}
        for row in _select(
            conn,
            f"SELECT DISTINCT ON (filename) {restore_cols} "
            "FROM backup_restore_test_history "
            "ORDER BY filename, finished_at DESC, id DESC", (),
        ):
            item = _row_dict(row, RESTORE_COLUMNS)
            latest_restore_tests[item["filename"]] = item
        verifications = [
            _row_dict(row, VERIFICATION_COLUMNS)
            for row in _select(
                conn,
                f"SELECT {verification_cols} FROM backup_verification_history "
                "ORDER BY verified_at DESC, id DESC LIMIT %s",
                (max(1, min(int(history_limit), 100)),),
            )
        ]
        restore_tests = [
            _row_dict(row, RESTORE_COLUMNS)
            for row in _select(
                conn,
                f"SELECT {restore_cols} FROM backup_restore_test_history "
                "ORDER BY finished_at DESC, id DESC LIMIT %s",
                (max(1, min(int(history_limit), 100)),),
            )
        ]
        schedule = None
        try:
            row = conn.execute(
                "SELECT enabled,cron_expression,revision,next_run_at,last_run_at,last_result,"
                "last_finished_at,updated_at FROM system_schedules WHERE id='backup-restore-test'"
            ).fetchone()
            if row:
                schedule = {
                    "enabled": bool(row[0]),
                    "cron_expression": row[1],
                    "revision": int(row[2] or 0),
                    "next_run_at": _iso(row[3]),
                    "last_run_at": _iso(row[4]),
                    "last_result": row[5],
                    "last_finished_at": _iso(row[6]),
                    "updated_at": _iso(row[7]),
                }
        except Exception:
            conn.rollback()
        return {
            "available": True,
            "latest_verifications": latest_verifications,
            "latest_restore_tests": latest_restore_tests,
            "verifications": verifications,
            "restore_tests": restore_tests,
            "restore_schedule": schedule,
        }
    except Exception:
        logger.debug("Backup history is unavailable", exc_info=True)
        try:
            conn.rollback()
        except Exception:
            pass
        return empty
    finally:
        conn.close()


def verification_state(record: dict | None, version_token: str,
                       now: int | None = None, max_age_seconds: int | None = None) -> str:
    """Classify one stored verification against the file version being viewed.

    ``missing``  — no record for this version: never verified, or the file changed since.
    ``failed``   — the record says the copy did not pass (checksum, archive or a recorded
                   failure code); re-verifying will not help until the file is fixed.
    ``expired``  — the copy passed, but the record is older than the allowed age; the file is
                   not in question, so the operator only has to verify it again.
    ``unusable`` — the record cannot be trusted (unreadable timestamp, passing flag without a
                   valid checksum and archive result).
    ``valid``    — passed and still inside the allowed age.
    """
    if not isinstance(record, dict):
        return "missing"
    if record.get("version_token") != version_token:
        return "missing"
    if record.get("verified_ok") is not True:
        return "failed"
    if record.get("checksum_status") != "valid" or record.get("archive_status") != "valid":
        return "failed"
    if max_age_seconds is not None and now is not None:
        verified_at = record.get("verified_at")
        if not isinstance(verified_at, str):
            return "unusable"
        try:
            stamp = datetime.fromisoformat(verified_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return "unusable"
        if now - stamp > max_age_seconds:
            return "expired"
    return "valid"


def verification_is_valid(record: dict | None, version_token: str,
                          now: int | None = None, max_age_seconds: int | None = None) -> bool:
    """True only for a verification that passed and is still inside the allowed age."""
    return verification_state(record, version_token, now=now,
                              max_age_seconds=max_age_seconds) == "valid"


def max_verification_age_seconds() -> int:
    try:
        value = int(os.getenv("BACKUP_VERIFICATION_MAX_AGE_SECONDS", "86400"))
    except (TypeError, ValueError):
        value = 86400
    return max(300, min(value, 30 * 86400))
