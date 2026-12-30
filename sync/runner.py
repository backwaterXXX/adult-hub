import json
import os
import random
import sys
import time
import signal
import subprocess
import threading
import tempfile
from typing import Optional
from common.logging_setup import configure_logging
from common import range_probe

LOGGER = configure_logging("sync.runner")

from sync.runner_helpers import (  # noqa: E402
    _WaitTimers,
    _sync_child_args,
    calculate_next_sleep_seconds,  # noqa: F401 - re-exported for runner.<name> callers
    format_duration,  # noqa: F401 - re-exported for runner.<name> callers
)

try:
    from common.config_loader import ConfigError
except ImportError:
    class ConfigError(Exception):
        pass

try:
    from common.job_queue import claim_job, finish_job, heartbeat_job, requeue_processing, pending_actions, reclaim_stale_processing, WORKER_ACTIONS, ALL_ACTIONS
except ImportError:  # pragma: no cover - the shared package ships in both images
    claim_job = finish_job = requeue_processing = None
    heartbeat_job = None
    pending_actions = None
    reclaim_stale_processing = None
    WORKER_ACTIONS = ()
    ALL_ACTIONS = ()

try:
    from common.worker_capabilities import publish_worker_capabilities
except ImportError:  # pragma: no cover - older deployments do not publish capabilities
    publish_worker_capabilities = None

try:
    from common.admin_schedules import dispatch_due_schedules
except ImportError:  # pragma: no cover - older deployments may not have migrations yet
    dispatch_due_schedules = None

try:
    from common.system_schedules import (
        claim_due_system_schedule, dispatch_due_system_schedules, ensure_system_schedules,
        finish_system_schedule, list_system_schedules, recover_system_schedules,
        reschedule_system_schedule, system_run_pending,
    )
except ImportError:  # pragma: no cover - older deployments may not have migrations yet
    claim_due_system_schedule = dispatch_due_system_schedules = ensure_system_schedules = finish_system_schedule = list_system_schedules = recover_system_schedules = reschedule_system_schedule = None
    system_run_pending = None

try:
    from sync.db_schema import init_db
except ImportError:  # pragma: no cover - module is present in the sync image
    init_db = None

try:
    from common.catalog_audit import summary_line
    from sync.catalog_audit_schedule import run_catalog_audit
except ImportError:  # pragma: no cover - older deployments ship neither module
    summary_line = run_catalog_audit = None

try:
    from common.app_version import __version__ as APP_VERSION
except ImportError:
    APP_VERSION = os.getenv("APP_VERSION", "0+unknown")

# Config globals — safe defaults until _init_config() runs. The daemon entry point
# (__main__ below) calls _init_config(), so importing this module never exits the process.
interval: int = 900
daily_at: Optional[str] = None
run_on_startup: bool = True
BASE_BACKOFF_SECONDS: int = 30
MAX_BACKOFF_SECONDS: int = 900
SHUTDOWN_GRACE_SECONDS: int = 180


def _init_config() -> None:
    """Load configuration into the module-level constants; exits the process on a config error.

    Called only by the daemon entry point, never as a side effect of import.
    """
    global interval, daily_at, run_on_startup
    global BASE_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS, SHUTDOWN_GRACE_SECONDS
    try:
        from common.config_loader import load_config
        cfg = load_config()
        interval = cfg.sync.interval_minutes * 60
        daily_at = getattr(cfg.sync, "daily_at", None)
        run_on_startup = getattr(cfg.sync, "run_on_startup", True)
        BASE_BACKOFF_SECONDS = cfg.sync.retry_backoff_base_seconds
        MAX_BACKOFF_SECONDS = cfg.sync.retry_backoff_max_seconds
        SHUTDOWN_GRACE_SECONDS = getattr(cfg.sync, "shutdown_grace_seconds", 180)
    except ConfigError as ce:
        LOGGER.critical("[sync-daemon] FATAL CONFIG ERROR: %s", ce)
        sys.exit(1)
    except Exception as e:
        LOGGER.critical("[sync-daemon] FATAL: config load failed unexpectedly: %s", e)
        sys.exit(1)


stop_event = threading.Event()
_process_lock = threading.RLock()  # guards current_process; re-entrant so the signal handler can run inside a locked block on the main thread
current_process = None
consecutive_errors = 0
requested_source = None
requested_sync_mode = "scheduled"
system_sync_due = False
SYNC_JOB_HEARTBEAT_INTERVAL_SECONDS = 15

def signal_handler(signum, frame):
    LOGGER.info("[sync-daemon] Received shutdown signal, stopping...")
    stop_event.set()
    with _process_lock:
        proc = current_process
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            LOGGER.debug("Ignored exception in signal_handler")

def install_signal_handlers() -> None:
    """Route SIGTERM and SIGINT to a graceful stop. Called only by the daemon entry point."""
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)


