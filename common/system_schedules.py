"""Shared, database-backed cron settings for the independent system workers."""

from __future__ import annotations

import json
import logging
import os
import uuid

from common import admin_schedules, db

logger = logging.getLogger(__name__)

_RUN_LOCKS = {
    "library-sync": 0x41485501,
    "database-backup": 0x41485502,
    "artwork-generation": 0x41485503,
    "scene-fingerprints": 0x41485504,
    "phash-generation": 0x41485505,
    "catalog-audit": 0x41485506,
    "catalog-automation": 0x41485507,
    "backup-restore-test": 0x41485508,
}
_ACTIVE_RUNS = {}

_NAMES = {
    "library-sync": "Library sync",
    "database-backup": "System database backup",
    "artwork-generation": "Daily artwork generation",
    "scene-fingerprints": "Scene fingerprints",
    "phash-generation": "pHash generation",
    "catalog-audit": "Catalog integrity audit",
    "catalog-automation": "Catalog automation (DB-only)",
    "backup-restore-test": "Weekly backup restore test",
}


def standing_phash_batch() -> int:
    """The configured batch, as it was before any pace profile existed."""
    try:
        return max(1, int(os.environ.get("TELEGRAM_PHASH_BATCH_SIZE", "20")))
    except (TypeError, ValueError):
        return 20


def _paced_phash_limit(conn=None) -> int:
    """How many films this run offers: the standing batch, or more while the host is idle.

    Resolved when the job is written rather than when this module is imported, so an
    operator changing the batch no longer has to restart the service for the schedule to
    notice. A profile that cannot be consulted falls back to the standing batch.
    """
    try:
        from common import face_pace
        return face_pace.batch_for(conn, base_batch=standing_phash_batch())
    except Exception as exc:
        logger.warning("pHash pace profile unavailable (%s); using the standing batch",
                       type(exc).__name__)
        return standing_phash_batch()


def _resolve_payload(conn, extra_payload: dict) -> dict:
    """Expand the entries that can only be answered at dispatch time."""
    return {key: value(conn) if callable(value) else value
            for key, value in extra_payload.items()}


_JOB_SYSTEM_SCHEDULES = {
    "database-backup": (
        "backup_create",
        {},
        "SELECT enabled,cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,"
        "revision,next_run_at,last_result,last_finished_at,last_job_id "
        "FROM system_schedules WHERE id=%s FOR UPDATE SKIP LOCKED",
    ),
    "scene-fingerprints": (
        "scene_backfill",
        {"limit": 500},
        "SELECT s.enabled,s.cron_expression,s.legacy_interval_minutes,s.legacy_daily_at,"
        "s.needs_conversion,s.revision,s.next_run_at,s.last_result,s.last_finished_at,s.last_job_id "
        "FROM system_schedules s WHERE s.id=%s FOR UPDATE SKIP LOCKED",
    ),
    "phash-generation": (
        "phash_generation",
        {"limit": _paced_phash_limit},
        "SELECT p.enabled,p.cron_expression,p.legacy_interval_minutes,p.legacy_daily_at,"
        "p.needs_conversion,p.revision,p.next_run_at,p.last_result,p.last_finished_at,p.last_job_id "
        "FROM system_schedules p WHERE p.id=%s FOR UPDATE SKIP LOCKED",
    ),
    "backup-restore-test": (
        "backup_restore_test",
        {"automatic": True},
        "SELECT r.enabled,r.cron_expression,r.legacy_interval_minutes,r.legacy_daily_at,"
        "r.needs_conversion,r.revision,r.next_run_at,r.last_result,r.last_finished_at,r.last_job_id "
        "FROM system_schedules r WHERE r.id=%s FOR UPDATE SKIP LOCKED",
    ),
}

# The schedules whose work only *adds* bytes to the data filesystem, so the floor can
# hold them: a dump into BACKUP_DIR and the archive it restores for verification.
# Space recovery is deliberately absent - history pruning and orphan cleanup are what
# lifts a floor, so stopping them would keep the volume stuck below it.
_DISK_WRITING_SCHEDULED_ACTIONS = frozenset({"backup_create", "backup_restore_test"})


