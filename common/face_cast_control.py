"""One way to read and switch off scheduled face analysis and cast writes.

The Admin panel used to be the only place where face analysis could be stopped.
Retiring that screen therefore needs an independent path an operator can run
without a browser: :mod:`tools.face_cast_control` is the command line, and both
it and the admin route (:mod:`resolver.admin_v2_phash_cast`) call the functions
below, so a stop means exactly the same thing in both places.

There is deliberately no way to *enable* anything here. A tool that can only
switch a feature off cannot bring an earlier switch-on back by accident.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from common.phash_schedule_face import VALID_AUTO_MODES, load_face_cast_settings

logger = logging.getLogger(__name__)

# The stopped state: no scheduled frame extraction, no writes, manual review only.
STOPPED_SCHEDULE_ANALYSIS = False
STOPPED_AUTO_APPLY = False
STOPPED_AUTO_MODE = "off"
# ``video_phash_jobs`` keeps a job in one of these states until a worker finishes
# it; ``video_face_analysis_jobs`` does the same for the face worker.
ACTIVE_JOB_STATES = ("queued", "processing", "leased")


def _as_tuple_row(row: Any) -> tuple | None:
    if row is None:
        return None
    if isinstance(row, (tuple, list)):
        return tuple(row)
    return None


def read_stored_row(conn: Any) -> dict[str, Any] | None:
    """Return the single settings row as stored, without resolving environment gates."""
    if conn is None:
        return None
    row = _as_tuple_row(
        conn.execute(
            "SELECT schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_at, updated_by "
            "FROM face_cast_settings WHERE id = 1"
        ).fetchone()
    )
    if row is None or len(row) < 5:
        return None
    return {
        "schedule_analysis_enabled": bool(row[0]),
        "auto_apply_enabled": bool(row[1]),
        "auto_mode": str(row[2] or "off"),
        "updated_at": str(row[3]) if row[3] else None,
        "updated_by": str(row[4]).strip() if row[4] else None,
    }


def apply_settings(
    conn: Any,
    *,
    schedule_analysis_enabled: bool,
    auto_apply_enabled: bool,
    auto_mode: str,
    actor: str,
    reason: str | None,
) -> dict[str, Any]:
    """Write one settings change and record it in the event history.

    The row is locked for the duration of the transaction so two operators (or an
    operator and the panel) cannot interleave a read and a write, and the before and
    after snapshots go into ``face_cast_setting_events`` so the history keeps every
    change rather than only the latest state.
    """
    mode = str(auto_mode or "off").strip().lower()
    if mode not in VALID_AUTO_MODES:
        raise ValueError(f"unknown auto mode: {auto_mode!r}")
    conn.execute("SELECT id FROM face_cast_settings WHERE id = 1 FOR UPDATE")
    before = load_face_cast_settings(conn)
    conn.execute(
        """
        INSERT INTO face_cast_settings
            (id, schedule_analysis_enabled, auto_apply_enabled, auto_mode, updated_at, updated_by)
        VALUES (1, %s, %s, %s, CURRENT_TIMESTAMP, %s)
        ON CONFLICT (id) DO UPDATE SET
            schedule_analysis_enabled = EXCLUDED.schedule_analysis_enabled,
            auto_apply_enabled = EXCLUDED.auto_apply_enabled,
            auto_mode = EXCLUDED.auto_mode,
            updated_at = CURRENT_TIMESTAMP,
            updated_by = EXCLUDED.updated_by
        """,
        (bool(schedule_analysis_enabled), bool(auto_apply_enabled), mode, actor),
    )
    after = load_face_cast_settings(conn)
    conn.execute(
        "INSERT INTO face_cast_setting_events (actor, before_settings, after_settings, reason) "
        "VALUES (%s, %s::jsonb, %s::jsonb, %s)",
        (
            actor,
            json.dumps({
                "schedule_analysis_enabled": before["schedule_analysis_wanted"],
                "auto_apply_enabled": before["auto_apply_wanted"],
                "auto_mode": before["auto_mode_wanted"],
            }),
            json.dumps({
                "schedule_analysis_enabled": after["schedule_analysis_wanted"],
                "auto_apply_enabled": after["auto_apply_wanted"],
                "auto_mode": after["auto_mode_wanted"],
            }),
            str(reason or "")[:300] or None,
        ),
    )
    return after


def apply_stop(conn: Any, *, actor: str, reason: str | None = "emergency_stop") -> dict[str, Any]:
    """Switch scheduled face analysis and cast writes off, returning the effective settings."""
    return apply_settings(
        conn,
        schedule_analysis_enabled=STOPPED_SCHEDULE_ANALYSIS,
        auto_apply_enabled=STOPPED_AUTO_APPLY,
        auto_mode=STOPPED_AUTO_MODE,
        actor=actor,
        reason=reason,
    )


def verify_stop(settings: dict[str, Any], *, require_database_source: bool = False
                ) -> tuple[bool, list[str]]:
    """Check the *effective* state, not just what was written.

    A written row is not a stopped feature: environment kill switches, a missing
    settings row and an unavailable database all change what the workers actually
    do. Anything short of three explicit "off" values is reported as a failure.
    """
    problems: list[str] = []
    # A missing row is not a failure: nothing is stored, so the environment decides.
    # An unreadable database is, because then nothing is known about the feature.
    if settings.get("db_status") == "unavailable":
        problems.append("the settings table could not be read, so no state can be trusted")
    if settings.get("schedule_analysis_enabled"):
        problems.append("scheduled face analysis is still enabled")
    if settings.get("auto_apply_enabled"):
        problems.append("automatic cast writes are still enabled")
    if settings.get("auto_mode") not in {"off", None}:
        problems.append(f"cast mode is {settings.get('auto_mode')!r}, not 'off'")
    if require_database_source and settings.get("settings_source") != "database":
        problems.append(
            "the database row is not the effective source "
            f"({settings.get('settings_source')}); the operator override was not recorded"
        )
    return (not problems, problems)


def source_note(settings: dict[str, Any]) -> str | None:
    """Explain a state that is off only because the environment says so."""
    if settings.get("db_status") == "unavailable":
        return None
    if settings.get("db_status") == "missing_row" and not (
            settings.get("schedule_analysis_enabled") or settings.get("auto_apply_enabled")
            or settings.get("auto_mode") not in {"off", None}):
        return ("no settings row is stored, so only the environment decides; a stop records one "
                "and makes the value independent of the environment")
    if settings.get("settings_source") == "database":
        return None
    if settings.get("schedule_analysis_enabled") or settings.get("auto_apply_enabled") \
            or settings.get("auto_mode") not in {"off", None}:
        return None
    return ("off because the environment gates are closed; no operator override is recorded, "
            "so enabling the feature later needs a configuration change")


def in_flight_jobs(conn: Any) -> dict[str, Any]:
    """Count work that is already queued or running when the stop is written.

    A job that is already running finishes the step it is on: it re-reads the live
    settings before writing a decision, so a stop issued now prevents new writes but
    does not interrupt the current step. Decisions that were already applied are a
    separate, reversible matter and are not touched here.
    """
    counts: dict[str, int] = {}
    for table in ("video_phash_jobs", "video_face_analysis_jobs"):
        rows = conn.execute(
            f"SELECT state, COUNT(*) FROM {table} WHERE state = ANY(%s) GROUP BY state",
            (list(ACTIVE_JOB_STATES),),
        ).fetchall()
        for state, count in rows or []:
            key = f"{table}:{state}"
            counts[key] = int(count)
    return {"active": counts, "total_active": sum(counts.values())}


def recent_events(conn: Any, limit: int = 5) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT event_id, actor, before_settings, after_settings, reason, created_at "
        "FROM face_cast_setting_events ORDER BY event_id DESC LIMIT %s",
        (int(limit),),
    ).fetchall()
    events = []
    for row in rows or []:
        events.append({
            "event_id": int(row[0]),
            "actor": str(row[1]),
            "before": _json_obj(row[2]),
            "after": _json_obj(row[3]),
            "reason": row[4],
            "created_at": str(row[5]),
        })
    return events


def schedule_rows(conn: Any) -> list[dict[str, Any]]:
    """Scheduler rows that can start face analysis, with their stored state."""
    rows = conn.execute(
        "SELECT id, name, action, enabled, next_run_at, last_run_at, last_result "
        "FROM admin_schedules WHERE action ILIKE %s OR action ILIKE %s ORDER BY id",
        ("%phash%", "%face%"),
    ).fetchall()
    return [
        {
            "id": str(row[0]),
            "name": str(row[1]),
            "action": str(row[2]),
            "enabled": bool(row[3]),
            "next_run_at": str(row[4]) if row[4] else None,
            "last_run_at": str(row[5]) if row[5] else None,
            "last_result": row[6],
        }
        for row in rows or []
    ]


def _json_obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def status(conn: Any) -> dict[str, Any]:
    """Everything an operator needs before deciding to stop, or to prove a stop holds."""
    settings = load_face_cast_settings(conn)
    stopped, problems = verify_stop(settings)
    payload: dict[str, Any] = {
        "settings": settings,
        "stored_row": None,
        "stopped": stopped,
        "problems": problems,
        "notes": [note for note in [source_note(settings)] if note],
        "events": [],
        "schedules": [],
        "jobs": {"active": {}, "total_active": 0},
        "errors": [],
    }
    try:
        payload["stored_row"] = read_stored_row(conn)
    except Exception as exc:  # a broken database must not hide the rest of the report
        logger.warning("Could not read the face-cast settings row", exc_info=True)
        payload["errors"].append(f"settings row unreadable: {exc}")
    try:
        payload["events"] = recent_events(conn)
    except Exception as exc:
        payload["errors"].append(f"event history unreadable: {exc}")
    try:
        payload["schedules"] = schedule_rows(conn)
    except Exception as exc:
        payload["errors"].append(f"schedules unreadable: {exc}")
    try:
        payload["jobs"] = in_flight_jobs(conn)
    except Exception as exc:
        payload["errors"].append(f"job queue unreadable: {exc}")
    return payload


def stop(conn: Any, *, actor: str, reason: str | None = "emergency_stop") -> dict[str, Any]:
    """Write the stop, then look again at what the workers would actually do."""
    if not str(actor or "").strip():
        raise ValueError("a stop needs the operator who issued it")
    settings = apply_stop(conn, actor=str(actor).strip(), reason=reason)
    verified, problems = verify_stop(settings, require_database_source=True)
    payload: dict[str, Any] = {
        "stopped": verified,
        "verified": verified,
        "problems": problems,
        "notes": [],
        "settings": settings,
        "stored_row": read_stored_row(conn),
        "jobs": {"active": {}, "total_active": 0},
        "errors": [],
    }
    try:
        payload["jobs"] = in_flight_jobs(conn)
    except Exception as exc:
        logger.warning("Could not count in-flight jobs", exc_info=True)
        payload["errors"].append(f"job queue unreadable: {exc}")
    return payload
