#!/usr/bin/env python3
"""Run, watch and assess the reversible auto-cast pilot (A58) - database only.

Usage:
    python3 tools/face_cast_pilot.py --status
    python3 tools/face_cast_pilot.py --dry-run --limit 100 --hours 72
    python3 tools/face_cast_pilot.py --enable --max-applies 10 --actor alice \
        --reason "controlled cohort"
    python3 tools/face_cast_pilot.py --evaluate
    python3 tools/face_cast_pilot.py --disable --actor alice

The pilot sits behind every existing lock: it never touches the environment
kill switch, never sets ``auto_mode``/``auto_apply_enabled``, and a fresh
database starts with ``pilot_enabled=false``. Enabling it here only stores the
quota; writes still require all v0.8.16 gates (opt-in, confirmation, gallery,
recheck) and the operator's own flags.

``--enable`` requires ``--max-applies``: a pilot without a hard cap on
successful appends is exactly the uncapped behaviour the gate audit flagged.
``--disable`` removes that cap only - it is NOT a kill switch; if the flags in
the database still say ``auto_mode=auto`` with ``auto_apply_enabled=true``,
writes continue uncapped (``--status`` reports ``auto_still_wanted`` in that
state). To stop writes use the admin panel / ``POST /api/v2/phash-cast/stop``
or set ``auto_mode=off``.
``--dry-run`` runs the same qualification chain as the writer - flags, kill
switch, replay guard and cap state included - over recent stored decisions and
prints aggregate verdicts; no labels, no hand-built catalogue, and nothing is
written (not even counters). ``--hours`` must be 1..8760 and ``--source`` one
of ``all``, ``phash-generation`` or ``queue``.

``--evaluate`` prints the automatic assessment (quota, rejection counters,
audit/undo health) and exits non-zero when the pilot needs attention, so a
cron can watch it without anyone cataloguing films.

This tool connects to the database named by ``DATABASE_URL``/``HUB_DB_URL``
and performs no network calls of its own.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db, face_cast_pilot  # noqa: E402 - the checkout is added to sys.path above
from common.face_cast_auto import dry_run_recent_qualifications  # noqa: E402

EXIT_OK = 0
EXIT_ATTENTION = 2
EXIT_DATABASE = 3


def _connect():
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "").strip()
    if not db_url:
        raise RuntimeError("DATABASE_URL is not set, so the pilot cannot be inspected")
    return db.connect(db_url)


def _print(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True, default=str))
        return
    for line in _render(payload):
        print(line)


def _render(payload: dict) -> list[str]:
    lines: list[str] = []
    pilot = payload.get("pilot") or {}
    audit = payload.get("audit") or {}
    counters = payload.get("rejection_counters") or {}
    lines.append(f"pilot enabled: {bool(pilot.get('pilot_enabled'))}")
    lines.append(f"quota: {pilot.get('pilot_applied_count', 0)} applied"
                 f" / max {pilot.get('pilot_max_applies')}"
                 f" / remaining {pilot.get('pilot_applies_remaining')}")
    if audit:
        lines.append(
            "audit: applied={applied} reverted={reverted} conflicts={revert_conflicts}"
            " blocked={blocked} failed={failed} already_in_cast={already_in_cast}".format(**audit))
    if counters:
        lines.append("rejection counters:")
        lines.extend(f"  {reason}: {count}" for reason, count in counters.items())
    if "verdict" in payload:
        lines.append(f"verdict: {payload['verdict']}")
        lines.extend(f"  - {finding}" for finding in payload.get("findings") or [])
    if "dry_run" in payload:
        report = payload["dry_run"]
        lines.append(f"dry-run: evaluated {report['evaluated']} decisions"
                     f" ({report['skipped_no_identity_rows']} shadow rows without identity skipped)")
        lines.append(f"  by verdict: {report['by_verdict']}")
        lines.append(f"  by reason: {report['by_reason']}")
    return lines


def _status(conn) -> dict:
    return face_cast_pilot.pilot_assessment(conn)


def _dry_run(conn, limit: int, hours: int | None, source: str) -> dict:
    return {"dry_run": dry_run_recent_qualifications(conn, limit=limit, hours=hours,
                                                     source=source)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true", default=True)
    action.add_argument("--dry-run", action="store_true")
    action.add_argument("--enable", action="store_true")
    action.add_argument("--disable", action="store_true")
    action.add_argument("--evaluate", action="store_true")
    parser.add_argument("--max-applies", type=int, default=None)
    parser.add_argument("--reset-count", action="store_true",
                        help="zero pilot_applied_count when (re)configuring the pilot")
    parser.add_argument("--actor", default=None)
    parser.add_argument("--reason", default=None)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--hours", type=int, default=None)
    parser.add_argument("--source", default="all")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        conn = _connect()
    except Exception as exc:
        print(f"database unavailable: {exc}", file=sys.stderr)
        return EXIT_DATABASE

    try:
        with conn:
            if args.enable:
                if args.actor is None or not str(args.actor).strip():
                    print("--enable needs --actor", file=sys.stderr)
                    return EXIT_ATTENTION
                state = face_cast_pilot.apply_pilot_settings(
                    conn,
                    pilot_enabled=True,
                    pilot_max_applies=args.max_applies,
                    reset_applied_count=args.reset_count,
                    actor=str(args.actor).strip(),
                    reason=args.reason,
                )
                payload = {"pilot": state, **face_cast_pilot.pilot_assessment(conn)}
                _print(payload, args.json)
                return EXIT_OK
            if args.disable:
                if args.actor is None or not str(args.actor).strip():
                    print("--disable needs --actor", file=sys.stderr)
                    return EXIT_ATTENTION
                state = face_cast_pilot.apply_pilot_settings(
                    conn,
                    pilot_enabled=False,
                    pilot_max_applies=None,
                    reset_applied_count=False,
                    actor=str(args.actor).strip(),
                    reason=args.reason or "pilot_disabled",
                )
                payload = {"pilot": state, **face_cast_pilot.pilot_assessment(conn)}
                _print(payload, args.json)
                return EXIT_OK
        if args.dry_run:
            report = _dry_run(conn, args.limit, args.hours, args.source)
            _print({**face_cast_pilot.pilot_assessment(conn), **report}, args.json)
            return EXIT_OK
        assessment = _status(conn) if not args.evaluate else face_cast_pilot.pilot_assessment(conn)
        _print(assessment, args.json)
        if args.evaluate and assessment["verdict"] == "attention":
            return EXIT_ATTENTION
        return EXIT_OK
    except ValueError as exc:
        print(f"invalid request: {exc}", file=sys.stderr)
        return EXIT_ATTENTION
    except Exception as exc:
        print(f"pilot inspection failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_DATABASE
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