def log_startup_banner() -> None:
    if daily_at:
        LOGGER.info("[sync-daemon] Adult-Hub %s; scheduled daily sync at %s (retry base %ss, max %ss)...", APP_VERSION, daily_at, BASE_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS)
    else:
        LOGGER.info("[sync-daemon] Adult-Hub %s; starting periodic sync runner (every %s min, retry base %ss, max %ss)...", APP_VERSION, interval // 60, BASE_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS)

TRIGGER_FILE = os.getenv("SYNC_TRIGGER_FILE", "/data/cache/sync.trigger")
STATUS_FILE = os.getenv("SYNC_STATUS_FILE", "/data/cache/sync_status.json")
DB_URL = (os.getenv("DATABASE_URL") or "").strip() or None
WORKER_CAPABILITIES_FILE = os.getenv("ADMIN_WORKER_CAPABILITIES_PATH", "/data/cache/worker-capabilities.json")
SYNC_HISTORY_FILE = os.getenv("SYNC_HISTORY_FILE", "/data/cache/sync_history.json")


def _failed_sync_sources(started_at: int, ended_at: int, source_filter: str | None) -> list[dict]:
    """Read safe per-source failures for the sync child that just finished."""
    try:
        with open(SYNC_HISTORY_FILE, encoding="utf-8") as history_file:
            history = json.load(history_file)
        runs = history.get("runs", []) if isinstance(history, dict) else []
        matching = [run for run in runs if isinstance(run, dict)
                    and type(run.get("started_at")) is int
                    and started_at - 2 <= run["started_at"] <= ended_at
                    and run.get("source_filter") == source_filter]
        if not matching:
            return []
        run = max(matching, key=lambda item: item.get("started_at", 0))
        failures = []
        for source in run.get("sources", []):
            if not isinstance(source, dict) or source.get("success") is not False:
                continue
            label = source.get("label")
            error = source.get("error")
            if isinstance(label, str) and len(label) <= 256:
                item = {"label": label}
                if isinstance(error, str) and error in {
                    "Sync failed (RuntimeError).", "Sync failed (TimeoutError).",
                    "Sync failed (ValueError).", "Sync failed (OSError).",
                }:
                    item["error"] = error
                if (str(source.get("source", "")).startswith("telegram:")
                        and error == "Sync failed (RuntimeError)."):
                    detail = source.get("detail")
                    if isinstance(detail, str) and 0 < len(detail) <= 700:
                        item["detail"] = detail
                    else:
                        item["detail"] = "Telegram fetch/history operation failed."
                failures.append(item)
        return failures[:100]
    except (OSError, ValueError, TypeError):
        return []


def publish_worker_heartbeat(running: bool = True) -> None:
    if publish_worker_capabilities is None:
        return
    try:
        publish_worker_capabilities(
            WORKER_CAPABILITIES_FILE, version=APP_VERSION, actions=ALL_ACTIONS, running=running
        )
    except Exception as e:
        LOGGER.warning("[sync-daemon] Could not publish worker capabilities: %s", e)
    try:
        from common import db
        from common.phash_schedule_face import publish_sync_face_cast_status

        # The operator can switch the schedule on in the database, and the panel
        # reads this heartbeat: publish from the same settings the pipeline uses.
        conn = None
        try:
            conn = db.connect(DB_URL) if DB_URL else None
            publish_sync_face_cast_status(conn, running=running)
        finally:
            if conn is not None:
                conn.close()
    except Exception as e:
        LOGGER.debug("[sync-daemon] Could not publish sync face-cast status: %s", e)


def worker_heartbeat_loop() -> None:
    while not stop_event.is_set():
        publish_worker_heartbeat()
        stop_event.wait(5.0)


def update_sync_status(running: bool, exit_code: Optional[int] = None, success: Optional[bool] = None, source: Optional[str] = None):
    try:
        from pathlib import Path
        p = Path(STATUS_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "running": running,
            "updated_at": int(time.time()),
            "updated_human": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if running:
            data["started_at"] = int(time.time())
            data["active_source"] = source
        else:
            data["last_exit_code"] = exit_code
            data["last_success"] = success
        fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_name, 0o666)
            except OSError:
                pass
            os.replace(tmp_name, p)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except Exception as e:
        LOGGER.warning("[sync-daemon] Could not update status file: %s", e)


def run_jobs_worker() -> int:
    """Run ``python -m sync.sync --jobs-only`` to process queued jobs without a full sync."""
    global current_process
    LOGGER.info("[sync-daemon] On-demand jobs trigger detected, executing jobs-only worker...")
    timers = _WaitTimers()
    try:
        proc = subprocess.Popen([sys.executable, "-m", "sync.sync", "--jobs-only"])
        with _process_lock:
            current_process = proc
        while proc.poll() is None:
            if stop_event.is_set():
                _stop_child(proc)
                break
            _dispatch_system_schedules_due(timers)
            _dispatch_admin_schedules_due(timers)
            _dispatch_artwork_schedule_due(timers)
            _dispatch_audit_schedule_due(timers)
            _dispatch_automation_schedule_due(timers)
            time.sleep(0.2)
        code = proc.returncode if proc.returncode is not None else 0
        if code != 0:
            LOGGER.warning("[sync-daemon] Jobs worker exited with code %s", code)
        return code
    except Exception as e:
        LOGGER.warning("[sync-daemon] Jobs worker execution error: %s", e)
        return -1
    finally:
        with _process_lock:
            current_process = None


def log_next_sync_schedule():
    try:
        schedule = next(item for item in list_system_schedules(DB_URL) if item["id"] == "library-sync")
        if schedule.get("enabled") and schedule.get("next_run_at"):
            from datetime import datetime
            from zoneinfo import ZoneInfo
            zone = schedule.get("timezone", "UTC")
            upcoming = datetime.fromisoformat(schedule["next_run_at"]).astimezone(ZoneInfo(zone))
            LOGGER.info("[sync-daemon] Next scheduled sync at %s (%s).", upcoming.isoformat(), zone)
        else:
            LOGGER.info("[sync-daemon] Library sync schedule is disabled or has no next run.")
    except Exception as exc:
        LOGGER.warning("[sync-daemon] Could not read next sync schedule: %s", exc)


def _poll_system_schedule(timers: _WaitTimers, allow_schedule: bool) -> bool:
    """True when the Library sync cron slot was claimed, so the wait should end."""
    global system_sync_due
    if allow_schedule and claim_due_system_schedule and time.monotonic() >= timers.next_system_schedule_check:
        try:
            if claim_due_system_schedule(DB_URL, "library-sync"):
                system_sync_due = True
                return True
        except Exception as e:
            if time.monotonic() >= timers.next_system_schedule_error_log:
                LOGGER.warning("[sync-daemon] Could not check the Library sync cron schedule: %s", e)
                timers.next_system_schedule_error_log = time.monotonic() + 60.0
        timers.next_system_schedule_check = time.monotonic() + 10.0
    return False


def _dispatch_admin_schedules_due(timers: _WaitTimers) -> bool:
    """Queue due Admin schedules. True when any were queued (a worker wake-up)."""
    worker_wake = False
    if dispatch_due_schedules and time.monotonic() >= timers.next_schedule_dispatch:
        try:
            worker_wake = dispatch_due_schedules(DB_URL) > 0
        except Exception as e:
            if time.monotonic() >= timers.next_schedule_error_log:
                LOGGER.warning("[sync-daemon] Could not dispatch Admin schedules: %s", e)
                timers.next_schedule_error_log = time.monotonic() + 60.0
        timers.next_schedule_dispatch = time.monotonic() + 30.0
    return worker_wake


def _dispatch_system_schedules_due(timers: _WaitTimers) -> bool:
    """Queue due system schedules (database-backup). True when any were queued."""
    worker_wake = False
    if dispatch_due_system_schedules and time.monotonic() >= timers.next_system_schedule_dispatch:
        try:
            worker_wake = dispatch_due_system_schedules(DB_URL) > 0
        except Exception as e:
            if time.monotonic() >= timers.next_system_schedule_error_log:
                LOGGER.warning("[sync-daemon] Could not dispatch system schedules: %s", e)
                timers.next_system_schedule_error_log = time.monotonic() + 60.0
        timers.next_system_schedule_dispatch = time.monotonic() + 15.0
    return worker_wake


def _dispatch_artwork_batch() -> tuple[bool, int]:
    try:
        from pathlib import Path
        from sync.artwork_schedule import queue_artwork_generation_batch
        result = queue_artwork_generation_batch(DB_URL, Path(os.getenv("MEDIA_DIR", "/media/adult")))
        queued = len(result.get("job_ids") or [])
        LOGGER.info(
            "[sync-daemon] Daily artwork generation queued %s job(s) from %s candidate(s); "
            "%s stale artwork finding(s) resolved; %s repeated poster hash(es) in %s cluster(s) known.",
            queued, result.get("candidates", 0), result.get("artwork_findings_resolved", 0),
            result.get("repeated_artwork_hashes", 0), result.get("repeated_artwork_clusters", 0),
        )
        try:
            from common import adaptive_throttle

            reason = adaptive_throttle.disk_floor_reason()
            if reason:
                # The prewarm is the one part of this pass that writes gigabytes of new
                # files here and now: it encodes variants for up to
                # ARTWORK_DERIVATIVE_PREWARM_LIMIT artwork files inside the daemon, with
                # no job claim to gate it. Held, not failed - every candidate is picked
                # up again by the next pass, a client that asks for a variant before then
                # gets it generated on the request path, and the artwork jobs queued
                # above stay queued until their own claim gate opens.
                LOGGER.warning(
                    "[sync-daemon] Artwork derivative prewarm held while the disk floor "
                    "holds (%s); the queued artwork jobs and the next pass are unaffected.",
                    reason,
                )
                return True, queued
            from resolver.artwork_derivatives import prewarm_directory

            limit = int(os.getenv("ARTWORK_DERIVATIVE_PREWARM_LIMIT", "200") or "200")
            prewarm = prewarm_directory(
                Path(os.getenv("MEDIA_DIR", "/media/adult")), limit=limit
            )
            LOGGER.info(
                "[sync-daemon] Artwork derivative prewarm generated %s file(s) / %s variant(s) "
                "(%s artwork file(s) scanned, %s unchanged skipped).",
                prewarm["generated_files"], prewarm["generated_variants"],
                prewarm["scanned"], prewarm["skipped"],
            )
        except Exception as e:
            LOGGER.warning("[sync-daemon] Artwork derivative prewarm failed: %s", e)
        return True, queued
    except Exception as e:
        LOGGER.warning("[sync-daemon] Daily artwork generation batch failed: %s", e)
        return False, 0


def _dispatch_artwork_schedule_due(timers: _WaitTimers) -> bool:
    """Queue due artwork generation batch. True when any jobs were queued."""
    if not (claim_due_system_schedule and finish_system_schedule):
        return False
    if time.monotonic() < timers.next_artwork_dispatch:
        return False
    worker_wake = False
    try:
        if claim_due_system_schedule(DB_URL, "artwork-generation"):
            success, queued = _dispatch_artwork_batch()
            finish_system_schedule(DB_URL, "artwork-generation", success=success)
            timers.next_artwork_dispatch = time.monotonic() + (30.0 if success else 300.0)
            return queued > 0
    except Exception as e:
        if time.monotonic() >= timers.next_artwork_error_log:
            LOGGER.warning("[sync-daemon] Could not check artwork generation schedule: %s", e)
            timers.next_artwork_error_log = time.monotonic() + 60.0
    timers.next_artwork_dispatch = time.monotonic() + 30.0
    return worker_wake


def _run_catalog_audit() -> bool:
    """Write the catalog audit report. True when the run completed."""
    if run_catalog_audit is None:
        return False
    try:
        report = run_catalog_audit(DB_URL)
    except Exception as e:
        LOGGER.warning("[sync-daemon] Catalog audit failed: %s", e)
        return False
    LOGGER.info("[sync-daemon] %s", summary_line(report) if summary_line else "catalog audit written")
    return True


def _next_automation_delay_seconds(
    report: dict,
    *,
    success: bool,
    consecutive_empty: int,
    consecutive_failures: int,
) -> int:
    """Compute adaptive DB-only automation interval in seconds."""
    from sync import sync_settings
    base_min = max(5, int(getattr(sync_settings, "CATALOG_AUTOMATION_INTERVAL_MINUTES", 30)))
    min_min = max(5, int(getattr(sync_settings, "CATALOG_AUTOMATION_MIN_INTERVAL_MINUTES", 15)))
    max_min = max(base_min, int(getattr(sync_settings, "CATALOG_AUTOMATION_MAX_INTERVAL_MINUTES", 120)))
    if not success or report.get("failed", 0) > 0:
        minutes = min(max_min, base_min * (2 ** min(consecutive_failures, 3)))
        return minutes * 60
    if not getattr(sync_settings, "CATALOG_AUTOMATION_ADAPTIVE", True):
        return base_min * 60
    if report.get("truncated"):
        return min_min * 60
    if report.get("considered", 0) == 0:
        minutes = min(max_min, base_min * (2 ** min(consecutive_empty, 2)))
        return minutes * 60
    return base_min * 60


_automation_empty_streak = 0
_automation_fail_streak = 0
# Logged when the resolved mode changes, so a disabled schedule does not repeat
# the same line every 30 seconds.
_automation_last_mode = None
# A pass that found the lock held leaves the slot in place; retry sooner than
# the cron interval so the work still happens once the sync pass ends.
AUTOMATION_OVERLAP_RETRY_SECONDS = 120


def _automation_scope_refused(report: dict) -> tuple[bool, bool, int | None]:
    """A scheduler scope this pass could not honour runs nothing, and says why.

    Answering a broken or unusable scope with the general policy would be the wider
    answer to a narrower request, which is the one failure this stored row exists to
    prevent. The slot records a failure instead, so both the schedule row and the log
    show that the pass did not run.
    """
    global _automation_empty_streak, _automation_fail_streak
    _automation_fail_streak += 1
    _automation_empty_streak = 0
    LOGGER.warning(
        "[sync-daemon] Catalog automation refused: the %s scope is unusable (%s);"
        " the general policy did not run in its place.",
        report.get("scope_source") or "scheduler", report.get("scope_error"),
    )
    return False, False, _next_automation_delay_seconds(
        report, success=False, consecutive_empty=0,
        consecutive_failures=_automation_fail_streak,
    )


def _log_kept_scheduler_scope(report: dict, explicit: list) -> None:
    """Name the scope that came from the stored row rather than from the call."""
    scope = report.get("scope")
    requested = scope.get("requested") if scope else None
    if requested and not explicit:
        LOGGER.info("[sync-daemon] Catalog automation keeps the stored scope %s",
                    ",".join(str(rule_id) for rule_id in requested))


def _explicit_automation_scope(rule_ids) -> list[str]:
    """The scope of this call, cleaned. Nothing passed means the stored row answers."""
    scope = [str(rule_id) for rule_id in (rule_ids or ()) if str(rule_id or "").strip()]
    if scope:
        LOGGER.info("[sync-daemon] Catalog automation scoped to %s", ",".join(scope))
    return scope


def _run_independent_catalog_automation(
        rule_ids: tuple[str, ...] | list[str] | None = None) -> tuple[bool, bool, int | None]:
    """Run DB-only catalog automation without media, sources, or artwork.

    Returns ``(success, skipped_overlap, delay_seconds)``. ``rule_ids`` narrows the
    slot to one rule and the stages it owns. With nothing passed the slot asks the
    durable scheduler scope what it may run: a scope an operator stored is still in
    force after a restart, and a stored scope that cannot be honoured runs nothing
    rather than the whole pass. Nothing stored is the released shape - the whole pass.
    """
    global _automation_empty_streak, _automation_fail_streak
    from common import automation, db
    from sync import sync_settings

    if not getattr(sync_settings, "CATALOG_AUTOMATION_ENABLED", True):
        return True, False, None
    limit = int(getattr(sync_settings, "CATALOG_AUTOMATION_PER_RUN", 200))
    scope = _explicit_automation_scope(rule_ids)
    conn = None
    try:
        from common import catalog_automation_control

        conn = db.connect(DB_URL)
        stopped, stop_error = catalog_automation_control.stop_blocks(conn)
        if stopped:
            if stop_error:
                LOGGER.warning(
                    "[sync-daemon] Catalog automation stop state could not be read (%s); no work run.",
                    stop_error,
                )
                return False, False, _next_automation_delay_seconds(
                    {}, success=False, consecutive_empty=_automation_empty_streak,
                    consecutive_failures=_automation_fail_streak + 1,
                )
            LOGGER.info("[sync-daemon] Catalog automation writes are stopped by the emergency switch.")
            return True, False, None
        with conn:
            report = automation.scheduled_pass(conn, limit=limit,
                                               explicit_rule_ids=scope or None)
    except Exception as e:
        _automation_fail_streak += 1
        LOGGER.warning("[sync-daemon] Independent catalog automation failed: %s", e)
        return False, False, _next_automation_delay_seconds(
            {}, success=False, consecutive_empty=_automation_empty_streak,
            consecutive_failures=_automation_fail_streak,
        )
    finally:
        if conn is not None:
            conn.close()

    if report.get("scope_refused"):
        return _automation_scope_refused(report)
    _log_kept_scheduler_scope(report, scope)

    if report.get("busy"):
        LOGGER.info("[sync-daemon] Independent catalog automation skipped: lock held.")
        return False, True, None

    if report.get("failed", 0) > 0:
        _automation_fail_streak += 1
        _automation_empty_streak = 0
        LOGGER.warning("[sync-daemon] Independent catalog automation had %s failed item(s).", report["failed"])
        return False, False, _next_automation_delay_seconds(
            report, success=False, consecutive_empty=0,
            consecutive_failures=_automation_fail_streak,
        )

    _automation_fail_streak = 0
    if report.get("considered", 0) == 0:
        _automation_empty_streak += 1
    else:
        _automation_empty_streak = 0
        LOGGER.info(
            "[sync-daemon] Independent catalog automation: %s applied, %s closed,"
            " %s archived, %s deferred, %s review",
            report.get("auto_applied"), report.get("closed"), report.get("archived"),
            report.get("deferred"), report.get("review"),
        )
    delay = _next_automation_delay_seconds(
        report, success=True, consecutive_empty=_automation_empty_streak, consecutive_failures=0,
    )
    return True, False, delay


def _automation_flags() -> tuple[bool, bool]:
    """Return (global switch, independent flag), tolerating an unimportable settings module.

    The settings module is imported lazily here because it opens its own log file
    at import time; a broken settings module must never stop the poll, and the
    conservative answer keeps the work in the library-sync stage.
    """
    try:
        from sync import sync_settings
    except Exception:  # pragma: no cover - only a broken installation reaches this
        return True, False
    return (
        bool(getattr(sync_settings, "CATALOG_AUTOMATION_ENABLED", True)),
        bool(getattr(sync_settings, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False)),
    )


def _automation_mode():
    """Return the shared mode resolution for the independent automation schedule."""
    from common import automation_schedule
    global_enabled, independent_flag = _automation_flags()
    return automation_schedule.resolve_mode_for_url(
        DB_URL, global_enabled=global_enabled, independent_flag=independent_flag,
    )


def _log_automation_mode(mode) -> None:
    """Say what owns catalog automation, once per change rather than once per poll."""
    global _automation_last_mode
    if _automation_last_mode is None:
        # The first look sets the baseline silently: the Admin panel already reports
        # the owner, and an idle daemon should not write a log line.
        _automation_last_mode = mode.mode
        return
    if mode.mode != _automation_last_mode:
        LOGGER.info("[sync-daemon] Catalog automation schedule: %s", mode.describe())
        _automation_last_mode = mode.mode


def _automation_slot_is_ours(mode) -> bool:
    """True when this poll may claim the slot: the schedule owns it, or an operator asked.

    An operator asking for a run keeps that run, but cyclic slots stay with the owner
    the panel shows; claiming them here would report work the configuration switched
    off as done.
    """
    from common import automation_schedule

    if mode.reason in (automation_schedule.REASON_STOP_OVERRIDE,
                       automation_schedule.REASON_STOP_UNREADABLE):
        return False
    if mode.independent:
        return True
    if not system_run_pending:
        return False
    try:
        return bool(system_run_pending(DB_URL, "catalog-automation"))
    except Exception:
        # An unreachable database is reported by the claim, with its own throttle.
        return False


def _reschedule_after_automation(*, skipped_overlap: bool, delay, revision) -> None:
    """Move the slot: soon after an overlap, after the adaptive delay otherwise."""
    if not reschedule_system_schedule:
        return
    if skipped_overlap:
        # A long sync pass holds the lock; retry soon instead of leaving the slot
        # for the full cron interval. The revision guard keeps an Admin edit made
        # during the pass.
        reschedule_system_schedule(DB_URL, "catalog-automation",
                                   delay_seconds=AUTOMATION_OVERLAP_RETRY_SECONDS,
                                   expected_revision=revision)
    elif delay is not None:
        reschedule_system_schedule(DB_URL, "catalog-automation", delay_seconds=delay,
                                   expected_revision=revision)


def _run_automation_schedule_slot() -> None:
    """Claim the slot, run one pass, and record what it did."""
    if not claim_due_system_schedule(DB_URL, "catalog-automation"):
        return
    success = False
    skipped_overlap = False
    delay = None
    revision = None
    try:
        success, skipped_overlap, delay = _run_independent_catalog_automation()
    finally:
        revision = finish_system_schedule(
            DB_URL, "catalog-automation",
            success=success, skipped_overlap=skipped_overlap,
        )
    _reschedule_after_automation(skipped_overlap=skipped_overlap, delay=delay, revision=revision)


def _dispatch_automation_schedule_due(timers: _WaitTimers) -> None:
    """Run DB-only catalog automation when its schedule slot or an admin request claims it."""
    if not (claim_due_system_schedule and finish_system_schedule):
        return
    if time.monotonic() < timers.next_automation_check:
        return
    try:
        mode = _automation_mode()
        _log_automation_mode(mode)
        if _automation_slot_is_ours(mode):
            _run_automation_schedule_slot()
    except Exception as e:
        if time.monotonic() >= timers.next_automation_error_log:
            LOGGER.warning("[sync-daemon] Could not run catalog automation schedule: %s", e)
            timers.next_automation_error_log = time.monotonic() + 60.0
    timers.next_automation_check = time.monotonic() + 30.0


def _dispatch_audit_schedule_due(timers: _WaitTimers) -> None:
    """Run the catalog audit when its cron slot or an admin request claims it."""
    if not (claim_due_system_schedule and finish_system_schedule):
        return
    if time.monotonic() < timers.next_audit_check:
        return
    try:
        if claim_due_system_schedule(DB_URL, "catalog-audit"):
            finish_system_schedule(DB_URL, "catalog-audit", success=_run_catalog_audit())
    except Exception as e:
        if time.monotonic() >= timers.next_audit_error_log:
            LOGGER.warning("[sync-daemon] Could not run the catalog audit schedule: %s", e)
            timers.next_audit_error_log = time.monotonic() + 60.0
    timers.next_audit_check = time.monotonic() + 30.0


def _read_pending_actions(timers: _WaitTimers):
    actions = set()
    if pending_actions:
        try:
            actions = pending_actions(DB_URL)
        except Exception as e:
            if time.monotonic() >= timers.next_queue_error_log:
                LOGGER.warning("[sync-daemon] Could not inspect durable queue: %s", e)
                timers.next_queue_error_log = time.monotonic() + 30.0
    if reclaim_stale_processing:
        # Orphaned leases (dead worker, silent heartbeat) return to the queue;
        # jobs out of retry budget retire as failed. A live run always
        # heartbeats, so it is never reclaimed.
        try:
            recovered = reclaim_stale_processing(DB_URL)
            if recovered:
                LOGGER.info("[sync-daemon] Reclaimed %s job(s) left processing by a dead worker.", recovered)
        except Exception as e:
            if time.monotonic() >= timers.next_queue_error_log:
                LOGGER.warning("[sync-daemon] Could not reclaim stale jobs: %s", e)
                timers.next_queue_error_log = time.monotonic() + 30.0
    return actions


def _consume_trigger_file(trig):
    """Handle the wake file once. Returns (worker_wake, on_demand_sync_requested)."""
    global requested_source, requested_sync_mode
    if not trig.exists():
        return False, False
    try:
        import json
        payload = json.loads(trig.read_text()) if trig.stat().st_size else {}
    except Exception:
        payload = {}

    if isinstance(payload, dict) and payload.get("action") == "jobs":
        trig.unlink(missing_ok=True)
        return True, False
    if isinstance(payload, dict) and payload.get("action") == "sync":
        # Durable signals carry no request themselves. The next poll
        # finds the persisted job, even if this signal was stale.
        trig.unlink(missing_ok=True)
        return False, False
    # Retain compatibility with manually written legacy triggers.
    requested_source = payload.get("source") if isinstance(payload, dict) else None
    requested_mode = payload.get("sync_mode", "scheduled") if isinstance(payload, dict) else "scheduled"
    trig.unlink(missing_ok=True)
    label = f" for {requested_source}" if requested_source else ""
    LOGGER.info("[sync-daemon] On-demand sync trigger detected%s, executing sync immediately!", label)
    requested_sync_mode = requested_mode if requested_mode in {"scheduled", "new", "backfill"} else "scheduled"
    return False, True


def wait_with_trigger(duration: float, *, allow_schedule: bool = True):
    from pathlib import Path
    trig = Path(TRIGGER_FILE)
    step = 1.0
    # Poll the durable queue less often than the 1 s stop/trigger tick. A wake
    # file or schedule still starts a worker immediately; only the database
    # fallback for a lost wake signal waits for this interval.
    queue_poll = max(1.0, float(os.getenv("SYNC_QUEUE_POLL_SECONDS", "5")))
    deadline = time.monotonic() + duration
    timers = _WaitTimers()
    while not stop_event.is_set():
        if _poll_system_schedule(timers, allow_schedule):
            return False
        admin_wake = _dispatch_admin_schedules_due(timers)
        system_wake = _dispatch_system_schedules_due(timers)
        artwork_wake = _dispatch_artwork_schedule_due(timers)
        _dispatch_audit_schedule_due(timers)
        _dispatch_automation_schedule_due(timers)
        worker_wake = admin_wake or system_wake or artwork_wake
        actions = set()
        if time.monotonic() >= timers.next_queue_check:
            actions = _read_pending_actions(timers)
            timers.next_queue_check = time.monotonic() + queue_poll
        if "sync" in actions:
            # A wake file may be missing or overwritten by another action.
            # Claim through the runner; a failed claim must not fall through
            # to an unrelated scheduled full sync.
            if run_pending_sync_jobs():
                continue
        trigger_wake, sync_requested = _consume_trigger_file(trig)
        if sync_requested:
            return True
        worker_wake = worker_wake or trigger_wake
        if (worker_wake or actions.intersection(WORKER_ACTIONS)) and time.monotonic() >= timers.next_worker_attempt:
            run_jobs_worker()
            # Avoid respawning rapidly when an external full sync owns the
            # lock or the child fails. It alone owns recovery of processing.
            timers.next_worker_attempt = time.monotonic() + 5.0
            timers.next_queue_check = time.monotonic() + queue_poll
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        stop_event.wait(timeout=min(step, remaining))
    return False


def _stop_child(process, grace_seconds: float | None = None):
    """Ask the sync child to stop, then force and reap it after a grace period.

    The full-sync child turns SIGTERM into a stop request it honours at its next
    channel boundary, so the default wait is that drain: ending it sooner would
    kill it with a batch half-published, which is the failure this exists to
    avoid. A child that never reaches its checkpoint is forced once the window
    expires.
    """
    if grace_seconds is None:
        grace_seconds = SHUTDOWN_GRACE_SECONDS
    if process.poll() is not None:
        return process.wait()
    try:
        process.terminate()
    except ProcessLookupError:
        return process.wait()
    try:
        return process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()


def _wait_for_sync_child(process) -> bool:
    """Poll the sync child. True when a shutdown stopped it."""
    timers = _WaitTimers()
    while process.poll() is None:
        if stop_event.is_set():
            _stop_child(process)
            return True
        _dispatch_system_schedules_due(timers)
        _dispatch_admin_schedules_due(timers)
        _dispatch_artwork_schedule_due(timers)
        _dispatch_audit_schedule_due(timers)
        _dispatch_automation_schedule_due(timers)
        time.sleep(0.5)
    return False


def _report_sync_exit(exit_code: int, interrupted: bool) -> bool:
    """Log how the sync child ended. Returns True when it succeeded."""
    if exit_code == 0:
        return True
    if interrupted:
        if exit_code < 0:
            LOGGER.warning(
                "[sync-daemon] Sync child was killed by signal %s instead of "
                "reaching its shutdown checkpoint within %ss.", -exit_code, SHUTDOWN_GRACE_SECONDS,
            )
        else:
            LOGGER.info("[sync-daemon] Sync child stopped during shutdown (exit %s).", exit_code)
    elif consecutive_errors < 3:
        LOGGER.warning("[sync-daemon] Sync exited with code %s", exit_code)
    return False


def _reap_sync_child() -> None:
    global current_process
    with _process_lock:
        proc = current_process
        current_process = None
    if proc is not None:
        try:
            if proc.poll() is None:
                _stop_child(proc)
            proc.wait()
        except Exception as e:
            LOGGER.warning("[sync-daemon] Could not reap sync process: %s", e)


def run_full_sync(source_filter=None, sync_mode="scheduled"):
    """Execute one full sync child and publish its status. Returns (success, exit_code)."""
    global current_process
    source_arg, mode_arg = _sync_child_args(source_filter, sync_mode)
    LOGGER.info("[sync-daemon] Executing sync%s...", f" for {source_filter}" if source_filter else "")
    update_sync_status(running=True, source=source_filter)
    success = False
    exit_code = -1
    try:
        proc = subprocess.Popen([sys.executable, "-m", "sync.sync", *source_arg, *mode_arg])
        with _process_lock:
            current_process = proc
        interrupted = _wait_for_sync_child(proc)
        exit_code = proc.returncode if proc.returncode is not None else -1
        success = _report_sync_exit(exit_code, interrupted)
    except Exception as e:
        if consecutive_errors < 3:
            LOGGER.warning("[sync-daemon] Sync execution error: %s", e)
    finally:
        _reap_sync_child()
        update_sync_status(running=False, exit_code=exit_code, success=success)
    return success, exit_code


def _clear_sync_trigger() -> None:
    """Drop a satisfied wake signal so it cannot start a redundant full sync."""
    from pathlib import Path
    try:
        trig = Path(TRIGGER_FILE)
        if not trig.exists():
            return
        payload = json.loads(trig.read_text()) if trig.stat().st_size else {}
        if isinstance(payload, dict) and payload.get("action") == "sync":
            trig.unlink(missing_ok=True)
    except Exception:
        LOGGER.debug("Ignored exception in _clear_sync_trigger")


def _latest_scheduled_sync_start() -> int | None:
    """Start time of the last successful whole-library scheduled pass, if recorded."""
    try:
        with open(SYNC_HISTORY_FILE, encoding="utf-8") as history_file:
            runs = json.load(history_file).get("runs", [])
    except (OSError, ValueError, AttributeError):
        return None
    candidates = [run["started_at"] for run in runs if isinstance(run, dict)
                  and run.get("sync_mode") == "scheduled"
                  and run.get("source_filter") in (None, "")
                  and run.get("success") is True
                  and type(run.get("started_at")) is int]
    return max(candidates) if candidates else None


def _claim_pending_sync_job():
    try:
        return claim_job(DB_URL, "sync")
    except Exception as e:
        LOGGER.warning("[sync-daemon] Could not claim sync job: %s", e)
        return None


def _sync_job_request(job):
    """Return (source, sync_mode) from a claimed job payload."""
    try:
        payload = json.loads(job.get("payload") or "{}")
    except (TypeError, ValueError):
        payload = {}
    source = payload.get("source") if isinstance(payload, dict) else None
    sync_mode = payload.get("sync_mode", "scheduled") if isinstance(payload, dict) else "scheduled"
    if sync_mode not in {"scheduled", "new", "backfill"}:
        sync_mode = "scheduled"
    return source, sync_mode


def _sync_job_heartbeat_loop(job, heartbeat_stop: threading.Event) -> None:
    while not heartbeat_stop.wait(SYNC_JOB_HEARTBEAT_INTERVAL_SECONDS):
        try:
            if heartbeat_job:
                heartbeat_job(DB_URL, job["id"], lease_token=job["lease_token"])
        except Exception as exc:
            LOGGER.warning("[sync-daemon] Could not update sync-job heartbeat (%s).", type(exc).__name__)


def _finish_sync_job(job, success: bool, result: dict) -> None:
    for delay in (1, 2, None):
        try:
            finalized = finish_job(DB_URL, job["id"], "done" if success else "failed", result,
                                   lease_token=job["lease_token"])
            if not finalized:
                LOGGER.warning("[sync-daemon] Sync job %s was no longer pending when its result arrived.", job["id"])
            return
        except Exception as exc:
            LOGGER.warning("[sync-daemon] Could not record sync job result: %s", exc)
            if delay is None or stop_event.wait(delay):
                return


def _execute_sync_job(job, source, sync_mode) -> None:
    sync_started_at = int(time.time())
    success, exit_code = run_full_sync(source, sync_mode)
    sync_ended_at = int(time.time())
    result = {
        "source": source,
        "sync_mode": sync_mode,
        "local_state": "sync completed" if success else "sync failed",
        "exit_code": exit_code,
        "message": f"On-demand sync{' for ' + source if source else ''} {'completed' if success else 'failed'}.",
    }
    if not success:
        source_failures = _failed_sync_sources(sync_started_at, sync_ended_at, source)
        if source_failures:
            result["source_failures"] = source_failures
    if stop_event.is_set():
        # A pass cut short by this shutdown is not the requester's failure:
        # leaving the job in `processing` hands it to requeue_processing() on
        # the next start, which is the designed recovery for a lost worker.
        LOGGER.info("[sync-daemon] Leaving sync job %s for the next start to requeue: "
                    "this pass was stopped by a shutdown.", job["id"])
    else:
        _finish_sync_job(job, success, result)


def run_pending_sync_jobs() -> bool:
    """Claim and run one durable on-demand sync job. Returns True if one ran.

    Requests survive a worker restart because they are persisted in the shared
    jobs table; the signal file only wakes the runner.
    """
    if not (claim_job and finish_job):
        return False
    job = _claim_pending_sync_job()
    if not job:
        return False
    source, sync_mode = _sync_job_request(job)
    label = f" for {source}" if source else ""
    LOGGER.info("[sync-daemon] Running durable sync job %s%s...", job["id"], label)
    heartbeat_stop = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_sync_job_heartbeat_loop,
        args=(job, heartbeat_stop),
        name=f"sync-job-heartbeat-{str(job['id'])[:8]}",
        daemon=True,
    )
    heartbeat_thread.start()
    try:
        _execute_sync_job(job, source, sync_mode)
    finally:
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=2)
    _clear_sync_trigger()
    return True


