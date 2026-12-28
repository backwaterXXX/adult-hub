"""One analysis job, one process: the detector never holds the pHash queue.

The pHash worker leaves the frames of a film behind and files a row in
``video_face_analysis_jobs``. This worker scores those frames with the real models
and records the decision, so a film's fingerprint is finished before its face
analysis begins and a slow detector costs the queue nothing.

Two boundaries are deliberate: detection runs in a child process (``resolver.
face_analysis_entry``), so a wedged model can be killed without touching the
worker; and the decision is written by ``evaluate_face_shadow``, the same code the
inline path used, so both paths produce identical decisions and rows.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from common import db
from common import transfer_priority
from common.adaptive_throttle import AdaptiveResourceGovernor
from common.face_analysis_jobs import (
    abandon,
    claim_next,
    finish,
    recover_processing,
    stale_dirs,
)
from common.face_only_analysis import defer_for_playback, retry_or_exhaust
from common.phash_schedule_face import (
    drop_frames_dir,
    publish_face_worker_status,
    schedule_face_analysis_enabled,
)
from resolver.face_shadow import evaluate_face_shadow, face_shadow_enabled

LOGGER = logging.getLogger(__name__)

DB_URL = os.getenv("DATABASE_URL")
POLL_SECONDS = max(1.0, float(os.getenv("FACE_ANALYSIS_POLL_SECONDS", "5")))
MAINTENANCE_SECONDS = 3600.0
STALE_HOURS = max(1, int(os.getenv("FACE_ANALYSIS_STALE_HOURS", "24")))
# A claimed row older than this lost its worker; shorter than STALE_HOURS so the
# frames are still there when the retry happens.
RECOVERY_HOURS = max(1, int(os.getenv("FACE_ANALYSIS_RECOVERY_HOURS", "1")))
RECOVERY_SECONDS = float(RECOVERY_HOURS) * 3600.0
_stop = threading.Event()


def queue_enabled(conn: Any = None) -> bool:
    """The queue is opt-in: without the flag the pHash worker keeps analysing."""
    if os.getenv("PHASH_FACE_ANALYSIS_QUEUE", "false").strip().lower() == "true":
        return True
    if conn is not None and schedule_face_analysis_enabled(conn):
        return True
    return False


def analysis_timeout_seconds() -> float:
    raw = os.getenv("PHASH_FACE_ANALYSIS_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw is not None else 120.0
    except (TypeError, ValueError):
        return 120.0
    return max(5.0, min(value, 900.0))


def _handle_stop(signum, _frame) -> None:
    LOGGER.info("received signal %s; finishing the current analysis", signum)
    _stop.set()


def analyse_frames(frames_dir: str, video_id: str) -> dict[str, Any]:
    """Score one directory of frames in its own process, JSON in and JSON out."""
    payload = {"video_id": video_id, "frames_dir": frames_dir}
    process = subprocess.Popen(
        [sys.executable, "-m", "resolver.face_analysis_entry"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        raw, stderr = process.communicate(json.dumps(payload),
                                          timeout=analysis_timeout_seconds())
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        return {"status": "skipped", "reason": "AnalysisTimeout", "video_id": video_id}
    if process.returncode != 0:
        detail = (stderr or "").strip().splitlines()
        return {"status": "skipped", "reason": "AnalysisFailed", "video_id": video_id,
                "error": (detail[-1] if detail else "")[:200]}
    try:
        result = json.loads(raw or "{}")
    except ValueError:
        return {"status": "skipped", "reason": "AnalysisUnreadable", "video_id": video_id}
    return result if isinstance(result, dict) else {
        "status": "skipped", "reason": "AnalysisUnreadable", "video_id": video_id}


def _drop_frames(frames_dir: str) -> bool:
    """The frames belong to the row; once it is closed they are dead weight.

    Only a directory this application created under the frames root is removed:
    a row's ``frames_dir`` is data, not a permission to delete a path.
    """
    return drop_frames_dir(frames_dir)


def process_one(conn, job: dict[str, Any]) -> dict[str, Any]:
    """Score one claimed row and close it, whatever happens.

    Closing honestly includes the ledger: a row whose decision or moments could not be
    stored is not ``done``, because the next reviewer of that film would be shown a
    number with nothing behind it. The attempt is retried with the queue's own ladder and
    keeps its frames while a retry is still possible - deleting them is what turned the
    night scan's eight refused writes into eight unrecoverable analyses.
    """
    job_id = job["job_id"]
    frames_dir = job["frames_dir"]
    keep_frames = False
    try:
        if (job.get("source_kind") == "phash-generation"
                and not schedule_face_analysis_enabled(conn)):
            finish(conn, job_id, state="skipped", reason="disabled_while_queued")
            LOGGER.info("Scheduled face analysis job %s skipped (flag off)", job_id)
            return {"job_id": job_id, "state": "skipped", "reason": "disabled_while_queued"}
        payload = analyse_frames(frames_dir, job["video_id"])
        if payload.get("status") == "deferred":
            # A viewer took the machine while the film was being scored. The row keeps
            # its attempt and its frames and goes back to the queue: charging a
            # somebody else's playback session would spend the retries of this film,
            # and closing it on the frames it managed to see would record half an
            # answer. The claim gate keeps it parked until the session ends.
            defer_for_playback(conn, job_id)
            keep_frames = True
            LOGGER.info("Face analysis job %s yielded to playback and is queued again", job_id)
            return {"job_id": job_id, "state": "queued",
                    "reason": str(payload.get("reason") or "playback_deferred")}
        if payload.get("status") != "ok":
            reason = str(payload.get("reason") or "unavailable")
            finish(conn, job_id, state="skipped", reason=reason,
                   error=payload.get("error"))
            LOGGER.info("Face analysis job %s skipped (%s)", job_id, reason)
            return {"job_id": job_id, "state": "skipped", "reason": reason}
        try:
            decision = evaluate_face_shadow(DB_URL, job_id, payload, logger=LOGGER,
                                            cancel=_stop.is_set)
        except Exception as exc:
            finish(conn, job_id, state="failed",
                   error=f"decision failed: {type(exc).__name__}")
            LOGGER.warning("Face analysis job %s decision failed (%s)", job_id,
                           type(exc).__name__)
            return {"job_id": job_id, "state": "failed", "reason": type(exc).__name__}
        level = str(decision.get("level") or "no_result")
        reason = str(decision.get("reason") or "")
        # Asked before the row is closed either way: an unreadable ledger is a lost
        # attempt as much as a lost decision is, and a run that wrote nothing - even one
        # that only managed to fail - must not spend the frames it was retried for.
        unwritten = [str(name) for name in ((decision.get("ledger") or {}).get("unwritten") or [])]
        if unwritten:
            detail = "ledger_unwritten:" + "+".join(unwritten)
            retry = retry_or_exhaust(conn, job, error=detail)
            keep_frames = retry["state"] == "queued"
            LOGGER.warning("Face analysis job %s wrote no %s (%s; attempt %s)", job_id,
                           " and ".join(unwritten), retry["state"], retry.get("attempts"))
            return {"job_id": job_id, "state": retry["state"], "reason": "ledger_unwritten",
                    "unwritten": unwritten, "attempts": retry.get("attempts")}
        if level == "skipped":
            # The run stopped before a decision - the mode could not be read, so it
            # was not allowed to keep anything about the film. The row says why, and
            # the next attempt starts from the queue again instead of the history.
            finish(conn, job_id, state="skipped", reason=reason)
            LOGGER.info("Face analysis job %s skipped (%s)", job_id, reason)
            return {"job_id": job_id, "state": "skipped", "reason": reason}
        finish(conn, job_id, state="done", level=level, reason=reason)
        LOGGER.info("Face analysis job %s done (%s/%s)", job_id, level, reason)
        return {"job_id": job_id, "state": "done", "level": level, "reason": reason,
                "ledger": decision.get("ledger")}
    finally:
        if not keep_frames:
            _drop_frames(frames_dir)


def _recover_lost_jobs(conn) -> dict[str, int]:
    """Return the rows a killed worker left in ``processing`` to the queue."""
    recovered = recover_processing(conn, hours=RECOVERY_HOURS)
    conn.commit()
    if recovered.get("requeued") or recovered.get("failed"):
        LOGGER.info(
            "Recovered %d lost analysis %s; closed %d with missing frames",
            recovered.get("requeued", 0),
            "job" if recovered.get("requeued") == 1 else "jobs",
            recovered.get("failed", 0),
        )
    return recovered


def _recover_lost_jobs_at_startup() -> None:
    """First thing the process does: take back what a dead worker left behind."""
    try:
        conn = db.connect(DB_URL)
    except Exception:
        LOGGER.warning("Face analysis worker could not check for lost jobs at startup")
        return
    try:
        _recover_lost_jobs(conn)
    except Exception as exc:
        LOGGER.warning("Startup recovery of lost analysis jobs failed (%s)", type(exc).__name__)
        conn.rollback()
    finally:
        conn.close()


def _purge_stale(conn) -> int:
    removed = 0
    for frames_dir in stale_dirs(conn, hours=STALE_HOURS):
        if not os.path.isdir(frames_dir):
            continue
        if _drop_frames(frames_dir):
            removed += 1
    return removed


def run_cycle(conn, resource_governor=None) -> dict[str, Any] | None:
    """Claim and finish one analysis, or return None when deferred/empty."""
    if transfer_priority.playback_active():
        # The governor only approximates a viewer and grants one claim once its
        # defer budget is spent; analysis runs in the resolver's own CPU and
        # memory budget, so a session blocks the claim outright.
        return None
    if resource_governor is not None and resource_governor.should_defer("face"):
        return None
    job = claim_next(conn)
    if job is None:
        return None
    conn.commit()
    if resource_governor is not None:
        resource_governor.note_started("face")
    try:
        return process_one(conn, job)
    except Exception as exc:
        conn.rollback()
        abandon(conn, job["job_id"], error=type(exc).__name__)
        LOGGER.warning("Face analysis job %s returned to the queue (%s)", job["job_id"],
                       type(exc).__name__)
        return {"job_id": job["job_id"], "state": "queued", "reason": type(exc).__name__}
    finally:
        conn.commit()


def _maintain(conn, last: float) -> float:
    """Reclaim frame directories nobody is going to score, once an hour."""
    if time.monotonic() - last < MAINTENANCE_SECONDS:
        return last
    removed = _purge_stale(conn)
    conn.commit()
    if removed:
        LOGGER.info("Removed %d stale analysis frame directories", removed)
    return time.monotonic()


def _connect(conn):
    if conn is not None:
        try:
            conn.close()
        except Exception:
            LOGGER.debug("Could not close analysis queue connection", exc_info=True)
    return None


def _startup_queue_enabled() -> bool:
    """Whether this process has work, using the database the panel writes to.

    An operator can switch the schedule on from the panel, which is a database
    row. Deciding on the environment alone left that switch with no worker: sync
    queued films and nothing ever consumed them.
    """
    if os.getenv("PHASH_FACE_ANALYSIS_QUEUE", "false").strip().lower() == "true":
        return True
    try:
        conn = db.connect(DB_URL)
    except Exception:
        LOGGER.warning("Face analysis queue could not read the database; treating it as disabled")
        return False
    try:
        return queue_enabled(conn)
    finally:
        conn.close()


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    if not _startup_queue_enabled():
        LOGGER.warning(
            "Face analysis queue is disabled (PHASH_FACE_ANALYSIS_QUEUE and the database); exiting")
        return 0
    if not face_shadow_enabled():
        LOGGER.warning("Biometric shadow is disabled; the analysis worker has nothing to do")
    last_maintenance = 0.0
    last_recovery = 0.0
    last_job_at: float | None = None
    conn = None
    _recover_lost_jobs_at_startup()
    resource_governor = AdaptiveResourceGovernor(logger=LOGGER)
    while not _stop.is_set():
        try:
            conn = conn or db.connect(DB_URL)
            last_maintenance = _maintain(conn, last_maintenance)
            if time.monotonic() - last_recovery >= RECOVERY_SECONDS:
                # Same job as the startup pass, repeated so a long-lived worker
                # also picks up rows another worker lost.
                last_recovery = time.monotonic()
                _recover_lost_jobs(conn)
            publish_face_worker_status(conn, running=True, last_job_at=last_job_at)
            outcome = run_cycle(conn, resource_governor)
            if outcome is not None:
                last_job_at = time.time()
                publish_face_worker_status(conn, running=True, last_job_at=last_job_at)
            else:
                _stop.wait(POLL_SECONDS)
        except Exception as exc:
            LOGGER.warning("Face analysis worker cycle failed (%s)", type(exc).__name__)
            conn = _connect(conn)
            _stop.wait(POLL_SECONDS)
    try:
        if conn is not None:
            publish_face_worker_status(conn, running=False, last_job_at=last_job_at)
    except Exception:
        LOGGER.debug("Could not publish the worker stop status", exc_info=True)
    if conn is not None:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
