"""Handlers for duplicate-job actions backed by external services or tools."""
from __future__ import annotations

from sync import duplicate_jobs as _core

import copy
import math
import logging
from pathlib import Path
from common import adaptive_throttle, schedule_stages, transfer_priority
from common.transfer_priority import DiskFloorDeferred, PlaybackDeferred, SourceUnavailableDeferred

logger = logging.getLogger(__name__)


class ChannelRemovalStillActive(RuntimeError):
    """Channel removal is still active; the re-add job should be requeued."""


def _sync_stop_requested():
    """The worker's shutdown flag, so a batch stop never loses a running pass."""
    try:
        from sync.sync_shutdown import stop_requested
        return stop_requested
    except ImportError:
        return None


def _is_channel_removal_active_db(conn, channel_id: str) -> bool:
    from common.managed_sources import canonical_channel_id
    clean = canonical_channel_id(channel_id)
    try:
        rows = conn.execute(
            "SELECT payload FROM video_duplicate_jobs WHERE action='source_remove' AND state IN ('queued', 'processing')"
        ).fetchall()
        for (p_raw,) in rows:
            try:
                p = _core.json.loads(p_raw) if isinstance(p_raw, str) else p_raw
                if isinstance(p, dict) and canonical_channel_id(str(p.get("channel_id", ""))) == clean:
                    return True
            except Exception:
                logger.debug("Ignored exception in _is_channel_removal_active_db", exc_info=True)
    except Exception:
        logger.debug("Ignored exception in _is_channel_removal_active_db", exc_info=True)
    return False


def execute_external_operation(action, conn, job_id, payload, media_dir, services):
    """Run the action, reporting scheduled-stage results for the stages it owns."""
    stage = schedule_stages.stage_for_job(action)
    if stage is None:
        return _execute(action, conn, job_id, payload, media_dir, services)
    db_url = getattr(conn, "_url", None) or _core.os.getenv("DATABASE_URL")
    schedule_id, stage_id = stage
    schedule_stages.record_stage_start(db_url, schedule_id, stage_id)
    try:
        result = _execute(action, conn, job_id, payload, media_dir, services)
    except PlaybackDeferred:
        schedule_stages.record_stage_deferred(db_url, schedule_id, stage_id)
        raise
    except Exception as error:
        schedule_stages.record_stage_finish(db_url, schedule_id, stage_id,
                                            success=False, error=str(error))
        raise
    schedule_stages.record_stage_finish(db_url, schedule_id, stage_id, success=True)
    return result


def _channel_candidate_overrides(payload: dict, current: dict, channel_id: str, ch_canon: str) -> dict:
    from common.managed_sources import canonical_channel_id
    if isinstance(payload.get("overrides"), dict):
        candidate = copy.deepcopy(payload["overrides"])
    else:
        candidate = copy.deepcopy(current.get("overrides") or {})

    tg = candidate.setdefault("telegram", {})
    removed = list(tg.get("removed_channels", []))
    tg["removed_channels"] = [
        cid for cid in removed if canonical_channel_id(str(cid)) != ch_canon
    ]
    if not tg["removed_channels"]:
        tg.pop("removed_channels", None)

    channels = tg.setdefault("channels", {})
    existing_key = next((k for k in channels if canonical_channel_id(str(k)) == ch_canon), channel_id)
    existing_conf = channels.pop(existing_key, {})
    new_conf = dict(existing_conf)
    if isinstance(payload.get("channel_config"), dict):
        new_conf.update(payload["channel_config"])
    if payload.get("studio"):
        new_conf["studio"] = str(payload["studio"]).strip()
    new_conf["enabled"] = True
    channels[channel_id] = new_conf
    return candidate


def _resolve_config_path(payload: dict) -> str:
    config_path = payload.get("config_path") or _core.os.getenv("CONFIG_PATH", "/config/config.yaml")
    if not _core.Path(config_path).exists() and _core.Path("config.yaml").exists():
        config_path = "config.yaml"
    return config_path


def _action_source_remove(conn, job_id, payload, media_dir, services):
    if not isinstance(payload.get("channel_id"), str):
        raise ValueError("Channel removal requires a valid Telegram channel ID.")
    from sync.source_removal import remove_telegram_channel
    result = remove_telegram_channel(
        conn, media_dir, payload["channel_id"], job_id, services,
        _core._record_job_progress,
    )
    return result, True


def _action_source_readd(conn, job_id, payload, media_dir, services):
    channel_id = str(payload.get("channel_id") or "").strip()
    if not channel_id:
        raise ValueError("Channel re-add requires a valid Telegram channel ID.")
    from common.managed_sources import (
        ManagedConfigConflict,
        canonical_channel_id,
        is_channel_locked,
        preview_overrides,
        read_overrides,
        update_overrides,
    )
    if is_channel_locked(channel_id) or _is_channel_removal_active_db(conn, channel_id):
        raise ChannelRemovalStillActive(f"Channel removal is still active for '{channel_id}'.")

    ch_canon = canonical_channel_id(channel_id)
    current = read_overrides()
    base_revision = payload.get("base_revision")
    if base_revision is not None and current["revision"] != base_revision:
        # The payload carries the full overrides snapshot from the request. Applying it
        # over a newer revision would silently drop the changes made since then.
        raise ManagedConfigConflict(
            f"Source settings changed after the re-add for '{channel_id}' was queued. Submit it again."
        )
    candidate = _channel_candidate_overrides(payload, current, channel_id, ch_canon)
    config_path = _resolve_config_path(payload)

    preview_result = preview_overrides(
        config_path, candidate, expected_revision=current["revision"]
    )
    saved = update_overrides(
        config_path,
        candidate,
        expected_revision=current["revision"],
        audit_event={"changes": preview_result["changes"], "truncated": preview_result["truncated"]},
    )
    result = {
        "local_state": "source_readded",
        "channel_id": channel_id,
        "revision": saved["revision"],
        "changes": preview_result["changes"],
    }
    return result, True


def _disk_held_background(payload) -> str | None:
    """Reason string when a cron-issued disk-writing run must wait, else ``None``.

    Only the scheduler's own runs wait: an archive an operator asked for - from the
    Admin backups panel (no schedule id) or from "run this schedule now"
    (``_manual``) - is a deliberate write on a volume they are watching, and a backup
    is what makes a full disk recoverable. ``_system_schedule_id`` alone is not
    evidence of a person: it is on every scheduled job.
    """
    if payload.get("_system_schedule_id") and not payload.get("_manual"):
        return adaptive_throttle.disk_floor_reason()
    return None


