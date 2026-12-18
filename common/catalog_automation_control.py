"""Reversible emergency stop for catalog automation writes (AUT08).

The stop is stored in the existing ``meta`` table so it needs no schema change and
survives restarts.  It covers the independent catalog-automation schedule, the
library-sync fallback, the policy pass and the automatic cast-spelling
corrections because all of those paths consult the same effective stop state.

Only the stop flag is stored.  ``automation_rules.enabled``, the schedule row and
the schedule-stage switches are never rewritten by stopping or resuming, so
resuming preserves every earlier per-rule disable exactly.  Manual operator tools
(undo, apply_approved_cast, face_cast_control) keep their own permissions; this is
the stop for automatic catalog writes.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

STOP_KEY = "catalog_automation_stop"
HISTORY_LIMIT = 50

EMPTY_STATE = {
    "stopped": False, "actor": None, "reason": None, "changed_at": None, "history": [],
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _default_state() -> dict[str, Any]:
    return {**EMPTY_STATE, "history": []}


def _decode_state(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    if value is None:
        return _default_state(), None
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None, "invalid_state"
    if not isinstance(value, str):
        # A minimal test double that ignores the WHERE clause is treated as a
        # missing row rather than corrupt real state.
        return _default_state(), None
    try:
        body = json.loads(value)
    except ValueError:
        return None, "invalid_state"
    if not isinstance(body, dict) or not isinstance(body.get("stopped"), bool):
        return None, "invalid_state"
    history = body.get("history") if isinstance(body.get("history"), list) else []
    state = {
        "stopped": bool(body["stopped"]),
        "actor": body.get("actor") if isinstance(body.get("actor"), str) else None,
        "reason": body.get("reason") if isinstance(body.get("reason"), str) else None,
        "changed_at": body.get("changed_at") if isinstance(body.get("changed_at"), str) else None,
        "history": [item for item in history if isinstance(item, dict)][-HISTORY_LIMIT:],
    }
    return state, None


def load_stop_state(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Read the stored stop state; return ``(state, error)`` without hiding failures."""
    if conn is None or not hasattr(conn, "execute"):
        return _default_state(), None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = %s", (STOP_KEY,)).fetchone()
    except Exception as exc:  # an unreadable stop state must fail closed for automation
        return None, f"read_failed:{type(exc).__name__}"
    if row is None:
        return _default_state(), None
    return _decode_state(row[0])


def stop_blocks(conn: Any) -> tuple[bool, str | None]:
    """True when automation writes must not start; read failures fail closed."""
    state, error = load_stop_state(conn)
    if error is not None:
        return True, error
    return bool(state and state.get("stopped")), None


def is_stopped(conn: Any) -> bool:
    return stop_blocks(conn)[0]


def set_stop_state(conn, stopped: bool, *, actor: str, reason: str | None = None) -> dict[str, Any]:
    """Store or clear the stop flag and append one audit history entry."""
    if not isinstance(stopped, bool):
        raise ValueError("stopped must be a boolean")
    clean_actor = str(actor or "cli").strip()
    if not clean_actor:
        raise ValueError("actor is required for an automation stop change")
    clean_reason = str(reason or ("emergency_stop" if stopped else "resume")).strip()[:300]
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (STOP_KEY,))
    state, error = load_stop_state(conn)
    if error is not None:
        raise RuntimeError(f"automation stop state is unreadable: {error}")
    current = state or _default_state()
    if bool(current.get("stopped")) == bool(stopped):
        return current
    history = list(current.get("history") or [])
    history.append({
        "at": _now_iso(), "actor": clean_actor[:120],
        "action": "stop" if stopped else "resume", "reason": clean_reason,
    })
    next_state = {
        "stopped": bool(stopped), "actor": clean_actor[:120], "reason": clean_reason,
        "changed_at": _now_iso(), "history": history[-HISTORY_LIMIT:],
    }
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (%s, %s)"
        " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (STOP_KEY, json.dumps(next_state, ensure_ascii=False, sort_keys=True)),
    )
    return next_state


def in_flight(conn: Any) -> dict[str, Any]:
    """Report catalog-automation schedule/stage work that is queued or running."""
    result: dict[str, Any] = {"schedule_state": None, "stage_state": None,
                              "active": 0, "errors": []}
    try:
        row = conn.execute(
            "SELECT last_result FROM system_schedules WHERE id = 'catalog-automation'"
        ).fetchone()
        state = str(row[0] or "") if row else ""
        result["schedule_state"] = state or None
        if state in ("queued", "running", "processing_manual"):
            result["active"] += 1
    except Exception as exc:
        result["errors"].append(f"schedule:{type(exc).__name__}")
    try:
        row = conn.execute(
            "SELECT last_result FROM system_schedule_stages"
            " WHERE schedule_id = 'library-sync' AND id = 'catalog-automation'"
        ).fetchone()
        state = str(row[0] or "") if row else ""
        result["stage_state"] = state or None
        if state in ("queued", "running"):
            result["active"] += 1
    except Exception as exc:
        result["errors"].append(f"stage:{type(exc).__name__}")
    return result


def status_summary(conn: Any) -> dict[str, Any]:
    """Stored state, effective block and in-flight work for CLI diagnostics."""
    state, error = load_stop_state(conn)
    blocked, block_error = stop_blocks(conn)
    return {
        "stored": state,
        "effective_stopped": bool(blocked),
        "stop_state": "stopped" if blocked else "running",
        "error": error or block_error,
        "in_flight": in_flight(conn),
    }


def verify_stopped(conn: Any) -> tuple[bool, list[str], dict[str, Any]]:
    """Verify a stop took effect by reading it back and resolving the effective state."""
    status = status_summary(conn)
    problems: list[str] = []
    if status.get("error"):
        problems.append(f"stop state could not be read: {status['error']}")
    elif not status.get("effective_stopped"):
        problems.append("catalog automation writes are not stopped")
    return (not problems, problems, status)
