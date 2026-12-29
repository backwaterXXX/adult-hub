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


#: Where the *scheduled* pass keeps its rule scope. The scope used to be a call
#: argument only, so the slot returned to the general policy on the next restart and
#: nobody had decided that; a stored row is read back on every cycle, like the stop
#: flag, and a row that cannot be honoured stops the pass instead of widening it.
SCHEDULER_SCOPE_KEY = "catalog_automation_scheduler_scope"
SCOPE_HISTORY_LIMIT = 20


def _default_scope() -> dict[str, Any]:
    return {"declared": False, "rule_ids": [], "actor": None, "changed_at": None,
            "history": []}


def _known_rule_ids() -> set[str]:
    """Rules the engine implements, read lazily so this module imports on its own."""
    from common import automation

    return {str(entry.rule_id) for entry in automation.RULES}


def _clean_rule_ids(value: Any) -> tuple[list[str] | None, str | None]:
    """Validate a scope: an unusable one answers with the reason, never with a guess.

    An empty scope is refused rather than read as "all rules", because the caller of
    this module asked for a subset and the general policy is the wider answer.
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        # A scalar is not a scope: splitting a rule id into characters would turn a
        # misconfiguration into a list of ids nobody wrote.
        return None, "invalid_rule_ids"
    rule_ids = sorted({str(rule_id).strip() for rule_id in value if str(rule_id or "").strip()})
    if not rule_ids:
        return None, "empty_scope"
    unknown = [rule_id for rule_id in rule_ids if rule_id not in _known_rule_ids()]
    if unknown:
        return None, "unknown_rule:" + ",".join(unknown)
    return rule_ids, None


def _decode_scope(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    if value is None:
        return _default_scope(), None
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None, "invalid_scope"
    if not isinstance(value, str):
        # A minimal test double that ignores the WHERE clause is an absent row here too.
        return _default_scope(), None
    try:
        body = json.loads(value)
    except ValueError:
        return None, "invalid_scope"
    if not isinstance(body, dict) or not isinstance(body.get("declared"), bool):
        return None, "invalid_scope"
    state = {
        "declared": bool(body["declared"]),
        "rule_ids": [],
        "actor": body.get("actor") if isinstance(body.get("actor"), str) else None,
        "changed_at": (body.get("changed_at") if isinstance(body.get("changed_at"), str)
                       else None),
        "history": [item for item in (body.get("history") or [])
                    if isinstance(item, dict)][-SCOPE_HISTORY_LIMIT:],
    }
    if not state["declared"]:
        return state, None
    rule_ids, error = _clean_rule_ids(body.get("rule_ids"))
    if error is not None:
        return None, error
    state["rule_ids"] = rule_ids
    return state, None


def load_scheduler_scope(conn: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Read the stored scope; return ``(state, error)`` without hiding failures."""
    if conn is None or not hasattr(conn, "execute"):
        return _default_scope(), None
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = %s",
                           (SCHEDULER_SCOPE_KEY,)).fetchone()
    except Exception as exc:  # an unreadable scope must not widen the pass
        return None, f"read_failed:{type(exc).__name__}"
    if row is None:
        return _default_scope(), None
    return _decode_scope(row[0])


def resolve_scheduler_scope(conn: Any, *,
                            explicit_rule_ids: Any = None) -> dict[str, Any]:
    """What the next scheduled pass may run: the caller's scope, else the stored scope.

    ``{"rule_ids": ..., "declared": ..., "source": ..., "error": ...}``. An error means
    the caller must run nothing at all: the stored scope was narrower than the general
    policy by request, so answering a broken scope with the general policy would be the
    one failure mode this row exists to prevent. No row and no argument is the released
    shape - the full pass - so the default stays exactly where it was.
    """
    requested = [str(rule_id).strip() for rule_id in (explicit_rule_ids or ())
                 if str(rule_id or "").strip()]
    if requested:
        rule_ids, error = _clean_rule_ids(requested)
        return {"rule_ids": rule_ids if error is None else None, "declared": True,
                "source": "argument", "error": error}
    state, error = load_scheduler_scope(conn)
    if error is not None:
        return {"rule_ids": None, "declared": True, "source": "stored", "error": error}
    if state is None:
        return {"rule_ids": None, "declared": True, "source": "stored",
                "error": "invalid_scope"}
    if not state["declared"]:
        return {"rule_ids": None, "declared": False, "source": "stored", "error": None}
    return {"rule_ids": list(state["rule_ids"]), "declared": True, "source": "stored",
            "error": None}


def _write_scope(conn, state: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (%s, %s)"
        " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (SCHEDULER_SCOPE_KEY, json.dumps(state, ensure_ascii=False, sort_keys=True)))


def _scope_transition(conn, *, declared: bool, rule_ids: list[str], actor: str,
                      action: str) -> dict[str, Any]:
    """Append one audited history entry and store the scope, refusing an unusable one."""
    clean_actor = str(actor or "cli").strip()
    if not clean_actor:
        raise ValueError("actor is required for a scheduler scope change")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (SCHEDULER_SCOPE_KEY,))
    state, error = load_scheduler_scope(conn)
    if error is not None:
        raise RuntimeError(f"scheduler scope is unreadable: {error}")
    current = state or _default_scope()
    if bool(current.get("declared")) == bool(declared) and list(current.get("rule_ids") or []) == list(rule_ids):
        return current
    history = list(current.get("history") or [])
    history.append({"at": _now_iso(), "actor": clean_actor[:120], "action": action,
                    "rule_ids": list(rule_ids)})
    next_state = {"declared": bool(declared), "rule_ids": list(rule_ids),
                  "actor": clean_actor[:120], "changed_at": _now_iso(),
                  "history": history[-SCOPE_HISTORY_LIMIT:]}
    _write_scope(conn, next_state)
    return next_state


def set_scheduler_scope(conn, rule_ids: Any, *, actor: str) -> dict[str, Any]:
    """Bind the scheduled pass to these rules until an operator says otherwise."""
    clean_ids, error = _clean_rule_ids(rule_ids)
    if error is not None:
        raise ValueError(f"scheduler scope is unusable: {error}")
    return _scope_transition(conn, declared=True, rule_ids=clean_ids or [], actor=actor,
                             action="declare")


def clear_scheduler_scope(conn, *, actor: str) -> dict[str, Any]:
    """Say out loud that the scheduled pass is the full pass again.

    The row stays as a tombstone: an absent row and a deliberate clear are different
    facts, and the history has to survive the one that changes the pass.
    """
    return _scope_transition(conn, declared=False, rule_ids=[], actor=actor, action="clear")


def scope_summary(conn: Any) -> dict[str, Any]:
    """Stored scope, the effective scope of the next pass, and why it was refused."""
    state, error = load_scheduler_scope(conn)
    resolved = resolve_scheduler_scope(conn)
    return {
        "stored": state,
        "declared": bool(state and state.get("declared")),
        "rule_ids": list((state or {}).get("rule_ids") or []),
        "next_pass_rule_ids": list(resolved.get("rule_ids") or []),
        "next_pass_is_scoped": bool(resolved.get("rule_ids")),
        "source": resolved.get("source"),
        "error": error or resolved.get("error"),
    }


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
    """Stored state, effective block, scheduler scope and in-flight work for the CLI."""
    state, error = load_stop_state(conn)
    blocked, block_error = stop_blocks(conn)
    scope = scope_summary(conn)
    return {
        "stored": state,
        "effective_stopped": bool(blocked),
        "stop_state": "stopped" if blocked else "running",
        "error": error or block_error,
        "scheduler_scope": scope,
        "scope_error": scope.get("error"),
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
