#!/usr/bin/env python3
"""Report what the face-shadow phase did on normally processed pHash jobs.

Usage:
    python3 tools/observe_face_shadow.py --since-hours 168

Stage 5.2 needs the behaviour of everyday work rather than a backfill, so this
tool only reads what the worker already left behind: the decision rows of
``video_face_decisions`` (migration 0036) and the pHash jobs beside them. It
prints, for one time window:

* decisions per level and reason, including the ``skipped:`` attempts,
* how many jobs finished, failed or hit a timeout,
* pHash duration and transfer for jobs that carried a decision versus jobs that
  did not, which is what tells whether the analysis slows fingerprinting down,
* the shape of the frame counters, so a detector that finds nothing is visible,
* the SHADOW verdicts: how many films a write would have touched and the code for
  why the rest were held back. In SHADOW there is no candidate id, no name and no
  cast list to read - ``performers`` in the decision summary stays 0 by design.

CPU and memory are not in the database: read them with
``docker stats --no-stream adult-resolver`` while this report is being read, and
playback latency with the resolver's own admin metrics. No writes, no network,
no image or embedding data.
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


DECISION_SUMMARY = """
    SELECT level, reason, count(*) AS decisions,
           count(DISTINCT video_id) AS videos,
           count(DISTINCT performer_id) AS performers,
           round(avg(score)::numeric, 4) AS avg_score,
           round(avg(score_margin)::numeric, 4) AS avg_margin,
           round(avg(support)::numeric, 2) AS avg_support
    FROM video_face_decisions
    WHERE created_at >= now() - make_interval(hours => %s)
    GROUP BY level, reason
    ORDER BY decisions DESC
"""

FRAME_SHAPE = """
    SELECT count(*) AS decisions,
           sum(frames_in) AS frames_in,
           sum(faces_usable) AS faces_usable,
           sum(frames_without_face) AS frames_without_face,
           sum(frames_multiple_faces) AS frames_multiple_faces,
           sum(frames_small_face) AS frames_small_face,
           sum(frames_invalid) AS frames_invalid
    FROM video_face_decisions
    WHERE created_at >= now() - make_interval(hours => %s)
"""

SHADOW_VERDICTS = """
    SELECT auto_gate, auto_gate_reason,
           count(DISTINCT video_id) AS films,
           count(*) AS decisions
    FROM video_face_decisions
    WHERE auto_gate IS NOT NULL
      AND created_at >= now() - make_interval(hours => %s)
    GROUP BY auto_gate, auto_gate_reason
    ORDER BY decisions DESC, auto_gate, auto_gate_reason
"""

JOB_STATES = """
    SELECT state, error_code, count(*) AS jobs
    FROM video_phash_jobs
    WHERE finished_at >= now() - make_interval(hours => %s)
    GROUP BY state, error_code
    ORDER BY jobs DESC
"""

JOB_COST = """
    WITH marked AS (
        SELECT j.id, j.state, j.bytes_read, j.processing_duration_ms,
               (d.job_id IS NOT NULL) AS analysed
        FROM video_phash_jobs AS j
        LEFT JOIN video_face_decisions AS d ON d.job_id = j.id
        WHERE j.state = 'done' AND j.finished_at >= now() - make_interval(hours => %s)
    )
    SELECT analysed, count(*) AS jobs,
           round(avg(processing_duration_ms)) AS avg_ms,
           round(percentile_cont(0.5) WITHIN GROUP (ORDER BY processing_duration_ms)) AS p50_ms,
           round(percentile_cont(0.9) WITHIN GROUP (ORDER BY processing_duration_ms)) AS p90_ms,
           round(avg(bytes_read) / 1048576.0, 1) AS avg_mib,
           round(sum(bytes_read) / 1073741824.0, 3) AS total_gib
    FROM marked
    GROUP BY analysed
    ORDER BY analysed DESC
"""


def _rows(conn, sql: str, hours: int) -> list[dict]:
    cursor = conn.execute(sql, (hours,))
    names = [column.name for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since-hours", type=int, default=168,
                        help="Window in hours, clamped to 1-8760")
    args = parser.parse_args(argv)
    hours = max(1, min(int(args.since_hours), 8760))

    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL")
              or "dbname=adulthub").strip()
    conn = db.connect(db_url)
    try:
        report = {
            "ok": True,
            "window_hours": hours,
            "decisions": _rows(conn, DECISION_SUMMARY, hours),
            "frame_shape": _rows(conn, FRAME_SHAPE, hours),
            "shadow_verdicts": _rows(conn, SHADOW_VERDICTS, hours),
            "phash_jobs": _rows(conn, JOB_STATES, hours),
            "cost": _rows(conn, JOB_COST, hours),
        }
        conn.rollback()
    finally:
        conn.close()
    print(json.dumps(report, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
