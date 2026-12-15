"""Per-film, per-stage memory: why would this analysis run again?

Nothing in the catalog is worth re-analysing twice without a reason. Until now
each stage said that in its own way - a missing row, an attempt table, a job row,
a file stat - and the stages that had no marker simply scanned the whole catalog
on every pass. This module is the one place that answers the question for a
stage with a bounded input:

    the same inputs (input_version) with the same code (algorithm_version) that
    already reached ``done`` is not work; a durable ``no_match`` waits for its
    retry time; an ``error`` backs off and eventually gives up.

The ledger is deliberately small and keyed by ``(video_id, stage)``: one row per
film and stage, so it cannot grow with the number of passes, and a stage that
wants to forget a film has one call for it.

Two rules keep it useful rather than clever:

* the caller decides what the input version is - it is a hash of the columns the
  stage reads, so a title change re-runs the title stage and nothing else;
* ``should_process`` never returns ``True`` "just in case": the reason it returns
  is the reason a run is allowed, and it is recorded with the attempt.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

# Outcomes that mean "this stage reached a conclusion about this film".
OUTCOME_DONE = "done"
OUTCOME_NO_MATCH = "no_match"
OUTCOME_ERROR = "error"
OUTCOME_SKIPPED = "skipped"
OUTCOMES = (OUTCOME_DONE, OUTCOME_NO_MATCH, OUTCOME_ERROR, OUTCOME_SKIPPED)

# Backoff for a transient failure: 5 min, 10, 20, ... capped at a day. A durable
# no-match is not retried on a timer unless the caller asks for one, because a
# source that does not know a film today usually still does not know it
# tomorrow, and each retry costs a request.
ERROR_BACKOFF_BASE_SECONDS = 300
ERROR_BACKOFF_MAX_SECONDS = 86_400
DEFAULT_MAX_ATTEMPTS = 4
NO_MATCH_RETRY_SECONDS = 30 * 24 * 3600

# Stage ids are free text, but the ones this checkout knows are here so a report
# can name them and so a typo shows up in one place instead of in the data.
STAGES = {
    "title_performers": "cast parsed from the title or caption",
    "cast_automation": "automatic review of cast proposals",
    "metadata_automation": "automatic review of metadata proposals",
    "scene_identify": "scene identification against catalogue providers",
    "artwork": "poster artwork generation",
    "phash": "perceptual fingerprint",
}


def input_version(*parts: Any) -> str:
    """A stable hash of the inputs a stage reads, so change is detectable."""
    body = json.dumps(parts, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _as_seconds(value) -> float | None:
    """``common.db`` returns timestamptz columns of known names as epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return value.timestamp()
    except AttributeError:
        return None


def get_state(conn, video_id: str, stage: str) -> dict[str, Any] | None:
    """The ledger row for one film and stage, or None when it never ran."""
    row = conn.execute(
        "SELECT video_id, stage, input_version, algorithm_version, outcome, reason,"
        "       attempt_count, error_streak, last_attempt_at, next_attempt_at"
        " FROM processing_state WHERE video_id = %s AND stage = %s",
        (str(video_id), str(stage)),
    ).fetchone()
    if row is None:
        return None
    return {
        "video_id": str(row[0]),
        "stage": str(row[1]),
        "input_version": str(row[2]),
        "algorithm_version": str(row[3]),
        "outcome": str(row[4]),
        "reason": row[5],
        "attempt_count": int(row[6] or 0),
        "error_streak": int(row[7] or 0),
        "last_attempt_at": _as_seconds(row[8]),
        "next_attempt_at": _as_seconds(row[9]),
    }