def _initialize_runner_schedules() -> None:
    if not ensure_system_schedules or not claim_due_system_schedule or not finish_system_schedule:
        raise RuntimeError("System schedule support is unavailable; refusing to start sync runner.")
    try:
        from sync import sync_settings
        auto_enabled = bool(getattr(sync_settings, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False))
        auto_interval = int(getattr(sync_settings, "CATALOG_AUTOMATION_INTERVAL_MINUTES", 30))
        ensure_system_schedules(DB_URL, sync_daily_at=daily_at, sync_interval_minutes=interval // 60,
                                backup_daily_at=os.getenv("BACKUP_DAILY_AT", "04:30"),
                                automation_interval_minutes=auto_interval,
                                automation_enabled=auto_enabled,
                                include_artwork=True)
    except Exception as e:
        LOGGER.error("[sync-daemon] Could not initialize system cron settings: %s", e)
        raise RuntimeError("Could not initialize system cron settings.") from e


def _recover_sync_jobs() -> None:
    if requeue_processing:
        try:
            recovered = requeue_processing(DB_URL, "sync")
            if recovered:
                LOGGER.info("[sync-daemon] Recovered %s interrupted sync job(s).", recovered)
        except Exception as e:
            LOGGER.warning("[sync-daemon] Could not recover sync jobs: %s", e)


