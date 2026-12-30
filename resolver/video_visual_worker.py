"""Worker for bounded Telegram frame signatures and visual pair screening."""
from __future__ import annotations

import hashlib
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request

from common import adaptive_throttle, db, phash_range_cache, range_probe, transfer_priority
from common.extraction_causes import sanitize_detail
from common.phash_endpoint import EndpointError
from common.telegram_transfer_budget import (DailyTelegramTransferBudgetExceeded,
                                            DailyTelegramTransferBudgetUnavailable)
from common.transfer_priority import PlaybackDeferred, SourceUnavailableDeferred
from common.video_visual_jobs import (SOURCE_DEFER_SECONDS, claim_next, defer_for_playback,
                                     finish_comparison, finish_failure, finish_signature,
                                     heartbeat, recover_expired)
from sync.video_visual import compare_pair
from sync.fingerprint_mp4 import (IncompleteMediaRead, MediaAllowanceExhausted,
                                 MediaLayoutUnreadable)
from sync.video_fingerprints import (FingerprintBudgetExceeded, FrameDecodeFailed,
                                    RangeBlockError, telegram_phash)

LOG = logging.getLogger("resolver.video_visual_worker")
DB_URL = (os.getenv("DATABASE_URL") or "").strip() or None
STOP = False
IDLE_SECONDS = 2

# What a stopped run means, in the same shape the extraction child already answers with
# (``resolver.phash_subprocess_entry._FAILURES``): a reason, whether another attempt can
# change it, and the wait before that attempt. Order matters, because the deferred and
# budgeted classes are all ``RuntimeError`` subclasses and ``RetryableRangeBlockError``
# is a ``RangeBlockError`` whose parent already files it.
#
# A reason the queue recognises as fixed gets one attempt, not three: re-running it reads
# the same window of the same film, spends the transfer allowance again and ends on the
# same line. Anything unrecognised keeps its type and its retry, so an unseen failure is
# never condemned by a table that has not met it.
_FAILURES = (
    (DailyTelegramTransferBudgetExceeded, "daily_transfer_budget_exhausted", False, None),
    (DailyTelegramTransferBudgetUnavailable, "transfer_budget_unavailable", False, None),
    (SourceUnavailableDeferred, "source_unavailable", True, SOURCE_DEFER_SECONDS),
    (FingerprintBudgetExceeded, "byte_budget_exhausted", False, None),
    (MediaAllowanceExhausted, "byte_budget_exhausted", False, None),
    (IncompleteMediaRead, "incomplete_media_read", True, None),
    (MediaLayoutUnreadable, "invalid_video", False, None),
    (FrameDecodeFailed, "decode_failed", False, None),
    (RangeBlockError, "range_rejected", False, None),
    (TimeoutError, "timeout", True, None),
)


def _filed_as(exc: BaseException) -> tuple[str, bool, int | None, bool]:
    """(code, retryable, retry_seconds, recognised) for one stopped run."""
    for error_type, code, retryable, retry_seconds in _FAILURES:
        if isinstance(exc, error_type):
            return code, retryable, retry_seconds, True
    return type(exc).__name__, True, None, False


def _stop(_signum, _frame):
    global STOP
    STOP = True


def _enabled() -> bool:
    return os.getenv("VIDEO_VISUAL_WORKER_ENABLED", "false").strip().lower() == "true"


def _resolver_ready() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8090/admin/health/ready", timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError, TimeoutError):
        return False


def _source(video: dict) -> str:
    fields = (str(video["id"]), str(video["duration"]), str(video.get("file_size_bytes") or ""),
              str(video.get("oshash") or ""))
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()


def _aspect(probe) -> float | None:
    if isinstance(probe, str):
        import json
        try:
            probe = json.loads(probe)
        except (TypeError, ValueError):
            return None
    if not isinstance(probe, dict):
        return None
    streams = [stream for stream in probe.get("streams", [])
               if isinstance(stream, dict) and stream.get("codec_type") == "video"]
    ratios = [float(stream["width"]) / float(stream["height"])
              for stream in streams if stream.get("width") and stream.get("height")]
    return ratios[0] if ratios else None


