"""Undo one performer merge by replaying what it replaced.

Usage:
    python3 tools/undo_performer_merge.py --list
    python3 tools/undo_performer_merge.py --merge-id merge-... --dry-run
    python3 tools/undo_performer_merge.py --merge-id merge-... --apply

A merge rewrites the cast of every film that credits the alias, moves a photo and
a biography to the canonical name and repoints the alias chain. The merge tool now
records the previous state of exactly those rows, in the same transaction, so one
mistaken pair can be taken back without restoring a whole-database dump - which
would also discard every analysis, decision and proposal stored since the dump.

The undo writes the recorded rows back in one transaction and marks the journal
entry as undone, so it cannot run twice. ``--dry-run`` is the default: it prints
how many films and profile rows the entry would restore and changes nothing.

A film or profile row that somebody edited after the merge is reported as skipped
and left alone, because putting the old value back would destroy that later work;
``--force`` is the deliberate exception.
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
from common.performer_merge_journal import list_merges, undo_merge  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--merge-id", action="append", default=[],
                        help="Journal entry to undo (repeatable)")
    parser.add_argument("--list", action="store_true",
                        help="Only list recent merges that can still be undone")
    parser.add_argument("--apply", action="store_true",
                        help="Write the undo; without it nothing is changed")
    parser.add_argument("--include-undone", action="store_true",
                        help="List entries that were already undone")
    parser.add_argument("--limit", type=int, default=20, help="Rows for --list")
    parser.add_argument("--force", action="store_true",
                        help="Restore even where somebody edited the film afterwards")
    parser.add_argument("--actor", default="cli")
    args = parser.parse_args(argv)

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        if args.list or not args.merge_id:
            entries = list_merges(conn, limit=max(1, min(int(args.limit), 200)),
                                  include_undone=bool(args.include_undone))
            conn.rollback()
            print(json.dumps({"ok": True, "mode": "list", "merges": entries,
                              "count": len(entries)}, indent=2, sort_keys=True))
            return 0

        results = [undo_merge(conn, merge_id, dry_run=not args.apply, actor=args.actor,
                              force=bool(args.force))
                   for merge_id in args.merge_id]
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
        print(json.dumps({"ok": True, "applied": bool(args.apply),
                          "results": results}, indent=2, sort_keys=True, default=str))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
