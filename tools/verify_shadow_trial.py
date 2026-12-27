#!/usr/bin/env python3
"""Read-only: reconcile one SHADOW trial against the records it promised to leave.

Usage (inside ``adult-resolver``, where the playback ledger, the budget and the models live):

    python3 tools/verify_shadow_trial.py --phase pre --since 2026-12-27T04:20 \\
        --logs /tmp/pilot821/resolver.log
    python3 tools/verify_shadow_trial.py --phase post --run-id pilot821canary \\
        --since 2026-12-27T04:20 --ids-file cohort48.txt --logs /tmp/pilot821/resolver.log \\
        --counters-before /tmp/pilot821/counters-before.json

A night batch answers three different questions and the v0.8.20 pilot confused them:
which rows were *filed*, which *finished*, and which films hold *durable evidence*.
``state='done'`` proved none of the last two there, because the ledger writes were
rejected by a foreign key and the run still closed as done. So this report keeps the
categories apart and names one stop per way a trial can mislead a reader:

* ``categories`` - queued / processing / completed / no_hits / retried / errors / skipped,
  counted per queue row, with the unique films behind them;
* ``attribution`` - every decision must carry one well-formed ``run_token`` (migration
  0060) and the ledger read-back must answer for that same token, so an older run's rows
  are never counted as this trial's proof;
* ``moments`` - films with 1 and with >=2 moments, on both measures the schema allows:
  ``certified`` from ``video_face_evidence`` read through ``load_moment_ledger`` with the
  run's own token (the rule the auto-cast gate applies) and ``claimed`` from the
  decision's ``support``, which is the only measure a mode that stores no artifacts has;
* ``writes`` - proposals, proposal events, automation rows, cast and opt-in rows: a
  SHADOW trial must leave none of them. With no run named the window is still read; what
  is unavailable is the attribution, and it is reported as such rather than as a zero;
* ``gates`` - application version, schema head, the 0059/0060 rows and columns, the
  playback lease, the shared transfer budget, the effective auto-cast settings, and which
  release the version was compared against (a flag, the ``--phase pre`` capture, the
  checkout's own ``VERSION``);
* ``settings_events`` - what the settings audit of this window says about the flags: moving
  ``auto_mode`` is the trial's own switch, anything wider is a stop, and a history longer
  than the read is a stop too rather than a silence;
* ``stops`` - why the next wave must not start; each code is explained in ``STOP_CODES``.

Exit codes: 0 no stop, 1 at least one stop, 2 the report could not be produced (its payload
looked like a unit record, or the before-capture held no counters to compare against).
``findings`` never blocks a wave: ``moments_unproven`` says the yield measured is zero, which
is a result to report, and ``drift_unchecked`` says the report simply had no before-capture.

Guarantees, the ones the moment-gain report makes and for the same reason:
* every statement runs in a ``BEGIN READ ONLY`` transaction whose ``transaction_read_only``
  flag is confirmed from the server and ended with ``ROLLBACK``, behind a guard that
  refuses anything that is not a read;
* no film is fetched, no frame extracted, no queue row filed or changed, no flag touched,
  no cover generated, no cast row written - and the pilot is never started from here;
* the payload is counts and codes only: no film id, no job id, no name, no token text, no
  path. Bytes print as GiB so a 300 GB budget does not leave here as a twelve-digit number
  that the face-only route's own identifier patterns would (rightly) reject.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common import face_moment_gain as gain  # noqa: E402
from common import face_only_analysis as face_only  # noqa: E402
from common import phash_schedule_face as schedule_face  # noqa: E402
from common import video_face_evidence as face_evidence  # noqa: E402
from common.face_cast_auto import AUTO_CAST_ACTOR as AUTO_ACTOR  # noqa: E402 - not a literal
from common.face_run_attribution import RUN_TOKEN_PATTERN  # noqa: E402 - the shape of a run token
from tools.report_face_moment_gain import ReadOnlyConn, read_ids  # noqa: E402

def checkout_version() -> str:
    """The release this checkout is, read from the ``VERSION`` file shipped with the tree.

    A literal here went stale on every release, so ``--phase pre`` on a fresh candidate
    stopped on ``version_mismatch`` for the only reason that nobody remembered to edit
    the gate: a constant an operator has to chase is a constant that certifies nothing.
    """
    try:
        return (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def checkout_schema() -> int:
    """The schema head this checkout deploys to (``common.deploy_upgrade.LATEST_SCHEMA``)."""
    try:
        from common.deploy_upgrade import LATEST_SCHEMA
        return int(LATEST_SCHEMA)
    except (ImportError, TypeError, ValueError):
        return 0


#: Schema the candidate ships, taken from the tree so a migration bump moves the gate too.
EXPECTED_SCHEMA = checkout_schema()
#: The release this trial is scoped to: a mismatch means the images are not what was reviewed.
EXPECTED_VERSION = checkout_version()
#: Without these rows the fix this trial exists to measure is not applied.
REQUIRED_MIGRATIONS = (59, 60)
MAX_RUNS = 32
MAX_LOG_BYTES = 64 * 1024 * 1024
#: Rows of one window read at most; more than this is reported, never assumed away.
SETTINGS_EVENTS_READ_LIMIT = 512
#: Levels a named decision could have come from; ``video_face_decisions_level_ck``.
NAMED_LEVELS = ("auto", "candidate")
#: The modes that may keep an artifact, straight from ``resolver.face_shadow``.
ARTIFACT_MODES = ("off", "auto")
#: A film is a candidate for a second look once its decision claims this many moments.
TWO_MOMENTS = 2

STOP_CODES: dict[str, str] = {
    "version_unproven": "no application version could be read to compare with the release",
    "version_mismatch": "the deployed version is not the release this trial was reviewed on",
    "schema_unproven": "schema_migrations could not be read",
    "schema_mismatch": "the schema head is not the version the candidate expects",
    "schema_rows_missing": "the 0059/0060 migration rows are absent, so the fix is not applied",
    "ledger_columns_missing": "run_token or a job parent column is missing from the ledger tables",
    "viewer_unproven": "the playback lease ledger could not be read, so yielding is unknown",
    "viewer_active": "a viewer holds a playback lease now",
    "budget_unavailable": "the shared transfer ledger could not be read",
    "budget_low": "the remaining daily transfer allowance is under the wave floor",
    "auto_settings_unreadable": "the effective auto-cast settings could not be read",
    "auto_apply_enabled": "auto apply is on although the trial promised a mode that writes"
                          " nothing",
    "auto_apply_disabled": "auto apply is off although the trial promised a wave that casts,"
                           " so an empty result proves nothing",
    "auto_mode_mismatch": "the effective auto-cast mode is not the mode this trial promised",
    "logs_unreadable": "no worker log capture was readable, so stored-write errors are unknown",
    "log_fk_violations": "the worker logged a ledger write rejected by a foreign key",
    "log_unstored_writes": "the worker logged a record it could not store",
    "log_extraction_failures": "the worker logged extraction failures",
    "no_trial_rows": "--run-id names no queue row at all",
    "rows_open": "queue rows of this trial are still open",
    "failed_rows": "a row of this trial closed as failed",
    "attempts_exhausted": "a row burned its attempts; a person has to look",
    "ledger_unwritten": "a closed row left no decision for its own run",
    "run_token_inconsistent": "a decision names no run, a malformed run, or predates the window",
    "evidence_missing": "a decision owed a moment ledger and has none, or the ledger is unreadable",
    "artifact_written_in_shadow": "the mode promised no artifact and one was written",
    "named_decision_in_shadow": "a decision carries a performer claim although the mode forbids it",
    "cohort_uncovered": "films of the named cohort have no trial row, or an id the catalogue lacks",
    "proposal_written": "a cast proposal came from the trial or its window",
    "proposal_decided": "a proposal was acted on inside the window",
    "automation_rows_written": "automation recorded a change inside the window",
    "cast_rows_changed": "video_performers moved by more than this window's applied audit",
    "cast_audit_unattributed": "the window holds cast audit this wave cannot name, so its"
                               " movement is not this wave's own",
    "auto_wave_applied_nothing": "a wave that promised to cast applied nothing, so an empty"
                                 " result cannot certify the procedure",
    "optin_rows_changed": "face_cast_eligible_performers differs from the before-capture",
    "settings_events_unreadable": "the settings history of the window could not be read,"
                                  " so a widening inside the trial is unknown",
    "settings_events_truncated": "the settings audit of the window is longer than this report"
                                 " reads, so an older change stays hidden",
    "settings_widened_in_window": "a settings change inside the window moved more than the"
                                  " cast mode, or its payload could not be read",
}
#: Reported, never blocking: a yield of zero is a result, not a malfunction.
FINDING_CODES = ("moments_unproven", "drift_unchecked")

#: Log markers, kept as patterns so the report says how many, never which.
_LOG_MARKERS: dict[str, re.Pattern[str]] = {
    "log_fk_violations": re.compile(r"not stored \(ForeignKeyViolation\)"),
    "log_unstored_writes": re.compile(
        r"(?:decision|evidence) not stored \((?!ForeignKeyViolation)"),
    "log_extraction_failures": re.compile(r"generation_failed"),
}
_REQUIRED_COLUMNS = ("run_token", "phash_job_id", "analysis_job_id")
#: Not one of the production statuses: this report refused the read, the ledger never said it.
_LEDGER_UNREADABLE = "unreadable"
_GIB = 1024 ** 3
_TOKEN_SHAPE = re.compile(RUN_TOKEN_PATTERN)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: Any) -> datetime | None:
    """When a row was written, always with a zone.

    ``common/db`` can hand a stamp back as an aware ``datetime`` or as epoch seconds, so
    both shapes are read; treating a number as unreadable would file every real row as
    history and answer "nothing was recorded" about rows this report can see.
    """
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _since(raw: str) -> datetime:
    """The measurement boundary: the moment the new images came up, not the ``ALTER``."""
    try:
        return gain.normalise_since(raw)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def _db_url(raw: str | None) -> str:
    url = (raw or os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "").strip()
    if not url:
        raise SystemExit("No database URL: pass --db-url or set DATABASE_URL")
    return url


def _gib(value: Any) -> float | None:
    try:
        return round(int(value) / _GIB, 2)
    except (TypeError, ValueError):
        return None


def _count(tally: dict[str, int], key: Any) -> None:
    name = str(key or "")[:80]
    if name:
        tally[name] = tally.get(name, 0) + 1


# ------------------------------------------------------------------ reads


def _rows(cursor) -> list[dict[str, Any]]:
    columns = list(cursor.columns)
    return [dict(zip(columns, record)) for record in cursor.fetchall()]


JOBS_SQL = (
    "SELECT job_id, video_id, state, attempts, level, reason, error, trigger_mode,"
    " source_kind, run_id, created_at, started_at, finished_at, available_at"
    " FROM video_face_analysis_jobs WHERE run_id = ANY(%s) ORDER BY created_at")
DECISIONS_SQL = (
    "SELECT job_id, video_id, level, reason, support, model_version, auto_gate,"
    " auto_gate_reason, run_token, performer_id IS NOT NULL AS is_named, created_at"
    " FROM video_face_decisions WHERE job_id = ANY(%s)")
LEDGER_OWNERSHIP_SQL = (
    "SELECT e.job_id, count(*) AS rows,"
    " count(*) FILTER (WHERE d.run_token IS NOT NULL AND e.run_token = d.run_token) AS own"
    " FROM video_face_evidence e LEFT JOIN video_face_decisions d ON d.job_id = e.job_id"
    " WHERE e.job_id = ANY(%s) GROUP BY e.job_id")
PROPOSALS_SQL = (
    "SELECT status, count(*) AS rows, bool_or(decision_job_id = ANY(%s)) AS from_trial"
    " FROM video_cast_proposals WHERE decision_job_id = ANY(%s) OR created_at >= %s"
    " GROUP BY status")
#: The same window without a trial to attribute to: an empty job list narrows nothing, it
#: removes the question, and the report has to say that instead of answering zero.
PROPOSALS_WINDOW_SQL = (
    "SELECT status, count(*) AS rows FROM video_cast_proposals"
    " WHERE created_at >= %s GROUP BY status")
PROPOSAL_EVENTS_SQL = (
    "SELECT action, to_status, count(*) AS rows FROM video_cast_proposal_events"
    " WHERE created_at >= %s GROUP BY action, to_status")
AUTOMATION_SQL = (
    "SELECT count(*) AS rows, count(*) FILTER (WHERE changed) AS changed,"
    " count(*) FILTER (WHERE cast_first OR cast_widened) AS cast"
    " FROM automation_decisions WHERE at >= %s")
#: One row more than the read limit, so a full window is visible as a full window.
SETTINGS_EVENTS_SQL = (
    "SELECT event_id, before_settings, after_settings FROM face_cast_setting_events"
    " WHERE created_at >= %s ORDER BY event_id DESC LIMIT %s")
#: The wave's own audit, kept apart from anybody else's: an application this wave cannot
#: name may never stand as the explanation for a cast row this wave moved.
CAST_AUDIT_SQL = (
    "SELECT count(*) FILTER (WHERE outcome = 'applied'"
    " AND run_id = ANY(%s) AND decided_by = %s) AS applied,"
    " count(*) FILTER (WHERE reverted_at IS NOT NULL"
    " AND run_id = ANY(%s) AND decided_by = %s) AS reverted,"
    " count(*) FILTER (WHERE outcome = 'applied'"
    " AND (run_id IS NULL OR run_id <> ALL(%s) OR decided_by IS DISTINCT FROM %s))"
    " AS foreign_applied"
    " FROM face_cast_decisions_audit WHERE created_at >= %s")
SCHEMA_HEAD_SQL = "SELECT version, name FROM schema_migrations"
SCHEMA_COLUMNS_SQL = (
    "SELECT column_name FROM information_schema.columns WHERE table_name = ANY(%s)"
    " AND column_name = ANY(%s)")
COUNTERS_SQL = (("cast_rows", "SELECT count(*) FROM video_performers"),
                ("optin_performers", "SELECT count(*) FROM face_cast_eligible_performers"),
                ("optin_events", "SELECT count(*) FROM face_cast_setting_events"))


def read_trial_rows(conn, run_ids: list[str]) -> list[dict[str, Any]]:
    return _rows(conn.execute(JOBS_SQL, (run_ids,)))


def read_decisions(conn, job_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not job_ids:
        return {}
    return {str(row["job_id"]): row for row in _rows(conn.execute(DECISIONS_SQL, (job_ids,)))}


def read_ledgers(conn, decisions: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The certified moments of each job, asked with that job's own run token.

    ``load_moment_ledger`` is the production read: it separates ``absent`` (nothing was
    ever written) from ``zero`` (a run looked and certified nothing) and it refuses a
    ledger that does not carry the token it was handed. A decision without a usable token is
    not read at all, so nobody can count another run's frames as this trial's evidence.
    """
    ledgers: dict[str, dict[str, Any]] = {}
    for job_id, decision in decisions.items():
        raw = decision.get("run_token")
        token = str(raw) if raw is not None and _TOKEN_SHAPE.match(str(raw)) else None
        if token is None:
            # Not a run token, so not a ledger this run can be shown to have written. The
            # production read raises on that shape, and a report must name the row instead.
            ledgers[job_id] = {"job_id": job_id, "status": _LEDGER_UNREADABLE,
                               "independent_moment_count": None, "run_token": None,
                               "crops_retained": 0, "crops_missing": 0}
            continue
        ledgers[job_id] = face_evidence.load_moment_ledger(conn, job_id, run_token=token)
    return ledgers