def _action_backup_create(conn, job_id, payload, media_dir, services):
    reason = _disk_held_background(payload)
    if reason:
        raise DiskFloorDeferred(
            f"scheduled database backup deferred while the disk floor holds ({reason})")
    _core._record_job_progress(conn, job_id, "creating_backup")
    backup_path = _core.db.pg_backup(
        getattr(conn, "_url", None) or _core.os.getenv("DATABASE_URL"),
        _core.os.getenv("BACKUP_DIR", "/data/backups"),
        job_id=job_id,
    )
    return {"backup_created": True, "backup_name": _core.Path(backup_path).name}, True


def _restore_failure_code(exc):
    code = getattr(exc, "code", None)
    if code:
        return str(code)[:48]
    if isinstance(exc, FileNotFoundError):
        return "backup_missing"
    if isinstance(exc, ValueError):
        return "validation_failed"
    return "restore_failed"


def _record_restore_history(conn, *, job_id, filename, version_token, archive_sha256,
                            outcome, failure_code, cleanup_failed, duration_ms,
                            result, trigger_source, started_at, finished_at):
    from common import backup_state
    try:
        backup_state.record_restore_test(
            conn,
            job_id=job_id,
            filename=filename or "unknown",
            version_token=version_token or "",
            archive_sha256=archive_sha256,
            outcome=outcome,
            failure_code=failure_code,
            cleanup_failed=cleanup_failed,
            duration_ms=duration_ms,
            catalog_rows=result.get("catalog_rows") if isinstance(result, dict) else None,
            schema_version=result.get("schema_version") if isinstance(result, dict) else None,
            validation=result.get("validation") if isinstance(result, dict) else None,
            trigger_source=trigger_source,
            started_at=started_at,
            finished_at=finished_at,
        )
    except Exception:
        logger.warning("Could not persist backup restore-test history job=%s", job_id, exc_info=True)


def _action_backup_restore_test(conn, job_id, payload, media_dir, services):
    from common.backup import (
        BackupRestoreTestError,
        BackupValidationError,
        latest_backup_for_restore_test,
    )
    from common import backup_state
    reason = _disk_held_background(payload)
    if reason:
        # The weekly verification restores a full archive into a temporary directory
        # and is the larger of the two scheduled writes. Nothing is recorded for the
        # held attempt: the slot stays claimed by this queued job, and no restore-test
        # history row appears to say the database was verified when it was not.
        raise DiskFloorDeferred(
            f"scheduled backup restore test deferred while the disk floor holds ({reason})")
    _core._record_job_progress(conn, job_id, "testing_backup_restore")
    started_at = int(_core.time.time())
    started_mono = _core.time.monotonic()
    backup_root = _core.Path(_core.os.getenv("BACKUP_DIR", "/data/backups")).resolve()
    automatic = (payload.get("automatic") is True
                 or payload.get("_system_schedule_id") == "backup-restore-test")
    trigger_source = "scheduled" if automatic else "manual"
    filename = ""
    version_token = ""
    result = None
    failure_code = None
    cleanup_failed = False
    try:
        if automatic:
            active_backup = conn.execute(
                "SELECT 1 FROM video_duplicate_jobs WHERE action='backup_create' "
                "AND state IN ('queued','processing') AND id<>%s LIMIT 1",
                (job_id,),
            ).fetchone()
            if active_backup:
                raise BackupRestoreTestError(
                    "backup_in_progress", "A database backup is still queued or running.")
            backup_path = latest_backup_for_restore_test(backup_root)
            filename = backup_path.name
            expected_token = None
        else:
            filename = payload.get("filename")
            candidate_path = backup_root / str(filename or "")
            backup_path = candidate_path.resolve()
            if (
                not isinstance(filename, str)
                or _core.Path(filename).name != filename
                or not filename.startswith("adulthub-")
                or not filename.endswith(".dump.gz")
                or candidate_path.is_symlink()
                or backup_path.parent != backup_root
            ):
                raise BackupValidationError(
                    "archive_invalid", "Backup restore test request is invalid.")
            expected_token = payload.get("version_token")
            if not isinstance(expected_token, str) or not expected_token:
                raise BackupValidationError(
                    "verification_required",
                    "Backup version was not recorded when the test was queued.",
                )
        version = backup_state.try_archive_version(backup_path)
        if version is None:
            raise BackupValidationError("backup_missing", "Backup archive was not found.")
        version_token = version["version_token"]
        if expected_token is not None and expected_token != version_token:
            raise BackupValidationError(
                "version_changed", "Backup changed since it was verified.")
        if automatic:
            expected_token = version_token
        result = _core.db.pg_restore_test(
            backup_path,
            _core.os.getenv("BACKUP_RESTORE_DATABASE_URL"),
            primary_db_url=getattr(conn, "_url", None) or _core.os.getenv("DATABASE_URL"),
            job_id=job_id,
            expected_version_token=expected_token,
        )
        finished_at = int(_core.time.time())
        duration_ms = max(0, int((_core.time.monotonic() - started_mono) * 1000))
        _record_restore_history(
            conn, job_id=job_id, filename=filename, version_token=version_token,
            archive_sha256=result.get("archive_sha256") if isinstance(result, dict) else None,
            outcome="passed", failure_code=None, cleanup_failed=False,
            duration_ms=duration_ms, result=result, trigger_source=trigger_source,
            started_at=started_at, finished_at=finished_at,
        )
        return {
            "restore_test": True,
            "catalog_rows": int(result.get("catalog_rows") or 0),
            "schema_version": result.get("schema_version"),
            "duration_ms": duration_ms,
        }, True
    except Exception as exc:
        failure_code = _restore_failure_code(exc)
        cleanup_failed = bool(getattr(exc, "cleanup_failed", False))
        finished_at = int(_core.time.time())
        duration_ms = max(0, int((_core.time.monotonic() - started_mono) * 1000))
        _record_restore_history(
            conn, job_id=job_id, filename=filename, version_token=version_token,
            archive_sha256=None, outcome="failed", failure_code=failure_code,
            cleanup_failed=cleanup_failed, duration_ms=duration_ms, result=result,
            trigger_source=trigger_source, started_at=started_at, finished_at=finished_at,
        )
        raise


def _action_duplicate_reconcile(conn, job_id, payload, media_dir, services):
    from sync.video_duplicate_automation import reconcile
    # Automatic merges hide library entries, so a scheduled pass only reports
    # candidates until the operator opts in. The opt-in is read from the environment
    # only; a job payload must not be able to override it.
    execute_merges = _core.os.getenv("DUPLICATE_AUTO_MERGE_ENABLED", "false").strip().lower() == "true"
    merge_telegram_file_id = (
        _core.os.getenv("DUPLICATE_AUTO_MERGE_TELEGRAM_FILE_ID", "true").strip().lower() == "true"
    )
    raw_limit = payload.get("limit")
    limit = int(raw_limit) if raw_limit is not None else None
    result = reconcile(
        getattr(conn, "_url", None) or _core.os.getenv("DATABASE_URL"),
        limit=limit,
        execute_merges=execute_merges,
        merge_telegram_file_id=merge_telegram_file_id,
    )
    result["local_state"] = "duplicate_reconciliation_completed"
    return result, True


