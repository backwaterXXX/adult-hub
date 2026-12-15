#!/usr/bin/env python3
"""Sort the proposal queue by rule, and undo what an automatic decision wrote.

Usage:
    python3 tools/catalog_automation.py --stats
    python3 tools/catalog_automation.py --rules
    python3 tools/catalog_automation.py --limit 200                  # dry run
    python3 tools/catalog_automation.py --apply --limit 200
    python3 tools/catalog_automation.py --disable defer.stale_audit
    python3 tools/catalog_automation.py --enable  defer.stale_audit
    python3 tools/catalog_automation.py --revert 41                  # dry run
    python3 tools/catalog_automation.py --revert 41 --apply --force

The run is the same function the sync pass calls, so a manual run and a scheduled
one behave identically. ``--apply`` is required for anything that writes: the
default is a dry run that reports exactly the decisions it would have taken. A
revert restores the value the automation replaced and refuses when somebody has
edited the film since - ``--force`` is the deliberate exception.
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stats", action="store_true", help="Report the last week")
    parser.add_argument("--rules", action="store_true", help="List the rule registry")
    parser.add_argument("--apply", action="store_true", help="Write the decisions")
    parser.add_argument("--limit", type=int, default=automation.DEFAULT_BATCH)
    parser.add_argument("--rule", action="append", default=[],
                        help="Only act on this rule id (repeatable)")
    parser.add_argument("--hours", type=int, default=168)
    parser.add_argument("--disable", action="append", default=[],
                        help="Switch a rule off (repeatable)")
    parser.add_argument("--enable", action="append", default=[],
                        help="Switch a rule on (repeatable)")
    parser.add_argument("--revert", type=int, default=None,
                        help="Revert one automatic decision id")
    parser.add_argument("--force", action="store_true",
                        help="Revert even where the film was edited afterwards")
    parser.add_argument("--actor", default="cli")
    args = parser.parse_args(argv)

    conn = _connect()
    try:
        if args.stats:
            with conn:
                automation.ensure_rules(conn)
                payload = automation.automation_stats(conn, hours=args.hours)
            print(json.dumps({"ok": True, "mode": "stats", **payload}, indent=2,
                             sort_keys=True, default=str))
            return 0

        if args.rules:
            with conn:
                automation.ensure_rules(conn)
                stored = automation.load_rules(conn)
            rules = [{**entry, "enabled": stored.get(entry["rule_id"], {}).get("enabled", True)}
                     for entry in automation.rule_catalog()]
            print(json.dumps({"ok": True, "mode": "rules", "rules": rules}, indent=2,
                             sort_keys=True, default=str))
            return 0

        if args.disable or args.enable:
            results = []
            with conn:
                automation.ensure_rules(conn)
                for rule_id in args.disable:
                    results.append(automation.set_rule_enabled(conn, rule_id, False))
                for rule_id in args.enable:
                    results.append(automation.set_rule_enabled(conn, rule_id, True))
            unknown = [item for item in results if not item.get("found")]
            print(json.dumps({"ok": not unknown, "mode": "switch", "results": results,
                              "unknown": [item.get("rule_id") for item in unknown]},
                             indent=2, sort_keys=True, default=str))
            return 0 if not unknown else 2

        if args.revert is not None:
            if args.apply:
                with conn:
                    report = automation.revert_decision(
                        conn, args.revert, dry_run=False, actor=args.actor,
                        force=bool(args.force))
            else:
                with conn:
                    report = automation.revert_decision(
                        conn, args.revert, dry_run=True, actor=args.actor,
                        force=bool(args.force))
                    conn.rollback()
            print(json.dumps({"ok": bool(report.get("ok")), "mode": "revert",
                              "applied": bool(args.apply), **report},
                             indent=2, sort_keys=True, default=str))
            return 0 if report.get("ok") else 1

        if args.apply:
            with conn:
                automation.ensure_rules(conn)
                report = automation.run(conn, dry_run=False, limit=args.limit,
                                        actor=args.actor, rule_ids=args.rule or None)
        else:
            with conn:
                automation.ensure_rules(conn)
                report = automation.run(conn, dry_run=True, limit=args.limit,
                                        actor=args.actor, rule_ids=args.rule or None)
                conn.rollback()
        print(json.dumps({"ok": True, "applied": bool(args.apply), **report},
                         indent=2, sort_keys=True, default=str))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
