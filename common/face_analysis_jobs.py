"""The face analysis waiting room, so a slow detector cannot hold pHash open.

Stage 5.5 moved detection out of the pHash subprocess, but the worker still waited
for it: a film whose 25 frames take forty seconds to score kept the pHash queue
busy for forty seconds after the fingerprint was already stored. This queue breaks
that coupling. Extraction leaves its frames behind, one row says "these frames
still need scoring", and a separate worker picks it up whenever it can.

Three properties keep it honest:

* one row per pHash job, so a retried job replaces its analysis instead of
  stacking a second;
* the frames directory is the row's, not the worker's: whoever finishes the row
  deletes it, and a purge removes directories nobody claimed;
* a finished row keeps the level and the reason, so the queue answers "how many
  analyses ran, how many were skipped and why" without reading another table.

The stamps say ``clock_timestamp()``, not ``CURRENT_TIMESTAMP``: a worker holds one
transaction open between polls, and ``CURRENT_TIMESTAMP`` is that transaction's
start time - a claim made two minutes into a poll would look older than the row it
claimed.
"""

from __future__ import annotations

from typing import Any

STATES = ("queued", "processing", "done", "failed", "skipped")
TERMINAL_STATES = ("done", "failed", "skipped")


class AnalysisQueueUnavailable(RuntimeError):
    """The analysis queue refused work, usually because its schema is missing."""


def enqueue(
    conn,
    *,
    job_id: str,
    video_id: str,
    frames_dir: str,
    source_kind: str = "queue",
    run_id: str | None = None,
    trigger_mode: str = "queue",
    error: str | None = None,
) -> dict[str, Any]:
    """Say that this job's frames still need scoring.

    A re-run of the same pHash job replaces the row: the frames of the previous
    attempt were deleted with its directory, so keeping the old row would point at
    a path that no longer exists. ``error`` carries why a row is being filed for work
    that was already attempted, so the queue says what the last run left owed.
    """
    row = conn.execute(
        "INSERT INTO video_face_analysis_jobs"
        " (job_id, video_id, frames_dir, state, source_kind, run_id, trigger_mode, error)"
        " VALUES (%s, %s, %s, 'queued', %s, %s, %s, %s)"
        " ON CONFLICT (job_id) DO UPDATE SET frames_dir = EXCLUDED.frames_dir,"
        " state = 'queued', attempts = 0, error = EXCLUDED.error, level = NULL,"
        " reason = NULL,"
        " source_kind = EXCLUDED.source_kind, run_id = EXCLUDED.run_id,"
        " trigger_mode = EXCLUDED.trigger_mode,"
        " started_at = NULL, finished_at = NULL, available_at = clock_timestamp(),"
        " updated_at = clock_timestamp()"
        " RETURNING job_id, state",
        (str(job_id), str(video_id), str(frames_dir), str(source_kind or "queue"), run_id,
         str(trigger_mode or "queue"), error or None),
    ).fetchone()
    return {"job_id": str(row[0]), "state": str(row[1]), "queued": True}


