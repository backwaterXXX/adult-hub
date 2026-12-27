"""One way to read and switch off scheduled face analysis and cast writes.

The Admin panel used to be the only place where face analysis could be stopped.
Retiring that screen therefore needs an independent path an operator can run
without a browser: :mod:`tools.face_cast_control` is the command line, and both
it and the admin route (:mod:`resolver.admin_v2_phash_cast`) call the functions
below, so a stop means exactly the same thing in both places.

There is deliberately no way to *enable* anything here. A tool that can only
switch a feature off cannot bring an earlier switch-on back by accident.

Two closes are offered because they answer two different questions:

``stop`` (command line ``--off``) is the emergency switch. It is unconditional on
purpose: whoever reaches for it has already decided the feature must stop, and a
stop that hesitates over who wrote the row last is a stop that does not happen.

``supervised_close`` is the close an unattended supervisor is allowed to reach for
when it finishes or abandons its own wave. It writes only for an actor the owner
authorised, only after the supervisor states what the row holds right now, and the
statement is checked against the row inside the same locked transaction — so a
decision taken by a person after the supervisor's capture is never overwritten, and
a close that found such a decision says so instead of pretending the feature is off.
"""

from __future__ import annotations

import json
import logging
import os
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

#: Configuration, not a switch: the owner lists the actors that may close the row
#: from a command line (the panel has a session, the CLI has none). Unset authorises
#: nobody, so a supervised close is refused rather than granted to whoever asks.
SUPERVISOR_ALLOWLIST_ENV = "FACE_CAST_SUPERVISOR_ACTORS"

#: Why a supervised close changed nothing. Reported verbatim; never guessed away.
REFUSAL_UNAUTHORISED = "unauthorised_actor"
REFUSAL_ROW_CHANGED = "newer_operator_decision"
REFUSAL_RUN_OPEN = "own_wave_still_open"

#: A run prefix is a name, not a filter: anything that could name two waves at once
#: is refused before the database is asked, exactly as ``--revert-batch`` refuses it.
_RUN_PREFIX_MAX = 200
_RUN_PREFIX_WILDCARDS = "*%?"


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


class OperatorDecisionChanged(Exception):
    """The stored row does not hold the values the caller described.

    Raised inside the transaction that was about to write, after the row lock was
    taken, so the comparison and the write cannot interleave with another operator's
    change: either the row still says what the caller saw, or nothing is written.
    """

    def __init__(self, problems: list[str], actual: dict[str, Any]) -> None:
        super().__init__("; ".join(problems) or "the settings row is not what was expected")
        self.problems = list(problems)
        self.actual = dict(actual)


def _clean_actor(value: Any) -> str | None:
    name = str(value or "").strip()
    return name or None


def _normalize_mode(value: Any) -> str:
    return str(value or "off").strip().lower() or "off"


def _row_values(row: dict[str, Any] | None) -> tuple[bool, bool, str] | None:
    if row is None:
        return None
    return (bool(row["schedule_analysis_enabled"]), bool(row["auto_apply_enabled"]),
            _normalize_mode(row["auto_mode"]))


def expectation_problems(
    expect: dict[str, Any], stored: dict[str, Any] | None
) -> list[str]:
    """Compare what the caller believes the row holds with what the row actually holds.

    Only the keys the caller named are checked; an empty ``updated_by`` is a statement
    that nobody has overridden the row yet, and is matched against a missing row too.
    """
    problems: list[str] = []
    row = stored or {}
    if "updated_by" in expect:
        wanted = _clean_actor(expect["updated_by"])
        holder = _clean_actor(row.get("updated_by"))
        if wanted != holder:
            problems.append(
                f"the settings row was last written by {holder or 'nobody'}, "
                f"not by {wanted or 'nobody'} as expected")
    if "auto_mode" in expect:
        wanted = _normalize_mode(expect["auto_mode"])
        holder = _normalize_mode(row.get("auto_mode") or "off")
        if wanted != holder:
            problems.append(f"the stored cast mode is {holder!r}, not {wanted!r} as expected")
    if "auto_apply_enabled" in expect:
        wanted = bool(expect["auto_apply_enabled"])
        holder = bool(row.get("auto_apply_enabled"))
        if wanted != holder:
            problems.append(
                f"automatic cast writes are stored {'on' if holder else 'off'}, "
                f"not {'on' if wanted else 'off'} as expected")
    return problems


