"""Execution loop for durable duplicate decision jobs."""
from __future__ import annotations
import logging


logger = logging.getLogger(__name__)

from sync import duplicate_jobs as _core  # noqa: E402
from common.job_queue import MAX_JOB_ATTEMPTS, fail_exhausted_jobs  # noqa: E402
from common import transfer_priority  # noqa: E402
from common.transfer_priority import DiskFloorDeferred, PlaybackDeferred  # noqa: E402
from common.queue_primitives import generate_lease_token  # noqa: E402
from sync import duplicate_job_external_handlers as _external_handlers  # noqa: E402
from sync.duplicate_job_undo import _run_undo  # noqa: E402
from sync.duplicate_job_quarantine import _run_quarantine  # noqa: E402
from sync.duplicate_job_hide import _run_hide  # noqa: E402
from sync.duplicate_job_dispatch import _catalog_result, _run_catalog_full_audit, _run_external_action, _run_dismiss, _run_undismiss  # noqa: E402


# Audit repairs are claimed by family prefix: the plan producer names the action,
# and every name behind the prefix is routed to the same repair handler.
_AUDIT_REPAIR_ACTION_PREFIX = 'audit_repair'
_RESOURCE_ACTION_GROUPS = {
    "artwork_generate": "artwork",
    "phash_generation": "phash",
    "scene_backfill": "metadata",
    "telegram_fingerprint_scan": "phash",
}


class _JobRun:
    """Mutable state of one claimed job, read by the failure path to decide on compensation."""

    def __init__(self) -> None:
        self.moved: list[tuple[_core.Path, _core.Path]] = []
        self.catalog_committed = False


def _claim_next_job(conn, worker_actions, deferred, services, excluded_actions=()):
    """Atomically move the oldest queued job to 'processing'. Returns None when no job can be claimed."""
    try:
        conn.execute('BEGIN')
        query = ("SELECT id, action, payload FROM video_duplicate_jobs "
                 "WHERE state='queued' AND (action = ANY(%s) OR starts_with(action, %s)) "
                 "AND NOT id = ANY(%s)")
        params = [list(worker_actions), _AUDIT_REPAIR_ACTION_PREFIX, deferred]
        if excluded_actions:
            query += " AND NOT action = ANY(%s)"
            params.append(list(excluded_actions))
        query += " AND attempts < %s ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"
        params.append(MAX_JOB_ATTEMPTS)
        job = conn.execute(query, tuple(params)).fetchone()
        if not job:
            conn.commit()
            return None
        job_id, action, payload_raw = job
        now = int(_core.time.time())
        lease_token = generate_lease_token()
        updated = conn.execute(
            "UPDATE video_duplicate_jobs SET state='processing', lease_token=%s, updated_at=%s, attempts=attempts+1 "
            "WHERE id=%s AND state='queued' AND attempts < %s",
            (lease_token, now, job_id, MAX_JOB_ATTEMPTS),
        )
        if not int(getattr(updated, "rowcount", 0) or 0):
            conn.rollback()
            return None
        conn.commit()
    except Exception:
        conn.rollback()
        services.logger.exception('Could not claim duplicate decision job')
        return None
    return job_id, action, payload_raw, now, lease_token


def _load_job_payload(conn, job_id, action, payload_raw, services, lease_token):
    """Parse the job payload. Returns None after marking a corrupt job failed."""
    try:
        payload = _core.json.loads(payload_raw)
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        failure = _core.json.dumps({'error': 'Corrupt job payload; marked failed without execution.'}, ensure_ascii=False)
        with conn:
            conn.execute(
                "UPDATE video_duplicate_jobs SET state='failed', lease_token=NULL, result=%s, updated_at=%s "
                "WHERE id=%s AND state='processing' AND lease_token=%s",
                (failure, int(_core.time.time()), job_id, lease_token),
            )
        services.logger.warning('Duplicate operation %s has a corrupt payload; marked failed', job_id)
        return None
    if action == 'performer_merge' and payload.get('expected_revision'):
        prior = conn.execute('SELECT result FROM video_duplicate_jobs WHERE id=%s', (job_id,)).fetchone()
        try:
            prior_result = _core.json.loads(prior[0] or '{}') if prior else {}
        except (TypeError, ValueError):
            prior_result = {}
        prior_progress = prior_result.get('progress') if isinstance(prior_result, dict) else None
        if isinstance(prior_progress, dict) and prior_progress.get('stage') == 'merging_performers':
            resume = payload.get('_resume') if isinstance(payload.get('_resume'), dict) else {}
            resume['merge_started'] = True
            payload['_resume'] = resume
    return payload


