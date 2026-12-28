"""Metadata-related durable duplicate job handlers."""
from __future__ import annotations

from sync import duplicate_jobs as _core

def _validate_metadata_request(payload: dict) -> tuple:
    from common.video_metadata import validate_override_patch
    video_id = str(payload.get('video_id') or '')
    expected_revision = payload.get('expected_revision')
    if not video_id or type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('Invalid metadata update request.')
    changes, resets = validate_override_patch(payload.get('changes'), payload.get('reset_fields', []))
    if not changes and (not resets):
        raise ValueError('Choose at least one metadata change.')
    return video_id, expected_revision, changes, resets


def _lock_metadata_rows(conn, video_id: str) -> tuple:
    video_columns = _core.db.table_columns(conn, 'videos')
    video_row = conn.execute('SELECT * FROM videos WHERE id=%s FOR UPDATE', (video_id,)).fetchone()
    if video_row is None:
        raise ValueError('This catalog item no longer exists.')
    source = dict(zip(video_columns, video_row))
    override_row = conn.execute('SELECT fields,revision FROM video_metadata_overrides WHERE video_id=%s FOR UPDATE', (video_id,)).fetchone()
    return source, override_row


def _current_overrides(override_row) -> dict:
    try:
        raw_overrides = override_row[0] if override_row else '{}'
        current = raw_overrides if isinstance(raw_overrides, dict) else _core.json.loads(raw_overrides or '{}')
    except (TypeError, ValueError):
        current = {}
    if not isinstance(current, dict):
        current = {}
    return current


def _check_source_fingerprint(source: dict, expected_source_fingerprint, revision: int, expected_revision: int) -> None:
    if expected_source_fingerprint and revision == expected_revision:
        actual_source_fingerprint = _core.hashlib.sha256(_core.json.dumps({field: source.get(field) for field in ('title', 'plot', 'studio', 'performers', 'tags', 'date_released')}, sort_keys=True, ensure_ascii=False, default=str, separators=(',', ':')).encode('utf-8')).hexdigest()
        if actual_source_fingerprint != expected_source_fingerprint:
            raise ValueError('Metadata source values changed after the preview. Reload and review the latest values.')


def _apply_metadata_revision(conn, job_id: str, video_id: str, source: dict, current: dict, target: dict,
                             changes: dict, resets, revision: int, expected_revision: int) -> int:
    if revision == expected_revision:
        from common.video_metadata import resolve_metadata
        next_revision = revision + 1
        from common.admin_audit_events import record_metadata_change
        before_metadata = resolve_metadata(source, current)
        after_metadata = resolve_metadata(source, target)
        with conn:
            conn.execute('INSERT INTO video_metadata_overrides (video_id,fields,revision,updated_at) VALUES (%s,%s,%s,CURRENT_TIMESTAMP) ON CONFLICT(video_id) DO UPDATE SET fields=EXCLUDED.fields,revision=EXCLUDED.revision,updated_at=EXCLUDED.updated_at', (video_id, _core.Jsonb(target), next_revision))
            record_metadata_change(conn, job_id=job_id, video_id=video_id, before=before_metadata, after=after_metadata, before_overrides=current, after_overrides=target, fields=(*changes.keys(), *resets))
        return next_revision
    if revision == expected_revision + 1 and current == target:
        return revision
    raise ValueError('Metadata changed after the preview. Reload and review the latest values.')


def _metadata_update(conn, job_id: str, payload: dict, media_dir: _core.Path, services) -> dict:
    """Apply revisioned title/plot overrides."""
    video_id, expected_revision, changes, resets = _validate_metadata_request(payload)
    source, override_row = _lock_metadata_rows(conn, video_id)
    expected_source_fingerprint = payload.get('expected_source_fingerprint')
    current = _current_overrides(override_row)
    revision = int(override_row[1]) if override_row else 0
    target = dict(current)
    target.update(changes)
    for field in resets:
        target.pop(field, None)
    _check_source_fingerprint(source, expected_source_fingerprint, revision, expected_revision)
    revision = _apply_metadata_revision(conn, job_id, video_id, source, current, target,
                                        changes, resets, revision, expected_revision)
    return {'video_id': video_id, 'metadata_revision': revision, 'local_state': 'metadata_updated'}

