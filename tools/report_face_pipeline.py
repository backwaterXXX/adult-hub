#!/usr/bin/env python3
"""Report how the biometric pipeline is actually behaving in production.

Usage:
    python3 tools/report_face_pipeline.py [--days 30]

Read-only. Prints one JSON object with four sections:

* ``decisions`` - what the matcher decided, by level and reason;
* ``extraction_failures`` - the attempts that never got frames, broken down by
  decoder profile, codec, resolution bucket and provider, because
  "ffmpeg_split_failed" alone does not say what to fix;
* ``queues`` - the analysis queue and the two proposal queues side by side, which
  is what tells us when the old one can be retired;
* ``galleries`` - reference galleries by state, so a shrinking catalogue is
  visible instead of inferred;
* ``cast_changes`` - decisions that actually reached a cast, not just approvals;
* ``ml_worker`` - how long the separate analysis takes, what it fails with, and
  how many rows or frame directories were left behind.

No vectors, images or URLs are read or printed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db  # noqa: E402 - the checkout is added to sys.path above
from common.performer_lookalikes import audit_freshness  # noqa: E402

RESOLUTION_BUCKET = """
    CASE
      WHEN v.width IS NULL OR v.width <= 0 THEN 'unknown'
      WHEN v.width >= 1900 THEN '1080+'
      WHEN v.width >= 1200 THEN '720'
      WHEN v.width >= 800 THEN '480-720'
      ELSE 'below 480'
    END