def _drain_pending_jobs() -> bool:
    """Run queued on-demand jobs before any startup wait. True if one ran."""
    ran_jobs = False
    while run_pending_sync_jobs():
        ran_jobs = True
        if stop_event.is_set():
            break
    return ran_jobs


def _dispatch_admin_schedules_at_startup() -> None:
    # Dispatch schedules before a potentially long initial full sync. The
    # periodic wait loop is not reached until that sync exits; persisting
    # due work here lets the full-sync worker process it at safe checkpoints.
    if dispatch_due_schedules:
        try:
            scheduled = dispatch_due_schedules(DB_URL)
            if scheduled:
                LOGGER.info("[sync-daemon] Queued %s due Admin schedule(s) before sync.", scheduled)
        except Exception as e:
            LOGGER.warning("[sync-daemon] Could not dispatch Admin schedules at startup: %s", e)


def _dispatch_system_schedules_at_startup() -> None:
    if dispatch_due_system_schedules:
        try:
            scheduled = dispatch_due_system_schedules(DB_URL)
            if scheduled:
                LOGGER.info("[sync-daemon] Queued %s due System schedule(s) before sync.", scheduled)
        except Exception as e:
            LOGGER.warning("[sync-daemon] Could not dispatch System schedules at startup: %s", e)


