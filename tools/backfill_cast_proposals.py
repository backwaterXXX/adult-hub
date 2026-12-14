#!/usr/bin/env python3
"""Turn recorded shadow decisions into rows in the shared cast proposal queue.

Usage:
    python3 tools/backfill_cast_proposals.py --since-days 7
    python3 tools/backfill_cast_proposals.py --since-days 7 --apply

The shadow phase already stored every decision it took in ``video_face_decisions``
(migration 0036). Those rows are measurements; the reviewer works from proposals.
This tool moves the decisions that named a performer into ``video_cast_proposals``
with source ``phash`` and the numbers behind them as evidence, so the queue is not
empty once the panel is opened - without downloading a single byte from Telegram
and without touching cast entries. A rerun refreshes the evidence of the same
claim instead of adding a second proposal, so the tool is safe to repeat.

Rows that named nobody (``below_threshold``, ``no_usable_face``, the ``skipped:``
attempts) are not proposals: there is no performer to review.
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
from common.video_cast_proposals import upsert_proposal  # noqa: E402

DECISION_QUERY = """
    SELECT job_id, video_id, level, reason, performer_id, score, score_margin, support,
           frames_in, faces_usable, threshold, required_margin
    FROM video_face_decisions
    WHERE performer_id IS NOT NULL
      AND created_at >= now() - make_interval(days => %s)
    ORDER BY created_at
    LIMIT %s
"""

PERFORMER_NAME_QUERY = "SELECT name FROM performer_catalog WHERE id = %s"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since-days", type=int, default=7, help="Window, 1-3650 days")
    parser.add_argument("--limit", type=int, default=500, help="Maximum decisions per run")
    parser.add_argument("--apply", action="store_true", help="Write the proposals")
    args = parser.parse_args(argv)

    days = max(1, min(int(args.since_days), 3650))
    limit = max(1, min(int(args.limit), 5000))
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    created = skipped = 0
    try:
        rows = conn.execute(DECISION_QUERY, (days, limit)).fetchall()
        for row in rows:
            (_job_id, video_id, level, reason, performer_id, score, margin, support,
             frames_in, faces_usable, threshold, required_margin) = row
            name_row = conn.execute(PERFORMER_NAME_QUERY, (performer_id,)).fetchone()
            if name_row is None:
                skipped += 1
                continue
            if args.apply:
                upsert_proposal(
                    conn, video_id=str(video_id), performer_name=str(name_row[0]),
                    source="phash", performer_id=str(performer_id),
                    confidence=None if score is None else float(score),
                    evidence={
                        "level": level, "reason": reason, "score": score,
                        "margin": margin, "support": support, "frames_in": frames_in,
                        "faces_usable": faces_usable, "threshold": threshold,
                        "required_margin": required_margin,
                    },
                    note="backfill from video_face_decisions",
                )
            created += 1
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
        report = {"ok": True, "mode": "apply" if args.apply else "dry_run",
                  "since_days": days, "decisions": len(rows),
                  "proposals": created, "unknown_performers": skipped}
    finally:
        conn.close()
    print(json.dumps(report, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