def _signature(job: dict) -> None:
    conn = db.connect(DB_URL)
    try:
        conn.row_factory = db.Record
        video = conn.execute("""SELECT v.id,v.duration,v.file_size_bytes,f.fingerprint AS oshash
                              FROM videos v LEFT JOIN video_fingerprints f ON f.video_id=v.id AND f.algorithm='OSHASH'
                              WHERE v.id=%s AND v.provider='telegram'""", (job["video_id"],)).fetchone()
    finally:
        conn.close()
    if not video or not video["duration"]:
        finish_failure(DB_URL, job, "source_missing", retryable=False)
        return
    video = dict(video)
    if _source(video) != job["source_key"]:
        finish_failure(DB_URL, job, "source_changed", retryable=False)
        return
    result = telegram_phash(video["id"], float(video["duration"]), byte_budget=256 * 1024 * 1024,
                            timeout_seconds=900, resolver_url="http://127.0.0.1:8090/admin",
                            cache_dir=os.getenv("PHASH_RANGE_CACHE_DIR", "/data/cache/phash-ranges"),
                            cache_id=job["id"], include_visual_signature=True, include_thumbnail=False)
    finish_signature(DB_URL, job, source_key=job["source_key"], duration=float(video["duration"]),
                     signature=result[2], contact_sheet=result[3])


def _comparison(job: dict) -> None:
    conn = db.connect(DB_URL)
    try:
        conn.row_factory = db.Record
        rows = conn.execute("""SELECT video_id,source_key,duration_seconds
                              FROM video_visual_signatures WHERE video_id=ANY(%s)
                              ORDER BY video_id""", ([job["left_id"], job["right_id"]],)).fetchall()
        videos = conn.execute("""SELECT v.id,v.duration,v.file_size_bytes,f.fingerprint AS oshash,
                              f.media_probe_data FROM videos v LEFT JOIN video_fingerprints f
                              ON f.video_id=v.id AND f.algorithm='OSHASH'
                              WHERE v.id=ANY(%s) ORDER BY v.id""",
                              ([job["left_id"], job["right_id"]],)).fetchall()
    finally:
        conn.close()
    if len(rows) != 2:
        finish_failure(DB_URL, job, "signature_missing", retryable=True)
        return
    left, right = dict(rows[0]), dict(rows[1])
    if (left["source_key"], right["source_key"]) != (job["source_key"], job["right_source_key"]):
        finish_failure(DB_URL, job, "source_changed", retryable=True)
        return
    if len(videos) != 2 or any(_source(dict(video)) != expected for video, expected in
                               zip(videos, (job["source_key"], job["right_source_key"]))):
        finish_failure(DB_URL, job, "source_changed", retryable=True)
        return
    state, evidence, sheet = compare_pair(
        job["left_id"], job["right_id"], float(left["duration_seconds"]), float(right["duration_seconds"]),
        left_aspect=_aspect(videos[0]["media_probe_data"]),
        right_aspect=_aspect(videos[1]["media_probe_data"]),
        cache_dir=os.getenv("PHASH_RANGE_CACHE_DIR", "/data/cache/phash-ranges"),
    )
    finish_comparison(DB_URL, job, state=state, evidence=evidence, frame_sheet=sheet)


def _process_claimed_job(job) -> bool:
    heartbeat_stop = threading.Event()
    heartbeat_thread = threading.Thread(target=_keep_lease, args=(job, heartbeat_stop), daemon=True)
    heartbeat_thread.start()
    deferred = False
    try:
        if (job["kind"] == "signature" and transfer_priority.priority_enabled()
                and transfer_priority.playback_active()):
            raise PlaybackDeferred("visual signature deferred for active playback")
        (_signature if job["kind"] == "signature" else _comparison)(job)
    except PlaybackDeferred:
        deferred = True
        if defer_for_playback(DB_URL, job):
            LOG.info("Visual job %s deferred for active playback", job["id"])
    except EndpointError as exc:
        # A misconfigured address is not the film's fault and never heals on a retry: the
        # extraction route refuses it with the reason token and no second attempt, so the
        # visual queue has to say the same thing (raport-recheck-2612 R3).
        LOG.warning("Visual job %s refused: %s", job["id"], exc.reason)
        finish_failure(DB_URL, job, exc.reason, retryable=False,
                       error_detail=f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        code, retryable, retry_seconds, recognised = _filed_as(exc)
        detail = f"{type(exc).__name__}: {exc}"
        if recognised:
            # The reason is known, so the traceback would say nothing the row does not:
            # 74 traceback blocks in one hour is noise that hides the one failure that
            # needs a stack. The redacted sentence is logged instead and kept on the row.
            LOG.warning("Visual job %s filed as %s: %s", job["id"], code,
                        sanitize_detail(detail)[:300])
        else:
            LOG.exception("Visual job %s failed", job["id"])
        finish_failure(DB_URL, job, code, retryable=retryable, error_detail=detail,
                       retry_seconds=retry_seconds)
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=2)
    return deferred