def _validate_video_ids(payload: dict) -> list:
    video_ids = payload.get('video_ids')
    if not isinstance(video_ids, list) or not 1 <= len(video_ids) <= 20 or any((not isinstance(value, str) or not value or len(value) > 1000 for value in video_ids)) or (len(set(video_ids)) != len(video_ids)):
        raise ValueError('Choose between 1 and 20 distinct catalog items.')
    return video_ids


def _probe_availability_outcome(services, video_id: str) -> tuple:
    """(status, reason) — reason names why an inconclusive probe could not decide."""
    try:
        if services.probe_stream_detailed is not None:
            result = services.probe_stream_detailed(video_id)
            status, _, reason = str(result).partition(':')
            if status not in {'available', 'unavailable', 'transient_error', 'unknown'}:
                return 'unknown', None
            return status, (reason or None)
        result = services.probe_stream(video_id)
    except Exception as exc:
        error_name = type(exc).__name__.lower()
        if any((marker in error_name for marker in ('timeout', 'connect', 'network'))):
            return 'transient_error', None
        return 'unknown', f'probe_exception:{error_name}'
    return ('available', None) if result is True else ('unavailable', None) if result is False else ('unknown', None)


def _probe_availability_status(services, video_id: str) -> str:
    return _probe_availability_outcome(services, video_id)[0]


def _probe_telegram_metadata_only(conn, services, video_id: str) -> tuple[str, str | None, str | None]:  # noqa: C901
    """Verify Telegram sources using metadata-only message-check (never fetching media bytes).

    Returns (status, confirmed_source_id, confirmed_channel_id).
    Never deactivates a source on a single miss or on transient/inconclusive errors.
    """
    from sync.telegram_unavailable import _canon_channel, _exact_message_check_url, _fetch_message_status, _ref

    resolver_url = getattr(_core, 'RESOLVER_API_URL', '') or getattr(services, 'resolver_api_url', '') or ''
    fetch_fn = getattr(_core, 'fetch_json_with_retry', None)
    if not resolver_url or not callable(fetch_fn):
        return 'unknown', None, None

    sources = conn.execute(
        "SELECT source_id, channel_id FROM video_sources "
        "WHERE video_id=%s AND provider='telegram' AND is_active=1 ORDER BY priority ASC, id ASC",
        (video_id,),
    ).fetchall()
    candidates = [s for s, _ch in sources if s] or [video_id]
    unavailable_channels: set[str] = set()
    try:
        unavailable_channels = {
            _canon_channel(r[0])
            for r in conn.execute(
                "SELECT channel_id FROM telegram_channel_access WHERE status IN ('hidden', 'withdrawn')"
            ).fetchall()
            if r and r[0]
        }
    except Exception:
        pass

    saw_inconclusive = False
    missed_candidates: list[str] = []
    for cand_id in candidates:
        ref = _ref(cand_id)
        if ref is None:
            continue
        channel_ref, message_id, unique_id = ref
        if _canon_channel(channel_ref) in unavailable_channels:
            continue
        url = _exact_message_check_url(resolver_url, channel_ref, message_id, unique_id)
        try:
            msg_status = _fetch_message_status(url, fetch_fn)
        except Exception as exc:
            _core.logger.debug("Metadata-only message check inconclusive for %s: %s", cand_id, exc)
            saw_inconclusive = True
            continue
        if msg_status == 'available':
            return 'available', cand_id, channel_ref
        missed_candidates.append(cand_id)

    if saw_inconclusive or not missed_candidates:
        return 'unknown', None, None

    # Require two misses before deactivating sources / marking unavailable.
    old_row = conn.execute(
        "SELECT miss_count FROM telegram_unavailable_quarantine WHERE video_id=%s",
        (video_id,),
    ).fetchone()
    misses = int(old_row[0] or 0) + 1 if old_row else 1
    ref0 = _ref(video_id)
    now = int(_core.time.time())
    if misses < 2:
        if ref0 is not None:
            with conn:
                conn.execute(
                    """
                    INSERT INTO telegram_unavailable_quarantine
                        (video_id, channel_id, message_id, file_unique_id, status, miss_count, last_checked_at, files, last_error)
                    VALUES (%s, %s, %s, %s, 'suspect', %s, to_timestamp(%s), '[]'::jsonb, '')
                    ON CONFLICT (video_id) DO UPDATE SET
                        status='suspect',
                        miss_count=EXCLUDED.miss_count,
                        last_checked_at=EXCLUDED.last_checked_at
                    """,
                    (video_id, ref0[0], ref0[1], ref0[2], misses, now),
                )
        return 'unknown', None, None

    with conn:
        for cand_id in missed_candidates:
            conn.execute(
                "UPDATE video_sources SET is_active=0 WHERE video_id=%s AND source_id=%s",
                (video_id, cand_id),
            )
    return 'unavailable', None, None


