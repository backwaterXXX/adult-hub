#!/usr/bin/env python3
"""Copy the legacy proposal queues into the shared ones.

Usage:
    python3 tools/backfill_proposals.py            # import what is missing
    python3 tools/backfill_proposals.py --dry-run  # report, write nothing
    python3 tools/backfill_proposals.py --kind cast

Safe to repeat: a row already copied is recognised by its kind and source id, so
a second run imports nothing and reports it as kept. The source tables are only
read - nothing is deleted, edited or marked as migrated.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.proposal_backfill import KINDS, backfill  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=KINDS, action="append",
                        help="import one queue (default: all of them)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be imported and write nothing")
    parser.add_argument("--batch-size", type=int, default=500,
                        help="commit every N imported rows (default: 500)")
    args = parser.parse_args()

    kinds = args.kind or list(KINDS)
    conn = db.connect()
    try:
        runs = [backfill(conn, kind, dry_run=args.dry_run, batch_size=args.batch_size)
                for kind in kinds]
        print(json.dumps({"ok": True, "dry_run": bool(args.dry_run), "runs": runs},
                         sort_keys=True))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
