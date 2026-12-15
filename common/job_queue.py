"""Shared durable job queue primitives for admin operations.

Backend is the central PostgreSQL server (see ``common.db``). The resolver
produces jobs and the sync worker consumes them. Both images install this
package, so the queue semantics live here instead of in either router or
worker. ``sync`` jobs are consumed by the runner itself (a full sync
cannot run inside the jobs-only child that already holds the sync lock).
"""

from __future__ import annotations

import hashlib
import json
import os
import time

from common.db import (
    Connection,
    Record,
    UndefinedTable,
    connect as _db_connect,
)
from common.queue_primitives import (
    advisory_xact_lock,
    generate_job_id,
    generate_lease_token,
    serialize_result,
)

# Actions the generic jobs-only worker can execute while holding its lock.
WORKER_ACTIONS = (
    "hide", "dismiss", "undo", "undismiss", "performer_merge",
    "quarantine", "metadata_update", "availability_check", "availability_sweep",
    "consistency_audit", "metadata_quality_audit", "catalog_full_audit", "audit_repair_files", "orphan_file_operation",
    "backup_create", "backup_restore_test", "metadata_backfill", "telegram_fingerprint_scan", "artwork_download", "artwork_generate", "duplicate_reconcile",
    # One-off triggers for the dependent stages listed in the Schedules UI.
    "history_cleanup", "performer_catalog", "fansdb_performer_catalog", "scene_backfill", "telegram_title_cleanup",
    "source_remove", "source_readd", "phash_generation", "filesize_backfill",
    "dead_stream_quarantine",
)
# ``sync`` is claimed by the runner, which owns full-sync execution.
SYNC_ACTION = "sync"
ALL_ACTIONS = (*WORKER_ACTIONS, SYNC_ACTION)
MAX_JOB_RESULT_BYTES = 256 * 1024
# A claim consumes one attempt. A job whose worker died mid-run is recovered
# (requeued) until it burns this budget, then fails with ``attempts_exhausted``
# so a poison job cannot wedge the single worker forever.
MAX_JOB_ATTEMPTS = 3


def _reclaim_stale_seconds() -> int:
    """Seconds of silent heartbeat before a processing row counts as orphaned."""
    try:
        return int(os.environ.get("DUPLICATE_JOB_RECLAIM_SECONDS", "900"))
    except (TypeError, ValueError):
        return 900

def connect_queue(db_url: str | None = None) -> Connection:
    """Open the durable queue connection."""
    return _db_connect(db_url)


# Backwards-compatible alias (older code called ``connect(db_path)``).
connect = connect_queue


def _open(db_url: str | None) -> Connection | None:
    try:
        return _db_connect(db_url)
    except Exception:
        return None


MAX_IDENTITY_BYTES = 1_800


def job_identity(action: str, payload: dict) -> str:
    """Canonical semantics for pending requests; retain hide snapshot identity."""
    normalized = dict(payload)
    if action == "hide":
        normalized["loser_ids"] = sorted(set(payload.get("loser_ids", [])))
    elif action == "dismiss":
        left, right = sorted((payload.get("left_id", ""), payload.get("right_id", "")))
        normalized.update(left_id=left, right_id=right)
    elif action == "performer_merge":
        normalized["merges"] = sorted(
            [{"alias": pair["alias"].strip(), "canonical": pair["canonical"].strip()}
             for pair in payload.get("merges", [])], key=lambda pair: (pair["alias"], pair["canonical"]))
    elif action == SYNC_ACTION:
        normalized["source"] = (payload.get("source") or "").strip() or None
        normalized["sync_mode"] = payload.get("sync_mode") or "scheduled"
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    # The identity is stored in an indexed column, and a metadata change can carry
    # a plot of up to ten thousand characters: a long identity fails the insert with
    # "index row size exceeds btree maximum". Hashing keeps the identity stable and
    # comparable while staying short.
    if len(canonical.encode("utf-8")) > MAX_IDENTITY_BYTES:
        return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return canonical