def states_for(conn, video_ids: list[str], stage: str) -> dict[str, dict[str, Any]]:
    """The ledger rows for a batch of films, in one query.

    A stage that walks thousands of films must not pay one round trip per film for
    its own memory, so it reads the ledger for the whole batch and hands each row
    to ``should_process``.
    """
    ids = [str(video_id) for video_id in video_ids]
    if not ids:
        return {}
    rows = conn.execute(
        "SELECT video_id, stage, input_version, algorithm_version, outcome, reason,"
        "       attempt_count, error_streak, last_attempt_at, next_attempt_at"
        " FROM processing_state WHERE stage = %s AND video_id = ANY(%s)",
        (str(stage), ids),
    ).fetchall()
    return {
        str(row[0]): {
            "video_id": str(row[0]), "stage": str(row[1]), "input_version": str(row[2]),
            "algorithm_version": str(row[3]), "outcome": str(row[4]), "reason": row[5],
            "attempt_count": int(row[6] or 0), "error_streak": int(row[7] or 0),
            "last_attempt_at": _as_seconds(row[8]), "next_attempt_at": _as_seconds(row[9]),
        } for row in rows
    }


def should_process(conn, video_id: str, stage: str, *, input_version: str,
                   algorithm_version: str, now: float | None = None,
                   max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                   state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Decide whether this stage has a reason to look at this film again.

    ``state`` may carry a row already read with ``states_for``; without it the row
    is looked up for this film alone.

    Returns ``{"process": bool, "reason": str}``; the reason is one of
    ``first_attempt``, ``input_changed``, ``algorithm_version_changed``,
    ``retry_due``, ``already_done``, ``backoff``, ``gave_up``,
    ``permanent_no_match``.
    """
    import time as _time

    current = float(now) if now is not None else _time.time()
    if state is None:
        state = get_state(conn, video_id, stage)
    if state is None:
        return {"process": True, "reason": "first_attempt", "state": None}
    if state["algorithm_version"] != str(algorithm_version):
        # New code, new answer: the old conclusion does not cover this run.
        return {"process": True, "reason": "algorithm_version_changed", "state": state}
    if state["input_version"] != str(input_version):
        return {"process": True, "reason": "input_changed", "state": state}
    if state["outcome"] == OUTCOME_DONE:
        return {"process": False, "reason": "already_done", "state": state}
    if state["outcome"] == OUTCOME_SKIPPED:
        return {"process": False, "reason": "skipped", "state": state}
    return _retry_verdict(state, current=current, max_attempts=max_attempts)


def _retry_verdict(state: dict[str, Any], *, current: float,
                   max_attempts: int) -> dict[str, Any]:
    """Whether a conclusion that was not final is due for another attempt."""
    if state["outcome"] == OUTCOME_NO_MATCH:
        due = state["next_attempt_at"]
        if due is None:
            return {"process": False, "reason": "permanent_no_match", "state": state}
        if current < due:
            return {"process": False, "reason": "backoff", "state": state}
        return {"process": True, "reason": "retry_due", "state": state}
    # An error: retry after the backoff, and stop after the attempts run out.
    if state["attempt_count"] >= int(max_attempts):
        return {"process": False, "reason": "gave_up", "state": state}
    due = state["next_attempt_at"]
    if due is not None and current < due:
        return {"process": False, "reason": "backoff", "state": state}
    return {"process": True, "reason": "retry_due", "state": state}


def _backoff_seconds(streak: int, *, base: int, cap: int) -> int:
    step = max(0, min(int(streak) - 1, 30))
    return min(int(base) * (2 ** step), int(cap))


def record_attempt(conn, video_id: str, stage: str, *, input_version: str,
                   algorithm_version: str, outcome: str, reason: str | None = None,
                   retry_seconds: int | None = None,
                   max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                   error_backoff_base_seconds: int = ERROR_BACKOFF_BASE_SECONDS,
                   error_backoff_max_seconds: int = ERROR_BACKOFF_MAX_SECONDS) -> dict[str, Any]:
    """Write the conclusion of one attempt, in the caller's transaction.

    A ``done`` or ``skipped`` outcome clears any retry time; a ``no_match``
    waits ``retry_seconds`` (``None`` - the default - uses the monthly refresh,
    ``0`` makes it durable); an ``error`` backs off exponentially and records
    that it gave up once the attempts run out, so a broken stage stops asking.
    """
    target = str(outcome or "").strip().lower()
    if target not in OUTCOMES:
        raise ValueError(f"Unknown processing outcome: {outcome!r}")
    previous = get_state(conn, video_id, stage)
    attempts = int(previous["attempt_count"] or 0) + 1 if previous else 1
    streak = int(previous["error_streak"] or 0) if previous else 0
    if target == OUTCOME_ERROR:
        streak += 1
        delay = int(retry_seconds) if retry_seconds is not None else _backoff_seconds(
            streak, base=error_backoff_base_seconds, cap=error_backoff_max_seconds)
        gave_up = streak >= int(max_attempts) and attempts >= int(max_attempts)
    else:
        streak = 0
        gave_up = False
        if target == OUTCOME_NO_MATCH:
            delay = NO_MATCH_RETRY_SECONDS if retry_seconds is None else int(retry_seconds)
        else:
            # done / skipped reached a conclusion: the input version is the only
            # thing that may bring this film back.
            delay = 0
    # The retry time is computed by the database, so this module never has to
    # convert between the epoch seconds this layer returns and a timestamp.
    retry_sql = "NULL" if delay <= 0 else "CURRENT_TIMESTAMP + make_interval(secs => %s)"
    retry_params: tuple = () if delay <= 0 else (int(delay),)
    if previous is None:
        conn.execute(
            "INSERT INTO processing_state (video_id, stage, input_version, algorithm_version,"
            "  outcome, reason, attempt_count, error_streak, last_attempt_at, next_attempt_at)"
            f" VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, {retry_sql})",
            (str(video_id), str(stage), str(input_version), str(algorithm_version), target,
             reason, attempts, streak, *retry_params),
        )
    else:
        conn.execute(
            "UPDATE processing_state SET input_version = %s, algorithm_version = %s,"
            " outcome = %s, reason = %s, attempt_count = %s, error_streak = %s,"
            f" last_attempt_at = CURRENT_TIMESTAMP, next_attempt_at = {retry_sql},"
            " updated_at = CURRENT_TIMESTAMP"
            " WHERE video_id = %s AND stage = %s",
            (str(input_version), str(algorithm_version), target, reason, attempts, streak,
             *retry_params, str(video_id), str(stage)),
        )
    return {"video_id": str(video_id), "stage": str(stage), "outcome": target,
            "attempts": attempts, "gave_up": bool(gave_up),
            "retry_in_seconds": delay if delay > 0 else None}


def forget(conn, video_id: str | None = None, stage: str | None = None) -> int:
    """Drop ledger rows, so the next pass treats them as a first attempt."""
    clauses, params = [], []
    if video_id:
        clauses.append("video_id = %s")
        params.append(str(video_id))
    if stage:
        clauses.append("stage = %s")
        params.append(str(stage))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    cursor = conn.execute("DELETE FROM processing_state" + where, tuple(params) or None)
    return int(getattr(cursor, "rowcount", 0) or 0)


def stage_stats(conn, stages: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """What every stage has concluded so far, for the automation dashboard."""
    clauses, params = "", ()
    wanted = [str(stage) for stage in stages] if stages else []
    if wanted:
        clauses = " WHERE stage = ANY(%s)"
        params = (wanted,)
    rows = conn.execute(
        "SELECT stage, outcome, count(*),"
        "       count(*) FILTER (WHERE next_attempt_at IS NOT NULL"
        "                        AND next_attempt_at <= CURRENT_TIMESTAMP),"
        "       count(*) FILTER (WHERE error_streak > 0)"
        " FROM processing_state" + clauses +
        " GROUP BY stage, outcome ORDER BY stage, outcome",
        params or None,
    ).fetchall()
    return [{"stage": str(row[0]), "outcome": str(row[1]), "videos": int(row[2]),
             "due_now": int(row[3]), "failing": int(row[4])} for row in rows]
