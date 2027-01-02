#!/usr/bin/env python3
"""Read-only: what the face-cast auto path really decides, and why nothing more is cast.

Usage:
    python3 tools/face_cast_dry_run.py                        # last 72 h, both sources
    python3 tools/face_cast_dry_run.py --hours 168 --limit 200
    python3 tools/face_cast_dry_run.py --source queue --actual-only
    python3 tools/face_cast_dry_run.py --budget 1500 > /tmp/causes.json

This is the dry-run diagnostic that ships *in the release image*, so an operator can
answer "why is AUTO casting nothing" from the container that already has the database URL,
without a host checkout, without the admin panel and without a second implementation of the
gate. It prints two readings of the same cohort and never mixes them:

* ``actual`` - the supported dry-run result, reused verbatim. With ``auto_mode=off`` it says
  ``mode_off`` for every decision, because that is what auto really takes. The tool never
  flips a mode to make the numbers look interesting.
* ``chain_first_refusal`` / ``co_occurring_causes`` - the gate chain's own first refusal with
  the gates actually run (the mode switch ignored), and then every other finding, including
  the ones the first refusal hides. That is what separates a real identity collision from an
  absent confirmation, a refused consent from a consent row that was never written, and a
  missing fingerprint from a missing film.
* ``no_write_causes`` - the answers that stand *around* the chain, tallied from the real
  verdicts: the operator switch, the once-per-job replay guard, the pilot's cap, a gate of the
  chain, or nothing at all (``would_write``). With ``auto_mode=off`` this is the bucket that
  says why a cohort whose gates all stand open still writes no film.

Counts, not records: ``decisions`` and distinct ``films`` per code, never a film id, job id,
performer name, alias, cast value, token or verification note. A shape check
(``common.face_cast_causes.report_violations``) runs before anything is printed, so a payload
that grew an identifier somewhere refuses to print at all rather than leaking it.

Guarantees:
* the connection is one the server declares read only (``BEGIN READ ONLY``, confirmed with
  ``SHOW transaction_read_only``), every statement passes a guard that refuses a head that is
  not a read, and the transaction is ended with ``ROLLBACK``;
* the consent rows are read without ``FOR SHARE`` - the writer keeps that lock, a preview does
  not need it, and ``data_availability.consent_locks_held`` records the difference;
* no media is fetched, no frame is read, no queue row is filed, no flag or mode is touched,
  no file is written: redirect stdout if you want to keep a report;
* cost is bounded by ``--limit`` (the cohort clamp the supported dry-run already uses) and
  ``--budget`` (every read the run makes, the reused dry-run and the window census included).
  The ledger counts the statements this run really sends, each booked before it is issued, and
  the connection the diagnostics read through is the meter - so a helper nested inside the
  reused dry-run cannot spend a read the caller never granted. A run that stopped early says so
  in ``truncated`` and marks the section it could not afford unread, rather than presenting a
  fragment - or a zero it never measured - as a cohort.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common import face_cast_auto as auto  # noqa: E402
from common import face_cast_causes as causes  # noqa: E402
from common import face_moment_gain as gain  # noqa: E402
from tools.report_face_moment_gain import ReadOnlyConn  # noqa: E402

PURPOSE = "face-cast-dry-run"


def _db_url(raw: str | None) -> str:
    url = (raw or os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "").strip()
    if not url:
        raise SystemExit("No database URL: pass --db-url or set DATABASE_URL")
    return url


def _statement_heads(heads: list[str]) -> dict[str, int]:
    """Counts per statement head, so the read-only claim is checkable from the output."""
    out: dict[str, int] = {}
    for head in heads:
        key = head.split(" ", 1)[0]
        out[key] = out.get(key, 0) + 1
    return out


def _server_declares_read_only(conn: Any) -> str:
    """Ask the server, through the same guard the whole run went through."""
    return str(conn.execute("SHOW transaction_read_only").fetchone()[0] or "").lower()


def _error_code(exc: BaseException) -> str:
    """The exception class as a code: a report carries codes, never prose."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", type(exc).__name__).lower().strip("_")


def _error_origin(exc: BaseException) -> str:
    """The innermost function that was running, so a refused run is still locatable.

    Python identifiers only - a driver message can quote the statement it failed on, and a
    statement can name a film, so the frame is the half that is safe to print.
    """
    for frame in reversed(traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []):
        name = re.sub(r"[^a-z0-9_]+", "_", str(frame.name).lower()).strip("_")
        if name:
            return name[:64]
    return "unknown"