def read_ledger_ownership(conn, job_ids: list[str]) -> dict[str, int]:
    """Evidence rows on the trial's jobs, split by whether this trial's run wrote them.

    ``ledger_absent`` can mean two different things - nothing was ever stored, the v0.8.20
    failure, or an older run stored rows this one may not claim - and these numbers tell the
    two apart without reading a single crop.
    """
    out = {"jobs_with_rows": 0, "rows": 0, "rows_of_this_run": 0}
    if not job_ids:
        return out
    for row in _rows(conn.execute(LEDGER_OWNERSHIP_SQL, (job_ids,))):
        counted = int(row.get("rows") or 0)
        if not counted:
            continue
        out["jobs_with_rows"] += 1
        out["rows"] += counted
        out["rows_of_this_run"] += int(row.get("own") or 0)
    return out


def read_writes(conn, job_ids: list[str], since: datetime) -> dict[str, Any]:
    """Everything the write-shaped tables say about the window, trial-attribution included.

    An empty ``job_ids`` is a wave that named no run, not a window without writes, so the
    window reads still run. Only the per-trial attribution is unavailable then, and it is
    reported as ``None`` under ``job_scoped: false`` rather than as a zero that a reader
    would take for a measurement.
    """
    out: dict[str, Any] = {"proposals_total": 0, "proposals_from_trial": 0,
                           "proposal_statuses": {}, "proposal_events": {},
                           "automation_rows": 0, "automation_changed": 0, "automation_cast": 0,
                           "job_scoped": bool(job_ids)}
    # common/db rewrites the created_at comparisons into to_timestamp(%s), which takes
    # epoch seconds; a datetime parameter fails 42883 as soon as the trial has rows.
    # automation_decisions.at is not in that epoch API, so it keeps the aware datetime.
    boundary = since.timestamp()
    if job_ids:
        for row in _rows(conn.execute(PROPOSALS_SQL, (job_ids, job_ids, boundary))):
            counted = int(row.get("rows") or 0)
            out["proposals_total"] += counted
            out["proposals_from_trial"] += counted if row.get("from_trial") else 0
            _count(out["proposal_statuses"], row.get("status"))
    else:
        out["proposals_from_trial"] = None
        for row in _rows(conn.execute(PROPOSALS_WINDOW_SQL, (boundary,))):
            out["proposals_total"] += int(row.get("rows") or 0)
            _count(out["proposal_statuses"], row.get("status"))
    for row in _rows(conn.execute(PROPOSAL_EVENTS_SQL, (boundary,))):
        out["proposal_events"][f"{row.get('action')}->{row.get('to_status')}"[:60]] = \
            int(row.get("rows") or 0)
    automation = _rows(conn.execute(AUTOMATION_SQL, (since,)))
    if automation:
        row = automation[0]
        out["automation_rows"] = int(row.get("rows") or 0)
        out["automation_changed"] = int(row.get("changed") or 0)
        out["automation_cast"] = int(row.get("cast") or 0)
    return out