def _cron_for_interval(minutes: int) -> str | None:
    if type(minutes) is not int or minutes < 15:
        return None
    if minutes <= 60 and 60 % minutes == 0:
        return "0 * * * *" if minutes == 60 else f"*/{minutes} * * * *"
    if minutes == 1440:
        return "0 0 * * *"
    if minutes % 60 == 0 and 24 % (minutes // 60) == 0:
        hours = minutes // 60
        return "0 * * * *" if hours == 1 else f"0 */{hours} * * *"
    return None


def _defaults(daily_at, interval_minutes):
    if daily_at:
        try:
            hour, minute = map(int, str(daily_at).split(":"))
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return f"{minute} {hour} * * *", None, None
        except (TypeError, ValueError):
            raise ValueError("Daily schedule must use HH:MM in Europe/Warsaw.") from None
        raise ValueError("Daily schedule must use HH:MM in Europe/Warsaw.")
    try:
        minutes = int(interval_minutes)
    except (TypeError, ValueError):
        minutes = 60
    expression = _cron_for_interval(minutes)
    if expression:
        return expression, None, None
    return None, minutes if 15 <= minutes <= 43200 else 60, None


def ensure_system_schedules(db_url, *, sync_daily_at=None, sync_interval_minutes=60,
                            backup_daily_at="04:30", artwork_daily_at="06:00",
                            fingerprints_daily_at=None, fingerprints_interval_minutes=60,
                            phash_daily_at=None, phash_interval_minutes=240,
                            audit_daily_at="05:00",
                            automation_interval_minutes=30, automation_enabled=False,
                            restore_test_cron="0 6 * * 0", restore_test_enabled=False,
                            include_sync=True, include_artwork=True, include_fingerprints=True,
                            include_phash=True, include_audit=True, include_automation=True,
                            include_restore_test=True) -> None:
    """Seed effective defaults once; later config changes never overwrite Admin edits."""
    sync_cron, legacy_interval, legacy_daily = _defaults(sync_daily_at, sync_interval_minutes)
    if backup_daily_at:
        backup_cron, backup_interval, backup_legacy_daily = _defaults(backup_daily_at, None)
    else:
        backup_cron, backup_interval, backup_legacy_daily = _defaults(None, 60)
    artwork_cron, artwork_interval, artwork_legacy_daily = _defaults(artwork_daily_at, None)
    fingerprints_cron, fingerprints_interval, fingerprints_legacy_daily = _defaults(fingerprints_daily_at, fingerprints_interval_minutes)
    phash_cron, phash_interval, phash_legacy_daily = _defaults(phash_daily_at, phash_interval_minutes)
    audit_cron, audit_interval, audit_legacy_daily = _defaults(audit_daily_at, None)
    auto_cron, auto_interval, auto_legacy_daily = _defaults(None, automation_interval_minutes)
    restore_cron = (restore_test_cron or "").strip() or "0 6 * * 0"
    restore_interval = None
    restore_legacy_daily = None
    optional_rows = (
        (include_sync, "library-sync", sync_cron, legacy_interval, legacy_daily, True),
        (True, "database-backup", backup_cron, backup_interval, backup_legacy_daily, True),
        (include_artwork, "artwork-generation", artwork_cron, artwork_interval, artwork_legacy_daily, True),
        (include_fingerprints, "scene-fingerprints", fingerprints_cron, fingerprints_interval, fingerprints_legacy_daily, True),
        (include_phash, "phash-generation", phash_cron, phash_interval, phash_legacy_daily, True),
        (include_audit, "catalog-audit", audit_cron, audit_interval, audit_legacy_daily, True),
        (include_automation, "catalog-automation", auto_cron, auto_interval, auto_legacy_daily, bool(automation_enabled)),
        (include_restore_test, "backup-restore-test", restore_cron, restore_interval,
         restore_legacy_daily, bool(restore_test_enabled)),
    )
    values = [
        (schedule_id, _NAMES[schedule_id], expr, old_int, old_day, default_en)
        for enabled, schedule_id, expr, old_int, old_day, default_en in optional_rows
        if enabled
    ]
    conn = db.connect(db_url)
    try:
        with conn:
            for schedule_id, name, expression, old_interval, old_daily, default_enabled in values:
                needs_conversion = expression is None
                if expression:
                    next_at = admin_schedules.next_cron(expression)
                elif old_daily:
                    next_at = admin_schedules.next_run("daily", None, old_daily)
                else:
                    next_at = admin_schedules.next_run("interval", old_interval, None)
                if schedule_id == "catalog-automation":
                    conn.execute(
                        "INSERT INTO system_schedules (id,name,cron_expression,legacy_interval_minutes,"
                        "legacy_daily_at,needs_conversion,enabled,revision,next_run_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s) ON CONFLICT(id) DO UPDATE SET "
                        "cron_expression=EXCLUDED.cron_expression,"
                        "legacy_interval_minutes=EXCLUDED.legacy_interval_minutes,"
                        "legacy_daily_at=EXCLUDED.legacy_daily_at,"
                        "needs_conversion=EXCLUDED.needs_conversion,"
                        "enabled=EXCLUDED.enabled,"
                        "next_run_at=EXCLUDED.next_run_at,"
                        "updated_at=CURRENT_TIMESTAMP "
                        "WHERE system_schedules.revision = 1 AND ("
                        "system_schedules.enabled IS DISTINCT FROM EXCLUDED.enabled OR "
                        "system_schedules.cron_expression IS DISTINCT FROM EXCLUDED.cron_expression OR "
                        "system_schedules.legacy_interval_minutes IS DISTINCT FROM EXCLUDED.legacy_interval_minutes OR "
                        "system_schedules.legacy_daily_at IS DISTINCT FROM EXCLUDED.legacy_daily_at OR "
                        "system_schedules.needs_conversion IS DISTINCT FROM EXCLUDED.needs_conversion)",
                        (schedule_id, name, expression, old_interval, old_daily, needs_conversion,
                         default_enabled, next_at),
                    )
                else:
                    conn.execute(
                        "INSERT INTO system_schedules (id,name,cron_expression,legacy_interval_minutes,"
                        "legacy_daily_at,needs_conversion,enabled,revision,next_run_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,1,%s) ON CONFLICT(id) DO NOTHING",
                        (schedule_id, name, expression, old_interval, old_daily, needs_conversion,
                         default_enabled, next_at),
                    )
    finally:
        conn.close()


def reschedule_system_schedule(db_url, schedule_id: str, *, delay_seconds: int,
                               expected_revision: int | None = None) -> bool:
    """Move ``next_run_at`` for an adaptive schedule without altering its cron/revision.

    ``expected_revision`` confines the write to the revision the caller observed:
    an operator who changed the schedule in Admin meanwhile keeps their edit.
    Returns True when the row was moved.
    """
    delay = max(60, int(delay_seconds))
    conn = db.connect(db_url)
    try:
        with conn:
            cursor = conn.execute(
                "UPDATE system_schedules SET next_run_at = CURRENT_TIMESTAMP + make_interval(secs => %s)"
                " WHERE id = %s AND enabled = TRUE"
                " AND last_result NOT IN ('queued', 'running', 'processing_manual')"
                " AND (CAST(%s AS integer) IS NULL OR revision = CAST(%s AS integer))",
                (delay, schedule_id, expected_revision, expected_revision),
            )
            return bool(getattr(cursor, "rowcount", 0))
    finally:
        conn.close()


def system_run_pending(db_url, schedule_id: str) -> bool:
    """True when an operator queued a run, which the worker honours even for a disabled row."""
    conn = db.connect(db_url)
    try:
        row = conn.execute(
            "SELECT 1 FROM system_schedules WHERE id = %s"
            " AND last_result IN ('queued', 'processing_manual')",
            (schedule_id,),
        ).fetchone()
        return bool(row)
    finally:
        conn.close()


def list_system_schedules(db_url) -> list[dict]:
    conn = db.connect(db_url)
    try:
        rows = conn.execute(
            "SELECT s.id,s.name,s.cron_expression,s.legacy_interval_minutes,s.legacy_daily_at,s.needs_conversion,"
            "s.enabled,s.revision,s.next_run_at,s.last_run_at,s.last_result,s.last_finished_at,s.last_job_id,"
            "j.state,j.updated_at "
            "FROM system_schedules s LEFT JOIN video_duplicate_jobs j ON j.id=s.last_job_id ORDER BY s.id"
        ).fetchall()
        result = []
        for row in rows:
            stored_result = row[10]
            job_state = row[13] if row[13] in {"queued", "processing", "done", "failed", "cancelled"} else None
            finished = row[14] if job_state in {"done", "failed", "cancelled"} else row[11]
            if row[0] == "database-backup" and row[12]:
                if job_state == "queued":
                    effective_result = "queued"
                elif job_state == "processing":
                    effective_result = stored_result if stored_result in {"processing_manual", "processing"} else "processing"
                else:
                    effective_result = stored_result
            else:
                effective_result = stored_result
            result.append({
                "id": row[0], "name": row[1], "cron_expression": row[2],
                "legacy_interval_minutes": row[3], "legacy_daily_at": row[4],
                "needs_conversion": bool(row[5]), "enabled": bool(row[6]),
                "revision": int(row[7]),
                "next_run_at": admin_schedules._utc(row[8]).isoformat() if row[8] else None,
                "last_run_at": admin_schedules._utc(row[9]).isoformat() if row[9] else None,
                "last_result": effective_result, "timezone": "Europe/Warsaw",
                "last_finished_at": admin_schedules._utc(finished).isoformat() if finished else None,
                "last_job_id": row[12],
            })
        return result
    finally:
        conn.close()


def _update_system_schedule_row(conn, schedule_id: str, expression: str, enabled: bool,
                                upcoming, instant) -> None:
    if expression:
        conn.execute(
            "UPDATE system_schedules SET cron_expression=%s,legacy_interval_minutes=NULL,"
            "legacy_daily_at=NULL,needs_conversion=FALSE,enabled=%s,revision=revision+1,"
            "next_run_at=%s,updated_at=%s WHERE id=%s",
            (expression, enabled, upcoming, instant.timestamp(), schedule_id),
        )
    else:
        conn.execute(
            "UPDATE system_schedules SET enabled=%s,revision=revision+1,next_run_at=%s,updated_at=%s WHERE id=%s",
            (enabled, upcoming, instant.timestamp(), schedule_id),
        )


def _record_system_schedule_changes(conn, schedule_id: str, row, expression: str, enabled: bool,
                                    revision: int) -> None:
    from common.admin_audit_events import record_schedule_cron, record_schedule_enabled
    if expression and row[0] != expression and not record_schedule_cron(
            conn, schedule_id=f"system-{schedule_id}", before=row[0], after=expression,
            revision_before=revision):
        raise RuntimeError("Could not record the system schedule cron audit event.")
    if bool(row[1]) != enabled and not record_schedule_enabled(
            conn, schedule_id=f"system-{schedule_id}", before=bool(row[1]), after=enabled,
            revision_before=revision, revision_after=revision + 1):
        raise RuntimeError("Could not record the system schedule enabled audit event.")


def set_system_schedule(db_url, schedule_id: str, *, expression: str, enabled: bool,
                        revision: int, now=None) -> dict:
    if schedule_id not in _NAMES:
        return {"outcome": "not_found"}
    if type(enabled) is not bool or type(revision) is not int or revision < 1:
        raise ValueError("Provide a cron expression, enabled state and valid revision.")
    if not isinstance(expression, str):
        raise ValueError("Provide a cron expression.")
    expression = " ".join(expression.split())
    instant = admin_schedules._utc(now)
    upcoming = admin_schedules.next_cron(expression, after=instant) if expression and enabled else None
    conn = db.connect(db_url)
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT cron_expression,enabled,revision,legacy_interval_minutes,legacy_daily_at,needs_conversion "
            "FROM system_schedules WHERE id=%s FOR UPDATE",
            (schedule_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            return {"outcome": "not_found"}
        if int(row[2]) != revision:
            conn.rollback()
            return {"outcome": "conflict", "revision": int(row[2])}
        if not expression and not row[5]:
            raise ValueError("Provide a cron expression.")
        if not expression and enabled:
            old_type = "daily" if row[4] else "interval"
            upcoming = admin_schedules.next_run(old_type, row[3], row[4], after=instant)
        _update_system_schedule_row(conn, schedule_id, expression, enabled, upcoming, instant)
        _record_system_schedule_changes(conn, schedule_id, row, expression, enabled, revision)
        conn.commit()
        return {"outcome": "updated", "revision": revision + 1,
                "cron_expression": expression or None, "enabled": enabled}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _request_backup_run(conn, instant) -> dict:
    row = conn.execute(
        "SELECT enabled,cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,"
        "revision,next_run_at,last_result,last_job_id FROM system_schedules WHERE id='database-backup' FOR UPDATE"
    ).fetchone()
    if not row:
        conn.rollback()
        return {"outcome": "not_found"}
    enabled, cron_expr, leg_int, leg_daily, needs_conv, revision, next_run_at, last_result, last_job_id = row
    if last_job_id:
        job = conn.execute("SELECT state FROM video_duplicate_jobs WHERE id=%s", (last_job_id,)).fetchone()
        if job and job[0] in {"queued", "processing"}:
            conn.rollback()
            return {"outcome": "conflict"}
    if last_result in {"queued", "processing", "processing_manual"}:
        conn.rollback()
        return {"outcome": "conflict"}
    slot_due = bool(enabled and next_run_at is not None and admin_schedules._utc(next_run_at) <= instant)
    job_id = uuid.uuid4().hex
    payload = {
        "_system_schedule_id": "database-backup",
        "_system_schedule_revision": int(revision),
        "_manual": True,
        "_slot_due": slot_due,
    }
    epoch = int(instant.timestamp())
    conn.execute(
        "INSERT INTO video_duplicate_jobs (id, action, state, payload, result, created_at, updated_at) "
        "VALUES (%s, 'backup_create', 'queued', %s, NULL, %s, %s)",
        (job_id, json.dumps(payload, ensure_ascii=False), epoch, epoch),
    )
    conn.execute(
        "UPDATE system_schedules SET last_job_id=%s, last_run_at=%s, last_result='queued', updated_at=%s "
        "WHERE id='database-backup'",
        (job_id, instant.timestamp(), instant.timestamp()),
    )
    conn.commit()
    return {"outcome": "queued", "job_id": job_id}


def _request_restore_test_run(conn, instant) -> dict:
    row = conn.execute(
        "SELECT enabled,cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,"
        "revision,next_run_at,last_result,last_job_id FROM system_schedules "
        "WHERE id='backup-restore-test' FOR UPDATE"
    ).fetchone()
    if not row:
        conn.rollback()
        return {"outcome": "not_found"}
    enabled, cron_expr, leg_int, leg_daily, needs_conv, revision, next_run_at, last_result, last_job_id = row
    if last_job_id:
        job = conn.execute("SELECT state FROM video_duplicate_jobs WHERE id=%s", (last_job_id,)).fetchone()
        if job and job[0] in {"queued", "processing"}:
            conn.rollback()
            return {"outcome": "conflict"}
    if last_result in {"queued", "processing", "processing_manual"}:
        conn.rollback()
        return {"outcome": "conflict"}
    slot_due = bool(enabled and next_run_at is not None and admin_schedules._utc(next_run_at) <= instant)
    job_id = uuid.uuid4().hex
    payload = {
        "_system_schedule_id": "backup-restore-test",
        "_system_schedule_revision": int(revision),
        "_manual": True,
        "_slot_due": slot_due,
        "automatic": True,
    }
    epoch = int(instant.timestamp())
    conn.execute(
        "INSERT INTO video_duplicate_jobs (id, action, state, payload, result, created_at, updated_at) "
        "VALUES (%s, 'backup_restore_test', 'queued', %s, NULL, %s, %s)",
        (job_id, json.dumps(payload, ensure_ascii=False), epoch, epoch),
    )
    conn.execute(
        "UPDATE system_schedules SET last_job_id=%s, last_run_at=%s, last_result='queued', updated_at=%s "
        "WHERE id='backup-restore-test'",
        (job_id, instant.timestamp(), instant.timestamp()),
    )
    conn.commit()
    return {"outcome": "queued", "job_id": job_id}


def _request_fingerprints_run(conn, instant) -> dict:
    row = conn.execute(
        "SELECT enabled,cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,"
        "revision,next_run_at,last_result,last_job_id FROM system_schedules WHERE id='scene-fingerprints' FOR UPDATE"
    ).fetchone()
    if not row:
        conn.rollback()
        return {"outcome": "not_found"}
    enabled, cron_expr, leg_int, leg_daily, needs_conv, revision, next_run_at, last_result, last_job_id = row
    if last_job_id:
        job = conn.execute("SELECT state FROM video_duplicate_jobs WHERE id=%s", (last_job_id,)).fetchone()
        if job and job[0] in {"queued", "processing"}:
            conn.rollback()
            return {"outcome": "conflict"}
    if last_result in {"queued", "processing", "processing_manual"}:
        conn.rollback()
        return {"outcome": "conflict"}
    slot_due = bool(enabled and next_run_at is not None and admin_schedules._utc(next_run_at) <= instant)
    job_id = uuid.uuid4().hex
    payload = {
        "_system_schedule_id": "scene-fingerprints",
        "_system_schedule_revision": int(revision),
        "_manual": True,
        "_slot_due": slot_due,
        "limit": 500,
    }
    epoch = int(instant.timestamp())
    conn.execute(
        "INSERT INTO video_duplicate_jobs (id, action, state, payload, result, created_at, updated_at) "
        "VALUES (%s, 'scene_backfill', 'queued', %s, NULL, %s, %s)",
        (job_id, json.dumps(payload, ensure_ascii=False), epoch, epoch),
    )
    conn.execute(
        "UPDATE system_schedules SET last_job_id=%s, last_run_at=%s, last_result='queued', updated_at=%s "
        "WHERE id='scene-fingerprints'",
        (job_id, instant.timestamp(), instant.timestamp()),
    )
    conn.commit()
    return {"outcome": "queued", "job_id": job_id}


def _request_phash_generation_run(conn, instant) -> dict:
    row = conn.execute(
        "SELECT enabled,cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,"
        "revision,next_run_at,last_result,last_job_id FROM system_schedules WHERE id='phash-generation' FOR UPDATE"
    ).fetchone()
    if not row:
        conn.rollback()
        return {"outcome": "not_found"}
    enabled, cron_expr, leg_int, leg_daily, needs_conv, revision, next_run_at, last_result, last_job_id = row
    if last_job_id:
        job = conn.execute("SELECT state FROM video_duplicate_jobs WHERE id=%s", (last_job_id,)).fetchone()
        if job and job[0] in {"queued", "processing"}:
            conn.rollback()
            return {"outcome": "conflict"}
    if last_result in {"queued", "processing", "processing_manual"}:
        conn.rollback()
        return {"outcome": "conflict"}
    slot_due = bool(enabled and next_run_at is not None and admin_schedules._utc(next_run_at) <= instant)
    job_id = uuid.uuid4().hex
    limit = _paced_phash_limit(conn)
    payload = {
        "_system_schedule_id": "phash-generation",
        "_system_schedule_revision": int(revision),
        "_manual": True,
        "_slot_due": slot_due,
        "limit": limit,
    }
    epoch = int(instant.timestamp())
    conn.execute(
        "INSERT INTO video_duplicate_jobs (id, action, state, payload, result, created_at, updated_at) "
        "VALUES (%s, 'phash_generation', 'queued', %s, NULL, %s, %s)",
        (job_id, json.dumps(payload, ensure_ascii=False), epoch, epoch),
    )
    conn.execute(
        "UPDATE system_schedules SET last_job_id=%s, last_run_at=%s, last_result='queued', updated_at=%s "
        "WHERE id='phash-generation'",
        (job_id, instant.timestamp(), instant.timestamp()),
    )
    conn.commit()
    return {"outcome": "queued", "job_id": job_id}


def request_system_run(db_url, schedule_id: str, *, now=None) -> dict:
    """Request a run for the system worker, serialized with scheduled claims."""
    if schedule_id not in _NAMES:
        return {"outcome": "not_found"}
    instant = admin_schedules._utc(now)
    conn = db.connect(db_url)
    try:
        conn.execute("BEGIN")
        if schedule_id == "database-backup":
            return _request_backup_run(conn, instant)
        if schedule_id == "backup-restore-test":
            return _request_restore_test_run(conn, instant)
        if schedule_id == "scene-fingerprints":
            return _request_fingerprints_run(conn, instant)
        if schedule_id == "phash-generation":
            return _request_phash_generation_run(conn, instant)
        locked = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (_RUN_LOCKS[schedule_id],)).fetchone()[0]
        if not locked:
            conn.rollback()
            return {"outcome": "conflict"}
        row = conn.execute("SELECT last_result FROM system_schedules WHERE id=%s FOR UPDATE", (schedule_id,)).fetchone()
        if not row:
            conn.rollback()
            return {"outcome": "not_found"}
        if row[0] == "queued":
            conn.rollback()
            return {"outcome": "conflict"}
        conn.execute("UPDATE system_schedules SET last_result='queued',updated_at=%s WHERE id=%s", (instant.timestamp(), schedule_id))
        conn.commit()
        return {"outcome": "queued"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_due_system_schedule(db_url, schedule_id: str, *, now=None) -> bool:
    """Claim a manual or due run; keep a scheduled slot owed until success."""
    if schedule_id not in _RUN_LOCKS:
        return False
    instant = admin_schedules._utc(now)
    conn = db.connect(db_url)
    retained = False
    try:
        conn.execute("BEGIN")
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (_RUN_LOCKS[schedule_id],)).fetchone()[0]:
            conn.rollback()
            return False
        row = conn.execute(
            "SELECT enabled,next_run_at,last_result,revision FROM system_schedules WHERE id=%s FOR UPDATE",
            (schedule_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            return False
        manual = row[2] in {"queued", "processing_manual"}
        abandoned = row[2] == "processing"
        due = bool(row[0] and (abandoned or (row[1] is not None and admin_schedules._utc(row[1]) <= instant)))
        if not manual and not due:
            conn.rollback()
            return False
        result = "processing_manual" if manual else "processing"
        conn.execute("UPDATE system_schedules SET last_run_at=%s,last_result=%s,updated_at=%s WHERE id=%s",
                     (instant.timestamp(), result, instant.timestamp(), schedule_id))
        conn.commit()
        _ACTIVE_RUNS[schedule_id] = (conn, manual, int(row[3]), due)
        retained = True
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        if not retained:
            conn.close()


def finish_system_schedule(db_url, schedule_id: str, *, success: bool, now=None,
                           skipped_overlap: bool = False, interrupted: bool = False) -> int | None:
    """Record the result of a claimed run and return the revision it was claimed at.

    The caller passes that revision back to ``reschedule_system_schedule`` so a
    follow-up adjustment cannot overwrite an Admin edit made during the run.
    """
    if any(type(value) is not bool for value in (success, skipped_overlap, interrupted)):
        raise ValueError("success, skipped_overlap and interrupted must be boolean")
    instant = admin_schedules._utc(now)
    active = _ACTIVE_RUNS.pop(schedule_id, None)
    if active is None:
        return None
    conn, manual, revision, slot_due = active
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,enabled,revision "
            "FROM system_schedules WHERE id=%s FOR UPDATE", (schedule_id,),
        ).fetchone()
        if row:
            result = ("queued" if manual and interrupted else "skipped_overlap" if skipped_overlap
                      else "done" if success else "failed")
            if success and row[4] and int(row[5]) == revision and (not manual or slot_due):
                upcoming = (admin_schedules.next_run("daily" if row[2] else "interval", row[1], row[2], after=instant)
                            if row[3] else admin_schedules.next_cron(row[0], after=instant))
                conn.execute("UPDATE system_schedules SET last_result=%s,last_finished_at=%s,"
                             "next_run_at=%s,updated_at=%s WHERE id=%s",
                             (result, instant, upcoming, instant.timestamp(), schedule_id))
            else:
                conn.execute("UPDATE system_schedules SET last_result=%s,last_finished_at=%s,"
                             "updated_at=%s WHERE id=%s",
                             (result, instant, instant.timestamp(), schedule_id))
        conn.commit()
        return revision
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


BACKUP_RETRY_SECONDS = 300


def _is_job_active(conn, last_job_id: str | None) -> bool:
    if not last_job_id:
        return False
    job = conn.execute(
        "SELECT state FROM video_duplicate_jobs WHERE id=%s", (last_job_id,)
    ).fetchone()
    return bool(job and job[0] in {"queued", "processing"})


def _is_retry_delayed(last_result: str | None, last_finished, instant) -> bool:
    if last_result != "failed" or last_finished is None:
        return False
    return (instant - admin_schedules._utc(last_finished)).total_seconds() < BACKUP_RETRY_SECONDS


def _dispatch_system_schedule(conn, schedule_id: str, action: str, extra_payload: dict,
                              query: str, instant) -> bool:
    row = conn.execute(query, (schedule_id,)).fetchone()
    if not row:
        return False
    (enabled, _cron, _int, _daily, _conv, revision,
     next_run_at, last_result, last_finished, last_job_id) = row
    if _is_job_active(conn, last_job_id):
        return False
    is_manual = last_result in {"queued", "processing_manual"}
    slot_due = bool(enabled and next_run_at is not None
                    and admin_schedules._utc(next_run_at) <= instant)
    if not is_manual:
        if not slot_due or _is_retry_delayed(last_result, last_finished, instant):
            return False
    resolved = _resolve_payload(conn, extra_payload)
    paced_limit = resolved.get("limit")
    if isinstance(paced_limit, int) and not isinstance(paced_limit, bool) and paced_limit < 1:
        # The pace profile answers zero while the disk floor holds.  Queueing a pass
        # anyway would run it at the standing batch, which is the size the floor just
        # refused; leaving the slot owed starts it again on its own once space returns.
        return False
    if not is_manual and action in _DISK_WRITING_SCHEDULED_ACTIONS:
        from common import adaptive_throttle
        if adaptive_throttle.background_blocked_by_disk():
            # Same reasoning as the refused batch above, for the two schedules whose
            # work writes gigabytes instead of database rows: queueing the job would
            # add a claim-and-requeue cycle every worker pass for work that cannot run
            # (the handler holds it too, for space lost after queueing).  An operator's
            # own run is never held here.
            return False
    job_id = uuid.uuid4().hex
    payload = {
        **resolved,
        "_system_schedule_id": schedule_id,
        "_system_schedule_revision": int(revision),
        "_manual": is_manual,
        "_slot_due": slot_due,
    }
    epoch = int(instant.timestamp())
    conn.execute(
        "INSERT INTO video_duplicate_jobs (id, action, state, payload, result, created_at, updated_at) "
        "VALUES (%s, %s, 'queued', %s, NULL, %s, %s)",
        (job_id, action, json.dumps(payload, ensure_ascii=False), epoch, epoch),
    )
    conn.execute(
        "UPDATE system_schedules SET last_job_id=%s, last_run_at=%s, last_result='queued', updated_at=%s "
        "WHERE id=%s",
        (job_id, instant.timestamp(), instant.timestamp(), schedule_id),
    )
    return True


def dispatch_due_system_schedules(db_url, *, now=None) -> int:
    """Atomically persist queued jobs for due system schedules and update state."""
    instant = admin_schedules._utc(now)
    conn = db.connect(db_url)
    dispatched = 0
    try:
        conn.execute("BEGIN")
        for schedule_id, (action, extra_payload, query) in _JOB_SYSTEM_SCHEDULES.items():
            if _dispatch_system_schedule(conn, schedule_id, action, extra_payload, query, instant):
                dispatched += 1
        conn.commit()
        return dispatched
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_system_schedule_job_start(conn, job_id: str, payload: dict, *, now=None) -> None:
    schedule_id = payload.get("_system_schedule_id")
    if not schedule_id or schedule_id not in _JOB_SYSTEM_SCHEDULES:
        return
    instant = admin_schedules._utc(now)
    manual = bool(payload.get("_manual"))
    result = "processing_manual" if manual else "processing"
    with conn:
        conn.execute(
            "UPDATE system_schedules SET last_result=%s, updated_at=%s "
            "WHERE id=%s AND last_job_id=%s",
            (result, instant.timestamp(), schedule_id, job_id),
        )


def finish_system_schedule_job(conn, job_id: str, payload: dict, *, success: bool, now=None) -> None:
    schedule_id = payload.get("_system_schedule_id")
    if not schedule_id or schedule_id not in _JOB_SYSTEM_SCHEDULES:
        return
    instant = admin_schedules._utc(now)
    revision = payload.get("_system_schedule_revision")
    manual = bool(payload.get("_manual"))
    slot_due = bool(payload.get("_slot_due"))
    with conn:
        row = conn.execute(
            "SELECT cron_expression,legacy_interval_minutes,legacy_daily_at,needs_conversion,enabled,revision "
            "FROM system_schedules WHERE id=%s FOR UPDATE",
            (schedule_id,),
        ).fetchone()
        if not row:
            return
        cron_expr, leg_int, leg_daily, needs_conv, enabled, current_rev = row
        result = "done" if success else "failed"
        # The weekly restore test advances on failure too: a broken backup
        # must not retry every five minutes and must not be masked by a rapid
        # loop. Its next real attempt waits for the next cron slot; job-level
        # crash retries remain bounded by the queue's MAX_JOB_ATTEMPTS.
        advance_slot = success or schedule_id == "backup-restore-test"
        if advance_slot and enabled and int(current_rev) == revision and (not manual or slot_due):
            upcoming = (admin_schedules.next_run("daily" if leg_daily else "interval", leg_int, leg_daily, after=instant)
                        if needs_conv else admin_schedules.next_cron(cron_expr, after=instant))
            conn.execute(
                "UPDATE system_schedules SET last_result=%s, last_finished_at=%s, next_run_at=%s, updated_at=%s "
                "WHERE id=%s AND last_job_id=%s",
                (result, instant, upcoming, instant.timestamp(), schedule_id, job_id),
            )
        else:
            conn.execute(
                "UPDATE system_schedules SET last_result=%s, last_finished_at=%s, updated_at=%s "
                "WHERE id=%s AND last_job_id=%s",
                (result, instant, instant.timestamp(), schedule_id, job_id),
            )


def maybe_enqueue_backup_history_cleanup(conn, payload: dict, *, now=None) -> bool:
    schedule_id = payload.get("_system_schedule_id")
    if not schedule_id or schedule_id != "database-backup":
        return False
    from common import schedule_stages
    if not schedule_stages.stage_enabled(conn, "database-backup", "history-cleanup"):
        return False
    instant = admin_schedules._utc(now)
    with conn:
        active = conn.execute(
            "SELECT 1 FROM video_duplicate_jobs WHERE action='history_cleanup' AND state IN ('queued', 'processing') LIMIT 1"
        ).fetchone()
        if active:
            return False
        job_id = uuid.uuid4().hex
        epoch = int(instant.timestamp())
        conn.execute(
            "INSERT INTO video_duplicate_jobs (id, action, state, payload, result, created_at, updated_at) "
            "VALUES (%s, 'history_cleanup', 'queued', '{}', NULL, %s, %s)",
            (job_id, epoch, epoch),
        )
        conn.execute(
            "INSERT INTO system_schedule_stages (schedule_id, id, last_result, last_run_at, updated_at)"
            " VALUES ('database-backup', 'history-cleanup', 'queued', %s, %s)"
            " ON CONFLICT(schedule_id, id) DO UPDATE SET last_result='queued', last_run_at=%s, updated_at=%s",
            (instant.timestamp(), instant.timestamp(), instant.timestamp(), instant.timestamp()),
        )
        return True


def recover_system_schedules(db_url, *, now=None) -> None:  # noqa: C901 - recovery cases
    """Recover old queued/processing rows left by previous services or crashes."""
    instant = admin_schedules._utc(now)
    conn = db.connect(db_url)
    try:
        with conn:
            row = conn.execute(
                "SELECT last_job_id, last_result FROM system_schedules WHERE id='database-backup' FOR UPDATE"
            ).fetchone()
            if row:
                last_job_id, last_result = row
                if last_job_id:
                    job = conn.execute("SELECT state FROM video_duplicate_jobs WHERE id=%s", (last_job_id,)).fetchone()
                    if not job or job[0] not in {"queued", "processing"}:
                        if last_result in {"processing", "processing_manual", "queued"}:
                            conn.execute(
                                "UPDATE system_schedules SET last_result='failed', updated_at=%s WHERE id='database-backup'",
                                (instant.timestamp(),),
                            )
                else:
                    if last_result in {"processing", "processing_manual"}:
                        conn.execute(
                            "UPDATE system_schedules SET last_result='failed', updated_at=%s WHERE id='database-backup'",
                            (instant.timestamp(),),
                        )
            restore_row = conn.execute(
                "SELECT r.last_job_id, r.last_result, r.cron_expression, r.legacy_interval_minutes, "
                "r.legacy_daily_at, r.needs_conversion, r.enabled FROM system_schedules r "
                "WHERE r.id='backup-restore-test' FOR UPDATE"
            ).fetchone()
            if restore_row:
                (restore_job_id, restore_result, restore_cron, restore_int,
                 restore_daily, restore_conv, restore_enabled) = restore_row
                lost = False
                if restore_job_id:
                    job = conn.execute(
                        "SELECT state FROM video_duplicate_jobs WHERE id=%s", (restore_job_id,)
                    ).fetchone()
                    lost = (not job or job[0] not in {"queued", "processing"}) and restore_result in {
                        "processing", "processing_manual", "queued"}
                elif restore_result in {"processing", "processing_manual", "queued"}:
                    lost = True
                if lost:
                    upcoming = None
                    if restore_enabled:
                        try:
                            upcoming = (admin_schedules.next_run(
                                "daily" if restore_daily else "interval",
                                restore_int, restore_daily, after=instant)
                                if restore_conv else
                                admin_schedules.next_cron(restore_cron, after=instant))
                        except ValueError:
                            upcoming = None
                    if upcoming is not None:
                        conn.execute(
                            "UPDATE system_schedules SET last_result='failed', next_run_at=%s, "
                            "updated_at=%s WHERE id='backup-restore-test'",
                            (upcoming, instant.timestamp()),
                        )
                    else:
                        conn.execute(
                            "UPDATE system_schedules SET last_result='failed', updated_at=%s "
                            "WHERE id='backup-restore-test'",
                            (instant.timestamp(),),
                        )
            for schedule_id, lock_id in _RUN_LOCKS.items():
                lock_row = conn.execute(
                    "SELECT pg_try_advisory_xact_lock(%s)", (lock_id,)).fetchone()
                if not lock_row or not lock_row[0]:
                    continue
                srow = conn.execute(
                    "SELECT last_result FROM system_schedules WHERE id=%s FOR UPDATE", (schedule_id,),
                ).fetchone()
                if srow and srow[0] in {"processing", "processing_manual"}:
                    conn.execute(
                        "UPDATE system_schedules SET last_result='failed', updated_at=%s WHERE id=%s",
                        (instant.timestamp(), schedule_id),
                    )
    except Exception:
        logger.warning("Could not recover queued or processing database-backup schedule rows",
                       exc_info=True)
    finally:
        conn.close()
