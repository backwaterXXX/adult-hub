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
  ``--budget`` (the diagnostic's own reads). A run that stopped early says so in ``truncated``
  instead of presenting a fragment as a cohort.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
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


def _idle(conn: Any) -> bool:
    """Whether the session really left no transaction behind, read before it closes."""
    status = str(getattr(getattr(conn, "info", None), "transaction_status", "")).lower()
    return status.endswith("idle")


def build(args) -> dict[str, Any]:
    """One read-only session, one report, and the proof that the session stayed read only."""
    conn = gain.read_only_session(db, _db_url(args.db_url), purpose=PURPOSE)
    guarded = ReadOnlyConn(conn)
    try:
        report = causes.cohort_cause_diagnostics(
            guarded, limit=args.limit, hours=args.hours, source=args.source,
            max_queries=args.budget, walk=not args.actual_only,
        )
        # Read while the session is still open: after the finally closes it, even
        # ``conn.info`` is an error, and an error here would hide a good report.
        report["execution"] = {
            "statements_guarded": len(guarded.statements),
            "statement_heads": _statement_heads(guarded.statements),
            "session_idle_after_run": _idle(conn),
        }
        report["ok"] = True
    except Exception as exc:
        # A class name only: driver errors quote the statement they failed on, and a
        # statement can carry a film id.
        report = {"schema": causes.REPORT_SCHEMA, "ok": False, "mode": "error",
                  "error": type(exc).__name__, "writes": False, "read_only": True}
    finally:
        gain.close_session(guarded)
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