def _load_existing_jobs_by_action(conn, actions: list[str]) -> dict[str, dict[str, str]]:
    """Load and lock active jobs grouped by action and deduplication identity."""
    from collections import defaultdict
    existing_by_action: dict[str, dict[str, str]] = defaultdict(dict)
    for action in actions:
        # New rows carry the canonical identity in an indexed column; only
        # legacy rows with no key need parsing.
        for job_id, ident in conn.execute(
                "SELECT id, dedupe_key FROM video_duplicate_jobs "
                "WHERE action=%s AND state IN ('queued','processing') "
                "AND dedupe_key IS NOT NULL ORDER BY created_at, id FOR UPDATE",
                (action,)).fetchall():
            existing_by_action[action].setdefault(str(ident), job_id)
        for job_id, stored in conn.execute(
                "SELECT id, payload FROM video_duplicate_jobs "
                "WHERE action=%s AND state IN ('queued','processing') "
                "AND dedupe_key IS NULL ORDER BY created_at, id FOR UPDATE",
                (action,)).fetchall():
            try:
                ident = job_identity(action, json.loads(stored))
                existing_by_action[action].setdefault(ident, job_id)
            except (ValueError, TypeError, KeyError, AttributeError):
                pass
    return existing_by_action


def enqueue_jobs_batch(db_url: str | None, items: list[tuple[str, dict]]) -> list[str]:
    """Atomically enqueue multiple jobs in a single connection and transaction."""
    if not items:
        return []
    conn = connect_queue(db_url)
    try:
        job_ids = enqueue_jobs(conn, items)
        conn.commit()
        return job_ids
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def enqueue_jobs(conn, items: list[tuple[str, dict]]) -> list[str]:
    """Enqueue on a connection the caller owns, so the job commits with its cause.

    A decision that queues work has to commit both or neither: the caller stamps
    the proposal it came from in the same transaction.
    """
    if not items:
        return []
    actions = sorted({action for action, _ in items})
    for action in actions:
        advisory_xact_lock(conn, "enqueue_job:" + action)

    # Lock equivalent rows so concurrent producers cannot double-enqueue.
    existing_by_action = _load_existing_jobs_by_action(conn, actions)

    job_ids = []
    to_insert = []
    now = int(time.time())
    for action, payload in items:
        ident = job_identity(action, payload)
        if ident in existing_by_action[action]:
            job_ids.append(existing_by_action[action][ident])
        else:
            job_id = generate_job_id()
            job_ids.append(job_id)
            existing_by_action[action][ident] = job_id
            to_insert.append((job_id, action, "queued", json.dumps(payload, ensure_ascii=False), None, now, now, ident))

    if to_insert:
        conn.executemany(
            "INSERT INTO video_duplicate_jobs "
            "(id,action,state,payload,result,created_at,updated_at,dedupe_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", to_insert)
    return job_ids


def enqueue_job(db_url: str | None, action: str, payload: dict) -> str:
    """Reuse equivalent queued/processing jobs atomically across tabs/processes."""
    return enqueue_jobs_batch(db_url, [(action, payload)])[0]