def claim_next(conn) -> dict[str, Any] | None:
    """Take one queued analysis, or None when there is nothing waiting.

    ``SKIP LOCKED`` keeps two workers from scoring the same frames: the second one
    moves on to the next row instead of waiting for the first. A row waiting out a
    retry backoff is not "waiting for a worker" - it is not available yet, and taking it
    would spend an attempt seconds after the failure that asked for the delay. The
    comparison is ``clock_timestamp()`` for the same reason the rest of this module is:
    a worker that holds one transaction open between polls would otherwise keep seeing
    the moment it started.
    """
    row = conn.execute(
        "SELECT job_id, video_id, frames_dir, attempts, source_kind, run_id, trigger_mode"
        " FROM video_face_analysis_jobs"
        " WHERE state = 'queued' AND available_at <= clock_timestamp()"
        " ORDER BY created_at"
        " FOR UPDATE SKIP LOCKED"
        " LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    job_id = str(row[0])
    conn.execute(
        "UPDATE video_face_analysis_jobs SET state = 'processing', attempts = attempts + 1,"
        " started_at = clock_timestamp(), updated_at = clock_timestamp()"
        " WHERE job_id = %s",
        (job_id,),
    )
    return {
        "job_id": job_id,
        "video_id": str(row[1]),
        "frames_dir": str(row[2]),
        "attempts": int(row[3]) + 1,
        "source_kind": str(row[4] or "queue"),
        "run_id": str(row[5]) if row[5] is not None else None,
        "trigger_mode": str(row[6] or "queue"),
    }


def finish(conn, job_id: str, *, state: str, level: str | None = None,
           reason: str | None = None, error: str | None = None) -> bool:
    """Close one row: what the analysis decided, or why it never got there."""
    if state not in TERMINAL_STATES:
        raise ValueError(f"An analysis job cannot finish as {state!r}")
    row = conn.execute(
        "UPDATE video_face_analysis_jobs SET state = %s, level = %s, reason = %s,"
        " error = %s, finished_at = clock_timestamp(), updated_at = clock_timestamp()"
        " WHERE job_id = %s AND state = 'processing' RETURNING job_id",
        (state, level, reason, error, str(job_id)),
    ).fetchone()
    return row is not None


def abandon(conn, job_id: str, *, error: str, delay_seconds: float = 0.0) -> None:
    """Put a claimed row back in the queue after a worker-side failure.

    ``delay_seconds`` defers the retry in the row rather than in a sleep: the backoff is
    when the next worker may take it, and nothing has to hold anything open meanwhile.
    """
    conn.execute(
        "UPDATE video_face_analysis_jobs SET state = 'queued', error = %s,"
        " available_at = clock_timestamp() + (%s * INTERVAL '1 second'),"
        " updated_at = clock_timestamp() WHERE job_id = %s AND state = 'processing'",
        (error, max(0.0, float(delay_seconds)), str(job_id)),
    )


def pending_rows(conn, *, limit: int = 10) -> list[dict[str, Any]]:
    """The queue, oldest first - what a reviewer or a test wants to look at."""
    rows = conn.execute(
        "SELECT job_id, video_id, frames_dir, state, attempts, level, reason, error"
        " FROM video_face_analysis_jobs WHERE state IN ('queued', 'processing')"
        " ORDER BY created_at LIMIT %s",
        (max(1, min(int(limit), 500)),),
    ).fetchall()
    return [{"job_id": str(row[0]), "video_id": str(row[1]), "frames_dir": str(row[2]),
             "state": str(row[3]), "attempts": int(row[4]), "level": row[5],
             "reason": row[6], "error": row[7]} for row in rows]


def stale_dirs(conn, *, hours: int = 24, limit: int = 100) -> list[str]:
    """Frames nobody is going to score any more.

    A worker that dies between claiming and finishing leaves a row in
    ``processing`` and a directory on disk. Past the grace period the directory is
    worth reclaiming; the row keeps its state so the loss stays visible.
    """
    rows = conn.execute(
        "SELECT frames_dir FROM video_face_analysis_jobs"
        " WHERE state IN ('queued', 'processing', 'failed', 'skipped')"
        "   AND updated_at < clock_timestamp() - make_interval(hours => %s)"
        " ORDER BY updated_at LIMIT %s",
        (max(1, int(hours)), max(1, min(int(limit), 1000))),
    ).fetchall()
    return [str(row[0]) for row in rows if row[0]]


def recover_processing(conn, *, hours: int = 1, limit: int = 200) -> dict[str, int]:
    """Give back the rows a killed worker left in ``processing``.

    ``claim_next`` only ever takes ``queued`` rows, so a worker that is killed
    between claiming and finishing took its job out of the queue for good: the
    film was never scored again and nothing said so. A row whose frames still
    exist is put back in the queue; one whose frames are gone is closed as
    ``failed`` with ``frames_missing``, so the loss stays visible instead of
    silently returning to a queue that will never succeed.
    """
    import os

    rows = conn.execute(
        "SELECT job_id, frames_dir FROM video_face_analysis_jobs"
        " WHERE state = 'processing'"
        "   AND updated_at < clock_timestamp() - make_interval(hours => %s)"
        " ORDER BY updated_at FOR UPDATE SKIP LOCKED LIMIT %s",
        (max(1, int(hours)), max(1, min(int(limit), 1000))),
    ).fetchall()
    requeued = 0
    failed = 0
    for job_id, frames_dir in rows:
        if frames_dir and os.path.isdir(str(frames_dir)):
            conn.execute(
                "UPDATE video_face_analysis_jobs SET state = 'queued',"
                " started_at = NULL, error = 'recovered_after_worker_loss',"
                " available_at = clock_timestamp(), updated_at = clock_timestamp()"
                " WHERE job_id = %s",
                (str(job_id),),
            )
            requeued += 1
        else:
            conn.execute(
                "UPDATE video_face_analysis_jobs SET state = 'failed',"
                " reason = COALESCE(reason, 'frames_missing'),"
                " error = 'frames_missing_after_worker_loss',"
                " finished_at = clock_timestamp(), updated_at = clock_timestamp()"
                " WHERE job_id = %s",
                (str(job_id),),
            )
            failed += 1
    return {"requeued": requeued, "failed": failed}


def orphan_dirs(conn, root: str, *, hours: int = 24, limit: int = 100) -> list[str]:
    """Frame directories on disk that no row has ever named.

    A worker killed between creating the directory and filing the row leaves one
    behind, and nothing in the table knows about it. Old enough to be nobody's
    work in progress, it is worth reclaiming.
    """
    rows = conn.execute(
        "SELECT frames_dir FROM video_face_analysis_jobs"
    ).fetchall()
    known = {str(row[0]) for row in rows if row[0]}
    try:
        import os
        import time

        from common.phash_schedule_face import allowed_frames_path

        candidates = []
        cutoff = time.time() - max(1, int(hours)) * 3600
        for name in os.listdir(root):
            path = os.path.join(root, name)
            if not os.path.isdir(path) or path in known:
                continue
            # Only directories this application creates may be reclaimed; a
            # neighbour in the same volume is somebody else's data.
            if allowed_frames_path(path, root) is None:
                continue
            try:
                if os.path.getmtime(path) > cutoff:
                    continue
            except OSError:
                continue
            candidates.append(path)
        candidates.sort(key=lambda path: os.path.getmtime(path))
        return candidates[:max(1, min(int(limit), 1000))]
    except OSError:
        return []


def queue_stats(conn) -> dict[str, int]:
    rows = conn.execute(
        "SELECT state, count(*) FROM video_face_analysis_jobs GROUP BY state"
    ).fetchall()
    stats = dict.fromkeys(STATES, 0)
    for state, count in rows:
        stats[str(state)] = int(count)
    return stats
