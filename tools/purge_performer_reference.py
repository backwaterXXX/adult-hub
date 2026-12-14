#!/usr/bin/env python3
"""Withdraw the stored reference data of a performer, or preview the withdrawal.

Usage:
    python3 tools/purge_performer_reference.py --performer-id stashdb:abc --dry-run
    python3 tools/purge_performer_reference.py --performer-id stashdb:abc --apply

A performer's biometric reference data is their photo-level face vectors
(``performer_reference_embeddings``), the gallery centroid built from them
(``performer_reference_galleries``) and the bookkeeping rows that say which photos
were used (``performer_reference_images``). Nothing is stored on disk: reference
photos are downloaded, embedded and dropped, so deleting these rows removes the
data completely. Afterwards the performer simply has no gallery, and the matcher
stops scoring faces against them.

The tool prints what it would delete unless ``--apply`` is given, and it never
touches cast entries, scenes or the catalog.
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
from common.performer_reference_images import purge_reference_data  # noqa: E402

COUNT_QUERY = """
    SELECT
      (SELECT count(*) FROM performer_reference_images WHERE performer_id = ANY(%s)) AS images,
      (SELECT count(*) FROM performer_reference_embeddings WHERE performer_id = ANY(%s)) AS embeddings,
      (SELECT count(*) FROM performer_reference_galleries WHERE performer_id = ANY(%s)) AS galleries
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--performer-id", action="append", required=True,
                        help="Repeatable StashDB/local performer id")
    parser.add_argument("--apply", action="store_true",
                        help="Delete instead of only reporting what would go")
    args = parser.parse_args(argv)

    ids = sorted({str(value).strip() for value in args.performer_id if str(value).strip()})
    if not ids:
        print(json.dumps({"ok": False, "error_type": "NoPerformerId"}, sort_keys=True))
        return 2

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        before = conn.execute(COUNT_QUERY, (ids, ids, ids)).fetchone()
        report = {
            "ok": True,
            "mode": "apply" if args.apply else "dry_run",
            "performers": ids,
            "would_delete": {"images": int(before[0]), "embeddings": int(before[1]),
                             "galleries": int(before[2])},
        }
        if args.apply:
            report["deleted"] = purge_reference_data(conn, ids)
            conn.commit()
        else:
            conn.rollback()
    finally:
        conn.close()
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
