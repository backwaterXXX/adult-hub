#!/usr/bin/env python3
"""Sort the proposal queue by rule, and undo what an automatic decision wrote.

Usage:
    python3 tools/catalog_automation.py --stats
    python3 tools/catalog_automation.py --rules
    python3 tools/catalog_automation.py --limit 200                  # dry run
    python3 tools/catalog_automation.py --apply --limit 200
    python3 tools/catalog_automation.py --rule auto_apply.confirmed_scene_credit
    python3 tools/catalog_automation.py --rule auto_apply.confirmed_scene_credit --apply --limit 25
    python3 tools/catalog_automation.py --disable defer.stale_audit
    python3 tools/catalog_automation.py --enable  defer.stale_audit
    python3 tools/catalog_automation.py --revert 41                  # dry run
    python3 tools/catalog_automation.py --revert 41 --apply --force
    python3 tools/catalog_automation.py --correct-cast --limit 200   # dry run
    python3 tools/catalog_automation.py --correct-cast --apply --limit 200
    python3 tools/catalog_automation.py --archive-optional --limit 200
    python3 tools/catalog_automation.py --archive-optional --apply --limit 200
    python3 tools/catalog_automation.py --archive-optional --after '...'
    python3 tools/catalog_automation.py --revert-batch triage-... --apply
    python3 tools/catalog_automation.py --dry-run-candidates
    python3 tools/catalog_automation.py --policy-summary
    python3 tools/catalog_automation.py --stop --actor alice --reason "emergency"
    python3 tools/catalog_automation.py --resume --actor alice
    python3 tools/catalog_automation.py --status
    python3 tools/catalog_automation.py --scheduler-scope
    python3 tools/catalog_automation.py --set-scheduler-scope auto_apply.confirmed_scene_credit --apply --actor alice
    python3 tools/catalog_automation.py --clear-scheduler-scope --apply --actor alice

The run is the same function the sync pass calls, so a manual run and a scheduled
one behave identically. ``--apply`` is required for anything that writes: the
default is a dry run that reports exactly the decisions it would have taken. A
revert restores the value the automation replaced and refuses when somebody has
edited the film since - ``--force`` is the deliberate exception. Optional
suggestions are archived as policy history, not treated as human rejections; the
same command can preview, resume by cursor, and revert an old-suggestion batch.

``--rule`` isolates the pass to the rules named: only the stages those rules own run,
and every other stage reports ``skipped: outside_rule_scope`` in the same output, so a
bounded batch of one rule cannot move another automation's rows or cursors. Without
``--rule`` the pass is exactly the scheduled one.

``--set-scheduler-scope`` is the same isolation, but stored: it is what the sync daemon's
schedule slot and the library-sync stage read back on every cycle, so a restart keeps the
scope instead of returning to the general policy. A stored scope that cannot be honoured
(unknown rule, empty list, unreadable row) stops the scheduled pass and says so; it never
widens the pass as a fallback. A scoped pass also carries a queue position, so a page full
of rows it must not decide is stepped over rather than re-read on every cycle.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common import automation  # noqa: E402


def _connect() -> db.Connection:
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    return db.connect(db_url)


def _emit(payload: dict) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def _cmd_stop(conn, args) -> int:
    from common import catalog_automation_control as control

    try:
        with conn:
            state = control.set_stop_state(
                conn, True, actor=args.actor, reason=args.reason or "emergency_stop")
    except Exception as exc:
        _emit({"ok": False, "mode": "stop", "error": type(exc).__name__,
               "detail": str(exc)[:200]})
        return 3
    ok, problems, status = control.verify_stopped(conn)
    _emit({"ok": ok, "mode": "stop", "stopped": ok, "state": state,
           "status": status, "problems": problems})
    return 0 if ok else 2


def _cmd_resume(conn, args) -> int:
    from common import catalog_automation_control as control

    try:
        with conn:
            state = control.set_stop_state(
                conn, False, actor=args.actor, reason=args.reason or "resume")
        status = control.status_summary(conn)
    except Exception as exc:
        _emit({"ok": False, "mode": "resume", "error": type(exc).__name__,
               "detail": str(exc)[:200]})
        return 3
    ok = not status.get("error") and not status.get("effective_stopped")
    _emit({"ok": ok, "mode": "resume", "stopped": bool(status.get("effective_stopped")),
           "state": state, "status": status})
    return 0 if ok else (3 if status.get("error") else 2)


def _cmd_scheduler_scope(conn, args) -> int:
    """Report, bind, or release the scope the scheduled catalog pass must keep.

    The scope is a stored row, not a flag on one command: it is what the sync daemon and
    the library-sync stage read back on every cycle, so a restart cannot quietly return
    them to the general policy. Writing it needs ``--apply``; reading it never writes.
    """
    from common import catalog_automation_control as control

    declaring = bool(args.set_scheduler_scope)
    clearing = bool(args.clear_scheduler_scope)
    if declaring and clearing:
        _emit({"ok": False, "mode": "scheduler_scope",
               "error": "--set-scheduler-scope and --clear-scheduler-scope are opposites"})
        return 2
    if not declaring and not clearing:
        with conn:
            summary = control.scope_summary(conn)
        _emit({"ok": not summary.get("error"), "mode": "scheduler_scope", "scope": summary,
               "applied": False})
        return 0 if not summary.get("error") else 3
    if not args.apply:
        _emit({"ok": False, "mode": "scheduler_scope", "applied": False,
               "error": "changing the scheduler scope needs --apply",
               "would_write": (sorted({str(rule_id).strip()
                                       for rule_id in args.set_scheduler_scope})
                               if declaring else "cleared")})
        return 2
    try:
        with conn:
            state = (control.set_scheduler_scope(conn, args.set_scheduler_scope,
                                                 actor=args.actor)
                     if declaring else control.clear_scheduler_scope(conn, actor=args.actor))
            summary = control.scope_summary(conn)
    except Exception as exc:
        _emit({"ok": False, "mode": "scheduler_scope", "applied": bool(args.apply),
               "error": type(exc).__name__, "detail": str(exc)[:200]})
        return 2
    _emit({"ok": not summary.get("error"), "mode": "scheduler_scope", "applied": True,
           "declared": bool(state.get("declared")), "state": state, "scope": summary})
    return 0 if not summary.get("error") else 3


def _cmd_status(conn, args) -> int:
    from common import catalog_automation_control as control

    status = control.status_summary(conn)
    ok = not status.get("error")
    _emit({"ok": ok, "mode": "status", "status": status})
    return 0 if ok else 3


def _cmd_stats(conn, args) -> int:
    with conn:
        automation.ensure_rules(conn)
        payload = automation.automation_stats(conn, hours=args.hours)
    _emit({"ok": True, "mode": "stats", **payload})
    return 0


def _cmd_rules(conn, args) -> int:
    with conn:
        automation.ensure_rules(conn)
        stored = automation.load_rules(conn)
    rules = [{**entry, "enabled": stored.get(entry["rule_id"], {}).get("enabled", True)}
             for entry in automation.rule_catalog()]
    _emit({"ok": True, "mode": "rules", "rules": rules})
    return 0


def _cmd_switch(conn, args) -> int:
    results = []
    with conn:
        automation.ensure_rules(conn)
        for rule_id in args.disable:
            results.append(automation.set_rule_enabled(conn, rule_id, False))
        for rule_id in args.enable:
            results.append(automation.set_rule_enabled(conn, rule_id, True))
    unknown = [item for item in results if not item.get("found")]
    _emit({"ok": not unknown, "mode": "switch", "results": results,
           "unknown": [item.get("rule_id") for item in unknown]})
    return 0 if not unknown else 2


def _cmd_policy_summary(conn, args) -> int:
    from common.proposal_policy import policy_summary

    with conn:
        payload = policy_summary(conn)
    _emit({"ok": True, "mode": "policy_summary", **payload})
    return 0


def _cmd_dry_run_candidates(conn, args) -> int:
    from common.autonomy_analysis import dry_run_summary

    with conn:
        payload = dry_run_summary(conn, limit=args.limit)
        conn.rollback()
    _emit({"ok": True, **payload})
    return 0


def _cmd_archive_optional(conn, args) -> int:
    from common.proposal_policy import triage_old_suggestions

    with conn:
        report = triage_old_suggestions(
            conn, dry_run=not args.apply, limit=args.limit, after=args.after,
            batch_id=args.batch_id, source=args.source)
        if not args.apply:
            conn.rollback()
    _emit({"ok": True, "mode": "archive_optional", **report})
    return 0


def _cmd_revert_batch(conn, args) -> int:
    from common.proposal_policy import revert_archived_batch

    with conn:
        report = revert_archived_batch(
            conn, args.revert_batch, dry_run=not args.apply, actor=args.actor)
        if not args.apply:
            conn.rollback()
    _emit({"ok": True, "mode": "revert_batch", **report})
    return 0


def _cmd_correct_cast(conn, args) -> int:
    from common.cast_corrections import correct_confirmed_cast_spellings

    with conn:
        report = correct_confirmed_cast_spellings(
            conn, dry_run=not args.apply, limit=args.limit,
            after_id=args.after, actor=args.actor)
        if not args.apply:
            conn.rollback()
    _emit({"ok": True, "mode": "correct_cast", **report})
    return 0


def _cmd_revert(conn, args) -> int:
    with conn:
        report = automation.revert_decision(
            conn, args.revert, dry_run=not args.apply, actor=args.actor,
            force=bool(args.force))
        if not args.apply:
            conn.rollback()
    _emit({"ok": bool(report.get("ok")), "mode": "revert",
           "applied": bool(args.apply), **report})
    return 0 if report.get("ok") else 1


def _cmd_run(conn, args) -> int:
    with conn:
        automation.ensure_rules(conn, args.rule or None)
        report = automation.run_with_advisory_lock(
            conn, dry_run=not args.apply, limit=args.limit, actor=args.actor,
            rule_ids=args.rule or None)
        if not args.apply:
            conn.rollback()
    refused = bool(report.get("scope_refused"))
    _emit({"ok": not refused, "applied": bool(args.apply), **report})
    return 2 if refused else 0


def _dispatch(conn, args) -> int:
    commands = (
        ("--stop", bool(args.stop), _cmd_stop),
        ("--resume", bool(args.resume), _cmd_resume),
        ("--status", bool(args.status), _cmd_status),
        ("--scheduler-scope", bool(args.scheduler_scope or args.set_scheduler_scope
                                   or args.clear_scheduler_scope), _cmd_scheduler_scope),
        ("--stats", bool(args.stats), _cmd_stats),
        ("--rules", bool(args.rules), _cmd_rules),
        ("--enable/--disable", bool(args.disable or args.enable), _cmd_switch),
        ("--policy-summary", bool(args.policy_summary), _cmd_policy_summary),
        ("--dry-run-candidates", bool(args.dry_run_candidates), _cmd_dry_run_candidates),
        ("--archive-optional", bool(args.archive_optional), _cmd_archive_optional),
        ("--revert-batch", bool(args.revert_batch), _cmd_revert_batch),
        ("--correct-cast", bool(args.correct_cast), _cmd_correct_cast),
        ("--revert", args.revert is not None, _cmd_revert),
    )
    for flag, selected, handler in commands:
        if not selected:
            continue
        if args.rule:
            # A scope that another command quietly ignores would report a bounded run
            # that wrote whatever it likes, so the combination is refused instead.
            _emit({"ok": False, "mode": "scope_refused",
                   "error": f"--rule cannot be combined with {flag}: that command"
                            " has its own scope",
                   "requested_rule_ids": args.rule})
            return 2
        return handler(conn, args)
    return _cmd_run(conn, args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stats", action="store_true", help="Report the last week")
    parser.add_argument("--rules", action="store_true", help="List the rule registry")
    parser.add_argument("--apply", action="store_true", help="Write the decisions")
    parser.add_argument("--limit", type=int, default=automation.DEFAULT_BATCH)
    parser.add_argument("--rule", action="append", default=[],
                        help="Run ONLY this rule (repeatable): the decision loop is narrowed"
                             " to it and the pass skips the stages it does not own - no"
                             " spelling corrections, no legacy policy triage")
    parser.add_argument("--hours", type=int, default=168)
    parser.add_argument("--disable", action="append", default=[],
                        help="Switch a rule off (repeatable)")
    parser.add_argument("--enable", action="append", default=[],
                        help="Switch a rule on (repeatable)")
    parser.add_argument("--revert", type=int, default=None,
                        help="Revert one automatic decision id (including a cast correction)")
    parser.add_argument("--force", action="store_true",
                        help="Revert even where the film was edited afterwards")
    parser.add_argument("--correct-cast", action="store_true",
                        help="Preview confirmed canonical cast spelling corrections")
    parser.add_argument("--archive-optional", action="store_true",
                        help="Preview old optional suggestions to archive as policy history")
    parser.add_argument("--source", choices=("all", "video_proposals", "video_cast_proposals"),
                        default="all", help="Queue for --archive-optional")
    parser.add_argument("--after", default=None,
                        help="Resume cursor returned by a previous bounded batch")
    parser.add_argument("--batch-id", default=None,
                        help="Explicit triage batch id for preview/apply/revert")
    parser.add_argument("--revert-batch", default=None,
                        help="Preview or revert a policy archive batch by its batch id")
    parser.add_argument("--dry-run-candidates", action="store_true",
                        help="Read-only R3-R5 candidates: typos, profile merges, exact copies")
    parser.add_argument("--policy-summary", action="store_true",
                        help="Count policy archives, pending work, and human decisions")
    parser.add_argument("--stop", action="store_true",
                        help="Stop all automatic catalog automation writes reversibly")
    parser.add_argument("--resume", action="store_true",
                        help="Resume catalog automation writes after --stop")
    parser.add_argument("--status", action="store_true",
                        help="Show the emergency stop state and in-flight automation work")
    parser.add_argument("--reason", default=None,
                        help="Audit reason recorded with --stop or --resume")
    parser.add_argument("--scheduler-scope", action="store_true",
                        help="Show the rule scope the scheduled pass must keep (read-only)")
    parser.add_argument("--set-scheduler-scope", action="append", default=[],
                        metavar="RULE_ID",
                        help="Bind the scheduled pass to RULE_ID until --clear-scheduler-scope"
                             " (needs --apply); a broken scope stops the pass instead of"
                             " falling back to the general policy")
    parser.add_argument("--clear-scheduler-scope", action="store_true",
                        help="Release the stored scheduler scope (needs --apply)")
    parser.add_argument("--actor", default="cli")
    args = parser.parse_args(argv)
    conn = _connect()
    try:
        return _dispatch(conn, args)
    finally:
        conn.close()

if __name__ == "__main__":
    raise SystemExit(main())