def _action_metadata_backfill(conn, job_id, payload, media_dir, services):
    if services.external_metadata_backfill is None:
        raise RuntimeError("External metadata scanning is unavailable in this worker.")

    def report_metadata_progress(
        completed: int,
        total: int,
        stage: str = "scanning_metadata",
        _job_id: str = job_id,
    ) -> None:
        _core._record_job_progress(conn, _job_id, stage, completed=completed, total=total)

    result = services.external_metadata_backfill(conn, media_dir, report_metadata_progress)
    result["local_state"] = "metadata_scan_completed"
    return result, True


def _action_telegram_fingerprint_scan(conn, job_id, payload, media_dir, services):
    video_ids = payload.get("video_ids")
    if (not isinstance(video_ids, list) or not 1 <= len(video_ids) <= 100
            or any(not isinstance(video_id, str) or not video_id for video_id in video_ids)
            or len(set(video_ids)) != len(video_ids)):
        raise ValueError("Telegram fingerprint scan requires 1–100 unique video IDs.")
    eligible = {
        row[0] for row in conn.execute(
            """SELECT id FROM videos WHERE id=ANY(%s) AND provider='telegram'
               AND duration>0 AND duration<10800
               AND NOT (left(lower(coalesce(scene_match_source,'')),7)='stashdb'
                        AND nullif(scene_match_external_id,'') IS NOT NULL)""",
            (video_ids,),
        ).fetchall()
    }
    if eligible != set(video_ids):
        raise ValueError("One or more videos no longer meet the Telegram fingerprint scan criteria.")
    if services.telegram_fingerprint_scan is None:
        raise RuntimeError("Telegram fingerprint scanning is unavailable in this worker.")

    progress = {"completed": 0, "total": 0}

    def report_scan_progress(completed, total, _job_id=job_id):
        progress["completed"], progress["total"] = int(completed), int(total)
        _core._record_job_progress(
            conn, _job_id, "metadata_scenes", completed=completed, total=total,
        )

    checked, enriched = services.telegram_fingerprint_scan(
        conn, media_dir, video_ids, report_scan_progress,
    )
    # The scan stops on its own when a viewer appears, so a batch that reported
    # every row is finished work: discarding it would re-scan under the next pass.
    if (transfer_priority.action_deferred("telegram_fingerprint_scan")
            and progress["completed"] < progress["total"]):
        raise PlaybackDeferred("fingerprint scan paused for active playback")
    return {
        "videos_requested": len(video_ids),
        "videos_checked": int(checked or 0),
        "metadata_enriched": int(enriched or 0),
        "local_state": "telegram_fingerprint_scan_completed",
    }, True


def _artwork_generate_request(payload: dict, default_timeout) -> tuple:
    video_id = payload.get("video_id")
    offset = payload.get("offset_seconds", 60)
    if not isinstance(video_id, str) or not video_id or len(video_id) > 1000:
        raise ValueError("Artwork generation requires one valid video ID.")
    if type(offset) is not int or offset <= 0:
        raise ValueError("Artwork generation requires a positive offset.")
    raw_timeout = payload.get("timeout", default_timeout)
    if type(raw_timeout) not in (int, float) or not math.isfinite(raw_timeout) or raw_timeout <= 0:
        raise ValueError("Artwork generation requires a positive timeout.")
    return video_id, offset, float(raw_timeout)


def _artwork_destination(conn, video_id: str, payload: dict, media_dir, resolve_media_path):
    rows = conn.execute(
        "SELECT sf.file_path FROM synced_files sf JOIN videos v ON v.id=sf.video_id "
        "WHERE sf.video_id=%s ORDER BY sf.file_path", (video_id,),
    ).fetchall()
    if not rows:
        raise ValueError("Target media file not found in library.")
    requested_path = payload.get("file_path")
    if requested_path is not None:
        if not isinstance(requested_path, str) or requested_path not in {str(row[0]) for row in rows}:
            raise ValueError("Artwork generation file is no longer registered for this item.")
        selected_path = requested_path
    else:
        selected_path = str(rows[0][0])
    dest = resolve_media_path(selected_path, media_dir).with_suffix(".jpg")
    if dest.is_symlink():
        raise ValueError("Artwork destination must not be a symlink.")
    return dest, selected_path


def _artwork_already_valid(dest) -> bool:
    from sync.artwork_schedule import artwork_needs_generation
    return not artwork_needs_generation(dest)


def _artwork_variant(payload: dict, api_base: str, video_id: str):
    variant = payload.get("variant")
    if not variant or variant == "auto":
        from common.video_variants import fetch_and_select_best_variant
        variant = fetch_and_select_best_variant(api_base, video_id, purpose="artwork")
    elif str(variant).lower() == "original":
        variant = None
    return variant


def _artwork_api_base() -> str:
    base = _core.os.getenv("RESOLVER_API_URL", "http://resolver:8090").rstrip("/")
    # The resolver only serves /play/* under /admin; bare /play/* answers 307,
    # which httpx does not follow while ffmpeg does.
    return base if base.endswith("/admin") else base + "/admin"


# A resolver that just restarted answers 502 for the first stream of a channel whose
# Telegram entity is not cached yet, and the same URL succeeds seconds later. One retry
# turns those transient failures into artwork instead of a failed job per day.
ARTWORK_RETRY_DELAY_SECONDS = 5.0
ARTWORK_EXTRACTION_ATTEMPTS = 2


def _extract_artwork_frame(extract, stream_url, dest, *, offset, timeout):
    """Extract one frame, retrying once after a short pause on failure."""
    delay = ARTWORK_RETRY_DELAY_SECONDS
    for attempt in range(ARTWORK_EXTRACTION_ATTEMPTS):
        success, error = extract(stream_url, dest, offset_seconds=offset, timeout=timeout)
        if success:
            return True, ""
        if _is_deferred_artwork_error(error):
            return False, error
        if attempt + 1 < ARTWORK_EXTRACTION_ATTEMPTS:
            logger.info("Artwork extraction failed for %s (%s); retrying in %ss",
                        stream_url, error, delay)
            _core.time.sleep(delay)
    return False, error


def _thumbnail_http_get(url: str, timeout: float = 15.0, **_kwargs) -> bytes:
    """Fetch one preview image; the resolver proxy is always plain HTTP here."""
    import httpx

    headers = transfer_priority.background_request_headers("thumbnail")
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        response = client.get(url, headers=headers)
        response.raise_for_status()
        return response.content