def _keep_lease(job, heartbeat_stop: threading.Event) -> None:
    while not heartbeat_stop.wait(15):
        try:
            if not heartbeat(DB_URL, job):
                LOG.error("Visual job lease was lost: %s", job["id"])
                return
        except Exception:
            LOG.exception("Could not extend visual job lease %s", job["id"])
            return


def _run_cycle() -> None:
    if not _resolver_ready():
        time.sleep(2)
        return
    if adaptive_throttle.background_blocked_by_disk():
        # A claimed signature pass fills the range cache the floor protects, so it
        # is not started at all; jobs stay queued and resume on the next poll.
        time.sleep(IDLE_SECONDS)
        return
    excluding = ()
    if transfer_priority.priority_enabled() and transfer_priority.playback_active():
        excluding = ("signature",)
    job = claim_next(DB_URL, excluded_kinds=excluding)
    if not job:
        time.sleep(2)
        return
    # Local-only comparisons (verify_pair) are never gated by a viewer; only
    # network signatures yield, and they are returned to the queue untouched.
    if _process_claimed_job(job):
        time.sleep(IDLE_SECONDS)


RANGE_CACHE_PURGE_SECONDS = 3600.0
_last_range_purge = 0.0


def _purge_range_caches(now: float | None = None) -> int:
    """Expire the byte-range caches this worker also fills."""
    return phash_range_cache.purge_expired(
        os.getenv("PHASH_RANGE_CACHE_DIR", "/data/cache/phash-ranges"), now=now,
    )


def _enforce_range_cache_byte_cap(now: float | None = None) -> int:
    """Drop least recently used range blocks past PHASH_RANGE_CACHE_MAX_BYTES."""
    return phash_range_cache.purge_over_byte_budget(
        os.getenv("PHASH_RANGE_CACHE_DIR", "/data/cache/phash-ranges"),
        phash_range_cache.configured_byte_cap(), now=now,
    ).removed


def _purge_range_caches_due(clock=None) -> None:
    """Run the range-cache expiry at most once an hour."""
    global _last_range_purge
    now = (clock or time.monotonic)()
    if now - _last_range_purge < RANGE_CACHE_PURGE_SECONDS:
        return
    _last_range_purge = now
    try:
        removed = _purge_range_caches()
        if removed:
            LOG.info("Removed %d expired pHash range caches", removed)
    except Exception as exc:
        LOG.warning("Could not purge expired pHash range caches (%s)", type(exc).__name__)
    try:
        evicted = _enforce_range_cache_byte_cap()
        if evicted:
            LOG.info("Evicted %d pHash range blocks past the byte cap", evicted)
    except Exception as exc:
        LOG.warning("Could not cap the pHash range cache by bytes (%s)", type(exc).__name__)


def main() -> int:
    # Frames and signatures are fetched here, through the gateway in ``sync/``:
    # the bytes belong to this resolver process, so it says so before any work.
    range_probe.declare_process_role("resolver")
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if not _enabled():
        LOG.info("Visual duplicate worker is idle; set VIDEO_VISUAL_WORKER_ENABLED=true to start it")
    first_cycle = True
    while not STOP:
        if not _enabled():
            time.sleep(IDLE_SECONDS)
            continue
        try:
            recover_expired(DB_URL, force=first_cycle)
            first_cycle = False
            _purge_range_caches_due()
            _run_cycle()
        except Exception:
            LOG.exception("Visual worker cycle failed")
            time.sleep(5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
