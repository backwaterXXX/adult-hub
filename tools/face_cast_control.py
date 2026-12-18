#!/usr/bin/env python3
"""Read, or switch off, scheduled face analysis and automatic cast writes.

Usage:
    python3 tools/face_cast_control.py --status
    python3 tools/face_cast_control.py --off --actor alice
    python3 tools/face_cast_control.py --off --actor alice --reason "wrong cast" --json

Without ``--off`` this tool only reads: the stored settings row, the values the
workers would actually use (environment gates and the row together), the scheduler
rows that can start face analysis, the recent change history and the jobs that are
queued or running right now.

``--off`` records the stopped state (no scheduled frame extraction, no automatic
cast writes, manual review only) together with the operator name, then reads the
settings again and reports the *effective* result. It exits non-zero when the
feature would still run, so a stop that did not take effect is never reported as
success. Running it twice is safe: the second run writes the same values and keeps
the earlier history.

There is no option that turns anything on. Enabling face analysis stays a
configuration decision, made outside this tool.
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
    parser.add_argument("--actor", default="", help="Who issued --off (required with --off)")
    parser.add_argument("--reason", default="", help="Short reason stored with the change")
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
        if hasattr(conn, "rollback"):
            conn.rollback()
        print(f"The stop could not be written: {exc}", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return EXIT_DATABASE, {}
    if hasattr(conn, "commit"):
        conn.commit()
    return None, payload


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


def main(argv: list[str] | None = None, *, connect=None, resolver_probe=None) -> int:
    args = _build_parser().parse_args(argv)
    if args.off and not args.actor.strip():
        print("--off needs --actor, so the change records who issued it.", file=sys.stderr)
        return EXIT_NOT_STOPPED

    connector = connect or _connect
    try:
        conn = connector()
    except Exception as exc:
        print(f"Could not reach the database: {exc}", file=sys.stderr)
        print("Nothing was changed.", file=sys.stderr)
        return EXIT_DATABASE

    try:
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