PLAYBACK_EVIDENCE = {
    'available': 'A media byte range was served by the resolver playback chain.',
    'unavailable': 'The resolver confirmed a missing or non-playable upstream item.',
    'transient_error': 'The playback probe failed because of a transient network error.',
    'unknown': 'The playback probe was inconclusive; no availability change was made.',
}

METADATA_EVIDENCE = {
    'available': 'Telegram message-check confirmed an active metadata copy without reading media bytes.',
    'unavailable': 'Telegram message-check confirmed no active copy remains.',
    'transient_error': 'Telegram message-check failed because of a transient error.',
    'unknown': 'Telegram message-check was inconclusive; no availability change was made.',
}


def availability_evidence(status: str, *, metadata_only: bool = False, reason: str | None = None) -> str:
    """Register text for one outcome; an inconclusive playback probe names its class."""
    if metadata_only:
        return METADATA_EVIDENCE[status]
    if status == 'unknown' and reason:
        return (f'The playback probe was inconclusive ({reason}); no availability change was made.')
    return PLAYBACK_EVIDENCE[status]


def _store_availability_status(
    conn,
    job_id: str,
    video_id: str,
    status: str,
    *,
    metadata_only: bool = False,
    reason: str | None = None,
    confirmed_source_id: str | None = None,
    confirmed_channel_id: str | None = None,
) -> None:
    evidence = availability_evidence(status, metadata_only=metadata_only, reason=reason)
    now = int(_core.time.time())
    with conn:
        conn.execute('INSERT INTO video_availability_checks (job_id,video_id,status,checked_at,evidence) VALUES (%s,%s,%s,to_timestamp(%s),%s) ON CONFLICT(job_id,video_id) DO UPDATE SET status=EXCLUDED.status,checked_at=EXCLUDED.checked_at,evidence=EXCLUDED.evidence', (job_id, video_id, status, now, evidence))
        if status == 'available':
            conn.execute('UPDATE videos SET playable=1 WHERE id=%s', (video_id,))
            conn.execute('DELETE FROM dead_streams WHERE video_id=%s', (video_id,))
            if confirmed_source_id:
                try:
                    conn.execute(
                        'UPDATE video_sources SET is_active=1 WHERE video_id=%s AND source_id=%s',
                        (video_id, confirmed_source_id),
                    )
                except Exception as exc:
                    _core.logger.warning("Could not reactivate confirmed source %s: %s", confirmed_source_id, exc)
            if confirmed_channel_id:
                try:
                    from resolver.providers.telegram_account_store import mark_channel_read_confirmed
                    mark_channel_read_confirmed(confirmed_channel_id, conn=conn)
                except Exception as exc:
                    _core.logger.warning("Could not mark confirmed read for channel %s: %s", confirmed_channel_id, exc)
            try:
                q_row = conn.execute(
                    'SELECT files FROM telegram_unavailable_quarantine WHERE video_id=%s',
                    (video_id,),
                ).fetchone()
                if q_row is not None:
                    from sync.telegram_unavailable import _restore_files
                    _restore_files(q_row[0])
                    conn.execute('DELETE FROM telegram_unavailable_quarantine WHERE video_id=%s', (video_id,))
            except Exception as exc:
                _core.logger.warning("Could not restore quarantined files for %s: %s", video_id, exc)
        elif status == 'unavailable':
            conn.execute('UPDATE videos SET playable=0 WHERE id=%s', (video_id,))
            conn.execute('INSERT INTO dead_streams (video_id,reason,detected_at) VALUES (%s,%s,%s) ON CONFLICT(video_id) DO UPDATE SET reason=EXCLUDED.reason,detected_at=EXCLUDED.detected_at', (video_id, 'availability check confirmed unavailable', now))
    if status in ('available', 'unavailable'):
        from sync.telegram_unavailable import _notify_cache_clear
        _notify_cache_clear(getattr(_core, 'RESOLVER_API_URL', None), _core.logger)