"""


def _decisions(conn, days: int) -> dict:
    rows = conn.execute(
        "SELECT level, reason, count(*) FROM video_face_decisions"
        " WHERE created_at > CURRENT_TIMESTAMP - make_interval(days => %s)"
        " GROUP BY 1, 2 ORDER BY 3 DESC", (days,)).fetchall()
    totals = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE reason LIKE 'skipped:%%')"
        " FROM video_face_decisions"
        " WHERE created_at > CURRENT_TIMESTAMP - make_interval(days => %s)", (days,)).fetchone()
    by_reason = [{"level": str(row[0]), "reason": str(row[1]), "attempts": int(row[2])}
                 for row in rows]
    return {"attempts": int(totals[0]), "never_analysed": int(totals[1]),
            "by_reason": by_reason}


def _extraction_failures(conn, days: int) -> list[dict]:
    # The decoder profile only exists on a pHash job, so a face-only decision joins to
    # nothing and is reported as "unknown" - but it is still an extraction failure this
    # report owes a line, which an inner join used to swallow.
    rows = conn.execute(
        "SELECT d.reason, coalesce(nullif(j.decoder_profile, ''), 'unknown'),"
        "       coalesce(nullif(v.video_codec, ''), 'unknown'),"
        "       " + RESOLUTION_BUCKET + ", split_part(d.video_id, ':', 2), count(*)"
        " FROM video_face_decisions d"
        " LEFT JOIN video_phash_jobs j ON j.id = d.phash_job_id"
        " LEFT JOIN videos v ON v.id = d.video_id"
        " WHERE d.created_at > CURRENT_TIMESTAMP - make_interval(days => %s)"
        "   AND d.reason LIKE 'skipped:%%'"
        " GROUP BY 1, 2, 3, 4, 5 ORDER BY 6 DESC", (days,)).fetchall()
    return [{"reason": str(row[0]), "decoder_profile": str(row[1]), "codec": str(row[2]),
             "resolution": str(row[3]), "provider": str(row[4]), "attempts": int(row[5])}
            for row in rows]


def _queues(conn) -> dict:
    analysis = conn.execute(
        "SELECT state, count(*) FROM video_face_analysis_jobs GROUP BY 1").fetchall()
    shared = conn.execute(
        "SELECT kind, status, count(*) FROM video_proposals GROUP BY 1, 2 ORDER BY 1, 2").fetchall()
    legacy = conn.execute(
        "SELECT 'cast' AS kind, status, count(*) FROM video_cast_proposals GROUP BY 2"
        " UNION ALL SELECT 'performer_name', status, count(*) FROM telegram_performer_proposals"
        " GROUP BY 2 UNION ALL SELECT 'metadata', status, count(*) FROM metadata_review_proposals"
        " GROUP BY 2").fetchall()
    only_shared = conn.execute(
        "SELECT count(*) FROM video_proposals p WHERE p.source_ref IS NULL").fetchone()[0]
    missing_shared = conn.execute(
        "SELECT count(*) FROM video_cast_proposals c WHERE NOT EXISTS ("
        "  SELECT 1 FROM video_proposals p WHERE p.kind = 'cast' AND p.source_ref = c.proposal_id)"
    ).fetchone()[0]
    return {
        "analysis_by_state": {str(state): int(count) for state, count in analysis},
        "shared_queue": [{"kind": str(row[0]), "status": str(row[1]), "proposals": int(row[2])}
                         for row in shared],
        "legacy_queues": [{"kind": str(row[0]), "status": str(row[1]), "proposals": int(row[2])}
                          for row in legacy],
        "shared_without_source_ref": int(only_shared),
        "legacy_cast_missing_from_shared": int(missing_shared),
    }


def _galleries(conn) -> dict:
    statuses = conn.execute(
        "SELECT status, count(*) FROM performer_reference_galleries GROUP BY 1 ORDER BY 1").fetchall()
    embeddings = conn.execute(
        "SELECT count(*) FROM performer_reference_embeddings").fetchone()[0]
    audited = conn.execute(
        "SELECT max(computed_at)::date, max(gallery_count) FROM performer_lookalike_audits"
    ).fetchone()
    # The same answer the decision layer refuses to act without; one function, so
    # the report and the rule that gates on it cannot disagree.
    freshness = audit_freshness(conn)
    return {"by_status": {str(name): int(count) for name, count in statuses},
            "accepted_embeddings": int(embeddings),
            "last_lookalike_audit": str(audited[0]) if audited and audited[0] else None,
            "galleries_in_last_audit": int(audited[1]) if audited and audited[1] else None,
            # A gallery built after the audit was never compared with its peers, so
            # the exclusions cannot cover it; rebuild the audit before trusting a
            # decision on either side of that pair.
            "galleries_built_after_audit": freshness["galleries_built_after_audit"],
            "galleries_updated_after_audit": freshness["galleries_updated_after_audit"],
            "audit_is_stale": freshness["audit_is_stale"]}


def percentile(values: list[float], share: float) -> float | None:
    """A simple nearest-rank percentile; None for an empty sample."""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        return None
    if share <= 0:
        return ordered[0]
    if share >= 1:
        return ordered[-1]
    index = min(len(ordered) - 1, max(0, int(round(share * (len(ordered) - 1)))))
    return ordered[index]


def _cast_changes(conn, days: int) -> dict:
    """What approving a claim actually changed, per kind and source."""
    rows = conn.execute(
        "SELECT kind, source, count(*) AS applied, count(DISTINCT video_id) AS films"
        " FROM video_proposals"
        " WHERE applied_at IS NOT NULL"
        "   AND applied_at > CURRENT_TIMESTAMP - make_interval(days => %s)"
        " GROUP BY 1, 2 ORDER BY 3 DESC", (days,)).fetchall()
    totals = conn.execute(
        "SELECT count(*), count(DISTINCT video_id) FROM video_proposals"
        " WHERE applied_at IS NOT NULL"
        "   AND applied_at > CURRENT_TIMESTAMP - make_interval(days => %s)", (days,)).fetchone()
    films = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE performers IS NOT NULL"
        "   AND performers::jsonb <> '[]'::jsonb) FROM videos").fetchone()
    return {"applied_proposals": int(totals[0] or 0),
            "films_changed": int(totals[1] or 0),
            "by_kind_and_source": [
                {"kind": str(row[0]), "source": str(row[1]),
                 "applied": int(row[2]), "films": int(row[3])} for row in rows],
            "films_total": int(films[0] or 0),
            "films_with_cast": int(films[1] or 0)}


def _ml_worker(conn) -> dict:
    """How the separate analysis behaves, and what it leaves behind."""
    durations = [float(row[0]) for row in conn.execute(
        "SELECT extract(epoch FROM (finished_at - started_at)) FROM video_face_analysis_jobs"
        " WHERE started_at IS NOT NULL AND finished_at IS NOT NULL").fetchall()
        if row[0] is not None]
    by_state = {" ".join(filter(None, (str(row[0]), str(row[1] or "")))): int(row[2])
                for row in conn.execute(
                    "SELECT state, coalesce(reason, ''), count(*) FROM video_face_analysis_jobs"
                    " GROUP BY 1, 2 ORDER BY 3 DESC").fetchall()}
    stuck = conn.execute(
        "SELECT count(*) FROM video_face_analysis_jobs"
        " WHERE state = 'processing'"
        "   AND started_at < CURRENT_TIMESTAMP - INTERVAL '2 hours'").fetchone()[0]
    queued_old = conn.execute(
        "SELECT count(*) FROM video_face_analysis_jobs"
        " WHERE state = 'queued'"
        "   AND created_at < CURRENT_TIMESTAMP - INTERVAL '1 day'").fetchone()[0]
    retried = conn.execute(
        "SELECT count(*) FROM video_face_analysis_jobs WHERE attempts > 0").fetchone()[0]
    return {"analyses_done": len(durations),
            "seconds_p50": round(percentile(durations, 0.5), 1) if durations else None,
            "seconds_p90": round(percentile(durations, 0.9), 1) if durations else None,
            "seconds_max": round(max(durations), 1) if durations else None,
            "by_state": by_state,
            "processing_over_two_hours": int(stuck or 0),
            "queued_over_a_day": int(queued_old or 0),
            "claimed_at_least_once": int(retried or 0)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args()
    days = max(1, min(int(args.days), 365))
    conn = db.connect()
    try:
        report = {
            "window_days": days,
            "decisions": _decisions(conn, days),
            "extraction_failures": _extraction_failures(conn, days),
            "queues": _queues(conn),
            "galleries": _galleries(conn),
            "cast_changes": _cast_changes(conn, days),
            "ml_worker": _ml_worker(conn),
        }
        conn.rollback()
    finally:
        conn.close()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
