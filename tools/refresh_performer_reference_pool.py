#!/usr/bin/env python3
"""Re-verify gallery reference profiles against StashDB by provider id - metadata only.

Usage:
    python3 tools/refresh_performer_reference_pool.py --limit 40
    python3 tools/refresh_performer_reference_pool.py --limit 40 --apply
    python3 tools/refresh_performer_reference_pool.py --limit 10 --status ready --apply

The scheduled ``performer-catalog`` stage imports the male catalogue segment, so the
profiles galleries are built from are never re-read by the schedule. This tool is the
bounded counterpart: one ``findPerformer(id:)`` read per profile, no catalogue paging,
no image bytes, and by default no removals - it records which url sets moved instead of
rebuilding them.

Without ``--apply`` nothing is written to PostgreSQL. The emitted JSON is aggregate
counts and skip reasons: no performer identifiers, no names, no urls.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402
from sync.performer_reference_refresh import (  # noqa: E402
    MAX_PROFILES_PER_RUN,
    pool_reference_profiles,
    refresh_reference_profiles,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=50,
                        help=f"Profiles to read this run (1-{MAX_PROFILES_PER_RUN})")
    parser.add_argument("--status", action="append", default=[],
                        help="Gallery status to sample (repeatable, default: no_vector)")
    parser.add_argument("--minimum-single-face", type=int, default=3,
                        help="Only profiles with at least this many one-face images")
    parser.add_argument("--pause-seconds", type=float, default=0.25,
                        help="Spacing between provider reads (0-5)")
    parser.add_argument("--apply", action="store_true",
                        help="Write the verified url sets into the reference registry")
    parser.add_argument("--allow-removals", action="store_true",
                        help="With --apply: deactivate urls the provider no longer lists")
    parser.add_argument("--db-url", help="Database URL (defaults to DATABASE_URL)")
    args = parser.parse_args(argv)

    if args.allow_removals and not args.apply:
        print(json.dumps({"ok": False, "error_type": "removals_require_apply"}, sort_keys=True))
        return 2
    db_url = (args.db_url or os.environ.get("DATABASE_URL")
              or os.environ.get("HUB_DB_URL") or "dbname=adulthub").strip()
    statuses = tuple(dict.fromkeys(
            value.strip() for value in args.status if value.strip())) or ("no_vector",)

    conn = db.connect(db_url)
    try:
        # Read the queue first and commit nothing, so a dry run leaves the
        # transaction state of the pool exactly as the worker sees it.
        considered = len(pool_reference_profiles(
            conn, statuses=statuses,
            minimum_single_face=args.minimum_single_face, limit=args.limit))
        conn.commit()
        summary = refresh_reference_profiles(
            conn, statuses=statuses, minimum_single_face=args.minimum_single_face,
            limit=args.limit, pause_seconds=args.pause_seconds, apply=bool(args.apply),
            allow_removals=bool(args.allow_removals))
        summary["ok"] = True
        summary["pool_selected"] = considered
        summary["scope"] = ("reference registry provenance only; no image bytes, "
                            "no cast rows, no catalogue paging, no identity changes")
        print(json.dumps(summary, sort_keys=True))
        return 0
    except Exception as exc:  # report the failure kind, never the payload
        conn.rollback()
        print(json.dumps({"ok": False, "error_type": type(exc).__name__}, sort_keys=True))
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
