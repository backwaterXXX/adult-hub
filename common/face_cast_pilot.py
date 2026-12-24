"""Reversible auto-cast pilot: config, hard quota, and identity-free counters (A58).

The pilot is the guarded way to let ``face_cast_auto`` write. Everything a run
needs to stay reversible and bounded lives here:

* ``apply_pilot_settings`` is the only writer of the three pilot columns; it
  locks the settings row, validates, and records the change in
  ``face_cast_settings_events``-style history like every other settings edit.
* ``consume_apply_quota`` reserves one successful write with a single
  conditional UPDATE. Parallel workers race on the settings row and the second
  one simply sees no row returned; a retry of an already-applied job never
  reaches this function because the audit replay guard short-circuits first.
* ``sync_audit_verdict`` / ``sync_shadow_verdict`` maintain
  ``face_cast_rejection_counters`` - a table that maps a gate reason code to a
  count and can hold no name, id or cast by construction. The counters track
  the *latest* verdict per decision key (upsert, not append), so retried jobs
  re-state their verdict instead of double-counting. They are only touched
  while ``pilot_enabled`` is true: a database that never runs the pilot writes
  nothing new.

Nothing here enables a write: ``auto_mode``, ``auto_apply_enabled`` and the
independent environment kill switch keep meaning what they meant before, and a
fresh database has ``pilot_enabled`` false.
"""

from __future__ import annotations

import json
import re
from typing import Any

from common.video_face_decisions import gate_reason_code

MAX_PILOT_APPLIES = 10_000
_REASON_CODE = re.compile(r"^[a-z0-9_]{1,64}$")

DEFAULT_PILOT_STATE: dict[str, Any] = {
    "pilot_enabled": False,
    "pilot_max_applies": None,
    "pilot_applied_count": 0,
    "pilot_applies_remaining": None,
}


def _pilot_columns_present(conn: Any) -> bool:
    """Catalog probe for the 0056 pilot columns; never raises on an old schema.

    In PostgreSQL a failing SELECT aborts the whole transaction, so "an
    unmigrated database behaves like pilot-off" cannot be implemented with
    try/except on the data read - the read must not fail in the first place.
    """
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'face_cast_settings' "
        "AND column_name IN ('pilot_enabled', 'pilot_max_applies', 'pilot_applied_count')",
    ).fetchall()
    return len(rows) == 3


def read_pilot_state(conn: Any) -> dict[str, Any]:
    """Pilot columns as stored, or defaults when the schema predates 0056.

    Read without a lock: the quota itself is enforced by the conditional UPDATE
    in :func:`consume_apply_quota`, never by this snapshot. The schema check is
    a catalog probe, so an unmigrated database returns defaults without ever
    leaving the caller's transaction aborted; a genuine connection failure
    propagates instead of masquerading as pilot-off.
    """
    if conn is None or not hasattr(conn, "execute"):
        return dict(DEFAULT_PILOT_STATE)
    if not _pilot_columns_present(conn):
        return dict(DEFAULT_PILOT_STATE)
    row = conn.execute(
        "SELECT pilot_enabled, pilot_max_applies, pilot_applied_count "
        "FROM face_cast_settings WHERE id = 1"
    ).fetchone()
    if row is None:
        return dict(DEFAULT_PILOT_STATE)
    state = {
        "pilot_enabled": bool(row[0]),
        "pilot_max_applies": None if row[1] is None else int(row[1]),
        "pilot_applied_count": int(row[2] or 0),
    }
    state["pilot_applies_remaining"] = (
        None if state["pilot_max_applies"] is None
        else max(0, state["pilot_max_applies"] - state["pilot_applied_count"])
    )
    return state