def _artwork_thumbnail_fallback(conn, video_id: str, dest, stored_path: str = "") -> str:
    """Store the provider preview when ffmpeg cannot decode the stream.

    Telegram keeps some files as undecodable previews, so frame extraction fails
    forever and those items stay without a poster. The catalog already holds a
    thumbnail URL for them (usually our own ``/admin/api/thumb`` preview proxy),
    and downloading that image needs no decoder at all.

    Returns ``"stored"``, ``"missing"`` when the provider had a thumbnail but no
    preview at all (the terminal case that earns a generated poster),
    ``"unavailable"`` when the item never had a thumbnail to try, or ``"error"``
    when the lookup failed for a transient reason and the job should be retried.
    """
    row = conn.execute("SELECT thumbnail FROM videos WHERE id=%s", (video_id,)).fetchone()
    raw_url = str(row[0] or "").strip() if row else ""
    if not raw_url:
        return "unavailable"
    try:
        from sync.thumbnails import (
            ThumbnailServices,
            download_image_if_missing,
            thumbnail_urls,
        )

        _public_url, fetch_url = thumbnail_urls(
            raw_url,
            resolver_public_url=_core.os.getenv("RESOLVER_PUBLIC_URL", ""),
            resolver_api_url=_core.os.getenv("RESOLVER_API_URL", "http://resolver:8090"),
        )
        services = ThumbnailServices(
            http_get=_thumbnail_http_get,
            logger=logger,
            time=_core.time,
            # The preview is a retry path, not a cache: never skip it on a marker.
            fail_ttl_seconds=0,
        )
        preview_existed = Path(dest).exists()
        published_here = False

        def _mark_published():
            nonlocal published_here
            published_here = True

        if download_image_if_missing(fetch_url, dest, services=services,
                                     on_published=_mark_published):
            # A message whose only thumb is 90x50 answers with a preview no card
            # can use, and storing it would mark the item finished and re-queue
            # it again on the next pass. Treat it as the missing preview it is,
            # so the generated poster takes over.
            if _preview_too_small(dest):
                try:
                    Path(dest).unlink()
                except OSError:
                    pass
                return "missing"
            if not preview_existed and published_here and stored_path:
                # This call linked the file and nothing occupied the path
                # before: record the provenance from the bytes just published.
                # A file that merely appeared during the retry earns no label.
                from sync.artwork_metadata import download_source_for_url, record_artwork_metadata

                record_artwork_metadata(
                    conn,
                    stored_path=stored_path,
                    video_id=video_id,
                    source=download_source_for_url(fetch_url),
                    path=dest,
                )
            return "stored"
        return "error"
    except Exception as exc:
        if _is_missing_preview_error(exc):
            return "missing"
        logger.debug("Artwork thumbnail fallback failed for %s", video_id, exc_info=True)
        return "error"