def _recover_system_schedules_state() -> None:
    if recover_system_schedules:
        try:
            recover_system_schedules(DB_URL)
        except Exception as e:
            LOGGER.warning("[sync-daemon] Could not recover system schedules: %s", e)


def _wait_for_configured_schedule():
    """Startup without an initial run: wait for the cron slot.

    Returns "break" when the runner should stop, "continue" when a request
    arrived and the loop should restart, and None to carry on with the pass.
    """
    LOGGER.info("[sync-daemon] Skipping initial run on startup (run_on_startup=false); waiting for the configured cron schedule.")
    log_next_sync_schedule()
    triggered = wait_with_trigger(float("inf"))
    if not triggered and stop_event.is_set():
        return "break"
    if triggered:
        # Re-check durable requests before falling back to the schedule.
        return "continue"
    return None


def _run_due_or_queued_sync(ran_jobs: bool, first_run: bool) -> bool:
    """Run the next sync pass: a due schedule or the queued request. Returns success."""
    global requested_source, requested_sync_mode, system_sync_due
    if ran_jobs and not system_sync_due:
        requested_source = None
        return True
    if first_run and not system_sync_due:
        try:
            if claim_due_system_schedule(DB_URL, "library-sync"):
                system_sync_due = True
        except Exception as e:
            LOGGER.warning("[sync-daemon] Could not claim a due Library sync slot: %s", e)
    source = None if system_sync_due else requested_source
    mode = "scheduled" if system_sync_due else requested_sync_mode
    success, _exit_code = run_full_sync(source, mode)
    requested_source = None
    requested_sync_mode = "scheduled"
    return success