def _committed_result_without_rerun(conn, job_id, action, payload, services):
    """Return the result of a job whose catalog change committed before a crash, or None to run it."""
    if action == 'quarantine':
        video_id = str(payload.get('video_id') or '')
        committed = conn.execute("SELECT 1 FROM video_duplicate_decisions WHERE loser_id=%s AND keeper_id=%s AND operation_id=%s AND state='active'", (video_id, video_id, job_id)).fetchone()
        if committed and (not conn.execute('SELECT 1 FROM videos WHERE id=%s', (video_id,)).fetchone()):
            return {'operation_id': job_id, 'quarantined': [video_id], 'local_state': 'quarantined'}
    if action == 'hide':
        requested = {str(x) for x in payload.get('loser_ids', [])}
        committed = {r[0] for r in conn.execute("SELECT loser_id FROM video_duplicate_decisions WHERE operation_id=%s AND state='active'", (job_id,)).fetchall()}
        if requested and requested == committed:
            return {'operation_id': job_id, 'hidden': sorted(requested), 'keeper_id': payload.get('keeper_id'), 'local_state': 'hidden'}
    if action == 'undo':
        operation = str(payload.get('operation_id') or '')
        active = conn.execute("SELECT count(*) FROM video_duplicate_decisions WHERE operation_id=%s AND state='active'", (operation,)).fetchone()[0]
        undone = conn.execute("SELECT loser_id FROM video_duplicate_decisions WHERE operation_id=%s AND state='undone'", (operation,)).fetchall()
        restored_ids = list(dict.fromkeys(str(row[0]) for row in undone))
        existing_ids = {
            str(row[0]) for row in conn.execute(
                'SELECT id FROM videos WHERE id = ANY(%s)', (restored_ids,)
            ).fetchall()
        } if restored_ids else set()
        if not active and restored_ids and existing_ids == set(restored_ids):
            return {'operation_id': operation, 'restored': restored_ids, 'local_state': 'restored'}
    return None


def _execute_action(conn, job_id, action, payload, media_dir, services, quarantine_root, now, run) -> dict:
    """Run the handler for one claimed job and return its result. Sets run.catalog_committed after catalog writes commit."""
    # Each entry pairs an action match with its runner. The first matching entry runs.
    dispatch = (
        (action == 'catalog_full_audit',
         lambda: _run_catalog_full_audit(conn)),
        (action == 'metadata_update',
         lambda: _catalog_result(run, _core._metadata_update(conn, job_id, payload, media_dir, services))),
        (action == 'availability_check',
         lambda: _catalog_result(run, _core._availability_check(conn, job_id, payload, services))),
        (action == 'availability_sweep',
         lambda: _catalog_result(run, _core._availability_sweep(conn, job_id, payload, services))),
        (action == 'consistency_audit',
         lambda: _catalog_result(run, _core._consistency_audit(conn, job_id, media_dir, services, payload))),
        (action == 'metadata_quality_audit',
         lambda: _catalog_result(run, _core._metadata_quality_audit(conn, job_id, payload))),
        (action.startswith(_AUDIT_REPAIR_ACTION_PREFIX),
         lambda: _catalog_result(run, _core._audit_repair_artwork(conn, job_id, payload, media_dir, services))),
        (action == 'orphan_file_operation',
         lambda: _catalog_result(run, _core._orphan_file_operation(conn, job_id, payload, media_dir, quarantine_root, services, run.moved))),
        (action == 'backup_create'
         or action == 'backup_restore_test'
         or action == 'metadata_backfill'
         or action == 'duplicate_reconcile'
         or action == 'telegram_fingerprint_scan'
         or action == 'artwork_download'
         or action == 'artwork_generate'
         or action == 'performer_merge'
         or action == 'history_cleanup'
         or action == 'performer_catalog'
         or action == 'fansdb_performer_catalog'
         or action == 'scene_backfill'
         or action == 'telegram_title_cleanup'
         or action == 'source_remove'
         or action == 'source_readd'
         or action == 'phash_generation'
         or action == 'filesize_backfill'
         or action == 'dead_stream_quarantine',
         lambda: _run_external_action(action, conn, job_id, payload, media_dir, services, run)),
        (action == 'dismiss',
         lambda: _run_dismiss(conn, job_id, payload, now)),
        (action == 'undismiss',
         lambda: _run_undismiss(conn, job_id, payload)),
        (action == 'hide',
         lambda: _run_hide(conn, job_id, payload, media_dir, services, quarantine_root, now, run)),
        (action == 'quarantine',
         lambda: _run_quarantine(conn, job_id, payload, media_dir, services, quarantine_root, now, run)),
        (action == 'undo',
         lambda: _run_undo(conn, job_id, payload, media_dir, services, quarantine_root, now, run)),
    )
    for matched, run_action in dispatch:
        if matched:
            return run_action()
    raise ValueError('Unsupported job type.')


