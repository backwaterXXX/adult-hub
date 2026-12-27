#!/usr/bin/env python3
"""Read, or switch off, scheduled face analysis and automatic cast writes.

Usage:
    python3 tools/face_cast_control.py --status
    python3 tools/face_cast_control.py --off --actor alice
    python3 tools/face_cast_control.py --off --actor alice --reason "wrong cast" --json
    python3 tools/face_cast_control.py --supervised-off --actor pilot --reason "wave done" \\
        --expect-actor pilot --run-prefix run-823a
    python3 tools/face_cast_control.py --revert-batch run-823a --actor alice
    python3 tools/face_cast_control.py --revert-batch run-823a --actor alice --apply

Without ``--off`` this tool only reads: the stored settings row, the values the
workers would actually use (environment gates and the row together), the scheduler
rows that can start face analysis, the recent change history and the jobs that are
queued or running right now.

``--off`` records the stopped state (no scheduled frame extraction, no automatic
cast writes, manual review only) together with the operator name, then reads the
settings again and reports the *effective* result. It exits non-zero when the
feature would still run, so a stop that did not take effect is never reported as
success. Running it twice is safe: the second run writes the same values and keeps
the earlier history. It is the emergency switch and it is unconditional on purpose:
it does not ask who wrote the row last, because a stop that hesitates is a stop that
does not happen.

``--supervised-off`` is the same close for a run that is watching its own work rather
than reacting to an incident, and its contract is deliberately narrower. It writes only
when the caller states what the settings row holds now (``--expect-actor``,
``--expect-mode``, ``--expect-apply``) and that statement still matches, compared inside
the transaction that holds the row lock, so a decision a person took after the caller
last looked is refused instead of overwritten. It writes only for an actor the owner put
in ``FACE_CAST_SUPERVISOR_ACTORS`` (an empty list authorises nobody), it refuses while the
named wave still has open rows (``--run-prefix``, overridden by ``--allow-active-jobs``,
which the recorded reason then says out loud), and a close it did not have to make is
recorded as no change rather than as fresh history. Exit code 6 means "refused, nothing
changed", which is not a failure to retry blindly: the writer is still armed and a person
has to decide. The reported outcome is the effective state, so ``--supervised-off`` cannot
call a run closed while automatic cast writes would still happen.

There is no option that turns anything on. Enabling face analysis stays a
configuration decision, made outside this tool.

``--revert-batch <batch_id>`` takes back the cast entries one named automatic
wave wrote. It is a preview unless ``--apply`` is given, so an unattended run can
read the plan and stop. A single exact batch identifier is required: there is no
pattern, no "all batches", and no fallback when the identifier names nothing.
Every decision keeps the protections of the undo path it delegates to, so a cast
that a person changed after the wave is left exactly as that person wrote it and
only recorded as a conflict. Running the same revert twice undoes nothing new.
Feature flags are not part of this option; switching them off stays ``--off``.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db, face_cast_control  # noqa: E402 - the checkout is added to sys.path above

EXIT_OK = 0
EXIT_NOT_STOPPED = 2
EXIT_DATABASE = 3
EXIT_REVERT_REFUSED = 4
EXIT_REVERT_INCOMPLETE = 5
EXIT_CLOSE_REFUSED = 6

# A batch identifier is a name, not a filter. Anything that could match more than
# one wave is refused before the database is asked, so a bad shell expansion cannot
# turn "revert my wave" into "revert every wave".
_BATCH_REF_MAX = 200
_BATCH_REF_WILDCARDS = "*%?"


def _rollback(conn) -> None:
    if hasattr(conn, "rollback"):
        conn.rollback()


def _commit(conn) -> None:
    if hasattr(conn, "commit"):
        conn.commit()


def _batch_ref_problem(value: str | None) -> str | None:
    """Why this ``--revert-batch`` argument must not reach the database."""
    ref = (value or "").strip()
    if not ref:
        return ("--revert-batch needs one batch id; an empty one names no wave, and the tool "
                "does not fall back to every batch.")
    if len(ref) > _BATCH_REF_MAX:
        return f"--revert-batch takes a batch id up to {_BATCH_REF_MAX} characters."
    if any(char in ref for char in _BATCH_REF_WILDCARDS):
        return ("--revert-batch takes one exact batch id; a pattern would name other waves, "
                "and no wave but the named one is ever reverted.")
    return None


def _connect():
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "").strip()
    if not db_url:
        raise RuntimeError("DATABASE_URL is not set, so the settings cannot be read")
    return db.connect(db_url)


def _probe_resolver(url: str) -> dict:
    base = (url or "").strip().rstrip("/")
    if not base:
        return {"state": "unknown", "detail": "no resolver URL configured"}
    try:
        with urllib.request.urlopen(f"{base}/admin/health", timeout=3) as response:
            return {"state": "ok" if response.status == 200 else "degraded",
                    "detail": f"HTTP {response.status}"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"state": "unreachable", "detail": str(exc)}


def _settings_lines(payload: dict) -> list[str]:
    settings = payload["settings"]
    stored = payload.get("stored_row") or {}
    lines = [
        "Effective state (what a worker would do now):",
        f"  scheduled face analysis : {'ON' if settings['schedule_analysis_enabled'] else 'off'}",
        f"  automatic cast writes   : {'ON' if settings['auto_apply_enabled'] else 'off'}",
        f"  cast mode               : {settings['auto_mode']}",
        f"  blocked by              : {settings['block_reason'] or 'nothing'}",
        "",
        "Wanted values and where they come from:",
        f"  schedule wanted         : {'ON' if settings['schedule_analysis_wanted'] else 'off'}"
        f" (env {'ON' if settings['schedule_analysis_env_enabled'] else 'off'})",
        f"  auto-apply wanted       : {'ON' if settings['auto_apply_wanted'] else 'off'}"
        f" (env {'ON' if settings['auto_apply_env_enabled'] else 'off'})",
        f"  mode wanted             : {settings['auto_mode_wanted']}",
        f"  precedence              : {settings['settings_source']}",
        f"  gates                   : biometric="
        f"{'ON' if settings['biometric_enabled'] else 'off'}, "
        f"shadow={'ON' if settings['face_shadow_enabled'] else 'off'}",
        "",
        "Stored row (face_cast_settings):",
        "  " + (json.dumps(stored, default=str) if stored else "no row; environment values decide"),
    ]
    schedules = payload.get("schedules") or []
    lines.append("")
    lines.append("Scheduler rows that can start face analysis:")
    if not schedules:
        lines.append("  none")
    for row in schedules:
        lines.append(
            f"  {row['id']}: enabled={'yes' if row['enabled'] else 'no'}"
            f", next={row['next_run_at'] or '—'}, last={row['last_run_at'] or '—'}"
            f", result={row['last_result'] or '—'}"
        )
    jobs = payload.get("jobs") or {}
    lines.append("")
    lines.append("Jobs queued or running right now:")
    if not jobs.get("active"):
        lines.append("  none")
    for key, count in sorted((jobs.get("active") or {}).items()):
        lines.append(f"  {key}: {count}")
    if jobs.get("total_active"):
        lines.append("  A job already running finishes its current step. It re-reads these")
        lines.append("  settings before writing, so the stop prevents new decisions, and cast")
        lines.append("  entries written earlier are reverted separately (they are not touched).")
    events = payload.get("events") or []
    lines.append("")
    lines.append("Recent settings changes:")
    if not events:
        lines.append("  none recorded")
    for event in events:
        lines.append(
            f"  #{event['event_id']} {event['created_at']} by {event['actor']}: "
            f"{json.dumps(event['after'])} ({event['reason'] or 'no reason'})"
        )
    for error in payload.get("errors") or []:
        lines.append("")
        lines.append(f"Warning: {error}")
    return lines


def _verdict_lines(payload: dict) -> list[str]:
    if payload.get("stopped"):
        return ["", "Result: face analysis is off. Scheduled extraction and automatic cast",
                "writes are both disabled according to the effective settings."]
    lines = ["", "Result: NOT stopped — the feature would still run:"]
    for problem in payload.get("problems") or []:
        lines.append(f"  - {problem}")
    return lines


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true",
                       help="Read the state; this is the default and changes nothing")
    group.add_argument("--off", action="store_true",
                       help="Switch scheduled face analysis and cast writes off")
    group.add_argument("--supervised-off", action="store_true",
                       help="Close the mode and the write consent as an authorised supervisor, "
                            "refusing instead of overwriting a decision made since --expect-*")
    group.add_argument("--revert-batch", default=None, metavar="BATCH_ID",
                       help="Preview (default) or revert the cast entries of one named wave")
    parser.add_argument("--actor", default="",
                        help="Who issued the change (required with --off, --supervised-off "
                             "and --revert-batch)")
    parser.add_argument("--reason", default="", help="Short reason stored with the change")
    parser.add_argument("--apply", action="store_true",
                        help="Write the --revert-batch plan; without it nothing is changed")
    parser.add_argument("--expect-actor", default=None, metavar="NAME",
                        help="--supervised-off only: who the settings row says wrote last; "
                             "an empty value means nobody has overridden it yet")
    parser.add_argument("--expect-mode", default=None, metavar="MODE",
                        help="--supervised-off only: cast mode the row must still hold "
                             f"({', '.join(sorted(face_cast_control.VALID_AUTO_MODES))})")
    parser.add_argument("--expect-apply", default=None, metavar="true|false",
                        help="--supervised-off only: whether the row must still allow writes")
    parser.add_argument("--run-prefix", default=None, metavar="RUN_ID_PREFIX",
                        help="--supervised-off only: refuse while this wave's own rows are "
                             "still open; a name, not a pattern")
    parser.add_argument("--allow-active-jobs", action="store_true",
                        help="--supervised-off only: close despite open rows of --run-prefix, "
                             "recording the override in the history")
    parser.add_argument("--json", action="store_true", help="Machine-readable output")
    parser.add_argument("--check-services", action="store_true",
                        help="Also probe the resolver health endpoint (needs RESOLVER_PUBLIC_URL)")
    return parser


def _apply(conn, args) -> tuple[int | None, dict]:
    """Run the requested change; ``(exit_code, payload)`` with ``None`` meaning "carry on"."""
    if not args.off:
        return None, face_cast_control.status(conn)
    try:
        payload = face_cast_control.stop(
            conn, actor=args.actor, reason=args.reason or "emergency_stop")
    except Exception as exc:
        _rollback(conn)
        print(f"The stop could not be written: {exc}", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return EXIT_DATABASE, {}
    _commit(conn)
    return None, payload


_EXPECT_APPLY_VALUES = {"true": True, "false": False}

_CLOSE_OUTCOMES = {
    "stopped": "CLOSED — the mode and the write consent are off, and the row is in force",
    "already_stopped": "no change — the row already held this close, recorded as it was",
    "written_not_in_force": "WRITTEN BUT NOT CLOSED — the row is off and the feature "
                            "would still run",
    "refused": "REFUSED — nothing was written, so whatever the row holds still holds",
}


def _supervised_expectations(args) -> tuple[dict, str | None]:
    """What the caller says the row holds, and why the request cannot go through.

    A close that states nothing would be a blind write, which is what ``--off`` is for;
    the supervised variant only exists to refuse a decision it never saw.
    """
    expect: dict = {}
    if args.expect_actor is not None:
        expect["updated_by"] = args.expect_actor.strip()
    if args.expect_mode is not None:
        mode = args.expect_mode.strip().lower()
        if mode not in face_cast_control.VALID_AUTO_MODES:
            return {}, ("--expect-mode takes one of "
                        f"{', '.join(sorted(face_cast_control.VALID_AUTO_MODES))}.")
        expect["auto_mode"] = mode
    if args.expect_apply is not None:
        value = args.expect_apply.strip().lower()
        if value not in _EXPECT_APPLY_VALUES:
            return {}, "--expect-apply takes true or false."
        expect["auto_apply_enabled"] = _EXPECT_APPLY_VALUES[value]
    if not expect:
        return {}, ("--supervised-off needs at least one of --expect-actor, --expect-mode or "
                    "--expect-apply, so it closes the state it actually saw rather than whatever "
                    "a person wrote since. --off is the emergency switch that does not ask.")
    if args.run_prefix is not None:
        problem = face_cast_control.run_prefix_problem(args.run_prefix)
        if problem:
            return {}, problem
    if args.allow_active_jobs and not (args.run_prefix or "").strip():
        return {}, ("--allow-active-jobs overrides the open-row check, and that check only runs "
                    "with --run-prefix; name the run, or drop the flag.")
    return expect, None


def _supervised_off(conn, args) -> tuple[int, dict]:
    """Close the flags as a supervisor: authorised, stated, and never a blind overwrite."""
    expect, _problem = _supervised_expectations(args)
    try:
        payload = face_cast_control.supervised_close(
            conn, actor=args.actor, reason=args.reason, expect=expect,
            run_id_prefix=args.run_prefix, allow_active_jobs=args.allow_active_jobs)
    except Exception as exc:
        _rollback(conn)
        print(f"The supervised close could not be written: {exc}", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return EXIT_DATABASE, {}
    # Only a real change is a commit: a refusal or an already-closed row leaves nothing
    # to record, and history that says nothing happened is history a reader cannot trust.
    _commit(conn) if payload.get("changed") else _rollback(conn)
    if payload.get("refusals"):
        return EXIT_CLOSE_REFUSED, payload
    if not payload.get("stopped"):
        return EXIT_NOT_STOPPED, payload
    return EXIT_OK, payload


def _close_lines(payload: dict) -> list[str]:
    expect = payload.get("expectations") or {}
    held = ", ".join(f"{name}={value}" for name, value in sorted(expect.items())) or "none stated"
    run_jobs = payload.get("run_jobs")
    stored = payload.get("stored_row")
    active = sorted((payload.get("jobs") or {}).get("active", {}).items())
    settings = payload.get("settings") or {}
    lines = [
        f"Supervised close by {payload['actor']}: {payload['reason']}",
        f"  expected the row held : {held}",
        "  own open rows         : "
        + (f"{run_jobs['open']} of run {run_jobs['run_prefix']!r}" if run_jobs
           else "not checked (no --run-prefix)"),
        "  active jobs now       : " + (", ".join(f"{key}={count}" for key, count in active)
                                         or "none"),
        "  row now               : " + (json.dumps(stored, default=str) if stored
                                         else "no row; environment values decide"
                                         if payload.get("row_read")
                                         else "not read (refused before the row was asked)"),
    ]
    if settings:
        lines.append(
            "  effective now         : "
            f"schedule={'ON' if settings.get('schedule_analysis_enabled') else 'off'}"
            f", auto_apply={'ON' if settings.get('auto_apply_enabled') else 'off'}"
            f", mode={settings.get('auto_mode')}, source={settings.get('settings_source')}")
    lines += ["", "Outcome: " + _CLOSE_OUTCOMES.get(payload.get("outcome"), "unknown outcome")]
    lines += [f"  - {problem}" for problem in payload.get("problems") or []]
    lines += [f"  history #{event['event_id']} by {event['actor']}: "
              f"{event['reason'] or 'no reason'}" for event in payload.get("events") or []]
    lines += [f"  note: {note}" for note in payload.get("notes") or []]
    lines += [f"  warning: {error}" for error in payload.get("errors") or []]
    if payload.get("outcome") == "refused":
        lines += ["", "A refusal does not disarm the writer. Either a person closes the row with",
                  "  tools/face_cast_control.py --off --actor <name> --reason <text>",
                  "which overwrites on purpose, or the decision standing here is the one to keep."]
    return lines


def _render_close(payload: dict, args) -> None:
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return
    print("\n".join(_close_lines(payload)))


def _revert_batch(conn, args) -> tuple[int, dict]:
    """Take back the cast entries of one named wave; every undo protection stays in force.

    The selection is the batch the operator named, the preview is the default, and the
    decision-by-decision veto lives in ``revert_face_cast_decision``: a cast a person
    changed after the wave is left untouched and only recorded as a conflict.
    """
    from common import face_cast_auto  # only the revert path needs the writer module

    batch_id = args.revert_batch.strip()
    payload: dict = {
        "mode": "revert_batch",
        "batch_id": batch_id,
        "actor": args.actor.strip(),
        "reason": args.reason or "operator_revert",
        "apply": bool(args.apply),
        "flags_changed": False,
        "notes": ["feature flags are untouched; making the writer stop is --off, its own step"],
    }
    try:
        summary = payload["batch"] = face_cast_auto.describe_cast_batch(conn, batch_id)
        if not summary["known"]:
            _rollback(conn)
            payload["status"] = "unknown_batch"
            return EXIT_REVERT_REFUSED, payload
        if not summary["revertible"]:
            _rollback(conn)
            payload["status"] = "already_reverted" if summary["reverted"] else "nothing_applied"
            return EXIT_OK, payload
        report = face_cast_auto.revert_face_cast_batch(
            conn, batch_id, actor=payload["actor"], reason=payload["reason"],
            dry_run=not args.apply)
    except Exception as exc:
        _rollback(conn)
        payload["status"] = "failed"
        payload["error"] = str(exc)
        print(f"The batch could not be reverted: {exc}", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return EXIT_DATABASE, payload
    # A preview must not leave even the conflict notes behind, so it is rolled back
    # whatever the undo path decided to write while reading.
    _commit(conn) if args.apply else _rollback(conn)
    payload.update({
        "status": "applied" if args.apply else "preview",
        "report": report,
        "reverted": report["reverted"],
        "conflicts": report["conflicts"],
    })
    return (EXIT_REVERT_INCOMPLETE if report["conflicts"] else EXIT_OK), payload


_REVERT_MODES = {
    "preview": "preview (dry-run) — nothing was written",
    "applied": "APPLIED — the cast rows were written back",
    "unknown_batch": "refused (dry-run) — the id names no wave, nothing was written",
    "nothing_applied": "refused (dry-run) — the batch applied no cast, nothing was written",
    "already_reverted": "no change (dry-run) — the batch was already reverted",
    "failed": "failed — the transaction was rolled back, nothing was written",
}


def _revert_plan_lines(payload: dict) -> list[str]:
    summary = payload.get("batch") or {}
    outcomes = ", ".join(
        f"{name}={count}" for name, count in sorted((summary.get("outcomes") or {}).items()))
    return [
        f"Batch {payload['batch_id']}" + (f" ({outcomes})" if outcomes else ""),
        f"  audit rows      : {summary.get('rows', 0)}",
        f"  pending revert  : {summary.get('revertible', 0)}",
        f"  already reverted: {summary.get('reverted', 0)}",
        f"  written by      : {', '.join(summary.get('decided_by') or []) or 'unknown'}",
        f"Issued by {payload['actor']}: {payload['reason']}",
        "",
        "Mode: " + _REVERT_MODES.get(payload.get("status"), "requested — outcome unknown"),
    ]


def _revert_result_lines(payload: dict) -> list[str]:
    status = payload.get("status")
    if status == "failed":
        return ["", "Result: FAILED — the database refused the revert, so the transaction was",
                "rolled back and no row of this batch changed. Nothing was retried either."]
    if status == "unknown_batch":
        return ["", "Result: REFUSED — no audit row carries this batch id, so nothing was",
                "reverted and no other batch was taken instead. Check the run id of the wave."]
    if status in {"already_reverted", "nothing_applied"}:
        what = ("every applied row of this batch is already reverted"
                if status == "already_reverted" else "this batch has no applied cast rows")
        return ["", f"Result: nothing to revert — {what}. Re-running is safe.",
                "        The batch was named exactly, so no other batch was considered."]
    report = payload.get("report") or {}
    lines = ["", f"Decisions in scope: {report.get('total', 0)}"]
    for item in report.get("items") or []:
        detail = f" ({item['reason']})" if item.get("reason") else ""
        lines.append(f"  #{item.get('decision_id')} video={item.get('video_id')}: "
                     f"{item.get('status')}{detail}")
    verb = "reverted" if payload.get("status") == "applied" else "would revert"
    lines += ["", f"Result: {report.get('reverted', 0)} {verb}, "
                  f"{report.get('conflicts', 0)} left untouched as conflicts."]
    if report.get("conflicts"):
        lines += ["  A conflict means a person changed that cast after the wave wrote it, or the",
                  "  film carries a manual override: its cast is exactly as that person left it and",
                  "  the audit row keeps outcome='applied' with a revert_conflict note.",
                  "  A human has to decide those; re-running does not overwrite the note's meaning."]
    return lines


def _render_revert(payload: dict, args) -> None:
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return
    lines = _revert_plan_lines(payload) + _revert_result_lines(payload)
    for note in payload.get("notes") or []:
        lines += ["", f"note: {note}"]
    print("\n".join(lines))


def _render(payload: dict, args) -> None:
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return
    lines = _settings_lines(payload)
    if args.off:
        lines += _verdict_lines(payload)
    else:
        lines += ["", "Stopped: " + ("yes" if payload["stopped"] else "no"),
                  *[f"  - {problem}" for problem in payload.get("problems") or []]]
        for note in payload.get("notes") or []:
            lines.append(f"  note: {note}")
    if payload.get("services"):
        lines += ["", "Services:"]
        for name, state in payload["services"].items():
            lines.append(f"  {name}: {state['state']} ({state['detail']})")
    print("\n".join(lines))


def _argument_refusal(args) -> tuple[int, str] | None:
    """Why this request must not reach the database, and which code reports it.

    Every refusal here happens before a connection is opened, so a mistyped command can
    neither read nor change anything.
    """
    if args.revert_batch is not None:
        problem = _batch_ref_problem(args.revert_batch) or (
            None if args.actor.strip() else
            "--revert-batch needs --actor, so every reverted row records who issued it.")
        return (EXIT_REVERT_REFUSED, problem) if problem else None
    if args.supervised_off:
        _expect, problem = _supervised_expectations(args)
        problem = problem or (None if args.actor.strip() else
                              "--supervised-off needs --actor, so the close can be checked "
                              "against the actors the owner authorised.")
        return (EXIT_CLOSE_REFUSED, problem) if problem else None
    if args.off and not args.actor.strip():
        return (EXIT_NOT_STOPPED,
                "--off needs --actor, so the change records who issued it.")
    return None


def main(argv: list[str] | None = None, *, connect=None, resolver_probe=None) -> int:
    args = _build_parser().parse_args(argv)
    refusal = _argument_refusal(args)
    if refusal is not None:
        code, message = refusal
        print(message, file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return code

    connector = connect or _connect
    try:
        conn = connector()
    except Exception as exc:
        print(f"Could not reach the database: {exc}", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return EXIT_DATABASE

    try:
        if args.revert_batch is not None:
            code, payload = _revert_batch(conn, args)
            _render_revert(payload, args)
            return code
        if args.supervised_off:
            code, payload = _supervised_off(conn, args)
            _render_close(payload, args)
            return code
        failed, payload = _apply(conn, args)
        if failed is not None:
            return failed
    finally:
        if hasattr(conn, "close"):
            conn.close()

    if args.check_services:
        probe = resolver_probe or _probe_resolver
        payload["services"] = {
            "resolver": probe(os.environ.get("RESOLVER_PUBLIC_URL", "")),
            "sync": {"state": "unknown",
                     "detail": "a container-level fact; check the sync service, not this tool"},
        }

    _render(payload, args)
    if args.off and not payload.get("stopped"):
        return EXIT_NOT_STOPPED
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