def _availability_check(conn, job_id: str, payload: dict, services) -> dict:
    """Probe at most 20 items, using metadata-only message checks when requested."""
    video_ids = _validate_video_ids(payload)
    metadata_only = bool(payload.get('metadata_only'))
    completed = {'available': 0, 'unavailable': 0, 'transient_error': 0, 'unknown': 0, 'skipped': 0}
    for index, video_id in enumerate(video_ids, start=1):
        _core._record_job_progress(conn, job_id, 'checking_availability', completed=index - 1, total=len(video_ids))
        exists = conn.execute('SELECT 1 FROM videos WHERE id=%s', (video_id,)).fetchone()
        if not exists:
            completed['skipped'] += 1
            _core._record_job_progress(conn, job_id, 'checking_availability', completed=index, total=len(video_ids))
            continue
        confirmed_source_id = None
        confirmed_channel_id = None
        reason = None
        if metadata_only and str(video_id).startswith('telegram:'):
            status, confirmed_source_id, confirmed_channel_id = _probe_telegram_metadata_only(conn, services, video_id)
        else:
            status, reason = _probe_availability_outcome(services, video_id)
        _store_availability_status(
            conn, job_id, video_id, status,
            metadata_only=metadata_only,
            reason=reason,
            confirmed_source_id=confirmed_source_id,
            confirmed_channel_id=confirmed_channel_id,
        )
        completed[status] += 1
        _core._record_job_progress(conn, job_id, 'checking_availability', completed=index, total=len(video_ids))
    return {'checked': sum(completed.values()) - completed['skipped'], 'counts': completed, 'local_state': 'availability_checked'}


DEFAULT_SWEEP_LIMIT = 200
MAX_SWEEP_LIMIT = 500


def _availability_sweep(conn, job_id: str, payload: dict, services) -> dict:
    """Probe the least recently checked catalog items without manual selection.

    Items with no recorded check go first, then the stalest checks, so an hourly
    sweep rotates the whole catalog. The per-item probe and every state change
    are the exact availability_check path; only the candidate selection is new.
    """
    limit = payload.get('limit') if isinstance(payload, dict) else None
    if type(limit) is not int or not 1 <= limit <= MAX_SWEEP_LIMIT:
        limit = DEFAULT_SWEEP_LIMIT
    rows = conn.execute(
        "SELECT v.id FROM videos v "
        "WHERE EXISTS (SELECT 1 FROM video_sources s WHERE s.video_id=v.id AND s.provider='telegram' AND s.is_active=1) "
        "ORDER BY (SELECT c.checked_at FROM video_availability_checks c WHERE c.video_id=v.id "
        "          ORDER BY c.checked_at DESC, c.id DESC LIMIT 1) ASC NULLS FIRST, v.id ASC "
        "LIMIT %s",
        (limit,),
    ).fetchall()
    video_ids = [str(row[0]) for row in rows]
    completed = {'available': 0, 'unavailable': 0, 'transient_error': 0, 'unknown': 0, 'skipped': 0}
    for index, video_id in enumerate(video_ids, start=1):
        _core._record_job_progress(conn, job_id, 'checking_availability', completed=index - 1, total=len(video_ids))
        status, reason = _probe_availability_outcome(services, video_id)
        _store_availability_status(conn, job_id, video_id, status, reason=reason)
        completed[status] += 1
        _core._record_job_progress(conn, job_id, 'checking_availability', completed=index, total=len(video_ids))
    return {'checked': len(video_ids), 'selected': len(video_ids), 'counts': completed, 'local_state': 'availability_checked'}