#: What ``common.face_cast_control.apply_settings`` records in both snapshots.
SETTINGS_KEYS = ("auto_mode", "auto_apply_enabled", "schedule_analysis_enabled")
#: The keys a wave is allowed to move inside its own window. A SHADOW trial switches the
#: mode only; a wave that promised to cast is the writer switch too, and nothing else.
MODE_SWITCH_KEYS = ("auto_mode",)
WAVE_SWITCH_KEYS: dict[str, tuple[str, ...]] = {
    "auto": ("auto_mode", "auto_apply_enabled"),
}


def _snapshot(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def read_settings_events(conn, since: datetime, *,
                         switch_keys: tuple[str, ...] = MODE_SWITCH_KEYS) -> dict[str, Any]:
    """What the settings history says about the window this trial owns.

    ``face_cast_setting_events`` is the append-only audit of operator switches, so its row
    count rises with the trial's own sanctioned off->shadow->off pair: counting it cannot
    tell a wave that touched nothing from a wave whose flags were widened underneath it.
    The payloads can, because a mode switch moves only the keys of the promise:
    ``auto_mode`` for a SHADOW trial, and that plus ``auto_apply_enabled`` for a wave that
    said it would cast.

    The read is bounded, so the bound is part of the answer: ``truncated`` says the window
    held more rows than were read, which is never the same as "the rows that were read were
    all there were". Silence about an older switch is only proof when nothing was left
    behind at the edge of the window.
    """
    out = {"readable": True, "in_window": 0, "mode_only": 0, "noop": 0,
           "widened": 0, "unproven": 0, "truncated": False,
           "limit": SETTINGS_EVENTS_READ_LIMIT}
    allowed = set(switch_keys)
    try:
        rows = _rows(conn.execute(SETTINGS_EVENTS_SQL,
                                  (since.timestamp(), SETTINGS_EVENTS_READ_LIMIT + 1)))
    except Exception:
        return {**out, "readable": False}
    out["truncated"] = len(rows) > SETTINGS_EVENTS_READ_LIMIT
    for row in rows[:SETTINGS_EVENTS_READ_LIMIT]:
        out["in_window"] += 1
        before, after = _snapshot(row.get("before_settings")), _snapshot(row.get("after_settings"))
        if before is None or after is None:
            out["unproven"] += 1
            continue
        moved = {key for key in set(before) & set(after) if before.get(key) != after.get(key)}
        if not moved:
            out["noop"] += 1
        elif moved - allowed or (set(before) | set(after)) - set(SETTINGS_KEYS):
            out["widened"] += 1
        else:
            out["mode_only"] += 1
    return out


def read_cast_audit(conn, since: datetime, run_ids: list[str] | None = None) -> dict[str, Any]:
    """What this window's own cast audit says *this wave* applied.

    A wave that is allowed to cast has to move ``video_performers`` - the drift check cannot
    then demand zero change, or the pilot could never be certified once it graduates from
    SHADOW. The writes it may point at are the rows its own audit recorded as applied under
    the runs it names, so the two are compared instead of one of them being forbidden. An
    application from another wave, or a row no run owns, is counted apart: it may explain
    movement in the tables, but it cannot stand as this wave's accounting.
    """
    runs = [str(value) for value in (run_ids or []) if str(value or "").strip()]
    out = {"readable": True, "applied": 0, "reverted": 0, "foreign_applied": 0,
           "runs_named": len(runs)}
    try:
        rows = _rows(conn.execute(CAST_AUDIT_SQL,
                                  (runs, AUTO_ACTOR, runs, AUTO_ACTOR, runs, AUTO_ACTOR,
                                   since.timestamp())))
    except Exception:
        return {**out, "readable": False}
    if rows:
        out["applied"] = int(rows[0].get("applied") or 0)
        out["reverted"] = int(rows[0].get("reverted") or 0)
        out["foreign_applied"] = int(rows[0].get("foreign_applied") or 0)
    return out


def read_schema(conn) -> dict[str, Any]:
    versions = sorted({int(row[0]) for row in conn.execute(SCHEMA_HEAD_SQL).fetchall()
                       if row[0] is not None})
    columns = sorted(str(row[0]) for row in conn.execute(
        SCHEMA_COLUMNS_SQL, (["video_face_decisions", "video_face_evidence"],
                            list(_REQUIRED_COLUMNS))).fetchall())
    return {"head": max(versions, default=0), "rows": versions, "columns": columns}


def read_counters(conn) -> dict[str, int]:
    counters: dict[str, int] = {}
    for name, statement in COUNTERS_SQL:
        row = conn.execute(statement).fetchone()
        counters[name] = int(row[0]) if row and row[0] is not None else 0
    return counters


def read_logs(paths: list[str]) -> dict[str, Any]:
    """Count failure markers in the operator's own capture; never print a line of it."""
    out: dict[str, Any] = {"readable": 0, "unreadable": 0}
    for name in _LOG_MARKERS:
        out[name] = 0
    for raw in paths:
        try:
            text = Path(raw).read_text(errors="replace")[:MAX_LOG_BYTES]
        except OSError:
            out["unreadable"] += 1
            continue
        out["readable"] += 1
        for name, pattern in _LOG_MARKERS.items():
            out[name] += len(pattern.findall(text))
    return out


def read_gates(*, expect_version: str, expect_schema: int, logs: dict[str, Any],
               expect_version_source: str = "checkout-file") -> dict[str, Any]:
    """What the environment says about itself right now."""
    from common import app_version
    from common.telegram_playback_activity import DEFAULT_PATH, has_active_playback
    from common.telegram_transfer_budget import budget_usage

    try:
        viewer, viewer_proven = bool(has_active_playback()), Path(DEFAULT_PATH).exists()
    except Exception:
        viewer, viewer_proven = False, False
    try:
        budget = budget_usage()
    except Exception:
        budget = {"available": False}
    return {"app_version": str(app_version.get_app_version() or "").strip(),
            "expect_version": expect_version,
            "expect_version_source": expect_version_source, "expect_schema": int(expect_schema),
            "viewer": viewer, "viewer_proven": viewer_proven,
            "budget_available": bool(budget.get("available")),
            "budget_remaining_gib": _gib(budget.get("remaining_bytes")),
            "budget_day": (str(budget.get("day") or "")[:10] or None),
            "log_captures": int(logs.get("readable") or 0)}


def read_settings(conn) -> dict[str, Any]:
    try:
        settings = schedule_face.load_face_cast_settings(conn)
    except Exception:
        return {"readable": False}
    return {"readable": True,
            "auto_mode": str(settings.get("auto_mode") or ""),
            "auto_apply_enabled": bool(settings.get("auto_apply_enabled")),
            "db_status": str(settings.get("db_status") or ""),
            "face_shadow_enabled": bool(settings.get("face_shadow_enabled")),
            "biometric_enabled": bool(settings.get("biometric_enabled"))}


# --------------------------------------------------------- classification


def classify(  # noqa: C901 - one queue row has to answer for its state, its decision and its ledger
        jobs: list[dict[str, Any]], decisions: dict[str, dict[str, Any]],
        ledgers: dict[str, dict[str, Any]], *, since: datetime,
        now: datetime | None = None) -> dict[str, Any]:
    """Split the trial's rows into categories a reader must not confuse.

    ``retried`` is neither a success nor an error: the row went back to the queue with its
    attempt spent, its frames kept and its retry deferred in ``available_at`` - which is
    the behaviour the runbook wants to see, and the reason ``rows_open`` stops a wave.
    ``errors`` counts the rows that closed wrong (``failed``, or ``done`` with no decision of
    its own) once each; a write-error marker on a row that is still queued is reported by
    ``ledger_unwritten`` or ``attempts_exhausted`` instead, because it is not lost yet.
    """
    moment_now = now or _now()
    cats = {"rows": len(jobs), "queued": 0, "processing": 0, "open": 0, "completed": 0,
            "no_hits": 0, "retried": 0, "retry_waiting": 0, "failed": 0, "skipped": 0,
            "errors": 0, "deferred_for_viewer": 0, "ledger_unwritten": 0,
            "attempts_exhausted": 0, "closed_without_decision": 0}
    films: dict[str, set[str]] = {name: set() for name in (
        "seen", "completed", "no_hits", "named", "certified_one", "certified_two_or_more",
        "claimed_two_or_more", "measured_zero", "ledger_absent", "unreadable")}
    attribution = {"decisions": 0, "tokens_missing": 0, "tokens_malformed": 0,
                   "ledgers_unreadable": 0, "named_decisions": 0,
                   "decisions_before_window": 0, "auto_gates": {}}
    moments = {"certified_rows": 0, "certified_max_for_one_film": 0, "crops_retained": 0,
               "claimed_support_rows": 0}
    reasons: dict[str, int] = {}

    for job in jobs:
        job_id = str(job.get("job_id") or "")
        video_id = str(job.get("video_id") or "")
        state = str(job.get("state") or "")
        reason = str(job.get("reason") or "")
        error = str(job.get("error") or "")
        films["seen"].add(video_id)
        _count(reasons, reason or error.split(":", 1)[0] or state)
        if state == "queued":
            cats["queued"] += 1
            cats["open"] += 1
            if int(job.get("attempts") or 0) > 0:
                cats["retried"] += 1
            if (_stamp(job.get("available_at")) or moment_now) > moment_now:
                cats["retry_waiting"] += 1
        elif state == "processing":
            cats["processing"] += 1
            cats["open"] += 1
        elif state == "done":
            cats["completed"] += 1
            films["completed"].add(video_id)
        elif state == "failed":
            cats["failed"] += 1
            cats["errors"] += 1
        elif state == "skipped":
            cats["skipped"] += 1
        if "playback_deferred" in reason or "playback_deferred" in error:
            cats["deferred_for_viewer"] += 1
        if "attempts_exhausted" in reason or "attempts_exhausted" in error:
            cats["attempts_exhausted"] += 1
        if "ledger_unwritten" in reason or "ledger_unwritten" in error:
            cats["ledger_unwritten"] += 1

        decision = decisions.get(job_id)
        if decision is None:
            if state == "done":
                cats["closed_without_decision"] += 1
                cats["errors"] += 1
            continue
        attribution["decisions"] += 1
        token = decision.get("run_token")
        written = _stamp(decision.get("created_at"))
        if written is not None and written < since:
            attribution["decisions_before_window"] += 1
        if token is None:
            attribution["tokens_missing"] += 1
        elif not _TOKEN_SHAPE.match(str(token)):
            attribution["tokens_malformed"] += 1
        _count(attribution["auto_gates"], decision.get("auto_gate"))
        level = str(decision.get("level") or "")
        if level == "no_result":
            cats["no_hits"] += 1
            films["no_hits"].add(video_id)
        _count(reasons, f"decision/{level}/{decision.get('reason')}")
        if decision.get("is_named"):
            attribution["named_decisions"] += 1
            films["named"].add(video_id)
        support = int(decision.get("support") or 0)
        moments["claimed_support_rows"] += support
        if support >= TWO_MOMENTS:
            films["claimed_two_or_more"].add(video_id)

        ledger = ledgers.get(job_id) or {}
        status = str(ledger.get("status") or "")
        count = ledger.get("independent_moment_count")
        if status in (face_evidence.LEDGER_RECORDED, face_evidence.LEDGER_ZERO) \
                and isinstance(count, int):
            moments["certified_rows"] += count
            moments["certified_max_for_one_film"] = max(moments["certified_max_for_one_film"],
                                                        count)
            moments["crops_retained"] += int(ledger.get("crops_retained") or 0)
            if count >= TWO_MOMENTS:
                films["certified_two_or_more"].add(video_id)
            elif count == 1:
                films["certified_one"].add(video_id)
            else:
                films["measured_zero"].add(video_id)
        elif status == face_evidence.LEDGER_ABSENT:
            if state == "done":
                films["ledger_absent"].add(video_id)
        elif state == "done":
            attribution["ledgers_unreadable"] += 1
        _count(reasons, f"ledger/{status or 'unknown'}")

    return {"categories": cats, "films": {key: len(value) for key, value in films.items()},
            "by_reason": reasons, "attribution": attribution, "moments": moments}


def cohort_coverage(cohort: list[str], jobs: list[dict[str, Any]],
                    decisions: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """How much of the named cohort this trial actually touched."""
    wanted = {value for value in cohort if value}
    touched = {str(job.get("video_id") or "") for job in jobs}
    decided = {str(row.get("video_id") or "") for row in decisions.values()}
    return {"requested": len(cohort), "with_trial_row": len(touched & wanted),
            "with_decision": len(decided & wanted),
            "uncovered": len(wanted - touched), "unknown_ids": len(cohort) - len(wanted)}


def stops_for(  # noqa: C901 - one stop per way a finished trial can mislead its reader
        *, phase: str, report: dict[str, Any], baseline: dict[str, Any] | None,
        expect_mode: str, min_remaining_gib: float) -> tuple[list[str], list[str]]:
    """Every reason the next wave must not start, and every finding worth reading aloud."""
    stops: list[str] = []
    findings: list[str] = []
    gates, schema = report["gates"], report["schema"]
    settings, logs, writes = report["settings"], report["logs"], report["writes"]
    cats, attribution = report["categories"], report["attribution"]
    films, moments = report["films"], report["moments"]

    expected = str(gates.get("expect_version") or "")
    if not gates.get("app_version") or not expected:
        # A version this side or that side could not be read is not a match, and a release
        # the checkout cannot name is not a release the wave can be judged on.
        stops.append("version_unproven")
    elif gates["app_version"] != expected:
        stops.append("version_mismatch")
    if schema.get("error"):
        stops.append("schema_unproven")
    else:
        if int(schema.get("head") or 0) != int(gates["expect_schema"]):
            stops.append("schema_mismatch")
        if any(row not in {int(v) for v in schema.get("rows", [])}
               for row in REQUIRED_MIGRATIONS):
            stops.append("schema_rows_missing")
        if set(schema.get("columns", [])) != set(_REQUIRED_COLUMNS):
            stops.append("ledger_columns_missing")
    if gates.get("viewer"):
        stops.append("viewer_active")
    elif phase == "pre" and not gates.get("viewer_proven"):
        # Outside the container the lease file simply is not there: "no viewer" would be
        # an answer the host never measured, so a pre-wave gate refuses to guess.
        stops.append("viewer_unproven")
    if not gates.get("budget_available"):
        stops.append("budget_unavailable")
    elif phase == "pre" and (gates.get("budget_remaining_gib") or 0.0) < min_remaining_gib:
        stops.append("budget_low")
    if not settings.get("readable"):
        stops.append("auto_settings_unreadable")
    else:
        # The promise decides the writer switch: a wave that named a no-write mode must not
        # run beside an enabled writer, and a wave that promised to cast cannot be certified
        # while the writer is off - its empty result would read as "nothing qualified".
        enabled = bool(settings.get("auto_apply_enabled"))
        if enabled and expect_mode != "auto":
            stops.append("auto_apply_enabled")
        elif expect_mode == "auto" and not enabled:
            stops.append("auto_apply_disabled")
        if settings.get("auto_mode") != expect_mode:
            stops.append("auto_mode_mismatch")
    if phase == "pre" and int(logs.get("readable") or 0) == 0:
        stops.append("logs_unreadable")
    for code in ("log_fk_violations", "log_unstored_writes", "log_extraction_failures"):
        if int(logs.get(code) or 0) > 0:
            stops.append(code)

    if cats.get("open"):
        # A row still in the queue is not a finished wave: starting the next one on top of
        # it would spend budget the trial has not accounted for yet.
        stops.append("rows_open")
    if cats.get("closed_without_decision") or cats.get("ledger_unwritten"):
        stops.append("ledger_unwritten")
    if phase == "post":
        if report["scope"]["runs_seen"] == 0:
            stops.append("no_trial_rows")
        if cats.get("failed"):
            stops.append("failed_rows")
        if cats.get("attempts_exhausted"):
            stops.append("attempts_exhausted")
        if attribution.get("tokens_missing") or attribution.get("tokens_malformed") \
                or attribution.get("decisions_before_window"):
            stops.append("run_token_inconsistent")

    may_write_artifacts = expect_mode in ARTIFACT_MODES
    if may_write_artifacts:
        if phase == "post" and (films.get("ledger_absent") or cats.get("ledger_unwritten")
                                or attribution.get("ledgers_unreadable")):
            stops.append("evidence_missing")
    elif phase == "post":
        if attribution.get("named_decisions"):
            stops.append("named_decision_in_shadow")
        if moments.get("certified_rows") or moments.get("crops_retained"):
            stops.append("artifact_written_in_shadow")

    if phase == "post" and films.get("completed"):
        reached = (films.get("certified_two_or_more") if may_write_artifacts
                   else films.get("claimed_two_or_more")) or 0
        if not reached:
            findings.append("moments_unproven")

    if int(writes.get("proposals_total") or 0) or int(writes.get("proposals_from_trial") or 0):
        stops.append("proposal_written")
    if any(not key.endswith("->pending") and "->" in key
           for key in writes.get("proposal_events", {})):
        stops.append("proposal_decided")
    if writes.get("automation_changed") or writes.get("automation_cast"):
        stops.append("automation_rows_written")
    events = report.get("settings_events") or {}
    if not events.get("readable"):
        stops.append("settings_events_unreadable")
    else:
        # The read is bounded, and a slice of the window is not the window: an older widening
        # stays hidden behind it, so the bound is reported even when the slice looks clean.
        if events.get("truncated"):
            stops.append("settings_events_truncated")
        if int(events.get("widened") or 0) or int(events.get("unproven") or 0):
            stops.append("settings_widened_in_window")
    audit = report.get("cast_audit") or {}
    if phase == "post" and expect_mode == "auto" \
            and bool(settings.get("auto_apply_enabled")) and audit.get("readable") \
            and int(audit.get("applied") or 0) == 0:
        # "clean" has to mean the procedure ran on a wave that actually wrote, or an empty
        # opt-in cohort graduates on the strength of having done nothing. An audit that could
        # not be read is the drift check's problem, and a writer nobody enabled is already
        # stopped as ``auto_apply_disabled`` - this code would only repeat it.
        stops.append("auto_wave_applied_nothing")
    if baseline is not None:
        counters = report["counters"]
        # One invariant per promise: a SHADOW trial applies nothing, so neither the tables nor
        # its own audit may show a write, and a wave that may cast may only move as far as the
        # rows its own audit recorded as applied under the runs it names. An unreadable audit
        # covers nothing, and somebody else's application explains a different wave.
        delta = int(counters.get("cast_rows", 0)) - int(baseline.get("cast_rows", 0))
        applied = int(audit.get("applied") or 0)
        if not audit.get("readable"):
            stops.append("cast_rows_changed")
        elif expect_mode == "auto":
            if delta != applied:
                stops.append("cast_rows_changed")
        elif delta or applied:
            stops.append("cast_rows_changed")
        if int(audit.get("foreign_applied") or 0) and int(audit.get("runs_named") or 0):
            # Rows the named runs do not own. An unscoped read claims no attribution at all, and
            # says so with ``runs_named: 0``; a report that did name its wave cannot borrow.
            stops.append("cast_audit_unattributed")
        # Only the eligibility rows are compared by count. The settings audit is not:
        # the trial's own mode switches append to it, so a diff there fires on every
        # wave; what belongs to the wave is the payload check above.
        if int(counters.get("optin_performers", -1)) != int(baseline.get("optin_performers", -2)):
            stops.append("optin_rows_changed")
    elif phase == "post":
        # Nothing to compare, so silence about the cast tables is an absence of measurement
        # and the report has to say so rather than look like a clean diff.
        findings.append("drift_unchecked")
    cohort = report.get("cohort") or {}
    if cohort.get("requested") and phase == "post" and (
            int(cohort.get("uncovered") or 0) or int(cohort.get("unknown_ids") or 0)):
        stops.append("cohort_uncovered")
    return sorted(set(stops)), sorted(set(findings) & set(FINDING_CODES))


# ------------------------------------------------------------------ build


#: The counters a before-capture has to carry for a drift check to mean anything.
COUNTER_NAMES = ("cast_rows", "optin_performers", "optin_events")


def load_baseline(path: Path) -> tuple[dict[str, Any] | None, str]:
    """The before-capture, in whichever of its two shapes the operator kept it.

    ``--phase pre`` prints the whole report, so its ``counters`` block is the baseline; a
    capture written as a flat counters dict is accepted too. Anything else is refused:
    handed a report and reading ``report["cast_rows"]`` at the top level, the drift check
    compared a missing key with a live count and printed ``cast_rows_changed`` for a trial
    that changed nothing - which is a stop nobody can clear by fixing the deployment.
    """
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, "counters_before_unreadable"
    if not isinstance(loaded, dict):
        return None, "counters_before_unreadable"
    counters = loaded.get("counters") if isinstance(loaded.get("counters"), dict) else loaded
    if not any(name in counters for name in COUNTER_NAMES):
        return None, "counters_before_unusable"
    gates = loaded.get("gates") if isinstance(loaded.get("gates"), dict) else {}
    return {"counters": counters, "gates": gates}, ""


#: A release marker: dotted digits with an optional suffix, and nothing else.
_VERSION_SHAPE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:[-_+][0-9A-Za-z.-]+)?$")


def is_expect_version(value: Any) -> bool:
    """Whether an operator handed the gate a version, rather than a string near one."""
    text = str(value or "").strip()
    return bool(text) and len(text) <= 64 and bool(_VERSION_SHAPE.match(text))


def resolve_expect_version(flag: str | None,
                           baseline_gates: dict[str, Any]) -> tuple[str, str]:
    """Which release this trial is scoped to, and where that answer came from.

    The checkout's ``VERSION`` file answers it for a ``--phase pre`` without anybody
    having to remember an edit, which is what a release marker is for. It cannot answer
    that for a post: run inside the image, the tool reads the very ``VERSION`` file it
    then compares against, so a match would prove nothing. The ``--phase pre`` capture
    recorded the version the wave started on, so the post is judged against that - which
    also catches a redeploy between the two phases, and needs no one to remember a flag
    on every release.
    """
    if flag:
        return str(flag), "flag"
    recorded = str(baseline_gates.get("app_version") or "").strip()
    if recorded:
        return recorded, "pre-capture"
    return EXPECTED_VERSION, ("checkout-file" if EXPECTED_VERSION else "checkout-unreadable")


def build(args) -> dict[str, Any]:
    run_ids = list(dict.fromkeys(str(v).strip() for v in args.run_id if str(v).strip()))
    if not run_ids and args.phase == "post":
        return {"ok": False, "mode": "refused", "reason": "no_run_id",
                "hint": "--phase post reconciles runs, so name them with --run-id"}
    cohort = read_ids(Path(args.ids_file), limit=face_only.MAX_COHORT_SCAN) if args.ids_file else []
    if args.expect_version and not is_expect_version(args.expect_version):
        # A flag that is not a version would only ever produce a mismatch the operator
        # reads as "wrong image deployed", so the gate refuses the input instead.
        return {"ok": False, "mode": "refused", "reason": "expect_version_invalid",
                "hint": "--expect-version takes a release marker such as 0.8.23"}
    logs = read_logs(list(args.logs))
    baseline = None
    baseline_gates: dict[str, Any] = {}
    if args.counters_before:
        loaded, reason = load_baseline(Path(args.counters_before))
        if loaded is None:
            # Without the before-capture the drift codes cannot fire, so a report must not
            # print a verdict that reads like "cast untouched".
            return {"ok": False, "mode": "refused", "reason": reason,
                    "hint": "capture --phase pre first; its counters block is the baseline"}
        baseline, baseline_gates = loaded["counters"], loaded["gates"]
    expect_version, expect_source = resolve_expect_version(args.expect_version, baseline_gates)
    gates = read_gates(expect_version=expect_version, expect_schema=args.expect_schema,
                       logs=logs, expect_version_source=expect_source)

    try:
        conn = ReadOnlyConn(gain.read_only_session(db, _db_url(args.db_url),
                                                  purpose="shadow-trial"))
    except Exception as exc:
        return {"ok": False, "mode": "error", "error": type(exc).__name__,
                "gates": gates, "logs": logs}
    try:
        jobs = read_trial_rows(conn, run_ids)
        job_ids = [str(job.get("job_id") or "") for job in jobs]
        decisions = read_decisions(conn, job_ids)
        ledgers = read_ledgers(conn, decisions)
        ownership = read_ledger_ownership(conn, job_ids)
        schema = read_schema(conn)
        writes = read_writes(conn, job_ids, args.since_moment)
        settings_events = read_settings_events(
            conn, args.since_moment,
            switch_keys=WAVE_SWITCH_KEYS.get(args.expect_mode, MODE_SWITCH_KEYS))
        cast_audit = read_cast_audit(conn, args.since_moment, run_ids)
        counters = read_counters(conn)
        settings = read_settings(conn)
    except Exception as exc:
        conn.rollback()
        return {"ok": False, "mode": "error", "error": type(exc).__name__,
                "gates": gates, "logs": logs}
    finally:
        gain.close_session(conn)

    report = {"ok": True, "mode": "shadow-trial", "phase": args.phase,
              "generated_at": _now().isoformat(timespec="seconds"),
              "since": args.since_moment.isoformat(timespec="seconds"),
              "expect_mode": args.expect_mode,
              "scope": {"runs_named": len(run_ids),
                        "runs_seen": len({str(job.get("run_id") or "") for job in jobs}),
                        "rows_closed": len([job for job in jobs
                                            if str(job.get("state"))
                                            in ("done", "failed", "skipped")])},
              "gates": gates, "schema": schema, "settings": settings, "logs": logs,
              "counters": counters, "writes": writes, "ledger_ownership": ownership,
              "settings_events": settings_events, "cast_audit": cast_audit,
              "cohort": cohort_coverage(cohort, jobs, decisions)}
    report.update(classify(jobs, decisions, ledgers, since=args.since_moment))
    stops, findings = stops_for(phase=args.phase, report=report, baseline=baseline,
                                expect_mode=args.expect_mode,
                                min_remaining_gib=args.min_remaining_gib)
    report["stops"], report["findings"] = stops, findings
    report["verdict"] = "clean" if not stops else "stop"
    return report


_PRINT_KEYS = ("ok", "mode", "phase", "since", "expect_mode", "verdict", "stops", "findings",
               "scope", "gates", "schema", "settings", "logs", "counters", "writes", "cohort",
               "categories", "films", "by_reason", "attribution", "moments", "settings_events",
               "cast_audit", "ledger_ownership")


def printable(report: dict[str, Any]) -> dict[str, Any]:
    """Counts and codes only: identifiers, names, token text and paths never leave here."""
    out: dict[str, Any] = {}
    for key in _PRINT_KEYS:
        value = report.get(key)
        if key == "schema" and isinstance(value, dict):
            value = {"head": value.get("head"),
                     "migrations_applied": len(value.get("rows") or []),
                     "ledger_columns": len(value.get("columns") or [])}
        elif key == "logs" and isinstance(value, dict):
            value = {name: int(value.get(name) or 0)
                     for name in ("readable", "unreadable", *_LOG_MARKERS)}
        elif key == "attribution" and isinstance(value, dict):
            labels = {str(name)[:40]: int(count)
                      for name, count in (value.get("auto_gates") or {}).items()}
            value = {name: item for name, item in value.items() if name != "auto_gates"}
            value["auto_gates"] = labels
        out[key] = value
    out["privacy_guard"] = _privacy_verdict(out)
    return out


def _privacy_verdict(payload: dict[str, Any]) -> str:
    """The face-only route's own patterns, applied to what this report would print."""
    text = json.dumps(payload, sort_keys=True, default=str)
    if any(pattern.search(text) for pattern in face_only._ID_PATTERNS):
        return "rejected"
    return "clean"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phase", choices=("pre", "post"), default="post",
                        help="pre: is a wave safe to start; post: reconcile what it did")
    parser.add_argument("--run-id", action="append", default=[],
                        help=f"The --run-id of a wave (repeatable, max {MAX_RUNS})")
    parser.add_argument("--since", required=True,
                        help="Deploy instant: the boundary of this trial's rows (ISO date/time)")
    parser.add_argument("--ids-file", help="Cohort file with one film id per line (read only)")
    parser.add_argument("--logs", action="append", default=[],
                        help="Worker log capture to count failure markers in (repeatable)")
    parser.add_argument("--counters-before",
                        help="Before-capture JSON: the --phase pre report, or its counters block")
    parser.add_argument("--expect-version", default=None,
                        help=f"The release this trial is scoped to (default: the --phase pre"
                             f" capture, else this checkout's VERSION"
                             f" {EXPECTED_VERSION or 'unreadable'})")
    parser.add_argument("--expect-schema", type=int, default=EXPECTED_SCHEMA)
    parser.add_argument("--expect-mode", default="shadow", choices=("shadow", "off", "auto"),
                        help="The auto-cast mode this trial promised; shadow keeps no artifact")
    parser.add_argument("--min-remaining-gib", type=float, default=25.0,
                        help="Transfer allowance below which --phase pre refuses the wave")
    parser.add_argument("--out", help="Also write the aggregate JSON here (owner-readable)")
    parser.add_argument("--db-url", help="Database URL (defaults to DATABASE_URL)")
    args = parser.parse_args(argv)
    args.run_id = list(dict.fromkeys(str(value) for value in args.run_id))[:MAX_RUNS]
    args.since_moment = _since(args.since)

    report = build(args)
    printed = printable(report) if report.get("ok") else report
    print(json.dumps(printed, sort_keys=True, default=str))
    if not printed.get("ok"):
        return 2
    if printed.get("privacy_guard") != "clean":
        print(json.dumps({"ok": False, "mode": "refused", "reason": "unit_record_shaped"},
                         sort_keys=True), file=sys.stderr)
        return 2
    if args.out:
        from tools.report_face_moment_gain import write_report
        write_report(printed, Path(args.out))
    return 0 if printed.get("verdict") == "clean" else 1


if __name__ == "__main__":
    raise SystemExit(main())
