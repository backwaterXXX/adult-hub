"""Choose which films to fingerprint next, and say what that batch costs.

Most of the library has no cast, and recognising a performer needs a pHash: the
fingerprint finds the scene in StashDB, and the frames taken from the same
download feed the face matcher. pHash work is therefore the gate to everything
else, but each job downloads part of a film, so it is spent from the Telegram
budget and paced by the worker.

This module answers the two questions a person needs before starting a batch:
which films are worth fingerprinting next, and what the batch will cost in
transfer and in worker time. It never guesses: the estimates come from what past
jobs actually read and how long they actually took.
"""

from __future__ import annotations

import os
from typing import Any

PHASH_ALGORITHM_VERSION = "stash-phash-689a6b400625d6da2afb58a7f908c88bcdb6f8ab-v2"
PHASH_DECODER_PROFILE = "resolver-ffmpeg-stash-v2"
# Behind anything a person asked for (duplicate-likelihood work sits at 0/100).
BACKFILL_PRIORITY = 200
DEFAULT_DAILY_BYTE_BUDGET = 30_000_000_000

ORDERS = ("popularity", "duration", "size", "id")

_ORDER_SQL = {
    "popularity": "favourites DESC, views DESC, v.duration DESC, v.id",
    "duration": "v.duration DESC, v.id",
    "size": "v.file_size_bytes DESC NULLS LAST, v.id",
    "id": "v.id",
}

# Films a person is waiting on first, then the largest (best quality) ones; every
# candidate lacks a trusted fingerprint of the current generator and has no job
# already in flight.
CANDIDATE_SQL = """
    SELECT v.id, v.title, v.duration, v.channel_name, v.file_size_bytes,
           coalesce(f.favourites, 0) AS favourites, coalesce(w.views, 0) AS views
    FROM videos v
    LEFT JOIN (SELECT video_id, count(*) AS favourites
                 FROM client_user_favorites GROUP BY video_id) f ON f.video_id = v.id
    LEFT JOIN (SELECT video_id, count(*) AS views
                 FROM client_user_watch_progress GROUP BY video_id) w ON w.video_id = v.id
    WHERE v.provider = 'telegram'
      AND coalesce(v.duration, 0) > 0
      AND (%s OR v.performers IS NULL OR jsonb_array_length(v.performers) = 0)
      AND NOT EXISTS (
            SELECT 1 FROM video_phash_provenance p
             WHERE p.video_id = v.id AND p.generator_version = %s)
      AND NOT EXISTS (
            SELECT 1 FROM video_phash_jobs j
             WHERE j.video_id = v.id AND j.state IN ('queued', 'processing'))
"""

HISTORY_SQL = """
    SELECT count(*) AS jobs,
           coalesce(avg(bytes_read), 0) AS avg_bytes,
           coalesce(avg(processing_duration_ms), 0) AS avg_ms
    FROM video_phash_jobs
    WHERE job_kind = 'phash' AND state = 'done'
      AND finished_at >= now() - make_interval(days => %s)
"""


def daily_budget() -> int:
    """The configured daily transfer budget, in bytes."""
    try:
        limit = int(os.environ.get("TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET",
                                   str(DEFAULT_DAILY_BYTE_BUDGET)))
    except (TypeError, ValueError):
        return DEFAULT_DAILY_BYTE_BUDGET
    return limit if limit > 0 else DEFAULT_DAILY_BYTE_BUDGET


def candidates(conn, *, limit: int = 50, order: str = "popularity",
               include_with_cast: bool = False) -> list[dict[str, Any]]:
    """The next films to fingerprint, in the order they should be queued."""
    if order not in _ORDER_SQL:
        raise ValueError(f"Unsupported order: {order}")
    rows = conn.execute(
        CANDIDATE_SQL + " ORDER BY " + _ORDER_SQL[order] + " LIMIT %s",
        (bool(include_with_cast), PHASH_ALGORITHM_VERSION + ":" + PHASH_DECODER_PROFILE,
         max(1, min(int(limit), 5000))),
    ).fetchall()
    return [{"video_id": row[0], "title": row[1], "duration": int(row[2] or 0),
             "channel_name": row[3], "file_size_bytes": row[4],
             "favourites": int(row[5] or 0), "views": int(row[6] or 0)} for row in rows]


def history(conn, *, days: int = 30) -> dict[str, Any]:
    """What recent finished jobs actually cost, so a plan is not a guess."""
    row = conn.execute(HISTORY_SQL, (max(1, min(int(days), 3650)),)).fetchone()
    jobs = int(row[0] or 0) if row else 0
    avg_bytes = float(row[1] or 0) if row else 0.0
    avg_ms = float(row[2] or 0) if row else 0.0
    return {"window_days": int(days), "jobs": jobs,
            "avg_bytes": None if not jobs else avg_bytes,
            "avg_seconds": None if not jobs else avg_ms / 1000.0}


def estimate(planned: int, past: dict[str, Any], *, budget: int | None = None) -> dict:
    """Transfer and worker time a batch of ``planned`` films implies."""
    budget = daily_budget() if budget is None else max(1, int(budget))
    avg_bytes = past.get("avg_bytes")
    avg_seconds = past.get("avg_seconds")
    if not planned or not avg_bytes:
        return {"films": int(planned), "bytes": None, "budget_days": None,
                "worker_seconds": None, "daily_budget_bytes": budget,
                "basis": "no finished job to measure yet"}
    total = int(avg_bytes * planned)
    return {"films": int(planned), "bytes": total,
            "budget_days": round(total / budget, 2),
            "worker_seconds": None if not avg_seconds else int(avg_seconds * planned),
            "daily_budget_bytes": budget,
            "basis": f"{past['jobs']} finished jobs in the last {past['window_days']} days"}


def plan(conn, *, limit: int = 50, order: str = "popularity",
         include_with_cast: bool = False, days: int = 30) -> dict[str, Any]:
    """One answer: the films to queue and what queueing them costs."""
    chosen = candidates(conn, limit=limit, order=order, include_with_cast=include_with_cast)
    past = history(conn, days=days)
    return {"order": order, "films": len(chosen), "candidates": chosen,
            "history": past, "estimate": estimate(len(chosen), past)}


def enqueue(db_url: str | None, chosen: list[dict[str, Any]], *,
            algorithm_version: str = PHASH_ALGORITHM_VERSION,
            decoder_profile: str = PHASH_DECODER_PROFILE, user_id: str = "backfill",
            priority: int = BACKFILL_PRIORITY) -> dict[str, Any]:
    """Queue the chosen films; each one keeps its own transaction and outcome."""
    from common import phash_jobs

    queued, existing, failed = [], [], []
    for film in chosen:
        try:
            result = phash_jobs.enqueue(
                db_url, video_id=film["video_id"],
                duration_us=int(film["duration"]) * 1_000_000,
                algorithm_version=algorithm_version, decoder_profile=decoder_profile,
                user_id=user_id, priority=priority)
        except Exception as exc:  # a single film must not end the batch
            failed.append({"video_id": film["video_id"], "error": type(exc).__name__})
            continue
        outcome = str(result.get("outcome") or "")
        if outcome == "queued":
            queued.append({"video_id": film["video_id"], "outcome": outcome})
        else:
            # existing: already in flight, terminal: nothing left to do,
            # not_found: no such film. None of them is a queued job, and
            # reporting them as one would make a plan look successful.
            existing.append({"video_id": film["video_id"], "outcome": outcome})
    return {"queued": len(queued), "existing": existing, "failed": failed,
            "queued_films": queued}