def _is_missing_preview_error(exc: Exception) -> bool:
    """True when the provider answered that this item has no preview at all."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in (404, 410)


def _preview_too_small(dest) -> bool:
    """True when the stored preview is below the catalog card size."""
    from common.image_utils import artwork_too_small

    return artwork_too_small(dest)


def _prewarm_artwork_derivatives(dest) -> None:
    """Generate the client variants of a poster this job just produced."""
    try:
        from resolver.artwork_derivatives import prewarm_file

        prewarm_file(dest)
    except Exception:
        logger.debug("artwork derivative prewarm failed for %s", dest, exc_info=True)


def _record_generated_artwork_metadata(conn, dest, stored_path, video_id, source,
                                       previous_bytes=None, published_bytes=None) -> None:
    """Tag the registered row with the bytes this artwork job just published.

    The provenance write runs inside a savepoint and a failed UPDATE is
    repaired before the job continues: the replaced file comes back when the
    path provably still holds this publication's bytes, otherwise the stale
    claim is cleared. A failure that leaves the row false re-raises so the job
    retry heals it instead of a claim nobody can vouch for surviving.
    """
    if not stored_path:
        return
    from sync.artwork_metadata import record_artwork_metadata

    record_artwork_metadata(conn, stored_path=stored_path, video_id=video_id,
                            source=source, path=dest,
                            previous_bytes=previous_bytes,
                            published_bytes=published_bytes)


def _action_artwork_generate(conn, job_id, payload, media_dir, services):  # noqa: C901 - deferral branches
    if transfer_priority.action_deferred("artwork_generate"):
        raise PlaybackDeferred("artwork generation deferred for active playback")
    from urllib.parse import quote
    from common.image_utils import (
        DEFAULT_ARTWORK_EXTRACTION_TIMEOUT,
        extract_video_frame,
    )
    from sync.artwork_metadata import capture_artwork_bytes
    from sync.media_files import resolve_media_path

    video_id, offset, timeout = _artwork_generate_request(payload, DEFAULT_ARTWORK_EXTRACTION_TIMEOUT)
    _core._record_job_progress(conn, job_id, "generating_artwork")
    dest, stored_path = _artwork_destination(conn, video_id, payload, media_dir, resolve_media_path)
    # The file this publication replaces, held for the repair path: when the
    # provenance UPDATE fails, the row must not keep claiming the old bytes.
    previous_artwork = capture_artwork_bytes(dest)
    if payload.get("only_if_artwork_invalid") is True and _artwork_already_valid(dest):
        return {"local_state": "artwork_already_valid", "skipped": True}, True
    api_base = _artwork_api_base()
    variant = _artwork_variant(payload, api_base, video_id)

    stream_query = f"?variant={quote(str(variant), safe='')}" if variant else ""
    separator = "&" if stream_query else "?"
    stream_url = (
        f"{api_base}/play/{quote(video_id, safe='')}/stream{stream_query}"
        f"{separator}usage=probe"
    )
    success, error = _extract_artwork_frame(
        extract_video_frame, stream_url, dest, offset=offset, timeout=timeout,
    )
    if not success and _is_deferred_artwork_error(error):
        _raise_artwork_deferral(stream_url)
    if not success:
        preview = _artwork_thumbnail_fallback(conn, video_id, dest, stored_path)
        if preview == "stored":
            _prewarm_artwork_derivatives(dest)
            return {"local_state": "artwork_from_thumbnail", "variant": "thumbnail"}, True
        if preview == "missing":
            from common.artwork_placeholder import write_placeholder_artwork

            # The channel label moved out of studio, so Telegram-only rows keep
            # their origin there: without the fallback the placeholder loses the
            # only attribution the item has.
            source = conn.execute(
                "SELECT title, COALESCE(NULLIF(studio, ''), channel_name) "
                "FROM videos WHERE id=%s",
                (video_id,),
            ).fetchone()
            title = str(source[0] or "") if source else ""
            studio = str(source[1] or "") if source else ""
            if write_placeholder_artwork(dest, title=title, studio=studio):
                # The bytes this publication put on disk, read before the
                # prewarm so a rival's later swap cannot pass as this frame.
                published_bytes = capture_artwork_bytes(dest)
                _prewarm_artwork_derivatives(dest)
                from sync.artwork_metadata import ARTWORK_SOURCE_UNKNOWN

                _record_generated_artwork_metadata(conn, dest, stored_path, video_id,
                                                   ARTWORK_SOURCE_UNKNOWN,
                                                   previous_bytes=previous_artwork,
                                                   published_bytes=published_bytes)
                return {"local_state": "artwork_placeholder"}, True
        try:
            import httpx
            probe = httpx.get(f"{api_base}/play/{quote(video_id, safe='')}/variants", timeout=3.0)
            if probe.status_code in (404, 410):
                now = int(_core.time.time())
                with conn:
                    conn.execute("UPDATE videos SET playable=0 WHERE id=%s", (video_id,))
                    conn.execute(
                        "INSERT INTO dead_streams (video_id, reason, detected_at) "
                        "VALUES (%s, %s, %s) ON CONFLICT(video_id) DO UPDATE SET "
                        "reason=EXCLUDED.reason, detected_at=EXCLUDED.detected_at",
                        (video_id, "artwork probe confirmed stream unavailable (404)", now),
                    )
        except Exception:
            pass
        raise RuntimeError(f"Failed to generate artwork: {error}")
    if _artwork_repeats_start_screen(dest):
        _retry_beyond_the_intro(conn, video_id, dest, stream_url, extract_video_frame,
                                offset=offset, timeout=timeout)
    poor_exposure_kept = _retry_better_exposure(conn, video_id, dest, stream_url, extract_video_frame,
                                                offset=offset, timeout=timeout)
    # The final frame bytes, read before the prewarm so a rival's swap during
    # it cannot pass as this publication for the repair's authorship check.
    published_bytes = capture_artwork_bytes(dest)
    _prewarm_artwork_derivatives(dest)
    from sync.artwork_metadata import ARTWORK_SOURCE_GENERATED_FRAME

    _record_generated_artwork_metadata(conn, dest, stored_path, video_id,
                                       ARTWORK_SOURCE_GENERATED_FRAME,
                                       previous_bytes=previous_artwork,
                                       published_bytes=published_bytes)
    result = {"local_state": "artwork_generated",
              "variant": str(variant or "original")}
    if poor_exposure_kept:
        # Read by the artwork schedule: after a few passes it stops spending
        # batch slots on a film whose every frame is too dark or washed out.
        result["artwork_poor_exposure_kept"] = True
    return result, True


# A start screen the channel puts in front of a film is still on the frame the
# schedule asks for when the intro runs long; go deeper before calling it artwork.
# One deeper retry can land on the same branded card, so the retry walks a ladder
# of offsets through the film and keeps the first frame that is not the card.
ARTWORK_DEEPER_OFFSET_STEP_SECONDS = 60
ARTWORK_FRAME_EDGE_MARGIN_SECONDS = 30
ARTWORK_FRAME_LADDER_SHARES = (0.45, 0.6, 0.75)
# Different points of the film to try when the scheduled frame is unusably
# dark or washed out; 0.2 covers an early bright scene, 0.5/0.65 land well
# past the middle where intros and recaps have long ended.
ARTWORK_EXPOSURE_LADDER_SHARES = (0.2, 0.5, 0.65)


def _artwork_repeats_start_screen(dest) -> bool:
    """True when the poster just written matches a known channel start screen.

    The bumper cache holds the hashes of posters that repeat across the library,
    so a frame that matches one of them is the branded card again rather than a
    frame of the film.
    """
    from pathlib import Path

    from common.image_utils import compute_content_dhash, is_bumper_hash
    from sync.thumbnails import known_bumper_hashes

    path = Path(dest)
    try:
        if not path.is_file():
            return False
        known = known_bumper_hashes()
        if not known:
            return False
        return is_bumper_hash(compute_content_dhash(path), known, max_distance=4)
    except Exception:
        logger.debug("Could not classify extracted artwork %s", path, exc_info=True)
        return False


def _video_duration(conn, video_id: str) -> int:
    """Return the stored duration in seconds, or zero when it is unknown."""
    try:
        row = conn.execute("SELECT duration FROM videos WHERE id=%s", (video_id,)).fetchone()
    except Exception:
        logger.debug("Could not read the duration of %s", video_id, exc_info=True)
        return 0
    try:
        return int(row[0] or 0) if row else 0
    except (TypeError, ValueError):
        return 0


def _deeper_artwork_offset(conn, video_id: str, offset: int) -> int | None:
    """Return a deeper offset that stays inside the film, or None when there is no room."""
    return _step_deeper(offset, _video_duration(conn, video_id))


def _step_deeper(offset: int, duration: int) -> int | None:
    """Return the next offset past one that only produced a start screen."""
    candidate = max(offset * 2, offset + ARTWORK_DEEPER_OFFSET_STEP_SECONDS)
    if duration > 0:
        candidate = min(candidate, duration - ARTWORK_FRAME_EDGE_MARGIN_SECONDS)
    return candidate if candidate > offset else None


def _artwork_offset_ladder(conn, video_id: str, offset: int) -> list[int]:
    """Return the deeper frames to try, shallowest first, after a start-screen hit.

    A long intro can cover the doubled offset too, so the ladder also samples later
    parts of the film. Offsets stay a margin away from the end, where the outro or
    the next channel card usually sits.
    """
    duration = _video_duration(conn, video_id)
    deeper = _step_deeper(offset, duration)
    candidates = [deeper] if deeper is not None else []
    if duration > 0:
        limit = duration - ARTWORK_FRAME_EDGE_MARGIN_SECONDS
        candidates.extend(min(int(duration * share), limit) for share in ARTWORK_FRAME_LADDER_SHARES)
    return sorted({candidate for candidate in candidates if candidate > offset})


def _is_deferred_artwork_error(error) -> bool:
    text = str(error or "").lower()
    return "deferred" in text or " 425" in f" {text}" or "http 425" in text


def _raise_artwork_deferral(stream_url: str) -> None:
    """Distinguish a withdrawn/disabled 425 from active-playback deferral."""
    try:
        import httpx

        resp = httpx.head(
            stream_url,
            headers=transfer_priority.background_request_headers("thumbnail"),
            timeout=3.0,
            follow_redirects=False,
        )
        if transfer_priority.deferred_reason(resp.status_code, resp.headers) == "source_unavailable":
            raise SourceUnavailableDeferred("artwork generation skipped: source unavailable")
    except SourceUnavailableDeferred:
        raise
    except Exception:
        pass
    raise PlaybackDeferred("artwork generation deferred for active playback")


def _retry_beyond_the_intro(conn, video_id, dest, stream_url, extract, *, offset, timeout) -> None:
    """Extract deeper frames until one of them leaves the channel's start screen."""
    ladder = _artwork_offset_ladder(conn, video_id, offset)
    if not ladder:
        raise RuntimeError(f"Failed to generate artwork: no room past {offset}s")
    tried: list[int] = []
    for candidate in ladder:
        success, error = _extract_artwork_frame(extract, stream_url, dest,
                                                offset=candidate, timeout=timeout)
        if not success and _is_deferred_artwork_error(error):
            _raise_artwork_deferral(stream_url)
        if not success:
            raise RuntimeError(f"Failed to generate artwork: {error or 'the frame could not be extracted'}")
        if not _artwork_repeats_start_screen(dest):
            logger.info("Artwork for %s came from the frame at %ss", video_id, candidate)
            return
        tried.append(candidate)
    frames = ", ".join(f"{candidate}s" for candidate in tried)
    raise RuntimeError(f"Failed to generate artwork: the frames at {frames} are still a start screen")