def read_job(db_url: str | None, job_id: str) -> dict | None:
    conn = _open(db_url)
    if conn is None:
        return None
    try:
        conn.row_factory = Record
        row = conn.execute("SELECT * FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()
        return dict(row) if row else None
    except UndefinedTable:
        return None
    finally:
        conn.close()


def retry_job(db_url: str | None, job_id: str) -> str | None:
    """Re-queue a recorded job with safe durable stage markers, deduplicated."""
    row = read_job(db_url, job_id)
    if row is None:
        return None
    if str(row.get("state") or "").lower() not in {"failed", "cancelled"}:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or row["action"] not in ALL_ACTIONS:
        return None
    if row["action"] == "metadata_update":
        _mark_metadata_resume(payload, _row_result(row))
    elif row["action"] == "performer_merge":
        _mark_merge_resume(payload, _row_result(row))
    return enqueue_job(db_url, row["action"], payload)


def _mark_metadata_resume(payload: dict, result: dict) -> None:
    # Keep only markers that prove a local stage already completed. The
    # worker still rechecks source fingerprint and override revision.
    resume = payload.get("_resume") if isinstance(payload.get("_resume"), dict) else {}
    for key in ("metadata_revision", "local_state"):
        if key in result:
            resume[key] = result[key]
    if resume:
        payload["_resume"] = resume


def _mark_merge_resume(payload: dict, result: dict) -> None:
    progress = result.get("progress")
    if isinstance(progress, dict) and progress.get("stage") == "merging_performers":
        resume = payload.get("_resume") if isinstance(payload.get("_resume"), dict) else {}
        resume["merge_started"] = True
        payload["_resume"] = resume


def _row_result(row) -> dict:
    """Return the job's stored result as a dict, or an empty dict when unreadable."""
    try:
        result = json.loads(row.get("result") or "{}")
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def cancel_queued_job(db_url: str | None, job_id: str) -> dict:
    """Cancel a queued job only if a worker has not claimed it yet.

    The row lock serializes this operation with ``claim_job``. Processing and
    terminal jobs are deliberately left untouched.
    """
    conn = connect_queue(db_url)
    conn.row_factory = Record
    try:
        row = conn.execute(
            "SELECT state,result FROM video_duplicate_jobs WHERE id=%s FOR UPDATE",
            (job_id,),
        ).fetchone()
        if row is None:
            conn.commit()
            return {"outcome": "not_found"}
        current = str(row["state"] or "")
        if current != "queued":
            conn.commit()
            return {"outcome": "conflict", "state": current}

        try:
            result = json.loads(row["result"]) if row["result"] else {}
        except (TypeError, ValueError):
            result = {}
        if not isinstance(result, dict):
            result = {}
        now = int(time.time())
        progress = result.get("progress") if isinstance(result.get("progress"), dict) else {}
        progress.update(stage="cancelled", updated_at=now)
        result["progress"] = progress
        events = result.get("events") if isinstance(result.get("events"), list) else []
        events.append({"stage": "cancelled", "updated_at": now})
        result["events"] = events[-20:]
        changed = conn.execute(
            "UPDATE video_duplicate_jobs SET state='cancelled',result=%s,updated_at=%s "
            "WHERE id=%s AND state='queued'",
            (json.dumps(result, ensure_ascii=False), now, job_id),
        ).rowcount
        if changed != 1:
            conn.rollback()
            return {"outcome": "conflict", "state": current}
        conn.commit()
        return {"outcome": "cancelled", "state": "cancelled"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def claim_job(db_url: str | None, action: str) -> dict | None:
    """Atomically claim the oldest queued job for one consumer.

    The returned record carries a fresh ``lease_token``. The other mutators
    (``finish_job``, ``heartbeat_job``) require it, so a worker that lost the
    job (for example after a restart requeued it) cannot finish or keep alive
    the run another process now owns. Each claim consumes one attempt; jobs
    that already burned ``MAX_JOB_ATTEMPTS`` claims are left for
    ``reclaim_stale_processing`` to retire.
    """
    conn = _open(db_url)
    if conn is None:
        return None
    try:
        conn.row_factory = Record
        row = conn.execute(
            "SELECT * FROM video_duplicate_jobs WHERE action=%s AND state='queued' AND attempts < %s "
            "ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED",
            (action, MAX_JOB_ATTEMPTS)).fetchone()
        if row is None:
            conn.commit()
            return None
        record = dict(row)
        token = generate_lease_token()
        changed = conn.execute(
            "UPDATE video_duplicate_jobs SET state='processing', lease_token=%s, updated_at=%s, "
            "attempts=attempts+1 "
            "WHERE id=%s AND state='queued' AND attempts < %s",
            (token, int(time.time()), record["id"], MAX_JOB_ATTEMPTS)).rowcount
        if changed != 1:
            conn.rollback()
            return None
        conn.commit()
        record["lease_token"] = token
        return record
    except UndefinedTable:
        conn.rollback()
        return None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def pending_actions(db_url: str | None) -> set[str]:
    """Inspect durable work without changing state.

    Worker processing rows need another worker invocation for recovery; only
    that worker may requeue them, while holding its existing OS locks.
    """
    conn = _open(db_url)
    if conn is None:
        return set()
    try:
        return {row[0] for row in conn.execute(
            "SELECT DISTINCT action FROM video_duplicate_jobs "
            "WHERE state='queued' OR (state='processing' AND action<>'sync')").fetchall()}
    except UndefinedTable:
        return set()
    finally:
        conn.close()


def finish_job(db_url: str | None, job_id: str, state: str, result: dict, *,
               lease_token: str) -> bool:
    """Finish a job this process claimed, without overwriting another owner's run."""
    if state not in {"done", "failed"}:
        raise ValueError("Job completion state must be 'done' or 'failed'.")
    serialized_result = serialize_result(result, max_bytes=MAX_JOB_RESULT_BYTES)
    conn = connect_queue(db_url)
    try:
        changed = conn.execute(
            "UPDATE video_duplicate_jobs SET state=%s, result=%s, lease_token=NULL, updated_at=%s "
            "WHERE id=%s AND state='processing' AND lease_token=%s",
            (state, serialized_result, int(time.time()), job_id, lease_token),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def heartbeat_job(db_url: str | None, job_id: str, *, now: int | None = None,
                  lease_token: str) -> bool:
    """Refresh the heartbeat for a job this process still owns."""
    conn = connect_queue(db_url)
    try:
        changed = conn.execute(
            "UPDATE video_duplicate_jobs SET updated_at=%s "
            "WHERE id=%s AND state='processing' AND lease_token=%s",
            (int(time.time()) if now is None else int(now), job_id, lease_token),
        ).rowcount
        conn.commit()
        return changed == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def requeue_processing(db_url: str | None, action: str) -> int:
    """Recover jobs interrupted by a worker restart. Safe only for the owner.

    The caller must hold the exclusive worker lock for ``action`` (the sync
    runner owns ``sync``), because a concurrently live instance keeps its
    in-flight job heartbeated and this blanket flip would double-run it.
    The duplicate decision worker follows the same rule: all of its callers hold
    ``.adult-hub-sync.lock`` exclusively, so any 'processing' row it finds there
    is an orphan of a crashed run. Jobs that exhausted their claim budget are
    left untouched here; ``reclaim_stale_processing`` retires them as failed.
    """
    conn = _open(db_url)
    if conn is None:
        return 0
    try:
        cur = conn.execute(
            "UPDATE video_duplicate_jobs SET state='queued', lease_token=NULL, updated_at=%s "
            "WHERE action=%s AND state='processing' AND attempts < %s",
            (int(time.time()), action, MAX_JOB_ATTEMPTS))
        changed = cur.rowcount
        conn.commit()
        return changed
    except UndefinedTable:
        conn.rollback()
        return 0
    finally:
        conn.close()


def _fail_attempts_exhausted(conn, job_id: str, now: int) -> None:
    """Retire one job with ``attempts_exhausted``, preserving its progress journal."""
    row = conn.execute("SELECT result FROM video_duplicate_jobs WHERE id=%s", (job_id,)).fetchone()
    try:
        result = json.loads(row[0]) if row and row[0] else {}
    except (TypeError, ValueError):
        result = {}
    if not isinstance(result, dict):
        result = {}
    result["error"] = ("Job was abandoned by dead workers too many times; "
                      "marked failed after exhausting its retry budget.")
    result["failure_code"] = "attempts_exhausted"
    progress = result.get("progress") if isinstance(result.get("progress"), dict) else {}
    progress.update(stage="failed", updated_at=now)
    result["progress"] = progress
    events = result.get("events") if isinstance(result.get("events"), list) else []
    events.append({"stage": "failed", "updated_at": now})
    result["events"] = events[-20:]
    conn.execute(
        "UPDATE video_duplicate_jobs SET state='failed', lease_token=NULL, result=%s, updated_at=%s "
        "WHERE id=%s AND state IN ('queued','processing')",
        (json.dumps(result, ensure_ascii=False), now, job_id))


def fail_exhausted_jobs(conn, *, actions: list[str] | None = None,
                        audit_repair_prefix: str | None = None) -> int:
    """Fail queued or processing jobs that burned ``MAX_JOB_ATTEMPTS`` claims.

    The caller owns the rows it names (worker actions under the sync lock) and
    commits the connection afterwards.
    """
    where = "attempts >= %s"
    params: list = [MAX_JOB_ATTEMPTS]
    if actions is not None:
        where += " AND (action = ANY(%s)"
        params.append(list(actions))
        if audit_repair_prefix:
            where += " OR starts_with(action, %s)"
            params.append(audit_repair_prefix)
        where += ")"
    rows = conn.execute(
        f"SELECT id FROM video_duplicate_jobs WHERE state IN ('queued','processing') AND {where}",
        tuple(params)).fetchall()
    now = int(time.time())
    for (job_id,) in rows:
        _fail_attempts_exhausted(conn, str(job_id), now)
    return len(rows)


def _reclaim_processing_rows(conn, stale_seconds: int) -> int:
    """Orphaned-lease recovery on an open connection (caller commits)."""
    if stale_seconds <= 0:
        return 0
    now = int(time.time())
    cutoff = now - stale_seconds
    exhausted = conn.execute(
        "SELECT id FROM video_duplicate_jobs "
        "WHERE state='processing' AND updated_at < %s AND attempts >= %s",
        (cutoff, MAX_JOB_ATTEMPTS)).fetchall()
    exhausted += conn.execute(
        "SELECT id FROM video_duplicate_jobs WHERE state='queued' AND attempts >= %s",
        (MAX_JOB_ATTEMPTS,)).fetchall()
    for (job_id,) in exhausted:
        _fail_attempts_exhausted(conn, str(job_id), now)
    requeued = conn.execute(
        "UPDATE video_duplicate_jobs SET state='queued', lease_token=NULL, updated_at=%s "
        "WHERE state='processing' AND updated_at < %s AND attempts < %s",
        (now, cutoff, MAX_JOB_ATTEMPTS)).rowcount
    return len(exhausted) + int(requeued or 0)


def reclaim_stale_processing(db_url: str | None, *, stale_seconds: int | None = None) -> int:
    """Recover jobs whose worker died, and retire jobs out of retry budget.

    A claimed job heartbeats ``updated_at`` roughly every 10 seconds, so a
    'processing' row older than the threshold has no live owner: its lease is
    dead and the row safely returns to the queue (the lease token stops the
    corpse from finishing it later). Rows that already burned
    ``MAX_JOB_ATTEMPTS`` claims fail with ``attempts_exhausted`` so a poison
    job cannot wedge the single worker forever; queued rows over the budget
    fail the same way instead of being claimed again.

    A hung worker that still heartbeats is deliberately untouched: reclaiming
    a live run would double-execute destructive jobs. The admin stage-staleness
    issue surfaces those runs to the operator instead.
    """
    threshold = _reclaim_stale_seconds() if stale_seconds is None else int(stale_seconds)
    conn = _open(db_url)
    if conn is None:
        return 0
    try:
        changed = _reclaim_processing_rows(conn, threshold)
        conn.commit()
        return changed
    except UndefinedTable:
        conn.rollback()
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
