"""Durable PostgreSQL queue for server-side video pHash generation."""

from __future__ import annotations

from common import db
from common.admin_job_health import timestamp_seconds
from common.queue_primitives import advisory_xact_lock, generate_job_id, generate_lease_token
from common.telegram_transfer_budget import (
    current_local_day_start_timestamp,
    next_daily_reset_timestamp,
)

MAX_ATTEMPTS = 3
LEASE_SECONDS = 90


def _duplicate_likelihood_priority(conn, video_id: str) -> int:
    """0 when the video likely has a duplicate waiting on its pHash, else 100."""
    row = conn.execute(
        """SELECT EXISTS (
               SELECT 1 FROM video_fingerprints f
               JOIN video_fingerprints f2 ON f2.fingerprint = f.fingerprint
                    AND f2.video_id <> f.video_id
               WHERE f.video_id = %s)
           OR EXISTS (
               SELECT 1 FROM videos v
               JOIN videos v2 ON v2.duration = v.duration AND v2.id <> v.id
               WHERE v.id = %s AND v.duration >= 60)""",
        (video_id, video_id),
    ).fetchone()
    return 0 if row and row[0] else 100


def _should_requeue(row) -> bool:
    """Whether a finished job is queued again when somebody asks for it.

    A fingerprint that is already computed and a thumbnail that exists are
    reported as complete before this is consulted; anything that was cancelled,
    finished or stopped by yesterday's transfer budget is work nobody is doing,
    so a new request may start it again instead of silently doing nothing.
    """
    if row['state'] in {'done', 'cancelled'}:
        return True
    return (row['state'] == 'failed'
            and row['error_code'] == 'daily_transfer_budget_exhausted'
            and (timestamp_seconds(row['updated_at']) or 0) < current_local_day_start_timestamp())


def enqueue(db_url: str | None, *, video_id: str, duration_us: int,
            algorithm_version: str, decoder_profile: str, user_id: str,
            priority: int | None = None) -> dict:
    conn = db.connect(db_url)
    try:
        conn.row_factory = db.Record
        identity = f"{video_id}:{algorithm_version}:{decoder_profile}"
        advisory_xact_lock(conn, "phash:" + identity)
        video = conn.execute(
            "SELECT provider FROM videos WHERE id=%s FOR UPDATE", (video_id,),
        ).fetchone()
        if video is None or video[0] != "telegram":
            conn.commit()
            return {"outcome": "not_found"}

        row = conn.execute(
            "SELECT * FROM video_phash_jobs WHERE video_id=%s AND algorithm_version=%s "
            "AND decoder_profile=%s AND job_kind='combined' AND state IN ('queued','processing') FOR UPDATE",
            (video_id, algorithm_version, decoder_profile),
        ).fetchone()
        # Jobs already running at upgrade retain their original combined behavior.
        if row is not None:
            conn.commit()
            legacy_job = dict(row)
            return {"outcome": "existing", "job": legacy_job,
                    "phash_job": legacy_job, "thumbnail_job": legacy_job}
        current = conn.execute(
            """SELECT p.fingerprint, f.fingerprint, t.video_id
               FROM video_phash_provenance p
               JOIN video_fingerprints f ON f.video_id=p.video_id AND f.algorithm='PHASH'
               LEFT JOIN video_phash_thumbnails t ON t.video_id=p.video_id
               WHERE p.video_id=%s AND p.generator_version=%s""",
            (video_id, algorithm_version + ":" + decoder_profile),
        ).fetchone()
        fingerprint_ready = bool(current and current[0] == current[1])
        thumbnail_ready = conn.execute(
            "SELECT 1 FROM video_phash_thumbnails WHERE video_id=%s", (video_id,),
        ).fetchone() is not None
        # The transfer budget is the scarce resource: a job whose video has a
        # same-fingerprint twin or a same-duration twin likely proves a duplicate
        # the moment it completes, so it jumps ahead of the generic backlog. A
        # caller planning a batch may ask for a lower rank instead, so its work
        # never jumps ahead of what a person asked for.
        priority = (max(0, int(priority)) if priority is not None
                    else _duplicate_likelihood_priority(conn, video_id))

        rows = {}
        outcomes = {}
        for kind, complete in (("phash", fingerprint_ready), ("thumbnail", thumbnail_ready)):
            row = conn.execute(
                "SELECT * FROM video_phash_jobs WHERE video_id=%s AND algorithm_version=%s "
                "AND decoder_profile=%s AND job_kind=%s FOR UPDATE",
                (video_id, algorithm_version, decoder_profile, kind),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    """INSERT INTO video_phash_jobs
                       (id,video_id,algorithm_version,decoder_profile,duration_us,submitted_by_user_id,
                        job_kind,state,fingerprint,priority,finished_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END)
                       RETURNING *""",
                    (("p-" if kind == "phash" else "t-") + generate_job_id(), video_id,
                     algorithm_version, decoder_profile, duration_us, user_id, kind,
                     'done' if complete else 'queued',
                     current[0] if complete and kind == 'phash' else None,
                     priority, complete),
                ).fetchone()
                outcome = 'complete' if complete else 'queued'
            elif complete:
                if row['state'] != 'done':
                    row = conn.execute(
                        """UPDATE video_phash_jobs SET state='done',fingerprint=%s,error_code=NULL,error_detail='',
                           processing_duration_ms=processing_duration_ms + CASE WHEN processing_started_at IS NOT NULL
                               THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-processing_started_at))*1000)::BIGINT)
                               ELSE 0 END,lease_token=NULL,lease_until=NULL,processing_started_at=NULL,
                           finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=%s RETURNING *""",
                        (current[0] if kind == 'phash' else None, row['id']),
                    ).fetchone()
                outcome = 'complete'
            elif _should_requeue(row):
                row = conn.execute(
                    """UPDATE video_phash_jobs SET state='queued',duration_us=%s,attempts=0,priority=%s,
                       available_at=CURRENT_TIMESTAMP,lease_token=NULL,lease_until=NULL,
                       fingerprint=NULL,bytes_read=NULL,error_code=NULL,error_detail='',finished_at=NULL,
                       updated_at=CURRENT_TIMESTAMP WHERE id=%s RETURNING *""",
                    (duration_us, priority, row['id']),
                ).fetchone()
                outcome = 'queued'
            else:
                outcome = 'existing' if row['state'] in {'queued', 'processing'} else 'terminal'
            rows[kind] = dict(row)
            outcomes[kind] = outcome
        conn.commit()
        # Return a real task ID for old clients, while exposing the independent
        # thumbnail task to newer clients.
        primary = 'phash' if outcomes['phash'] != 'complete' else 'thumbnail'
        outcome = outcomes[primary]
        if outcomes['phash'] == outcomes['thumbnail'] == 'complete':
            primary, outcome = 'phash', 'complete'
        return {'outcome': outcome, 'job': rows[primary], 'phash_job': rows['phash'],
                'thumbnail_job': rows['thumbnail']}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _public_job(conn, row) -> dict:
    item = dict(row)
    item["thumbnail_ready"] = conn.execute(
        "SELECT 1 FROM video_phash_thumbnails WHERE video_id=%s",
        (item["video_id"],),
    ).fetchone() is not None
    item.pop("submitted_by_user_id", None)
    item.pop("lease_token", None)
    item.pop("lease_until", None)
    item.pop("processing_started_at", None)
    item.pop("processing_duration_ms", None)
    return item


