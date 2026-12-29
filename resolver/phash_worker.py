"""Single-owner durable worker for resolver-side pHash and artwork generation."""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

from common import db, extraction_causes, phash_jobs, phash_range_cache, transfer_priority
from common.adaptive_throttle import AdaptiveResourceGovernor
from common.app_version import __version__
from common.logging_setup import configure_logging
from common.worker_capabilities import publish_worker_capabilities

from resolver.admin_v2_phash import _store
from resolver.face_shadow import (
    apply_face_shadow_consequences,
    evaluate_face_shadow,
    face_shadow_enabled,
)

LOGGER = configure_logging("resolver.phash_worker")
DB_URL = (os.getenv("DATABASE_URL") or "").strip() or None
CAPABILITIES_PATH = os.getenv("PHASH_WORKER_CAPABILITIES_PATH", "/data/cache/phash-worker-capabilities.json")
HEALTH_URL = "http://127.0.0.1:8090/admin/health/ready"
POLL_SECONDS = 2
HEARTBEAT_SECONDS = 15
MAX_TIMEOUT_SECONDS = 1200
MAX_BYTE_BUDGET = 1024 * 1024 * 1024
PHASH_RANGE_CACHE_DIR = os.getenv("PHASH_RANGE_CACHE_DIR", "/data/cache/phash-ranges")
FACE_ANALYSIS_STALE_HOURS = os.getenv("FACE_ANALYSIS_STALE_HOURS", "24")
PHASH_RANGE_CACHE_TTL_SECONDS = 24 * 60 * 60
_stop = threading.Event()
_active_lock = threading.Lock()
_active_process: subprocess.Popen | None = None


def _handle_stop(_signum, _frame) -> None:
    _stop.set()
    with _active_lock:
        process = _active_process
    if process is not None and process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def _publish(running: bool) -> None:
    try:
        publish_worker_capabilities(
            CAPABILITIES_PATH, version=__version__, actions=("video_phash",), running=running,
        )
    except Exception as exc:
        LOGGER.warning("Could not publish pHash worker status (%s)", type(exc).__name__)


def _resolver_ready() -> bool:
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError, TimeoutError):
        return False


def face_analysis_separate() -> bool:
    """Run the face analysis in its own process, after the fingerprint is safe."""
    return os.getenv("PHASH_FACE_ANALYSIS_SEPARATE", "false").strip().lower() == "true"


def face_analysis_queue_enabled() -> bool:
    """Leave the frames for a worker instead of scoring them here (stage 5.6)."""
    return os.getenv("PHASH_FACE_ANALYSIS_QUEUE", "false").strip().lower() == "true"