def _retry_better_exposure(conn, video_id, dest, stream_url, extract, *, offset, timeout) -> bool:  # noqa: C901 - deferral branches
    """Re-extract at other offsets when the frame is too dark or washed out.

    A night scene at the scheduled offset is still a real frame, but as a card
    nobody can recognize it. Walk a few other points of the film and keep the
    first well-exposed frame; when every offset is unusable the film itself is
    dark, so the last attempt stays (a dim poster beats none) and the caller
    marks the job so the daily batch stops re-queuing it.
    """
    from common.image_utils import is_poorly_exposed_frame

    if not is_poorly_exposed_frame(dest):
        return False
    duration = _video_duration(conn, video_id)
    candidates: list[int] = []
    if duration > 0:
        limit = duration - ARTWORK_FRAME_EDGE_MARGIN_SECONDS
        for share in ARTWORK_EXPOSURE_LADDER_SHARES:
            candidate = min(int(duration * share), limit)
            if candidate > 0 and candidate != offset:
                candidates.append(candidate)
    for candidate in candidates:
        success, _error = _extract_artwork_frame(extract, stream_url, dest,
                                                 offset=candidate, timeout=timeout)
        if not success:
            if _is_deferred_artwork_error(_error):
                _raise_artwork_deferral(stream_url)
            continue
        if _artwork_repeats_start_screen(dest):
            continue
        if not is_poorly_exposed_frame(dest):
            logger.info("Artwork for %s came from the better-exposed frame at %ss", video_id, candidate)
            return False
    if candidates:
        logger.info("Artwork for %s stays poorly exposed; every offset of the film is too dark or washed out",
                    video_id)
        return True
    return False


def _action_artwork_download(conn, job_id, payload, media_dir, services):
    video_id = payload.get("video_id")
    if not isinstance(video_id, str) or not video_id or len(video_id) > 1000:
        raise ValueError("Artwork download requires one valid video ID.")
    _core._record_job_progress(conn, job_id, "downloading_artwork")
    from sync.scene_artwork_download import download_artwork_for_video
    result = download_artwork_for_video(conn, media_dir, video_id)
    if result.get("downloaded") is True:
        result["local_state"] = "artwork_downloaded"
    return result, True


def _performer_merge_pairs(merges) -> list:
    if not isinstance(merges, list) or not merges:
        raise ValueError("No performer pairs to merge.")
    pairs = []
    for pair in merges:
        if not isinstance(pair, dict):
            raise ValueError("Invalid performer pair.")
        alias, canonical = pair.get("alias"), pair.get("canonical")
        if (
            not isinstance(alias, str)
            or not isinstance(canonical, str)
            or not alias.strip()
            or not canonical.strip()
            or alias.strip() == canonical.strip()
        ):
            raise ValueError("A distinct alias and canonical name are required.")
        pairs.append((alias.strip(), canonical.strip()))
    return pairs


def _check_performer_merge_revision(conn, fuzzy_performers, pairs: list, expected_revision, resume: dict) -> None:
    if len(pairs) != 1 or not isinstance(expected_revision, str):
        raise ValueError("Invalid revision-bound performer merge plan.")
    if not resume.get("merge_started"):
        current_revision = fuzzy_performers.performer_merge_revision(conn, *pairs[0], legacy=not expected_revision.startswith("v2:"))
        if current_revision != expected_revision:
            raise ValueError("Performer records changed after this preview. Create a new preview.")


def _action_performer_merge(conn, job_id, payload, media_dir, services):
    pairs = _performer_merge_pairs(payload.get("merges"))
    from sync import fuzzy_performers

    db_url = getattr(conn, "_url", None) or _core.os.getenv("DATABASE_URL")
    expected_revision = payload.get("expected_revision")
    resume = payload.get("_resume") if isinstance(payload.get("_resume"), dict) else {}
    if expected_revision is not None:
        _check_performer_merge_revision(conn, fuzzy_performers, pairs, expected_revision, resume)
    _core._record_job_progress(conn, job_id, "merging_performers")
    result = fuzzy_performers.execute_performer_merges(db_url, media_dir, pairs)
    if not result.get("ok"):
        raise RuntimeError(result.get("error", "Performer merge failed."))
    return result, False


def _prune_audit_findings(conn) -> int:
    try:
        from common.audit_finding_retention import prune_superseded_findings
        return int(prune_superseded_findings(conn) or 0)
    except Exception:
        logger.debug("Audit finding retention skipped", exc_info=True)
        return 0


def _analyze_housekeeping_tables(conn) -> bool:
    """Refresh planner statistics after a prune without holding a transaction."""
    from common import db

    url = getattr(conn, "_url", None) or _core.os.getenv("DATABASE_URL")
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        vacuum_conn = db.connect(url)
        try:
            vacuum_conn.autocommit = True
            vacuum_conn.execute(
                "VACUUM (ANALYZE) video_visual_history, video_visual_signatures, "
                "admin_audit_items, external_metadata_attempts, video_duplicate_jobs"
            )
        finally:
            vacuum_conn.close()
        return True
    except Exception:
        logger.debug("Housekeeping ANALYZE skipped", exc_info=True)
        return False


