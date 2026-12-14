#!/usr/bin/env python3
"""Write the approved cast proposals of a film into its cast.

Usage:
    python3 tools/apply_approved_cast.py --list
    python3 tools/apply_approved_cast.py --video-id telegram:... --apply
    python3 tools/apply_approved_cast.py --all --apply --limit 50

A reviewer approves claims in the panel; this tool is the deliberate step that
adds the approved names to ``videos.performers``. It only ever adds: names the
film already lists keep their order, nothing is removed, and a claim whose
performer the catalogue does not know is reported instead of written. Every
written proposal remembers when it reached the cast, so a rerun does nothing and
a name removed by hand later stays removed until somebody reverts the decision.

Without ``--apply`` the tool prints what it would do and writes nothing.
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
from common.video_cast_proposals import (  # noqa: E402
    UnknownVideo,
    apply_approved_cast,
    pending_application,
)


def _report(conn, video_id: str, actor: str, apply: bool) -> dict:
    try:
        report = apply_approved_cast(conn, video_id, actor=actor, dry_run=not apply)
    except UnknownVideo as exc:
        return {"video_id": video_id, "error": str(exc)}
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video-id", action="append", default=[],
                        help="Film to apply (repeatable)")
    parser.add_argument("--all", action="store_true",
                        help="Every film whose approved claims are not in the cast yet")
    parser.add_argument("--list", action="store_true",
                        help="Only list the films waiting for an application")
    parser.add_argument("--limit", type=int, default=50, help="Maximum films for --all")
    parser.add_argument("--actor", default="cli", help="Who wrote the cast")
    parser.add_argument("--apply", action="store_true", help="Write the cast entries")
    args = parser.parse_args(argv)

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        waiting = pending_application(conn, limit=max(1, min(int(args.limit), 5000)))
        if args.list or not (args.video_id or args.all):
            conn.rollback()
            print(json.dumps({"ok": True, "mode": "list",
                              "films": len(waiting), "waiting": waiting},
                             default=str, sort_keys=True))
            return 0

        videos = [str(video) for video in args.video_id]
        if args.all:
            videos.extend(item["video_id"] for item in waiting
                          if item["video_id"] not in videos)
        videos = videos[:max(1, min(int(args.limit), 5000))]

        reports = [_report(conn, video, args.actor, args.apply) for video in videos]
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
        print(json.dumps({"ok": True, "mode": "apply" if args.apply else "dry_run",
                          "films": len(reports),
                          "added": sum(len(report.get("added") or []) for report in reports),
                          "reports": reports}, default=str, sort_keys=True))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
