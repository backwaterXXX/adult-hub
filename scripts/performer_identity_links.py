#!/usr/bin/env python3
"""Operator surface for id-level cross-provider identity links (alias-fix-2512).

The face-cast alias gate can only explain a conflict when a *durable* record
says two catalogue rows are one identity. Those records live in
``performer_identity_links`` and this script is how a human gets, checks and
retires them:

* ``stats``   - how much proof exists and what the gate would do with it
  (aggregates only, both with and without link attribution);
* ``acquire`` - read-only look at the claims the persisted provider payloads and
  merge journal support right now, with provenance counts per origin;
* ``record``  - store those claims as ``proposed`` candidates; a candidate proves
  nothing and is never read by a gate;
* ``confirm`` - promote one *existing* candidate to ``confirmed``, the only state
  the gate trusts. Needs ``--apply`` and a named ``--actor``;
* ``retract`` - withdraw a live claim, which returns the pair to blocking.

Nothing here merges rows, renames a performer, edits a cast, or relaxes any gate
other than by storing the evidence a gate may later attribute. Confirmation is
per pair and by name of the operator, so history stays attributable.

Usage:
  python3 scripts/performer_identity_links.py stats
  python3 scripts/performer_identity_links.py acquire
  python3 scripts/performer_identity_links.py record
  python3 scripts/performer_identity_links.py confirm \\
      --left stashdb:alice --right fansdb:900 --actor admin --apply
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from common import db
from common.performer_identity_conflicts import IDENTITY_LINK_EVIDENCE_FLAG
from common.performer_identity_links import (
    LINK_TABLE,
    assertion_stats,
    collect_link_assertions,
    confirm_link,
    link_counters,
    record_assertions,
    retract_link,
    table_exists,
)

STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "1s"


def _database_url() -> str:
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    return url


def _open_read_only(conn: Any) -> None:
    conn.execute("BEGIN TRANSACTION READ ONLY")
    conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
    conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
    if str(conn.execute("SHOW transaction_read_only").fetchone()[0]) != "on":
        raise SystemExit("refusing to continue: transaction is not read-only")


def _require_table(conn: Any) -> None:
    if not table_exists(conn, LINK_TABLE):
        raise SystemExit(
            f"{LINK_TABLE} is missing: apply migrations before using identity links")


def _read_report(conn: Any, *, limit: int) -> dict:
    """Aggregates for ``stats``/``acquire``; no names, no unit rows."""
    from scripts.identity_links_dryrun import live_gate_view, load_auto_targets

    targets = load_auto_targets(conn)
    return {
        "link_table": link_counters(conn),
        "acquirable": assertion_stats(conn, limit=limit),
        "gate": {"without_links": live_gate_view(conn, targets, use_links=False),
                 "with_links": live_gate_view(conn, targets, use_links=True)},
        "flag": IDENTITY_LINK_EVIDENCE_FLAG,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db-url", default=None, help="PostgreSQL DSN (default: DATABASE_URL)")
    parser.add_argument("--limit", type=int, default=4000,
                        help="cap on payload rows scanned by acquire/record")
    parser.add_argument("--actor", default=None, help="operator name for --apply writes")
    parser.add_argument("--apply", action="store_true", help="allow writes (default: dry run)")
    parser.add_argument("--left", default=None, help="catalogue row id (confirm/retract)")
    parser.add_argument("--right", default=None, help="catalogue row id (confirm/retract)")
    parser.add_argument("command", choices=("stats", "acquire", "record", "confirm", "retract"))
    args = parser.parse_args(argv)

    conn = db.connect(args.db_url or _database_url())
    try:
        _require_table(conn)
        if args.command in ("stats", "acquire"):
            _open_read_only(conn)
            report = _read_report(conn, limit=args.limit)
            conn.rollback()
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.command == "record":
            assertions = collect_link_assertions(conn, limit=args.limit)
            stats = record_assertions(conn, assertions, actor=args.actor,
                                      dry_run=not args.apply)
            if args.apply:
                conn.commit()
            else:
                conn.rollback()
            print(json.dumps({"mode": "write" if args.apply else "dry_run",
                              "assertions": len(assertions), **stats},
                             indent=2, sort_keys=True))
            return 0
        if not args.left or not args.right:
            raise SystemExit(f"{args.command} needs --left and --right row ids")
        if not args.actor:
            raise SystemExit(f"{args.command} needs --actor")
        if not args.apply:
            print(json.dumps({"mode": "dry_run", "command": args.command,
                              "hint": "add --apply to write"}, indent=2, sort_keys=True))
            return 0
        if args.command == "confirm":
            result = confirm_link(conn, args.left, args.right, actor=args.actor)
        else:
            result = retract_link(conn, args.left, args.right, actor=args.actor)
        conn.commit()
        print(json.dumps({"mode": "write", "command": args.command, **result},
                         indent=2, sort_keys=True))
        if args.command == "confirm" and not result["confirmed"]:
            # Exit non-zero when nothing was promoted, so a scripted review
            # cannot read a silent refusal as success.
            return 1
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
