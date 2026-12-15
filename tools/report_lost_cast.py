#!/usr/bin/env python3
"""Report the cast a historical rebuild dropped, and recover it additively.

Usage:
    python3 tools/report_lost_cast.py                      # report only
    python3 tools/report_lost_cast.py --run-id <uuid>       # narrow to one run
    python3 tools/report_lost_cast.py --apply --limit 50    # add the names back
    python3 tools/report_lost_cast.py --apply --force       # even where edited since

Read-only unless ``--apply`` is given. Recovery only ever adds a name the rebuild
dropped, never replaces a cast, never brings back a name a person rejected for
that film, and leaves a film that was edited after the rebuild alone unless
``--force`` says otherwise. A second run therefore finds nothing to do.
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
from common.lost_cast import lost_cast_report, restore_lost_cast  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-id", default=None, help="Only this rebuild run (uuid)")
    parser.add_argument("--video-id", action="append", default=[],
                        help="Only this film (repeatable)")
    parser.add_argument("--limit", type=int, default=50,
                        help="Films to write in one run when applying")
    parser.add_argument("--apply", action="store_true",
                        help="Write the recovery; without it nothing changes")
    parser.add_argument("--force", action="store_true",
                        help="Recover even where the film was edited after the rebuild")
    parser.add_argument("--actor", default="cli")
    args = parser.parse_args(argv)

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        if args.apply:
            with conn:
                report = lost_cast_report(conn, run_id=args.run_id,
                                          limit=max(args.limit, 50))
                result = restore_lost_cast(
                    conn, run_id=args.run_id, video_ids=args.video_id or None,
                    dry_run=False, force=bool(args.force), limit=args.limit,
                    actor=args.actor)
            payload = {"ok": True, "applied": True, "summary": report["summary"],
                       "restore": result}
        else:
            with conn:
                report = lost_cast_report(conn, run_id=args.run_id, limit=args.limit)
                result = restore_lost_cast(
                    conn, run_id=args.run_id, video_ids=args.video_id or None,
                    dry_run=True, force=bool(args.force), limit=args.limit,
                    actor=args.actor)
                conn.rollback()
            payload = {"ok": True, "applied": False, "report": report, "preview": result}
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