def _apply_settings(
    conn: Any,
    *,
    schedule_analysis_enabled: bool,
    auto_apply_enabled: bool,
    auto_mode: str,
    actor: str,
    reason: str | None,
    expect: dict[str, Any] | None = None,
    skip_when_stopped: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Lock, compare, write and record in one transaction; ``(effective, was_written)``.

    The row is locked for the duration of the transaction so two operators (or an
    operator and the panel) cannot interleave a read and a write. When ``expect`` names
    values, they are checked against the row *after* the lock is held, which is what
    makes "do not overwrite a decision I never saw" atomic rather than a hopeful
    read-then-write. When ``skip_when_stopped`` already finds the wanted state in force,
    the write is left out: a second close would add history that records no decision and
    would claim the row for the wrong operator.
    """
    mode = _normalize_mode(auto_mode)
    if mode not in VALID_AUTO_MODES:
        raise ValueError(f"unknown auto mode: {auto_mode!r}")
    conn.execute("SELECT id FROM face_cast_settings WHERE id = 1 FOR UPDATE")
    wanted = (bool(schedule_analysis_enabled), bool(auto_apply_enabled), mode)
    stored = read_stored_row(conn)
    if expect is not None:
        problems = expectation_problems(expect, stored)
        if problems:
            raise OperatorDecisionChanged(problems, stored or {})
    if skip_when_stopped and _row_values(stored) == wanted:
        current = load_face_cast_settings(conn)
        # Skip only when the row is in force: a row that says off while the environment
        # still arms the writer has to be written down, not merely admired.
        if verify_stop(current, require_database_source=True)[0]:
            return current, False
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
    return after, True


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
    after, _written = _apply_settings(
        conn, schedule_analysis_enabled=schedule_analysis_enabled,
        auto_apply_enabled=auto_apply_enabled, auto_mode=auto_mode, actor=actor, reason=reason)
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


def run_prefix_problem(value: str | None) -> str | None:
    """Why this run prefix must not reach the database as a filter."""
    prefix = str(value or "").strip()
    if not prefix:
        return ("a supervised close that checks open work needs the run id prefix of its own "
                "wave; an empty one would name every wave.")
    if len(prefix) > _RUN_PREFIX_MAX:
        return f"a run id prefix is at most {_RUN_PREFIX_MAX} characters."
    if any(char in prefix for char in _RUN_PREFIX_WILDCARDS):
        return ("a run id prefix is a name, not a pattern; a wildcard would count somebody "
                "else's wave as your own.")
    return None


def open_run_jobs(conn: Any, run_id_prefix: str) -> dict[str, Any]:
    """Open rows this supervisor's own wave left in the queues, by table and state.

    ``in_flight_jobs`` counts everything, including work nobody here controls; a close
    needs the narrower question "is my own wave still running", because that is the one
    a supervisor can still act on (cancel it) before it disarms the writer.
    """
    escaped = (str(run_id_prefix or "").strip()
               .replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
    counts: dict[str, int] = {}
    for table in ("video_phash_jobs", "video_face_analysis_jobs"):
        rows = conn.execute(
            f"SELECT state, COUNT(*) FROM {table} "
            "WHERE run_id LIKE %s ESCAPE '\\' AND state = ANY(%s) GROUP BY state",
            (f"{escaped}%", list(ACTIVE_JOB_STATES)),
        ).fetchall()
        for state, count in rows or []:
            counts[f"{table}:{state}"] = int(count)
    return {"run_prefix": str(run_id_prefix or "").strip(), "open": sum(counts.values()),
            "by_state": counts}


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
        "row_read": True,
        "jobs": {"active": {}, "total_active": 0},
        "errors": [],
    }
    try:
        payload["jobs"] = in_flight_jobs(conn)
    except Exception as exc:
        logger.warning("Could not count in-flight jobs", exc_info=True)
        payload["errors"].append(f"job queue unreadable: {exc}")
    return payload


def supervisor_actors(environ: dict[str, str] | None = None) -> list[str]:
    """The actors the owner authorised to close the row without a browser session.

    Read from configuration, never raised by this module: a tool that can switch a
    feature off must not be able to enrol the operator allowed to do it. An unset or
    blank value authorises nobody, so the close is refused instead of granted.
    """
    source = os.environ if environ is None else environ
    raw = str(source.get(SUPERVISOR_ALLOWLIST_ENV, "") or "")
    return sorted({name.strip() for name in raw.split(",") if name.strip()})


def _close_payload(actor: str, reason: str, expect: dict[str, Any],
                   run_id_prefix: str | None) -> dict[str, Any]:
    return {
        "mode": "supervised_close",
        "actor": actor,
        "reason": reason,
        "expectations": dict(expect),
        "run_prefix": run_id_prefix,
        "outcome": "refused",
        "refusals": [],
        "changed": False,
        "stopped": False,
        "verified": False,
        "writer_armed": True,
        "problems": [],
        "notes": [],
        "settings": {},
        "stored_row": None,
        "row_read": False,
        "run_jobs": None,
        "jobs": {"active": {}, "total_active": 0},
        "events": [],
        "errors": [],
    }


def _refused(payload: dict[str, Any], code: str, problems: list[str]) -> dict[str, Any]:
    payload["outcome"] = "refused"
    payload["refusals"] = [code]
    payload["problems"] = list(problems)
    return payload


def supervised_close(
    conn: Any,
    *,
    actor: str,
    reason: str,
    expect: dict[str, Any],
    run_id_prefix: str | None = None,
    allow_active_jobs: bool = False,
    authorized_actors: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Close the cast mode and the write consent as a supervisor, or change nothing.

    Every protection is checked in the order that keeps the row honest: who is allowed
    to write at all, whether the supervisor's own wave is still open, and whether the
    row still holds the values the supervisor last saw. The last one is compared inside
    the locked transaction that writes, so a person who changed the row in the meantime
    is never silently overwritten and a close never reports success it did not achieve.

    Unlike :func:`stop` this refuses rather than forces. When it refuses, the writer
    stays exactly as it was and the payload says so — including that it is still armed,
    which is the state a supervisor must not be allowed to walk away from believing
    closed.
    """
    who, why, stated, prefix = _close_arguments(actor, reason, expect, run_id_prefix)
    payload = _close_payload(who, why, stated, prefix)
    allowed = supervisor_actors() if authorized_actors is None else list(authorized_actors)
    if who not in allowed:
        return _refused(payload, REFUSAL_UNAUTHORISED, [
            f"{who!r} is not authorised to close the settings from the command line; "
            f"authorised: {', '.join(allowed) if allowed else 'nobody is (the list is empty)'}",
            "an emergency stop does not need the list: tools/face_cast_control.py --off",
        ])

    blocked = _own_wave_refusal(conn, payload, prefix, allow_active_jobs)
    if blocked is not None:
        return blocked
    own_open = int((payload["run_jobs"] or {}).get("open", 0))

    # The override of an unfinished wave is a decision, so it is the reason's own words
    # in the history and not something a later reader has to infer from a timestamp.
    recorded = (f"{why}; open rows of run {prefix} accepted by {who}"
                if own_open and allow_active_jobs else why)
    try:
        settings, written = _apply_settings(
            conn,
            schedule_analysis_enabled=STOPPED_SCHEDULE_ANALYSIS,
            auto_apply_enabled=STOPPED_AUTO_APPLY,
            auto_mode=STOPPED_AUTO_MODE,
            actor=who,
            reason=recorded,
            expect=stated,
            skip_when_stopped=True,
        )
    except OperatorDecisionChanged as exc:
        payload["stored_row"] = exc.actual
        payload["row_read"] = True
        return _refused(payload, REFUSAL_ROW_CHANGED, list(exc.problems) + [
            "nothing was written, so the newer decision stands and the writer is still armed",
            f"the row is held by {(exc.actual or {}).get('updated_by') or 'nobody'}; "
            "a person has to close it, or --off overrides it as an emergency stop"])

    return _closed_report(conn, payload, settings, written)


def _close_arguments(actor: str, reason: str, expect: dict[str, Any] | None,
                     run_id_prefix: str | None) -> tuple[str, str, dict[str, Any], str | None]:
    """Who closes, why, and what they say the row holds; refused before anything is read.

    The stated expectation is not a formality: a close that names nothing would be a
    blind write, and a blind write is what :func:`stop` exists for.
    """
    who = _clean_actor(actor)
    if not who:
        raise ValueError("a supervised close needs the operator who issued it")
    why = str(reason or "").strip()
    if not why:
        raise ValueError("a supervised close needs a reason, so the history records why")
    stated = dict(expect or {})
    if not stated:
        raise ValueError(
            "a supervised close needs to state what the row holds now, so it cannot "
            "overwrite a decision it never saw")
    prefix = str(run_id_prefix or "").strip() or None
    if prefix is not None:
        problem = run_prefix_problem(prefix)
        if problem:
            raise ValueError(problem)
    return who, why, stated, prefix


def _own_wave_refusal(conn: Any, payload: dict[str, Any], prefix: str | None,
                      allow_active_jobs: bool) -> dict[str, Any] | None:
    """Refuse while the supervisor's own wave is still open, otherwise ``None``.

    Only the named run can refuse: somebody else's queued work must not be able to
    disarm nothing forever. An unreadable queue is a refusal as well, because "no open
    rows" cannot be claimed without having counted them.
    """
    if prefix is None:
        return None
    try:
        payload["run_jobs"] = open_run_jobs(conn, prefix)
    except Exception as exc:
        payload["errors"].append(f"open rows unreadable: {exc}")
        return _refused(payload, REFUSAL_RUN_OPEN, [
            "the supervisor's own open rows could not be counted, so the close cannot "
            "claim that no wave of its own is still writing"])
    own_open = int(payload["run_jobs"].get("open", 0))
    if own_open and not allow_active_jobs:
        return _refused(payload, REFUSAL_RUN_OPEN, [
            f"{own_open} row(s) of run {prefix!r} are still open, so the wave is not "
            "finished; cancel them first, or pass --allow-active-jobs to close anyway",
            "nothing was changed and the writer is still armed"])
    return None


def _closed_report(conn: Any, payload: dict[str, Any], settings: dict[str, Any],
                   written: bool) -> dict[str, Any]:
    """Report the close as the effective state, never as the intent to have written."""
    verified, problems = verify_stop(settings, require_database_source=True)
    payload.update({
        # A write that is not in force is its own outcome: reporting it as a close is
        # exactly how a writer survives an incident that everyone believes is over.
        "outcome": (("stopped" if written else "already_stopped")
                    if verified else "written_not_in_force"),
        "refusals": [],
        "changed": bool(written),
        "stopped": verified,
        "verified": verified,
        "writer_armed": bool(settings.get("auto_apply_enabled")),
        "problems": problems,
        "settings": settings,
        "stored_row": read_stored_row(conn),
        "row_read": True,
        "notes": [note for note in [source_note(settings)] if note],
    })
    try:
        payload["jobs"] = in_flight_jobs(conn)
    except Exception as exc:  # the close already decided; the report is not worth losing it
        logger.warning("Could not count in-flight jobs after a supervised close", exc_info=True)
        payload["errors"].append(f"job queue unreadable: {exc}")
    try:
        payload["events"] = recent_events(conn, limit=3)
    except Exception as exc:
        payload["errors"].append(f"event history unreadable: {exc}")
    if not verified:
        payload["notes"].append(
            "the close wrote the row and the row is still not in force; this is the state "
            "the guard's restore step must refuse to call a closed run")
    return payload