def build(args) -> dict[str, Any]:
    """One read-only session, one report, and the proof that the session stayed read only."""
    prologue: list[str] = []
    guarded: ReadOnlyConn | None = None
    session_is_read_only = False
    rollback_error: str | None = None
    try:
        # Inside the try on purpose. A URL that will not parse or a database that will not
        # answer is a finding the operator has to read as a report; printed as a traceback it
        # is prose, and this tool's own rule is that nothing but codes leaves the process.
        conn = gain.read_only_session(db, _db_url(args.db_url), purpose=PURPOSE,
                                      on_statement=prologue.append)
        guarded = ReadOnlyConn(conn)
        # Only true once the helper returned, which is only once the server said "on".
        session_is_read_only = True
        report = causes.cohort_cause_diagnostics(
            guarded, limit=args.limit, hours=args.hours, source=args.source,
            max_queries=args.budget, walk=not args.actual_only,
        )
        # Asked while the session is still open: after the finally ends it, the server has
        # no transaction left to declare anything about.
        report["read_only"] = _server_declares_read_only(guarded) == "on"
        # The server's answer is the run's verdict: a session that turned out not to be
        # read-only fails the command instead of reporting itself as a success.
        report["ok"] = report["read_only"]
    except Exception as exc:
        # Class name and frame only: see ``_error_origin``. ``reads_completed`` says how far
        # the run got, which is the difference between a bad connection and a bad report.
        report = {"schema": causes.REPORT_SCHEMA, "ok": False, "mode": "error",
                  "error": _error_code(exc), "error_origin": _error_origin(exc),
                  "reads_completed": len(guarded.statements) if guarded else 0,
                  "writes": False,
                  # A run that never opened a session never had a read-only transaction to
                  # claim; only a refused *report* inside a live session keeps the promise.
                  "read_only": session_is_read_only}
    finally:
        if guarded is not None:
            # Ending the transaction is the run's last read, and a connection that died during
            # the diagnostics can refuse it. Left to propagate, that one failure would turn a
            # report into a traceback - the thing this tool promises not to do - so it is
            # recorded instead. The helper closes the session on its way out either way.
            try:
                gain.close_session(guarded)
            except Exception as exc:
                rollback_error = _error_code(exc)
    # Recorded after the rollback, so the statement list is the whole session and the
    # read-only transaction is shown ending rather than being assumed to have ended.
    statements = [*prologue, *(guarded.statements if guarded else [])]
    report["execution"] = {
        "statements_total": len(statements),
        "statements_guarded": len(guarded.statements) if guarded else 0,
        "statement_heads": _statement_heads(statements),
    }
    if guarded is not None:
        # Only a session that existed had an end to confirm; a run that never connected says
        # nothing about one.
        report["execution"]["rollback"] = "failed" if rollback_error else "confirmed"
    if rollback_error:
        report["execution"]["rollback_error"] = rollback_error
        if report.get("ok") is True:
            # The reads this run sent were inside a server-declared read-only transaction, but
            # whether the server ever saw it end is no longer known, so the run stops calling
            # itself a success. An earlier finding keeps its own error code.
            report["ok"] = False
            report["mode"] = "error"
            report["error"] = f"rollback_{rollback_error}"
            report["error_origin"] = "close_session"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=100,
                        help=f"Decisions in the cohort (1-{causes.MAX_CAUSE_DECISIONS})")
    parser.add_argument("--hours", type=int, default=72,
                        help=f"Look-back window (1-{auto.MAX_DRY_RUN_HOURS})")
    parser.add_argument("--source", default="all",
                        choices=sorted(auto._DRY_RUN_SOURCES | {"all"}),
                        help="Restrict the cohort to one decision origin")
    parser.add_argument("--budget", type=int, default=causes.DEFAULT_QUERY_BUDGET,
                        help=f"Diagnostic reads before stopping (1-{causes.MAX_QUERY_BUDGET})")
    parser.add_argument("--actual-only", action="store_true",
                        help="Skip the cause walk and report only the real dry-run result")
    parser.add_argument("--db-url", help="Database URL (defaults to DATABASE_URL)")
    args = parser.parse_args(argv)
    args.limit = max(1, min(int(args.limit), causes.MAX_CAUSE_DECISIONS))
    args.budget = max(1, min(int(args.budget), causes.MAX_QUERY_BUDGET))

    report = build(args)
    printed = causes.guard_report(report)
    print(json.dumps(printed, sort_keys=True, default=str))
    return 0 if printed.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