def _action_history_cleanup(conn, job_id, payload, media_dir, services):
    _core._record_job_progress(conn, job_id, "pruning_history")
    from common.history_retention import prune_history
    counts = prune_history(conn)
    # The daily system backup chains this job, so this is the only place where the
    # retired client-auth rows are ever cleaned. Prune served rate-limit windows,
    # expired pairing sessions and revoked sessions here or those tables grow with
    # every pairing attempt and session refresh, forever.
    from common import db
    from common.client_auth.service import prune_retired_auth_data
    # An old schema without the client-auth tables must not fail the whole
    # cleanup: the history prune above already did its work.
    auth_counts = (prune_retired_auth_data(conn)
                   if "client_auth_rate_limits" in db.table_names(conn) else {})
    audit_findings_removed = _prune_audit_findings(conn)
    analyzed = _analyze_housekeeping_tables(conn)
    return {"history_rows_removed": counts, "auth_rows_removed": auth_counts,
            "audit_findings_removed": audit_findings_removed,
            "housekeeping_analyzed": analyzed,
            "local_state": "history_cleanup_completed"}, False


def _action_performer_catalog(conn, job_id, payload, media_dir, services):
    _core._record_job_progress(conn, job_id, "syncing_performer_catalog")
    from sync.performer_catalog_sync import sync_catalog
    performers, aliases = sync_catalog(conn)
    return {
        "catalogue_performers": performers,
        "catalogue_aliases": aliases,
        "local_state": "performer_catalog_completed",
    }, False


def _action_fansdb_performer_catalog(conn, job_id, payload, media_dir, services):
    _core._record_job_progress(conn, job_id, "syncing_fansdb_performer_catalog")
    from sync.fansdb_catalog_sync import sync_catalog
    performers, aliases = sync_catalog(conn)
    return {
        "catalogue_performers": performers,
        "catalogue_aliases": aliases,
        "local_state": "fansdb_performer_catalog_completed",
    }, False


def _action_scene_backfill(conn, job_id, payload, media_dir, services):
    try:
        from sync.scene_scrapers import backfill_scenes  # type: ignore
    except ImportError:
        raise RuntimeError("Scene identification is not installed in this worker.")
    limit = payload.get("limit")
    if not isinstance(limit, int) or limit < 1:
        limit = int(_core.os.getenv("SCENE_BACKFILL_PER_RUN", "500"))
    _core._record_job_progress(conn, job_id, "metadata_scenes", total=limit)
    gate = transfer_priority.PlaybackYieldGate("scene_backfill", base=_sync_stop_requested())
    matched, enriched = backfill_scenes(conn, media_dir, limit=limit, stop_requested=gate)
    if gate.yielded:
        raise PlaybackDeferred("scene backfill paused for active playback")
    return {
        "scene_identified": matched,
        "metadata_enriched": enriched,
        "local_state": "scene_backfill_completed",
    }, False


def _action_telegram_title_cleanup(conn, job_id, payload, media_dir, services):
    from sync.telegram_title_cleanup import cleanup_telegram_titles
    _core._record_job_progress(conn, job_id, "cleaning_telegram_titles")
    result = cleanup_telegram_titles(conn, media_dir, logger=services.logger)
    result["local_state"] = "telegram_title_cleanup_completed"
    return result, False


def _action_phash_generation(conn, job_id, payload, media_dir, services):
    if transfer_priority.action_deferred("phash_generation"):
        raise PlaybackDeferred("pHash generation deferred for active playback")
    try:
        from sync.scene_scrapers import generate_telegram_phashes
    except ImportError:
        raise RuntimeError("pHash generation is not installed in this worker.")

    limit = payload.get("limit")
    if not isinstance(limit, int) or limit < 1:
        try:
            limit = int(_core.os.getenv("TELEGRAM_PHASH_BATCH_SIZE", "20"))
        except (TypeError, ValueError):
            limit = 20
    limit = max(1, min(1000, limit))

    video_ids = payload.get("video_ids")
    if video_ids is not None:
        if not isinstance(video_ids, list) or not video_ids or any(not isinstance(v, str) for v in video_ids):
            raise ValueError("video_ids must be a non-empty list of video ID strings.")

    def report_phash_progress(completed, total, _job_id=job_id):
        _core._record_job_progress(
            conn, _job_id, "generating_phash", completed=completed, total=total,
        )

    _core._record_job_progress(conn, job_id, "generating_phash", completed=0, total=limit)
    import inspect

    face_stats: dict[str, int] = {
        "queued": 0,
        "no_frames": 0,
        "skipped_disabled": 0,
        "errors": 0,
        "dedup_reused": 0,
        "dedup_wait_timeout": 0,
    }
    kwargs = {
        "limit": limit,
        "video_ids": video_ids,
        "progress_callback": report_phash_progress,
    }
    params = inspect.signature(generate_telegram_phashes).parameters
    if "run_id" in params:
        kwargs["run_id"] = str(job_id)
    if "face_stats" in params:
        kwargs["face_stats"] = face_stats

    checked, generated = generate_telegram_phashes(conn, **kwargs)
    return {
        "videos_checked": int(checked or 0),
        "phash_generated": int(generated or 0),
        "face_analysis_queued": int(face_stats.get("queued", 0)),
        "face_analysis_no_frames": int(face_stats.get("no_frames", 0)),
        "face_analysis_skipped": int(face_stats.get("skipped_disabled", 0)),
        "face_analysis_errors": int(face_stats.get("errors", 0)),
        "phash_dedup_reused": int(face_stats.get("dedup_reused", 0)),
        "phash_dedup_wait_timeout": int(face_stats.get("dedup_wait_timeout", 0)),
        "batch_limit": limit,
        "local_state": "phash_generation_completed",
    }, False


def _action_filesize_backfill(conn, job_id, payload, media_dir, services):
    from tools.backfill_telegram_file_sizes import (
        _default_resolver_url,
        _fetch_missing_size_video_ids,
        _process_single_video,
    )
    import httpx

    limit = payload.get("limit")
    if not isinstance(limit, int) or limit < 1:
        limit = 500
    limit = max(1, min(2000, limit))

    resolver_url = (
        payload.get("resolver_url")
        or getattr(services, "resolver_api_url", None)
        or _core.os.getenv("RESOLVER_API_URL")
        or _default_resolver_url()
    )
    base_url = str(resolver_url).rstrip("/")

    video_ids = _fetch_missing_size_video_ids(conn, limit)
    total = len(video_ids)
    _core._record_job_progress(conn, job_id, "backfilling_file_sizes", completed=0, total=total)

    checked = 0
    updated = 0
    unavailable = 0
    failed = 0

    with httpx.Client(timeout=10.0) as http_client:
        for idx, vid in enumerate(video_ids, 1):
            outcome = _process_single_video(http_client, base_url, vid)
            if outcome is True:
                updated += 1
            elif outcome is None:
                unavailable += 1
            else:
                failed += 1
            checked += 1
            if idx % 10 == 0 or idx == total:
                _core._record_job_progress(
                    conn, job_id, "backfilling_file_sizes", completed=idx, total=total,
                )

    return {
        "videos_checked": checked,
        "sizes_updated": updated,
        "unavailable": unavailable,
        "failed": failed,
        "batch_limit": limit,
        "local_state": "filesize_backfill_completed",
    }, False