def _compensate_moves(moved, services) -> None:
    """Move files back to their original paths after a failed job that did not commit catalog changes."""
    for origin, target in reversed(moved):
        try:
            if target.exists() and (not origin.exists()):
                origin.parent.mkdir(parents=True, exist_ok=True)
                services.duplicate_move_file(target, origin)
        except Exception:
            services.logger.exception('Could not compensate duplicate operation file move')


def _record_job_failure(conn, job_id, action, exc, services, lease_token=None) -> None:
    """Mark a processing job failed and store the error message and failure code in its result."""
    previous = conn.execute('SELECT result FROM video_duplicate_jobs WHERE id=%s', (job_id,)).fetchone()
    try:
        failure_result = _core.json.loads(previous[0]) if previous and previous[0] else {}
        if not isinstance(failure_result, dict):
            failure_result = {}
    except (TypeError, ValueError):
        failure_result = {}
    failure_result['error'] = str(exc)[:300]
    from common.job_failures import classify_job_failure
    failure_code = classify_job_failure(action, failure_result)
    if failure_code:
        failure_result['failure_code'] = failure_code
    sql = ("UPDATE video_duplicate_jobs SET state='failed', lease_token=NULL, result=%s, "
           "updated_at=%s WHERE id=%s AND state='processing'")
    params: list = [_core.json.dumps(failure_result, ensure_ascii=False), int(_core.time.time()), job_id]
    if lease_token:
        sql += " AND lease_token=%s"
        params.append(lease_token)
    with conn:
        conn.execute(sql, tuple(params))
    services.logger.warning('Duplicate operation %s failed: %s', job_id, exc)


def _handle_system_schedule_start(conn: _core.db.Connection, job_id: str, action: str, payload: dict) -> None:
    if action in {'backup_create', 'backup_restore_test', 'scene_backfill', 'phash_generation'} and payload.get('_system_schedule_id'):
        from common.system_schedules import record_system_schedule_job_start
        record_system_schedule_job_start(conn, job_id, payload)


def _handle_system_schedule_finish(conn: _core.db.Connection, job_id: str, action: str, payload: dict, *, success: bool) -> None:
    if action in {'backup_create', 'backup_restore_test', 'scene_backfill', 'phash_generation'} and payload.get('_system_schedule_id'):
        from common.system_schedules import finish_system_schedule_job, maybe_enqueue_backup_history_cleanup
        finish_system_schedule_job(conn, job_id, payload, success=success)
        if success and action == 'backup_create':
            maybe_enqueue_backup_history_cleanup(conn, payload)


