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
* ``retract`` - withdraw one reading of a pair (``--polarity``, default
  ``supports``), which returns the pair to blocking on its own merits and leaves
  the opposite reading untouched. The retired claim is not re-proposed later, and
  a claim for the same reading cannot be confirmed after a retraction. An optional
  ``--reason`` says why, and lands in the row's history next to the actor and the
  instant;
* ``reinstate`` - undo a retraction that was made in error. Needs ``--apply``, a
  named ``--actor`` and a ``--reason``, which is written to the row's history. One
  call reverses one standing retraction of the reading, newest first, so a pair
  withdrawn twice needs this call twice before it can be confirmed again - and a
  reversal never bypasses a retraction that still stands. The reading comes back as a
  ``proposed`` candidate, never as proof: where no claim carries the reading the
  reversed row becomes it, and where one already does - the table allows one live claim
  per reading - the reversal is written on the withdrawal it consumed, which stays
  retracted. Either way the pair has to be confirmed again by hand, so a reversal cannot
  resurrect a withdrawn decision on its own.

Nothing here merges rows, renames a performer, edits a cast, or relaxes any gate
other than by storing the evidence a gate may later attribute. Confirmation is
per pair and by name of the operator, so history stays attributable. Every write
path takes the same table lock before it reads the decision history, so a replay
and a retraction cannot both act on the state from before the other committed.

Usage:
  python3 scripts/performer_identity_links.py stats
  python3 scripts/performer_identity_links.py acquire
  python3 scripts/performer_identity_links.py record
  python3 scripts/performer_identity_links.py confirm \\
      --left stashdb:alice --right fansdb:900 --actor admin --apply
  python3 scripts/performer_identity_links.py reinstate \\
      --left stashdb:alice --right fansdb:900 --actor admin \\
      --reason "retracted the wrong pair" --apply
  python3 scripts/performer_identity_links.py retract \\
      --left stashdb:alice --right fansdb:900 --actor admin \\
      --reason "one scene credits both as two people" --apply
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from common import db
from common.performer_identity_conflicts import (
    BOUND_ALIAS_SCOPE_FLAG,
    IDENTITY_LINK_EVIDENCE_FLAG,
)
from common.performer_identity_links import (
    LINK_TABLE,
    POLARITIES,
    POLARITY_SUPPORTS,
    assertion_stats,
    collect_link_assertions,
    confirm_link,
    link_counters,
    record_assertions,
    reinstate_link,
    retract_link,
    table_exists,
)

STATEMENT_TIMEOUT = "30s"
LOCK_TIMEOUT = "1s"
REVIEW_COMMANDS = ("confirm", "retract", "reinstate")
# What each review command had to change for the call to have meant anything.
REVIEW_OUTCOME = {"confirm": "confirmed", "retract": "retracted", "reinstate": "reinstated"}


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
    from scripts.identity_links_dryrun import live_gate_views, load_auto_targets

    targets = load_auto_targets(conn)
    return {
        "link_table": link_counters(conn),
        "acquirable": assertion_stats(conn, limit=limit),
        "gate": live_gate_views(conn, targets),
        "flags": [IDENTITY_LINK_EVIDENCE_FLAG, BOUND_ALIAS_SCOPE_FLAG],
    }


def _review_action(conn: Any, args: argparse.Namespace) -> dict:
    """Run one pair decision, with the reading named on the command."""
    if args.command == "confirm":
        return confirm_link(conn, args.left, args.right, actor=args.actor,
                            dry_run=not args.apply)
    if args.command == "retract":
        return retract_link(conn, args.left, args.right, actor=args.actor,
                            reason=args.reason, polarity=args.polarity,
                            dry_run=not args.apply)
    return reinstate_link(conn, args.left, args.right, actor=args.actor, reason=args.reason,
                          polarity=args.polarity, dry_run=not args.apply)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db-url", default=None, help="PostgreSQL DSN (default: DATABASE_URL)")
    parser.add_argument("--limit", type=int, default=4000,
                        help="cap on payload rows scanned by acquire/record")
    parser.add_argument("--actor", default=None, help="operator name for --apply writes")
    parser.add_argument("--apply", action="store_true", help="allow writes (default: dry run)")
    parser.add_argument("--left", default=None,
                        help="catalogue row id (confirm/retract/reinstate)")
    parser.add_argument("--right", default=None,
                        help="catalogue row id (confirm/retract/reinstate)")
    parser.add_argument("--reason", default=None,
                        help="why the reading was withdrawn (retract) or why the "
                             "withdrawal was wrong (reinstate)")
    parser.add_argument("--polarity", default=POLARITY_SUPPORTS,
                        choices=sorted(POLARITIES),
                        help="which reading retract/reinstate acts on (default: supports)")
    parser.add_argument("command", choices=("stats", "acquire", "record", *REVIEW_COMMANDS))
    args = parser.parse_args(argv)
    args.reason = str(args.reason or "").strip()

    conn = db.connect(args.db_url or _database_url())
    try:
        if not args.apply or args.command in ("stats", "acquire"):
            _open_read_only(conn)
        _require_table(conn)
        if args.command in ("stats", "acquire"):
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
        missing = [flag for flag, value in (("--left", args.left), ("--right", args.right),
                                            ("--actor", args.actor)) if not value]
        if args.command == "reinstate" and not args.reason:
            missing.append("--reason")
        if missing:
            raise SystemExit(f"{args.command} needs {' and '.join(missing)}")
        try:
            result = _review_action(conn, args)
        except ValueError as exc:
            # A rejected pair is a report with a non-zero code, not a traceback an
            # operator has to read and handle by hand.
            conn.rollback()
            print(json.dumps({"mode": "write" if args.apply else "dry_run",
                              "command": args.command, "error": str(exc)},
                             indent=2, sort_keys=True))
            return 2
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
        print(json.dumps({"mode": "write" if args.apply else "dry_run",
                          "command": args.command, **result}, indent=2, sort_keys=True))
        if args.apply and not result.get(REVIEW_OUTCOME[args.command]):
            # Exit non-zero when nothing changed, so a scripted review cannot read a
            # silent refusal - blocked, already applied, or an empty pair - as success.
            return 1
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