def _processing_time_select(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return f"""{prefix}processing_duration_ms + CASE
        WHEN {prefix}state = 'processing' AND {prefix}processing_started_at IS NOT NULL
        THEN GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - {prefix}processing_started_at)) * 1000)::BIGINT)
        ELSE 0
    END AS processing_time_ms"""


def read_job(db_url: str | None, job_id: str) -> dict | None:
    conn = db.connect(db_url)
    try:
        conn.row_factory = db.Record
        row = conn.execute(
            f"SELECT *, {_processing_time_select()} FROM video_phash_jobs WHERE id=%s", (job_id,),
        ).fetchone()
        result = _public_job(conn, row) if row else None
        conn.commit()
        return result
    finally:
        conn.close()


def list_jobs(db_url: str | None, *, state: str = "", limit: int = 50,
              offset: int = 0) -> dict:
    conn = db.connect(db_url)
    try:
        conn.row_factory = db.Record
        clauses, params = [], []
        if state == "active":
            clauses.append("state IN ('queued','processing')")
        elif state:
            clauses.append("state=%s")
            params.append(state)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = conn.execute("SELECT COUNT(*) FROM video_phash_jobs" + where, params).fetchone()[0]
        active = conn.execute(
            "SELECT COUNT(*) FROM video_phash_jobs WHERE state IN ('queued','processing')"
        ).fetchone()[0]
        jobs = [_public_job(conn, row) for row in conn.execute(
            f"SELECT j.*,v.title,{_processing_time_select('j')} "
            "FROM video_phash_jobs j JOIN videos v ON v.id=j.video_id" + where +
            " ORDER BY j.available_at,j.created_at,j.id LIMIT %s OFFSET %s",
            (*params, max(1, min(int(limit), 100)), max(0, int(offset))),
        ).fetchall()]
        conn.commit()
        return {"available": True, "jobs": jobs, "total": int(total),
                "active_total": int(active), "offset": max(0, int(offset)),
                "limit": max(1, min(int(limit), 100)),
                "truncated": max(0, int(offset)) + len(jobs) < total}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cancel_job(db_url: str | None, job_id: str) -> str:
    conn = db.connect(db_url)
    try:
        row = conn.execute(
            "SELECT state FROM video_phash_jobs WHERE id=%s FOR UPDATE", (job_id,),
        ).fetchone()
        if row is None:
            conn.commit()
            return "not_found"
        if row[0] not in {"queued", "processing"}:
            conn.commit()
            return "conflict"
        conn.execute(
            """UPDATE video_phash_jobs SET state='cancelled',error_code=NULL,error_detail='',
               processing_duration_ms=processing_duration_ms + CASE
                   WHEN state='processing' AND processing_started_at IS NOT NULL
                   THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-processing_started_at))*1000)::BIGINT)
                   ELSE 0 END,processing_started_at=NULL,lease_token=NULL,lease_until=NULL,
               finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
               WHERE id=%s AND state IN ('queued','processing')""",
            (job_id,),
        )
        conn.commit()
        return "cancelled"
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def retry_job(db_url: str | None, job_id: str) -> bool:
    conn = db.connect(db_url)
    try:
        changed = conn.execute(
            """UPDATE video_phash_jobs SET state='queued',attempts=0,available_at=CURRENT_TIMESTAMP,
               lease_token=NULL,lease_until=NULL,fingerprint=NULL,bytes_read=NULL,error_code=NULL,error_detail='',
               finished_at=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=%s AND state IN ('failed','cancelled')""",
            (job_id,),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def recover_expired(db_url: str | None) -> int:
    conn = db.connect(db_url)
    try:
        conn.execute(
            """UPDATE video_phash_jobs SET state='failed',lease_token=NULL,lease_until=NULL,
               processing_duration_ms=processing_duration_ms + CASE WHEN processing_started_at IS NOT NULL
                   THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (updated_at-processing_started_at))*1000)::BIGINT)
                   ELSE 0 END,processing_started_at=NULL,
               error_code='attempts_exhausted',finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
               WHERE state='processing' AND lease_until < CURRENT_TIMESTAMP AND attempts >= %s""",
            (MAX_ATTEMPTS,),
        )
        changed = conn.execute(
            """UPDATE video_phash_jobs SET state='queued',lease_token=NULL,lease_until=NULL,
               processing_duration_ms=processing_duration_ms + CASE WHEN processing_started_at IS NOT NULL
                   THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (updated_at-processing_started_at))*1000)::BIGINT)
                   ELSE 0 END,processing_started_at=NULL,
               error_code='worker_restarted',available_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
               WHERE state='processing' AND lease_until < CURRENT_TIMESTAMP AND attempts < %s""",
            (MAX_ATTEMPTS,),
        ).rowcount
        conn.commit()
        return changed
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_next(db_url: str | None) -> dict | None:
    conn = db.connect(db_url)
    try:
        conn.row_factory = db.Record
        row = conn.execute(
            """SELECT * FROM video_phash_jobs WHERE state='queued' AND available_at <= CURRENT_TIMESTAMP
               ORDER BY priority, available_at, created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"""
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        token = generate_lease_token()
        result = conn.execute(
            """UPDATE video_phash_jobs SET state='processing',attempts=attempts+1,
               lease_token=%s,lease_until=CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
               processing_started_at=CURRENT_TIMESTAMP,error_code=NULL,error_detail='',
               updated_at=CURRENT_TIMESTAMP WHERE id=%s RETURNING *""",
            (token, LEASE_SECONDS, row["id"]),
        ).fetchone()
        conn.commit()
        return dict(result)
    except db.IntegrityError:
        conn.rollback()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def heartbeat(db_url: str | None, job_id: str, token: str) -> bool:
    conn = db.connect(db_url)
    try:
        changed = conn.execute(
            """UPDATE video_phash_jobs SET lease_until=CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
               updated_at=CURRENT_TIMESTAMP WHERE id=%s AND state='processing' AND lease_token=%s""",
            (LEASE_SECONDS, job_id, token),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_failure(db_url: str | None, job: dict, error_code: str, *, retryable: bool,
                   error_detail: str = "") -> bool:
    error_detail = str(error_detail or "")[:2000]
    conn = db.connect(db_url)
    try:
        if retryable and int(job["attempts"]) < MAX_ATTEMPTS:
            delay = 30 if int(job["attempts"]) == 1 else 120
            changed = conn.execute(
                """UPDATE video_phash_jobs SET state='queued',lease_token=NULL,lease_until=NULL,
                   processing_duration_ms=processing_duration_ms + CASE WHEN processing_started_at IS NOT NULL
                       THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-processing_started_at))*1000)::BIGINT)
                       ELSE 0 END,processing_started_at=NULL,
                   error_code=%s,error_detail=%s,available_at=CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                   updated_at=CURRENT_TIMESTAMP WHERE id=%s AND state='processing' AND lease_token=%s""",
                (error_code, error_detail, delay, job["id"], job["lease_token"]),
            ).rowcount
        else:
            changed = conn.execute(
                """UPDATE video_phash_jobs SET state='failed',lease_token=NULL,lease_until=NULL,
                   processing_duration_ms=processing_duration_ms + CASE WHEN processing_started_at IS NOT NULL
                       THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-processing_started_at))*1000)::BIGINT)
                       ELSE 0 END,processing_started_at=NULL,
                   error_code=%s,error_detail=%s,finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
                   WHERE id=%s AND state='processing' AND lease_token=%s""",
                (error_code, error_detail, job["id"], job["lease_token"]),
            ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def defer_for_playback(db_url: str | None, job: dict) -> bool:
    """Return a claimed job to the queue without consuming an attempt.

    Waiting for the last viewer is not a failure.  The byte-range cache and the
    persisted per-job usage ledger stay intact, so resuming continues from the
    next missing block without recharging already fetched data.
    """
    conn = db.connect(db_url)
    try:
        changed = conn.execute(
            """UPDATE video_phash_jobs SET state='queued',attempts=GREATEST(attempts-1,0),
               available_at=CURRENT_TIMESTAMP,lease_token=NULL,lease_until=NULL,
               processing_started_at=NULL,error_code=NULL,error_detail='',
               updated_at=CURRENT_TIMESTAMP WHERE id=%s AND state='processing' AND lease_token=%s""",
            (job["id"], job["lease_token"]),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def defer_dedup(db_url: str | None, job: dict) -> bool:
    """Return a job to the queue without consuming an attempt after dedup wait."""
    conn = db.connect(db_url)
    try:
        changed = conn.execute(
            """UPDATE video_phash_jobs SET state='queued',attempts=GREATEST(attempts-1,0),
               available_at=CURRENT_TIMESTAMP,lease_token=NULL,lease_until=NULL,
               processing_started_at=NULL,error_code=NULL,error_detail='',
               updated_at=CURRENT_TIMESTAMP WHERE id=%s AND state='processing' AND lease_token=%s""",
            (job["id"], job["lease_token"]),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def defer_until_daily_reset(db_url: str | None, job: dict) -> bool:
    """Keep daily-budget-limited work queued until the transfer budget resets."""
    reset_at = next_daily_reset_timestamp()
    conn = db.connect(db_url)
    try:
        changed = conn.execute(
            """UPDATE video_phash_jobs SET state='queued',attempts=0,available_at=to_timestamp(%s),
               lease_token=NULL,lease_until=NULL,processing_duration_ms=processing_duration_ms + CASE
                   WHEN processing_started_at IS NOT NULL
                   THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-processing_started_at))*1000)::BIGINT)
                   ELSE 0 END,processing_started_at=NULL,error_code='daily_transfer_budget_exhausted',
               error_detail='Waiting for the daily Telegram transfer budget to reset.',finished_at=NULL,
               updated_at=CURRENT_TIMESTAMP WHERE id=%s AND state='processing' AND lease_token=%s""",
            (reset_at, job["id"], job["lease_token"]),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_success(conn, job: dict, fingerprint: str, bytes_read: int) -> bool:
    """Mark complete in the same transaction as fingerprint/provenance/thumbnail storage."""
    changed = conn.execute(
        """UPDATE video_phash_jobs SET state='done',fingerprint=%s,bytes_read=%s,error_code=NULL,error_detail='',
           processing_duration_ms=processing_duration_ms + CASE WHEN processing_started_at IS NOT NULL
               THEN GREATEST(0,FLOOR(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-processing_started_at))*1000)::BIGINT)
               ELSE 0 END,processing_started_at=NULL,
           lease_token=NULL,lease_until=NULL,finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
           WHERE id=%s AND state='processing' AND lease_token=%s
             AND lease_until >= CURRENT_TIMESTAMP""",
        (fingerprint, bytes_read, job["id"], job["lease_token"]),
    ).rowcount
    return changed == 1


def worker_lock(db_url: str | None):
    """Keep one PostgreSQL session advisory lock for the worker process lifetime."""
    conn = db.connect(db_url)
    try:
        conn.autocommit = True
        acquired = conn.execute("SELECT pg_try_advisory_lock(%s)", (0x504841534851,)).fetchone()[0]
        if acquired:
            return conn
        conn.close()
        return None
    except Exception:
        conn.close()
        raise