def process_video_duplicate_jobs_locked(conn: _core.db.Connection, media_dir: _core.Path, services: _core.DuplicateJobServices, *, include_long_running: bool=False) -> int:  # noqa: C901 - deferral branches
    """Run queued duplicate decisions in the sync process, with file quarantine and undo snapshots."""
    worker_actions = tuple((action for action in _core.WORKER_ACTIONS if include_long_running or action not in _core._LONG_RUNNING_WORKER_ACTIONS))
    now = int(_core.time.time())
    # Jobs left 'processing' belong to a crashed run of this same worker: every
    # caller holds .adult-hub-sync.lock exclusively, so no live worker can own
    # them and they are requeued immediately. Jobs that burned their claim
    # budget retire as failed here instead of looping through crashes.
    retired = fail_exhausted_jobs(conn, actions=list(worker_actions),
                                  audit_repair_prefix=_AUDIT_REPAIR_ACTION_PREFIX)
    if retired:
        services.logger.warning('Retired %s duplicate job(s) that exhausted %s attempts', retired, MAX_JOB_ATTEMPTS)
    recovered = conn.execute(
        "UPDATE video_duplicate_jobs SET state='queued', lease_token=NULL, updated_at=%s "
        "WHERE state='processing' AND (action = ANY(%s) OR starts_with(action, %s)) AND attempts < %s",
        (now, list(worker_actions), _AUDIT_REPAIR_ACTION_PREFIX, MAX_JOB_ATTEMPTS),
    ).rowcount
    if recovered:
        services.logger.info('Requeued %s duplicate job(s) left processing by a dead worker', recovered)
    conn.commit()
    completed = 0
    # A re-added channel parked behind an active removal keeps its created_at, so
    # claiming the oldest queued job would pick it again every iteration and stall
    # the rest of the queue. Deferred ids are skipped for the rest of this pass.
    deferred: list[str] = []
    while True:
        excluding = set()
        if transfer_priority.priority_enabled() and transfer_priority.playback_active():
            excluding.update(transfer_priority.PLAYBACK_DEFERRED_ACTIONS)
        governor = getattr(services, "resource_governor", None)
        if governor is not None:
            # Evaluate each resource group at most once per claim pass so an
            # anti-starvation allowance is shared by the group rather than
            # consumed by the first action name and starving the others.
            group_deferred: dict[str, bool] = {}
            for action_name, group in _RESOURCE_ACTION_GROUPS.items():
                if action_name in excluding:
                    continue
                if group not in group_deferred:
                    group_deferred[group] = governor.should_defer(group)
                if group_deferred[group]:
                    excluding.add(action_name)
        claimed = _claim_next_job(conn, worker_actions, deferred, services,
                                  excluded_actions=tuple(sorted(excluding)))
        if claimed is None:
            break
        job_id, action, payload_raw, now, lease_token = claimed
        lease_reset = _core._CURRENT_LEASE.set(lease_token)
        payload = _load_job_payload(conn, job_id, action, payload_raw, services, lease_token)
        if payload is None:
            _core._CURRENT_LEASE.reset(lease_reset)
            continue
        _core._record_job_progress(conn, job_id, 'starting', lease_token=lease_token)
        _handle_system_schedule_start(conn, job_id, action, payload)
        quarantine_root = services.jobs_lock_root(conn, media_dir) / 'duplicate-quarantine'
        run = _JobRun()
        early_result = _committed_result_without_rerun(conn, job_id, action, payload, services)
        if early_result is not None:
            _core._finish_job(conn, job_id, early_result, lease_token=lease_token)
            _handle_system_schedule_finish(conn, job_id, action, payload, success=True)
            _core._CURRENT_LEASE.reset(lease_reset)
            completed += 1
            continue
        if governor is not None:
            group = _RESOURCE_ACTION_GROUPS.get(action)
            if group:
                # Payload-less and already-completed claims do not consume the
                # anti-starvation allowance; only real work starts here.
                governor.note_started(group)
        heartbeat_stop = _core.threading.Event()
        heartbeat = _core.threading.Thread(target=_core._heartbeat_processing_job, args=(getattr(conn, '_url', None) or _core.os.getenv('DATABASE_URL'), job_id, heartbeat_stop, services.logger), kwargs={'lease_token': lease_token}, name=f'job-heartbeat-{job_id[:8]}', daemon=True)
        heartbeat.start()
        try:
            result = _execute_action(conn, job_id, action, payload, media_dir, services, quarantine_root, now, run)
            _core._finish_job(conn, job_id, result, lease_token=lease_token)
            _handle_system_schedule_finish(conn, job_id, action, payload, success=True)
            completed += 1
        except _external_handlers.ChannelRemovalStillActive as retry_exc:
            with conn:
                conn.execute(
                    "UPDATE video_duplicate_jobs SET state='queued', lease_token=NULL, updated_at=%s "
                    "WHERE id=%s AND state='processing' AND lease_token=%s",
                    (int(_core.time.time()), job_id, lease_token),
                )
            deferred.append(job_id)
            services.logger.info("Channel removal is still active; deferred job %s to the next pass: %s", job_id, retry_exc)
        except (PlaybackDeferred, DiskFloorDeferred) as deferred_exc:
            # A viewer is active or the data filesystem is under its floor: return the
            # job to the queue without spending an attempt, and skip it for the rest of
            # this pass so local jobs behind it (including backups) still make progress.
            # The schedule row is left untouched on purpose - the slot stays claimed by
            # this still-queued job, so no second run is dispatched while it waits.
            with conn:
                conn.execute(
                    "UPDATE video_duplicate_jobs SET state='queued', "
                    "attempts=GREATEST(attempts-1,0), lease_token=NULL, updated_at=%s "
                    "WHERE id=%s AND state='processing' AND lease_token=%s",
                    (int(_core.time.time()), job_id, lease_token),
                )
            deferred.append(job_id)
            services.logger.info("Duplicate job %s deferred (%s): %s", job_id,
                                 type(deferred_exc).__name__, deferred_exc)
        except Exception as exc:
            if not run.catalog_committed and action != 'orphan_file_operation':
                _compensate_moves(run.moved, services)
            _record_job_failure(conn, job_id, action, exc, services, lease_token)
            _handle_system_schedule_finish(conn, job_id, action, payload, success=False)
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=2)
            _core._CURRENT_LEASE.reset(lease_reset)
    return completed
