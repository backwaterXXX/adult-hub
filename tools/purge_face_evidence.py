#!/usr/bin/env python3
"""Drop the face crops kept behind biometric decisions after the retention window.

Usage:
    python3 tools/purge_face_evidence.py --older-than-days 90
    python3 tools/purge_face_evidence.py --older-than-days 90 --apply

``video_face_evidence`` holds one cropped face per named decision, so a reviewer
can see what the matcher compared. That is biometric data that only needs to
live as long as the decision is worth re-checking: the decision itself, the
proposal and the cast history stay untouched, only the picture goes. Without
``--apply`` the tool only reports how many crops are past the window.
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
from common.video_face_evidence import purge_evidence  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-than-days", type=int, default=90,
                        help="Retention window, 1-3650 days")
    parser.add_argument("--apply", action="store_true", help="Delete the crops")
    args = parser.parse_args(argv)

    days = max(1, min(int(args.older_than_days), 3650))
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        due = conn.execute(
            "SELECT count(*), coalesce(sum(octet_length(image_bytes)), 0)"
            " FROM video_face_evidence WHERE created_at < now() - make_interval(days => %s)",
            (days,),
        ).fetchone()
        removed = purge_evidence(conn, older_than_days=days) if args.apply else 0
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
        report = {"ok": True, "mode": "apply" if args.apply else "dry_run",
                  "older_than_days": days, "due": int(due[0]),
                  "bytes": int(due[1]), "removed": removed}
    finally:
        conn.close()
    print(json.dumps(report, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