def face_analysis_timeout_seconds() -> float:
    raw = os.getenv("PHASH_FACE_ANALYSIS_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw is not None else 120.0
    except (TypeError, ValueError):
        return 120.0
    return max(5.0, min(value, 900.0))


def _ml_frames_settings(job_kind: str) -> tuple[dict, str | None]:
    if job_kind == "thumbnail":
        return {}, None
    ml_enabled = os.getenv("PHASH_ML_FRAMES_ENABLED", "false").lower() == "true"
    shadow_enabled = face_shadow_enabled()
    if not ml_enabled and not shadow_enabled:
        return {}, None
    ml_root = ml_frames_root()
    try:
        os.makedirs(ml_root, mode=0o700, exist_ok=True)
        job_ml_dir = tempfile.mkdtemp(prefix="ml-job-", dir=ml_root)
    except OSError as exc:
        LOGGER.warning("Could not prepare ML frames directory (%s); continuing without ML", type(exc).__name__)
        return {}, None
    width = max(320, min(1920, int(os.getenv("PHASH_ML_FRAME_WIDTH", "960"))))
    max_bytes = max(0, min(512 * 1024 * 1024, int(os.getenv("PHASH_ML_MAX_BYTES", str(64 * 1024 * 1024)))))
    max_frames = max(0, min(50, int(os.getenv("PHASH_ML_MAX_FRAMES", "25"))))
    # A second ML frame between two pHash positions: one sighting is not support.
    extra_samples = max(0, min(1, int(os.getenv("PHASH_ML_EXTRA_SAMPLES", "0"))))
    settings: dict = {
        "ml_frames_dir": job_ml_dir,
        "ml_frame_width": width,
        "ml_max_bytes": max_bytes,
        "ml_max_frames": max_frames,
        "ml_extra_samples": extra_samples,
    }
    if shadow_enabled and face_analysis_separate():
        # Extraction only: the frames stay behind and the detector runs afterwards,
        # in a process whose failure cannot reach the fingerprint.
        settings["ml_keep_frames"] = True
    elif shadow_enabled:
        settings["face_shadow"] = True
    return settings, job_ml_dir


def _parse_worker_result(raw: str, job_kind: str) -> dict:
    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError
        if result.get("ok"):
            if result.get("thumbnail"):
                result["thumbnail"] = base64.b64decode(result["thumbnail"], validate=True)
            elif job_kind != "phash":
                raise ValueError("Missing thumbnail in worker result")
        elif result.get("error_detail"):
            result["error_detail"] = _safe_error_detail(result["error_detail"])
        return result
    except Exception as exc:
        detail = f"Invalid worker result ({type(exc).__name__}: {exc}); output: {raw[:500]}"
        return {"ok": False, "error_code": "generation_failed", "retryable": True,
                "error_detail": _safe_error_detail(detail)}


def _compute(job: dict) -> dict:
    job_kind = job.get("job_kind", "combined")
    ml_payload, job_ml_dir = _ml_frames_settings(job_kind)
    payload = {
        "video_id": job["video_id"], "duration_us": int(job["duration_us"]),
        "byte_budget": max(1, min(MAX_BYTE_BUDGET,
                                  int(os.getenv("PHASH_SERVER_BYTE_BUDGET", str(MAX_BYTE_BUDGET))))),
        "timeout_seconds": max(30, min(MAX_TIMEOUT_SECONDS,
                                       int(os.getenv("PHASH_SERVER_TIMEOUT_SECONDS", "600")))),
        "playback_bytes_per_second": max(64 * 1024, min(10_000_000,
            int(os.getenv("PHASH_SERVER_BYTES_PER_SECOND", str(2 * 1024 * 1024))))),
        "idle_bytes_per_second": max(64 * 1024, min(10_000_000,
            int(os.getenv("PHASH_SERVER_IDLE_BYTES_PER_SECOND", "10000000")))),
        "cache_dir": PHASH_RANGE_CACHE_DIR,
        "cache_id": (job["id"] if job_kind == "combined" else
                     f"split:{job['video_id']}:{job['algorithm_version']}:{job['decoder_profile']}"),
        "job_kind": job_kind,
        **ml_payload,
    }
    if job.get("_dedup_variant") is not None:
        payload["variant"] = job["_dedup_variant"]
    keep_frames = bool(ml_payload.get("ml_keep_frames")) and job_ml_dir is not None
    process = subprocess.Popen(
        [sys.executable, "-m", "resolver.phash_subprocess_entry"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    with _active_lock:
        global _active_process
        _active_process = process
    try:
        raw, stderr = process.communicate(json.dumps(payload), timeout=payload["timeout_seconds"] + 30)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        # No analysis will be queued for this attempt, so the frames are rubbish:
        # a kept directory with no row would never be claimed or purged.
        if job_ml_dir is not None and keep_frames:
            shutil.rmtree(job_ml_dir, ignore_errors=True)
        return {"ok": False, "error_code": "timeout", "retryable": True}
    finally:
        with _active_lock:
            _active_process = None
        if job_ml_dir is not None and not keep_frames:
            shutil.rmtree(job_ml_dir, ignore_errors=True)
    if process.returncode != 0:
        # Same reasoning as the timeout: the attempt failed before any row named
        # these frames, so nothing would ever claim them.
        if job_ml_dir is not None and keep_frames:
            shutil.rmtree(job_ml_dir, ignore_errors=True)
        return {"ok": False, "error_code": "generation_failed", "retryable": True,
                "error_detail": _safe_error_detail(stderr or f"Generator exited with status {process.returncode}")}
    result = _parse_worker_result(raw, job_kind)
    return _compute_face_frames(job, job_ml_dir, result, keep_frames)


def _compute_face_frames(job: dict, job_ml_dir: str | None, result: dict,
                         keep_frames: bool) -> dict:
    """Attach face analysis to a compute result; the frames are consumed either way."""
    if not keep_frames:
        return result
    if result.get("ok") and face_analysis_queue_enabled() \
            and _enqueue_face_analysis(job, job_ml_dir):
        # The frames belong to the queued analysis now; deleting them here
        # would hand the worker a directory that no longer exists.
        result["face_analysis_queued"] = True
        return result
    try:
        if result.get("ok"):
            result["face_shadow"] = _analyse_face_frames(job, job_ml_dir)
            # Scored and stored while the frames are still on disk, because this is the
            # last moment they exist: a run whose ledger refused the write can only be
            # retried with them. The proposal and the auto-cast wait for the fingerprint,
            # which ``_log_face_shadow`` pays once the job is filed.
            _record_inline_face_shadow(job, result)
            unwritten = _face_shadow_unwritten(result)
            if unwritten:
                result["face_shadow_unwritten"] = unwritten
                if _retry_face_analysis(job, job_ml_dir, unwritten):
                    # The row owns the directory now, and the queue will answer the
                    # records this attempt could not write.
                    result["face_analysis_queued"] = True
    finally:
        if not result.get("face_analysis_queued"):
            shutil.rmtree(job_ml_dir, ignore_errors=True)
    return result


def _record_inline_face_shadow(job: dict, result: dict) -> None:
    """Run the shadow decision for an inline analysis, without its consequences."""
    try:
        result["face_shadow_decision"] = evaluate_face_shadow(
            DB_URL, job["id"], result.get("face_shadow") or {}, logger=LOGGER,
            cancel=_stop.is_set, defer_consequences=True,
        )
    except Exception as exc:
        # The fingerprint is already computed and the job may still complete, but nothing
        # can be claimed about the biometric run - not even that it wrote a row.
        LOGGER.warning("Face shadow job %s failed inline (%s); keeping pHash",
                       job["id"], type(exc).__name__)
        result["face_shadow_decision"] = None


def _face_shadow_unwritten(result: dict) -> list[str]:
    """What the face run owes and cannot show. An unattributed run owes its decision."""
    if not face_shadow_enabled():
        return []
    if result.get("face_analysis_queued"):
        # This attempt never scored the frames: a queued analysis (or a retry row this
        # job just handed back) owns those records, and the row that carries them is the
        # one the worker will grade. Owning nothing means owing nothing here.
        return []
    decision = result.get("face_shadow_decision")
    if not isinstance(decision, dict):
        return ["decision"]
    ledger = decision.get("ledger")
    if not isinstance(ledger, dict):
        # The run was refused before it could write anything (the mode was unreadable), so
        # it owes no row - it just proved nothing either.
        return []
    return [str(name) for name in ledger.get("unwritten") or []]


def _retry_face_analysis(job: dict, frames_dir: str, unwritten: list[str]) -> bool:
    """Give an inline run that could not write its ledger back to the queue.

    Only when somebody can take the row: the frames of a queue nobody consumes are
    deleted with the rest, instead of sitting on the disk until the stale purge.
    """
    try:
        from common import db
        from common.face_analysis_jobs import enqueue
        from resolver.face_analysis_worker import queue_enabled

        conn = db.connect(DB_URL)
        try:
            if not queue_enabled(conn):
                LOGGER.warning("Face shadow job %s left no %s and the analysis queue is "
                               "disabled; the frames cannot be retried",
                               job.get("id"), " and ".join(unwritten))
                return False
            enqueue(conn, job_id=str(job["id"]), video_id=str(job["video_id"]),
                    frames_dir=str(frames_dir), trigger_mode="ledger-retry",
                    error="ledger_unwritten:" + "+".join(unwritten))
            conn.commit()
        finally:
            conn.close()
        LOGGER.warning("Face shadow job %s left no %s; frames handed back to the queue",
                       job.get("id"), " and ".join(unwritten))
        return True
    except Exception as exc:
        LOGGER.warning("Could not retry face analysis for job %s (%s)",
                       job.get("id"), type(exc).__name__)
        return False


def _enqueue_face_analysis(job: dict, frames_dir: str) -> bool:
    """File the frames for the analysis worker; fall back to inline on failure."""
    try:
        from common import db
        from common.face_analysis_jobs import enqueue

        conn = db.connect(DB_URL)
        try:
            enqueue(conn, job_id=str(job["id"]), video_id=str(job["video_id"]),
                    frames_dir=str(frames_dir))
            conn.commit()
        finally:
            conn.close()
        LOGGER.info("Face analysis for job %s queued", job.get("id"))
        return True
    except Exception as exc:
        LOGGER.warning("Could not queue face analysis for job %s (%s); analysing inline",
                       job.get("id"), type(exc).__name__)
        return False


def _analyse_face_frames(job: dict, frames_dir: str) -> dict | None:
    """Detect faces in the frames an extraction kept, in a separate process.

    A timeout, a crash or a missing model costs only the biometric analysis of this job:
    the fingerprint never passes through this process, so it cannot be damaged by it.
    """
    payload = {"video_id": job.get("video_id", ""), "frames_dir": frames_dir}
    process = subprocess.Popen(
        [sys.executable, "-m", "resolver.face_analysis_entry"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        raw, _stderr = process.communicate(json.dumps(payload),
                                          timeout=face_analysis_timeout_seconds())
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        LOGGER.warning("Face analysis for job %s timed out; keeping pHash", job.get("id"))
        return {"status": "skipped", "reason": "AnalysisTimeout",
                "video_id": str(job.get("video_id") or "")}
    if process.returncode != 0:
        LOGGER.warning("Face analysis for job %s failed; keeping pHash", job.get("id"))
        return {"status": "skipped", "reason": "AnalysisFailed",
                "video_id": str(job.get("video_id") or "")}
    try:
        result = json.loads(raw or "{}")
    except ValueError:
        return {"status": "skipped", "reason": "AnalysisUnreadable",
                "video_id": str(job.get("video_id") or "")}
    return result if isinstance(result, dict) else None


def _safe_error_detail(value: str) -> str:
    """Bound diagnostics and strip URLs, filesystem paths, and control characters."""
    return extraction_causes.sanitize_detail(value)


def _purge_expired_range_caches(now: float | None = None) -> int:
    """Remove the pHash cache directories whose ledger expired."""
    return phash_range_cache.purge_expired(
        PHASH_RANGE_CACHE_DIR, ttl_seconds=PHASH_RANGE_CACHE_TTL_SECONDS, now=now,
    )


def _enforce_range_cache_byte_cap(now: float | None = None) -> int:
    """Drop least recently used range blocks past PHASH_RANGE_CACHE_MAX_BYTES."""
    return phash_range_cache.purge_over_byte_budget(
        PHASH_RANGE_CACHE_DIR, phash_range_cache.configured_byte_cap(), now=now,
    ).removed


def _maintain_lease(job: dict, leader, heartbeat_stop: threading.Event,
                    lease_lost: threading.Event) -> None:
    """Heartbeat loop run on a helper thread while a job is processed."""
    while not heartbeat_stop.wait(HEARTBEAT_SECONDS):
        try:
            leader.execute("SELECT 1")
            if not phash_jobs.heartbeat(DB_URL, job["id"], job["lease_token"]):
                lease_lost.set()
                _handle_stop(signal.SIGTERM, None)
                return
            _publish(True)
        except Exception:
            lease_lost.set()
            _handle_stop(signal.SIGTERM, None)
            return


def _record_failed_result(job: dict, result: dict) -> None:
    error_code = result.get("error_code", "generation_failed")
    if error_code == "playback_deferred":
        if phash_jobs.defer_for_playback(DB_URL, job):
            LOGGER.info("pHash job %s deferred for active playback", job["id"])
    elif error_code == "daily_transfer_budget_exhausted":
        phash_jobs.defer_until_daily_reset(DB_URL, job)
    else:
        phash_jobs.finish_failure(
            DB_URL, job, error_code,
            retryable=bool(result.get("retryable")),
            error_detail=result.get("error_detail", ""),
        )


def _store_success(job: dict, result: dict) -> bool:
    """Persist a successful generation. Returns False when the job was not completed."""
    conn = db.connect(DB_URL)
    try:
        conn.row_factory = db.Record
        locked = conn.execute(
            """SELECT 1 FROM video_phash_jobs WHERE id=%s AND state='processing'
               AND lease_token=%s AND lease_until >= CURRENT_TIMESTAMP FOR UPDATE""",
            (job["id"], job["lease_token"]),
        ).fetchone()
        if not locked:
            conn.rollback()
            return False
        if job.get("job_kind", "combined") == "thumbnail":
            conn.execute(
                """INSERT INTO video_phash_thumbnails(video_id,image_bytes) VALUES (%s,%s)
                   ON CONFLICT(video_id) DO UPDATE SET image_bytes=EXCLUDED.image_bytes,
                   updated_at=CURRENT_TIMESTAMP""", (job["video_id"], result["thumbnail"]),
            )
            outcome = "stored"
        else:
            outcome = _store(
                SimpleNamespace(HUB_DB_URL=DB_URL), job["video_id"], result["fingerprint"],
                job["decoder_profile"], job["submitted_by_user_id"], result.get("thumbnail"),
                connection=conn,
            )
        if outcome == "conflict":
            conn.rollback()
            phash_jobs.finish_failure(DB_URL, job, "fingerprint_conflict", retryable=False)
            return False
        if not phash_jobs.finish_success(conn, job, result["fingerprint"], int(result["bytes_read"])):
            conn.rollback()
            return False
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return True


def _record_process_exception(job: dict, exc: Exception, lease_lost: threading.Event) -> None:
    error_detail = _safe_error_detail(f"{type(exc).__name__}: {exc}")
    LOGGER.error("pHash job %s failed (%s): %s", job["id"], type(exc).__name__, error_detail)
    if not lease_lost.is_set() and not _stop.is_set():
        try:
            phash_jobs.finish_failure(DB_URL, job, "generation_failed", retryable=True,
                                      error_detail=error_detail)
        except Exception:
            LOGGER.exception("Could not record pHash job failure %s", job["id"])


def _log_face_shadow(job: dict, result: dict) -> None:
    """Pay the face run's consequences now that the fingerprint is filed, and say what it owes.

    An inline run was already scored and stored by ``_compute_face_frames``; only the
    proposal and the auto-cast waited for this point, so a job whose fingerprint was never
    stored cannot leave a reviewer's proposal or a cast behind. The legacy in-process path
    has no frames left and still runs the whole evaluation here.
    """
    if not face_shadow_enabled():
        return
    if not isinstance(result.get("face_shadow_decision"), dict):
        if not result.get("face_shadow"):
            return
        try:
            result["face_shadow_decision"] = evaluate_face_shadow(
                DB_URL, job["id"], result["face_shadow"], logger=LOGGER,
                cancel=_stop.is_set,
            )
        except Exception as exc:
            LOGGER.warning("Face shadow job %s failed (%s); keeping pHash", job["id"], type(exc).__name__)
    if not isinstance(result.get("face_shadow_decision"), dict):
        result["face_shadow_unwritten"] = _face_shadow_unwritten(result)
        return
    try:
        apply_face_shadow_consequences(
            DB_URL, job["id"], result.get("face_shadow") or {},
            result["face_shadow_decision"], logger=LOGGER,
        )
    except Exception as exc:
        LOGGER.warning("Face shadow job %s consequences skipped (%s); keeping pHash",
                       job["id"], type(exc).__name__)
    result["face_shadow_unwritten"] = _face_shadow_unwritten(result)


def _dedup_applicable(job: dict) -> bool:
    if job.get("job_kind", "combined") != "phash":
        return False
    if not str(job.get("video_id") or "").startswith("telegram:"):
        return False
    from common import phash_dedup
    return phash_dedup.enabled()


def _resolver_needs_face_frames() -> bool:
    def _flag(name: str) -> bool:
        return (os.getenv(name) or "").strip().lower() == "true"
    return _flag("PHASH_ML_FRAMES_ENABLED") or _flag("PHASH_FACE_SHADOW_ENABLED")


def _resolver_face_analysis_handled(result: dict) -> bool:
    if result.get("face_analysis_queued"):
        return True
    shadow = result.get("face_shadow")
    return isinstance(shadow, dict) and shadow.get("status") == "ok"


def _dedup_identity(job: dict) -> tuple[dict, str]:
    from common import phash_dedup
    from common.phash_backfill import PHASH_ALGORITHM_VERSION, PHASH_DECODER_PROFILE

    try:
        chosen_variant, _original_size = phash_dedup.resolve_variant(
            str(job["video_id"]), "auto", resolver_url="http://127.0.0.1:8090",
        )
    except Exception:
        LOGGER.debug("Variant resolution failed for resolver pHash %s", job.get("id"), exc_info=True)
        chosen_variant = None
    identity = phash_dedup.build_identity(
        video_id=str(job["video_id"]), duration_us=int(job["duration_us"]),
        algorithm_version=job.get("algorithm_version") or PHASH_ALGORITHM_VERSION,
        decoder_profile=job.get("decoder_profile") or PHASH_DECODER_PROFILE,
        variant=chosen_variant or "original", provider="telegram",
    )
    return identity, chosen_variant or "original"


def _dedup_result_usable(result: dict) -> bool:
    if not result.get("fingerprint"):
        return False
    if _resolver_needs_face_frames() and not result.get("face_analysis_handled"):
        return False
    return True


def _dedup_reused(job: dict, claim, lease_lost: threading.Event) -> bool:
    """Store the winner's fingerprint for this job; False when the claim was won."""
    if not claim.reused:
        return False
    winner = claim.result or {}
    LOGGER.info("pHash job %s reuses %s result for %s", job.get("id"),
                winner.get("source"), job.get("video_id"))
    if lease_lost.is_set() or _stop.is_set():
        return True
    result = {
        "ok": True,
        "fingerprint": winner.get("fingerprint"),
        "bytes_read": 0,
        "thumbnail": None,
        "dedup_reused": True,
    }
    if not _store_success(job, result):
        return True
    LOGGER.info("Video %s job %s completed via dedup reuse", job.get("job_kind", "phash"),
                job["id"])
    return True


def _dedup_wait_outcome(job: dict, claim) -> bool:
    """Handle deferred/timeout/aborted claims; True when the job must not compute now."""
    from common import phash_dedup

    if claim.deferred_playback:
        try:
            if phash_jobs.defer_for_playback(DB_URL, job):
                LOGGER.info("pHash job %s deferred for active playback during dedup wait", job["id"])
        except Exception as exc:
            LOGGER.warning("Could not defer pHash job %s for playback after dedup wait (%s)",
                           job["id"], type(exc).__name__)
        return True
    if claim.timed_out:
        phash_dedup.note("resolver_dedup_wait_timeout")
        try:
            if phash_jobs.defer_dedup(DB_URL, job):
                LOGGER.info("pHash job %s deferred after dedup wait timeout", job["id"])
        except Exception as exc:
            LOGGER.warning("Could not defer pHash job %s after dedup wait (%s)",
                           job["id"], type(exc).__name__)
        return True
    return claim.aborted


def _dedup_owner(job: dict, claim, lease_lost: threading.Event, variant: str) -> None:
    job_for_compute = dict(job)
    job_for_compute["_dedup_variant"] = variant
    result = _compute(job_for_compute)
    if lease_lost.is_set() or _stop.is_set():
        claim.release_cancelled("lease_lost_or_stop")
        return
    if not result.get("ok"):
        try:
            _record_failed_result(job, result)
        finally:
            if result.get("error_code") == "playback_deferred":
                claim.release_deferred("playback_deferred")
            else:
                claim.release_failed(result.get("error_code") or "generation_failed")
        return
    if not _store_success(job, result):
        if lease_lost.is_set() or _stop.is_set():
            claim.release_cancelled("lease_lost_or_stop")
        else:
            claim.release_failed("store_not_completed")
        return
    _log_face_shadow(job, result)
    unwritten = _face_shadow_unwritten(result)
    claim.complete({
        "fingerprint": result.get("fingerprint"),
        "bytes_read": int(result.get("bytes_read") or 0),
        "source": "resolver",
        # A run that left records unwritten is not an answer anybody else's job may reuse:
        # `_dedup_result_usable` sends those jobs off to compute their own faces.
        "face_analysis_handled": _resolver_face_analysis_handled(result) and not unwritten,
        "face_analysis_queued": bool(result.get("face_analysis_queued")),
        "face_shadow_unwritten": unwritten,
        "stored": True,
    })
    if unwritten:
        LOGGER.warning("Video %s job %s stored its fingerprint but the face run left no %s",
                       job.get("job_kind", "phash"), job["id"], " and ".join(unwritten))
        return
    LOGGER.info("Video %s job %s completed", job.get("job_kind", "phash"), job["id"])


def _process_dedup(job: dict, lease_lost: threading.Event) -> None:
    from common import phash_dedup

    identity, variant = _dedup_identity(job)
    with phash_dedup.claim_work(
        identity, role="resolver", job_id=job.get("id"),
        should_abort=lambda: lease_lost.is_set() or _stop.is_set(),
        result_usable=_dedup_result_usable,
    ) as claim:
        if _dedup_reused(job, claim, lease_lost):
            return
        if _dedup_wait_outcome(job, claim):
            return
        _dedup_owner(job, claim, lease_lost, variant)


def _process(job: dict, leader) -> None:
    heartbeat_stop = threading.Event()
    lease_lost = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_maintain_lease, args=(job, leader, heartbeat_stop, lease_lost), daemon=True,
    )
    heartbeat_thread.start()
    try:
        if _dedup_applicable(job):
            _process_dedup(job, lease_lost)
            return
        result = _compute(job)
        if lease_lost.is_set() or _stop.is_set():
            return
        if not result.get("ok"):
            _record_failed_result(job, result)
            return
        if not _store_success(job, result):
            return
        _log_face_shadow(job, result)
        unwritten = _face_shadow_unwritten(result)
        if unwritten:
            LOGGER.warning("Video %s job %s stored its fingerprint but the face run left"
                           " no %s", job.get("job_kind", "combined"), job["id"],
                           " and ".join(unwritten))
            return
        LOGGER.info("Video %s job %s completed", job.get("job_kind", "combined"), job["id"])
    except Exception as exc:
        _record_process_exception(job, exc, lease_lost)
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=3)


def ml_frames_root() -> str:
    """Where extraction keeps its frames, shared with the analysis worker."""
    return (os.getenv("PHASH_ML_FRAMES_DIR") or "/data/cache/phash-ml-frames").strip()


def _sweep_orphan_ml_dirs_logged() -> None:
    """Reclaim frame directories no analysis row ever named.

    The queue's own purge can only see directories a row points at; a worker killed
    between creating one and filing the row leaves a directory nobody knows about.
    """
    root = ml_frames_root()
    if not os.path.isdir(root):
        return
    try:
        from common import db
        from common.face_analysis_jobs import orphan_dirs

        conn = db.connect(DB_URL)
        try:
            orphans = orphan_dirs(conn, root, hours=max(1, int(FACE_ANALYSIS_STALE_HOURS)))
        finally:
            conn.close()
        for path in orphans:
            shutil.rmtree(path, ignore_errors=True)
        if orphans:
            LOGGER.info("Removed %d unused ML frame directories", len(orphans))
    except Exception as exc:
        LOGGER.warning("Could not sweep unused ML frame directories (%s)", type(exc).__name__)


def _purge_range_caches_logged() -> None:
    try:
        removed = _purge_expired_range_caches()
        if removed:
            LOGGER.info("Removed %d expired pHash range caches", removed)
    except Exception as exc:
        LOGGER.warning("Could not purge expired pHash range caches (%s)", type(exc).__name__)
    try:
        evicted = _enforce_range_cache_byte_cap()
        if evicted:
            LOGGER.info("Evicted %d pHash range blocks past the byte cap", evicted)
    except Exception as exc:
        LOGGER.warning("Could not cap the pHash range cache by bytes (%s)", type(exc).__name__)


def _requeue_expired_leases() -> None:
    recovered = phash_jobs.recover_expired(DB_URL)
    if recovered:
        LOGGER.warning("Re-queued %d pHash jobs after expired leases", recovered)


def _has_pending_jobs(leader) -> bool:
    """Cheap leader-side probe: does the queue hold queued or in-flight work?

    Lease recovery, the resolver self-probe and claims each cost a fresh
    database connection or an HTTP round trip, so an idle queue should skip
    them. A failed probe (unknown schema, lost session) answers True to keep
    the previous always-check behaviour: a stuck 'processing' row must never
    stop recovery.
    """
    try:
        row = leader.execute(
            "SELECT 1 FROM video_phash_jobs WHERE state IN ('queued', 'processing') LIMIT 1"
        ).fetchone()
        return row is not None
    except Exception:
        return True


def _close_quietly(leader) -> None:
    try:
        leader.close()
    except Exception:
        LOGGER.debug("Could not close pHash queue leader connection", exc_info=True)


def _acquire_leader(last_recovery: float) -> tuple:
    """Try to become the queue leader. Returns (leader_or_None, last_recovery)."""
    leader = None
    try:
        leader = phash_jobs.worker_lock(DB_URL)
        if leader is not None:
            _requeue_expired_leases()
            last_recovery = time.monotonic()
    except Exception as exc:
        LOGGER.warning("pHash queue is unavailable (%s)", type(exc).__name__)
        if leader is not None:
            _close_quietly(leader)
        leader = None
    return leader, last_recovery


def _run_cycle(leader, last_recovery: float, resource_governor=None) -> float:
    """Run one claim cycle as leader. Returns the updated recovery timestamp."""
    if transfer_priority.priority_enabled() and transfer_priority.playback_active():
        # No database probe or claim while a viewer is active: avoid wakeups
        # and keep the queue untouched.  Resume automatically within one poll.
        _stop.wait(max(POLL_SECONDS, transfer_priority.worker_poll_seconds()))
        return last_recovery
    if resource_governor is not None and resource_governor.should_defer("phash"):
        _stop.wait(max(POLL_SECONDS, transfer_priority.worker_poll_seconds()))
        return last_recovery
    leader.execute("SELECT 1")
    if not _has_pending_jobs(leader):
        # Idle queue: one cheap probe replaces the per-cycle recovery
        # connection and resolver self-probe.
        _stop.wait(POLL_SECONDS)
        return last_recovery
    if time.monotonic() - last_recovery >= POLL_SECONDS:
        _requeue_expired_leases()
        last_recovery = time.monotonic()
    if not _resolver_ready():
        _stop.wait(POLL_SECONDS)
        return last_recovery
    job = phash_jobs.claim_next(DB_URL)
    if job is None:
        _stop.wait(POLL_SECONDS)
        return last_recovery
    if resource_governor is not None:
        resource_governor.note_started("phash")
    LOGGER.info("Claimed pHash job %s (attempt %s)", job["id"], job["attempts"])
    _process(job, leader)
    return last_recovery


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    leader = None
    last_publish = 0.0
    last_recovery = 0.0
    last_cache_purge = 0.0
    last_orphan_sweep = 0.0
    resource_governor = AdaptiveResourceGovernor(logger=LOGGER)
    while not _stop.is_set():
        if time.monotonic() - last_publish >= 5:
            _publish(True)
            last_publish = time.monotonic()
        if time.monotonic() - last_orphan_sweep >= 3600:
            # Scheduled face analysis can extract frames without uploading anything,
            # so this sweep must not wait for PHASH_UPLOAD_ENABLED: a directory left
            # behind by a failed store would otherwise sit there for ever.
            _sweep_orphan_ml_dirs_logged()
            last_orphan_sweep = time.monotonic()
        if not os.getenv("PHASH_UPLOAD_ENABLED", "false").lower() == "true":
            _stop.wait(POLL_SECONDS)
            continue
        if time.monotonic() - last_cache_purge >= 3600:
            # The visual duplicate worker fills the same cache and expires it on
            # its own loop, so this one keeps touching the disk only when it works.
            _purge_range_caches_logged()
            last_cache_purge = time.monotonic()
        if leader is None:
            leader, last_recovery = _acquire_leader(last_recovery)
            if leader is None:
                _stop.wait(POLL_SECONDS)
                continue
        try:
            last_recovery = _run_cycle(leader, last_recovery, resource_governor)
        except Exception as exc:
            LOGGER.error("pHash worker cycle failed (%s)", type(exc).__name__)
            _close_quietly(leader)
            leader = None
            _stop.wait(POLL_SECONDS)
    if leader is not None:
        leader.close()
    _publish(False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