def _action_dead_stream_quarantine(conn, job_id, payload, media_dir, services):
    from urllib.parse import quote
    from sync.telegram_unavailable import (
        _quarantine_files, _ref, _recover_orphaned_quarantine, _clear_quarantine_manifest,
        _quarantine_folder,
    )
    import httpx

    limit = payload.get("limit")
    if not isinstance(limit, int) or limit < 1:
        limit = 100
    limit = max(1, min(500, limit))

    resolver_url = (
        payload.get("resolver_url")
        or getattr(services, "resolver_api_url", None)
        or _core.os.getenv("RESOLVER_API_URL", "http://resolver:8090")
    ).rstrip("/")

    rows = conn.execute(
        """SELECT v.id
           FROM videos v
           LEFT JOIN telegram_unavailable_quarantine q ON q.video_id=v.id
           LEFT JOIN dead_streams d ON d.video_id=v.id
           WHERE v.provider='telegram'
             AND (q.status = 'suspect' OR v.playable = 0 OR d.video_id IS NOT NULL)
             AND (q.status IS DISTINCT FROM 'quarantined')
           ORDER BY COALESCE(q.last_checked_at, CURRENT_TIMESTAMP) ASC, v.id
           LIMIT %s""",
        (limit,),
    ).fetchall()

    total = len(rows)
    _core._record_job_progress(conn, job_id, "quarantining_dead_streams", completed=0, total=total)

    quarantine_root = services.jobs_lock_root(conn, media_dir) / "duplicate-quarantine"
    _recover_orphaned_quarantine(conn, quarantine_root, services.logger)
    now = int(_core.time.time())
    checked = 0
    quarantined = 0
    restored = 0
    errors = 0

    with httpx.Client(timeout=10.0) as client:
        for idx, (video_id,) in enumerate(rows, 1):
            url = f"{resolver_url}/admin/play/{quote(video_id, safe='')}/variants"
            try:
                resp = client.get(url)
                if resp.status_code in (404, 410):
                    files = _quarantine_files(conn, video_id, media_dir, quarantine_root)
                    folder = _quarantine_folder(quarantine_root, video_id)
                    ref = _ref(video_id)
                    chan_id = ref[0] if ref else ""
                    msg_id = ref[1] if ref else None
                    uniq_id = ref[2] if ref else ""
                    try:
                        with conn:
                            conn.execute("UPDATE videos SET playable=0 WHERE id=%s", (video_id,))
                            conn.execute(
                                "INSERT INTO dead_streams (video_id, reason, detected_at) "
                                "VALUES (%s, %s, %s) ON CONFLICT(video_id) DO UPDATE SET "
                                "reason=EXCLUDED.reason, detected_at=EXCLUDED.detected_at",
                                (video_id, "confirmed dead stream (404)", now),
                            )
                            conn.execute(
                                "INSERT INTO telegram_unavailable_quarantine "
                                "(video_id, channel_id, message_id, file_unique_id, status, miss_count, last_checked_at, files, last_error) "
                                "VALUES (%s, %s, %s, %s, 'quarantined', 2, to_timestamp(%s), %s::jsonb, '') "
                                "ON CONFLICT(video_id) DO UPDATE SET status='quarantined', miss_count=EXCLUDED.miss_count, last_checked_at=EXCLUDED.last_checked_at, files=EXCLUDED.files",
                                (video_id, chan_id, msg_id, uniq_id, now, _core.json.dumps(files)),
                            )
                    except Exception:
                        # The catalog write rolled back: put the files back so a
                        # retry starts from the original, unquarantined state.
                        from sync.telegram_unavailable import _restore_files
                        try:
                            _restore_files(files)
                        except Exception as restore_exc:
                            services.logger.warning(
                                "Could not restore files after a failed quarantine DB write for %s: %s",
                                video_id, restore_exc,
                            )
                        raise
                    _clear_quarantine_manifest(folder)
                    quarantined += 1
                elif resp.status_code == 200:
                    with conn:
                        conn.execute("UPDATE videos SET playable=1 WHERE id=%s", (video_id,))
                        conn.execute("DELETE FROM dead_streams WHERE video_id=%s", (video_id,))
                        conn.execute("DELETE FROM telegram_unavailable_quarantine WHERE video_id=%s", (video_id,))
                    restored += 1
                checked += 1
            except Exception as exc:
                errors += 1
                services.logger.warning("Could not probe candidate dead stream %s: %s", video_id, exc)

            if idx % 10 == 0 or idx == total:
                _core._record_job_progress(
                    conn, job_id, "quarantining_dead_streams", completed=idx, total=total,
                )

    return {
        "videos_checked": checked,
        "quarantined": quarantined,
        "restored": restored,
        "errors": errors,
        "local_state": "dead_streams_quarantined",
    }, False


_EXTERNAL_ACTION_HANDLERS = {
    "source_remove": _action_source_remove,
    "source_readd": _action_source_readd,
    "backup_create": _action_backup_create,
    "backup_restore_test": _action_backup_restore_test,
    "duplicate_reconcile": _action_duplicate_reconcile,
    "metadata_backfill": _action_metadata_backfill,
    "telegram_fingerprint_scan": _action_telegram_fingerprint_scan,
    "artwork_generate": _action_artwork_generate,
    "artwork_download": _action_artwork_download,
    "performer_merge": _action_performer_merge,
    "history_cleanup": _action_history_cleanup,
    "performer_catalog": _action_performer_catalog,
    "fansdb_performer_catalog": _action_fansdb_performer_catalog,
    "scene_backfill": _action_scene_backfill,
    "telegram_title_cleanup": _action_telegram_title_cleanup,
    "phash_generation": _action_phash_generation,
    "filesize_backfill": _action_filesize_backfill,
    "dead_stream_quarantine": _action_dead_stream_quarantine,
}


def _execute(action, conn, job_id, payload, media_dir, services):
    """Execute a maintenance or integration action and report commit status."""
    handler = _EXTERNAL_ACTION_HANDLERS.get(action)
    if handler is None:
        raise ValueError("Unsupported external job type.")
    if transfer_priority.action_deferred(action):
        raise PlaybackDeferred(f"{action} deferred for active playback")
    return handler(conn, job_id, payload, media_dir, services)