def _record_library_sync_result(success: bool) -> None:
    global system_sync_due
    try:
        finish_system_schedule(DB_URL, "library-sync", success=success and not stop_event.is_set(),
                               interrupted=stop_event.is_set())
    except Exception as e:
        LOGGER.warning("[sync-daemon] Could not record Library sync result: %s", e)
    system_sync_due = False


def _wait_after_success() -> None:
    global consecutive_errors
    if consecutive_errors > 0:
        LOGGER.info("[sync-daemon] Sync succeeded after %s failed attempts.", consecutive_errors)
    consecutive_errors = 0
    LOGGER.info("[sync-daemon] Waiting for the next cron run or an on-demand request...")
    log_next_sync_schedule()
    wait_with_trigger(float("inf"))


def _wait_after_failure(was_schedule_run: bool) -> None:
    global consecutive_errors
    consecutive_errors += 1
    backoff = min(BASE_BACKOFF_SECONDS * (2 ** (consecutive_errors - 1)), MAX_BACKOFF_SECONDS)
    backoff = max(0.0, min(
        MAX_BACKOFF_SECONDS,
        backoff + random.uniform(-0.20 * backoff, 0.20 * backoff),
    ))
    if consecutive_errors <= 3:
        LOGGER.warning("[sync-daemon] Sync failed (attempt %s). Retrying with backoff in %gs...",
                       consecutive_errors, backoff)
    else:
        # Suppress noisy repetitive logs on persistent errors
        LOGGER.warning("[sync-daemon] Consecutive sync failures (%s). Suppressed repetitive logs. "
                       "Retrying with backoff in %gs...", consecutive_errors, backoff)
    triggered = wait_with_trigger(backoff, allow_schedule=False)
    if was_schedule_run and not triggered and not stop_event.is_set():
        wait_with_trigger(float("inf"))


