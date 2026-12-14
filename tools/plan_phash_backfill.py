#!/usr/bin/env python3
"""Plan (and optionally queue) pHash generation for films that have no cast.

Usage:
    python3 tools/plan_phash_backfill.py --limit 50
    python3 tools/plan_phash_backfill.py --limit 200 --order size --apply

Fingerprinting is the gate to everything else: the pHash finds the scene in
StashDB, and the frames downloaded for it feed the face matcher. It is also the
part that costs Telegram transfer, so a batch is planned before it is queued.

Without ``--apply`` the tool only reports: the films that would be queued, what
recent finished jobs actually read and how long they took, and what that implies
for this batch. With ``--apply`` it queues them behind everything a person asked
for (priority 200), one job per film, and the worker's daily transfer budget
still stops it when the day is spent.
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
from common.phash_backfill import ORDERS, enqueue, plan  # noqa: E402


def _short(film: dict) -> dict:
    return {"video_id": film["video_id"], "title": film["title"],
            "duration": film["duration"], "channel_name": film["channel_name"],
            "favourites": film["favourites"], "views": film["views"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=50, help="Films to plan or queue (1-5000)")
    parser.add_argument("--order", choices=ORDERS, default="popularity",
                        help="Which films go first")
    parser.add_argument("--days", type=int, default=30,
                        help="Window used to measure what a job costs")
    parser.add_argument("--include-with-cast", action="store_true",
                        help="Also plan films that already have a cast")
    parser.add_argument("--apply", action="store_true", help="Queue the planned films")
    args = parser.parse_args(argv)

    limit = max(1, min(int(args.limit), 5000))
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        report = plan(conn, limit=limit, order=args.order,
                      include_with_cast=args.include_with_cast, days=args.days)
        conn.rollback()
    finally:
        conn.close()

    output = {"ok": True, "mode": "apply" if args.apply else "plan",
              "order": report["order"], "films": report["films"],
              "history": report["history"], "estimate": report["estimate"],
              "candidates": [_short(film) for film in report["candidates"]]}
    if args.apply and report["candidates"]:
        output["queued"] = enqueue(db_url, report["candidates"])
        output["mode"] = "apply"
    print(json.dumps(output, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