def apply_pilot_settings(
    conn: Any,
    *,
    pilot_enabled: bool,
    pilot_max_applies: int | None,
    reset_applied_count: bool = False,
    actor: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Store the pilot configuration with an operator-attributed history row.

    Enabling the pilot requires an explicit ``pilot_max_applies``: the point of
    the pilot is that successful appends are hard-capped, and "enabled with no
    cap" would silently reproduce the uncapped behaviour the gate audit flagged.
    """
    enabled = bool(pilot_enabled)
    if pilot_max_applies is None:
        max_applies = None
    else:
        if isinstance(pilot_max_applies, bool):
            raise ValueError("pilot_max_applies must be an integer or null")
        max_applies = int(pilot_max_applies)
        if max_applies < 0 or max_applies > MAX_PILOT_APPLIES:
            raise ValueError(f"pilot_max_applies must be between 0 and {MAX_PILOT_APPLIES}")
    if enabled and max_applies is None:
        raise ValueError("enabling the pilot requires an explicit pilot_max_applies cap")
    if not str(actor or "").strip():
        raise ValueError("a pilot change needs the operator who issued it")

    # The single settings row is created lazily (like the rest of the writers);
    # a pilot change must never rewrite the unrelated gate settings it shares.
    conn.execute("INSERT INTO face_cast_settings (id) VALUES (1)"
                 " ON CONFLICT (id) DO NOTHING")
    row = conn.execute("SELECT id FROM face_cast_settings WHERE id = 1 FOR UPDATE").fetchone()
    if row is None:
        raise RuntimeError("the face_cast_settings row (id=1) is missing")
    before = read_pilot_state(conn)
    conn.execute(
        "UPDATE face_cast_settings SET pilot_enabled = %s, pilot_max_applies = %s,"
        " pilot_applied_count = CASE WHEN %s THEN 0 ELSE pilot_applied_count END"
        " WHERE id = 1",
        (enabled, max_applies, bool(reset_applied_count)),
    )
    conn.execute(
        "INSERT INTO face_cast_setting_events (actor, before_settings, after_settings, reason) "
        "VALUES (%s, %s::jsonb, %s::jsonb, %s)",
        (
            str(actor).strip(),
            json.dumps(before, ensure_ascii=False),
            json.dumps(read_pilot_state(conn), ensure_ascii=False),
            str(reason or "")[:300] or None,
        ),
    )
    return read_pilot_state(conn)


def consume_apply_quota(conn: Any) -> tuple[bool, dict[str, Any]]:
    """Reserve one successful auto-apply, or refuse it under the cap.

    One conditional UPDATE does the counting, but the hard cap under
    concurrency is a transaction contract, not a property of this statement:
    the caller must run it inside the same transaction as the cast write and
    must hold the ``FOR UPDATE`` (settings edit) or ``FOR SHARE`` (auto-apply
    path) lock on the settings row, so a concurrent ``apply_pilot_settings``
    cannot re-read the cap mid-flight. A rollback of that transaction returns
    the quota; a revert of an applied cast deliberately does not.
    """
    if conn is None or not hasattr(conn, "execute") or not _pilot_columns_present(conn):
        # Pilot off (or a schema that predates 0056): today's behaviour, no cap.
        return True, {"pilot_enabled": False}
    row = conn.execute(
        "SELECT pilot_enabled, pilot_max_applies FROM face_cast_settings WHERE id = 1"
    ).fetchone()
    if row is None or not bool(row[0]):
        # Pilot off: deliberate - disabling the pilot removes the CAP, it is not
        # a kill switch. Writes stop via auto_mode='off' / auto_apply_enabled.
        return True, {"pilot_enabled": False}
    updated = conn.execute(
        "UPDATE face_cast_settings SET pilot_applied_count = pilot_applied_count + 1"
        " WHERE id = 1 AND pilot_enabled = TRUE"
        "   AND pilot_applied_count < pilot_max_applies"
        " RETURNING pilot_applied_count, pilot_max_applies"
    ).fetchone()
    if updated is None:
        state = read_pilot_state(conn)
        return False, state
    return True, {
        "pilot_enabled": True,
        "pilot_applied_count": int(updated[0]),
        "pilot_max_applies": None if updated[1] is None else int(updated[1]),
    }


def pilot_enabled_now(conn: Any) -> bool:
    return bool(read_pilot_state(conn)["pilot_enabled"])


def _bump_counter(conn: Any, reason: str, delta: int) -> None:
    code = gate_reason_code(reason)
    if not _REASON_CODE.fullmatch(code) or delta == 0:
        return
    # GREATEST clamps both branches: a decrement against a never-seen code must
    # not violate the non-negative CHECK on insert, and underflow must not break
    # an existing row on update. The delta is passed explicitly because the
    # insert branch can only ever offer a clamped value.
    conn.execute(
        "INSERT INTO face_cast_rejection_counters (reason, count, updated_at)"
        " VALUES (%s, GREATEST(%s, 0), CURRENT_TIMESTAMP)"
        " ON CONFLICT (reason) DO UPDATE SET"
        "   count = GREATEST(face_cast_rejection_counters.count + %s, 0),"
        "   updated_at = CURRENT_TIMESTAMP",
        (code, int(delta), int(delta)),
    )


def _counted(outcome: Any, reason: Any) -> str | None:
    """The reason code this verdict contributes to the rejection counters."""
    if str(outcome or "") != "blocked":
        return None
    return gate_reason_code(reason)


def sync_audit_verdict(
    conn: Any,
    *,
    job_id: str,
    performer_id: str,
    mode: str,
    outcome: str,
    reason: str,
) -> None:
    """Re-state one audit verdict in the counters (blocked only, no identity).

    Called by ``_record_audit`` immediately before the upsert, inside the same
    transaction and the per-video advisory lock, so "what the row says now" is
    stable. No-op unless the pilot is enabled.
    """
    if not pilot_enabled_now(conn):
        return
    old = conn.execute(
        "SELECT outcome, reason FROM face_cast_decisions_audit"
        " WHERE job_id = %s AND performer_id = %s AND mode = %s",
        (str(job_id), str(performer_id), str(mode)),
    ).fetchone()
    old_code = _counted(old[0], old[1]) if old is not None else None
    new_code = _counted(outcome, reason)
    if old_code and new_code and old_code == new_code:
        return
    if old_code:
        _bump_counter(conn, old_code, -1)
    if new_code:
        _bump_counter(conn, new_code, +1)


def sync_shadow_verdict(
    conn: Any,
    *,
    job_id: str,
    verdict: str,
    reason: Any,
) -> None:
    """Re-state one SHADOW verdict on the anonymous decision row in the counters.

    Reads the stored gate before ``record_auto_gate`` replaces it. The gate
    column stores verdicts as ``blocked``/``would_apply``/``already_in_cast``.
    """
    if not pilot_enabled_now(conn):
        return
    old = conn.execute(
        "SELECT auto_gate, auto_gate_reason FROM video_face_decisions WHERE job_id = %s",
        (str(job_id),),
    ).fetchone()
    if old is None:
        # No decision row means record_auto_gate will store nothing either;
        # counting a verdict that is not persisted anywhere would drift on retry.
        return
    old_code = _counted(old[0], old[1]) if old is not None else None
    new_code = _counted(verdict, reason)
    if old_code and new_code and old_code == new_code:
        return
    if old_code:
        _bump_counter(conn, old_code, -1)
    if new_code:
        _bump_counter(conn, new_code, +1)


def read_rejection_counters(conn: Any) -> dict[str, int]:
    if conn is None or not hasattr(conn, "execute"):
        return {}
    present = conn.execute(
        "SELECT to_regclass('face_cast_rejection_counters')"
    ).fetchone()[0]
    if present is None:  # schema predates 0056: no counters, never a failed read
        return {}
    rows = conn.execute(
        "SELECT reason, count FROM face_cast_rejection_counters"
        " WHERE count > 0 ORDER BY count DESC, reason ASC"
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows or []}


_AUDIT_TALLY = """
    SELECT
        count(*) FILTER (WHERE outcome = 'applied'),
        count(*) FILTER (WHERE outcome = 'reverted'),
        count(*) FILTER (WHERE outcome = 'revert_conflict' OR revert_note LIKE 'revert_conflict%'),
        count(*) FILTER (WHERE outcome = 'blocked'),
        count(*) FILTER (WHERE outcome = 'failed'),
        count(*) FILTER (WHERE outcome = 'already_in_cast'),
        count(*) FILTER (WHERE outcome = 'applied' AND reverted_at IS NULL)
    FROM face_cast_decisions_audit
"""


def pilot_assessment(conn: Any) -> dict[str, Any]:
    """Automatic pilot verdict: state, quota, counters and undo health.

    Everything here is an aggregate or a reason code - no names, no cast values -
    so the same structure answers "how is the pilot doing" for the operator CLI,
    the admin API and CI without cataloging films by hand.
    """
    state = read_pilot_state(conn)
    counters = read_rejection_counters(conn)
    row = conn.execute(_AUDIT_TALLY).fetchone()
    applied, reverted, revert_conflicts, blocked, failed, already_in_cast, outstanding = (
        int(v or 0) for v in row)
    findings: list[str] = []
    if not state["pilot_enabled"]:
        findings.append("pilot_off")
        wanted = conn.execute(
            "SELECT auto_mode, auto_apply_enabled FROM face_cast_settings WHERE id = 1"
        ).fetchone()
        if wanted is not None and str(wanted[0]) == "auto" and bool(wanted[1]):
            # Disabling the pilot removes the hard cap but leaves writes flowing;
            # surface that so "pilot off" is never mistaken for a kill switch.
            findings.append("auto_still_wanted")
    else:
        if state["pilot_applies_remaining"] == 0:
            findings.append("cap_reached")
        if failed:
            findings.append(f"audit_failures:{failed}")
        if revert_conflicts:
            findings.append(f"revert_conflicts:{revert_conflicts}")
        if not applied and blocked:
            findings.append("no_successful_appends_yet")
    top_blocker = next(iter(counters), None) if counters else None
    return {
        "pilot": state,
        "rejection_counters": counters,
        "top_blocker": top_blocker,
        "audit": {
            "applied": applied,
            "reverted": reverted,
            "revert_conflicts": revert_conflicts,
            "blocked": blocked,
            "failed": failed,
            "already_in_cast": already_in_cast,
            "outstanding_revertible": outstanding,
        },
        "verdict": ("pilot_off" if not state["pilot_enabled"]
                    else "attention" if findings else "ok"),
        "findings": findings,
    }