def run_loop():
    _initialize_runner_schedules()
    _recover_sync_jobs()
    _recover_system_schedules_state()
    first_run = True
    while not stop_event.is_set():
        # Durable on-demand requests take precedence over a scheduled run and are
        # restart-safe because they live in the shared jobs table. Drain them
        # before any startup wait so a restart cannot strand a request.
        ran_jobs = _drain_pending_jobs()
        if stop_event.is_set():
            break

        _dispatch_admin_schedules_at_startup()
        _dispatch_system_schedules_at_startup()

        if ran_jobs:
            first_run = False
        if first_run and not run_on_startup:
            first_run = False
            action = _wait_for_configured_schedule()
            if action == "break":
                break
            if action == "continue":
                continue

        success = _run_due_or_queued_sync(ran_jobs, first_run)
        was_schedule_run = system_sync_due
        if system_sync_due and finish_system_schedule:
            _record_library_sync_result(success)

        first_run = False
        if stop_event.is_set():
            break

        if success:
            _wait_after_success()
        else:
            _wait_after_failure(was_schedule_run)

    LOGGER.info("[sync-daemon] Sync runner exited.")


if __name__ == "__main__":
    # The sync daemon and the children it starts are the sync side of the range
    # gateway; the role is stated once here, before any job can fetch (0.8.37).
    range_probe.declare_process_role("sync")
    _init_config()
    install_signal_handlers()
    log_startup_banner()
    if init_db is not None:
        try:
            init_db(DB_URL).close()
        except Exception:
            LOGGER.exception("[sync-daemon] Could not apply database migrations; refusing to start.")
            sys.exit(1)
    heartbeat = threading.Thread(target=worker_heartbeat_loop, name="worker-capabilities", daemon=True)
    heartbeat.start()
    try:
        run_loop()
    finally:
        stop_event.set()
        publish_worker_heartbeat(running=False)
        heartbeat.join(timeout=2.0)
