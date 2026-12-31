"""Top-level scheduled sync orchestration."""
from __future__ import annotations

import os
from typing import Any, Dict, Optional, Set
from common.http_rate_limit import snapshot_host_rate_limit_stats
from common.telegram_access_guard import parse_access_timestamp, read_telegram_channel_access
from sync.sync_metrics import bind_active_metrics

from types import SimpleNamespace

from sync import sync as _core

from common import adaptive_throttle, automation_schedule, schedule_stages, transfer_priority
from sync import scanner_playback_yield as scanner_yield

_SYNC_SCHEDULE = "library-sync"
_ACTIVE_RESOURCE_GOVERNOR = None
_RESOURCE_STAGE_GROUPS = {
    "performer_title_backfill": "metadata",
    "metadata_scenes": "metadata",
    "metadata_pbc": "metadata",
    "metadata_tpdb": "metadata",
    "metadata_stashdb": "metadata",
    "metadata_fansdb": "metadata",
    "telegram_title_cleanup": "metadata",
}


def _skip_stage(name: str) -> bool:
    """True when shutdown or resource policy defers work to the next pass.

    Every enrichment and backfill stage selects its work again from scratch, so
    skipping one costs nothing but delay. Not skipping is what made a stop wait
    for a single stage longer than the container's grace period and end in SIGKILL.
    """
    if _core.stop_requested():
        _core.logger.warning("Shutdown requested; skipping the %s stage until the next pass.", name)
        return True
    # The floor is a reading of the filesystem, not a policy of one governor, so it
    # is asked once process-wide and it covers the stages no resource group maps.
    if adaptive_throttle.background_blocked_by_disk():
        _core.logger.warning("Disk floor holds; skipping the %s stage until the next pass.", name)
        return True
    governor = _ACTIVE_RESOURCE_GOVERNOR
    group = _RESOURCE_STAGE_GROUPS.get(name)
    if governor is not None and group and governor.should_defer(group):
        _core.logger.info("Background load; deferring the %s stage until the next pass.", name)
        return True
    return False


def _run_timed_stage(name: str, operation, *, check_deferral: bool = True):
    if check_deferral and _skip_stage(name):
        return None
    governor = _ACTIVE_RESOURCE_GOVERNOR
    group = _RESOURCE_STAGE_GROUPS.get(name)
    if governor is not None and group:
        governor.note_started(group)
    started = _core.time.monotonic()
    failed = False
    try:
        return operation()
    except Exception:
        failed = True
        raise
    finally:
        _core._observe_sync_stage(name, _core.time.monotonic() - started, failed)


def _run_duplicate_jobs_checkpoint(conn, collected=None):
    """Upkeep only: a failed checkpoint must not cost the pass its later stages or history entry."""
    try:
        options = {} if _ACTIVE_RESOURCE_GOVERNOR is None else {
            "resource_governor": _ACTIVE_RESOURCE_GOVERNOR,
        }
        _core.safe_process_duplicate_jobs_checkpoint(conn, _core.MEDIA_DIR, collected, **options)
    except Exception as e:
        _core.logger.warning("Could not process queued duplicate decisions: %s", e)


class _StageRecorder:
    """Records each dependent stage of one pass in the schedule history.

    ``stages`` holds the operator's stage switches, filled once the pass has its
    connection. ``target`` is the database URL the records are written to.
    """

    def __init__(self) -> None:
        self.stages: dict = {}
        self.active: set = set()
        self.target: Optional[str] = None

    def enabled(self, stage_id: str) -> bool:
        return bool(self.stages.get(stage_id, {}).get("enabled", True))

    def open(self, stage_id: str) -> bool:
        """Start one dependent stage unless an operator switched it off."""
        if not self.enabled(stage_id):
            _core.logger.info("Stage %s is disabled; skipping it in this pass.", stage_id)
            return False
        self.active.add(stage_id)
        if self.target is not None:
            schedule_stages.record_stage_start(self.target, _SYNC_SCHEDULE, stage_id)
        return True

    def close(self, stage_id: str, problems=()) -> None:
        if stage_id not in self.active:
            return
        self.active.discard(stage_id)
        if self.target is None:
            return
        detail = "; ".join(str(item) for item in problems if item)[:400] or None
        schedule_stages.record_stage_finish(self.target, _SYNC_SCHEDULE, stage_id,
                                            success=detail is None, error=detail)

    def run(self, stage_id: str, metric_name: Optional[str], operation):
        """One recorded stage around a single operation; failures keep propagating."""
        if metric_name and _skip_stage(metric_name):
            return None
        if not self.open(stage_id):
            return None
        problems: list = []
        try:
            if metric_name:
                return _run_timed_stage(metric_name, operation, check_deferral=False)
            return operation()
        except Exception as error:
            problems.append(_core._safe_error_detail(error))
            raise
        finally:
            self.close(stage_id, problems)

    def run_group(self, stage_id: str, operation):
        """One recorded stage made of steps that each stay individually tolerant."""
        if not self.open(stage_id):
            return
        problems: list = []
        try:
            operation(problems)
        finally:
            self.close(stage_id, problems)


class _SyncPass:
    """State shared by the stages of one scheduled sync pass."""

    def __init__(self, conn: Any, sync_mode: str, source_filter: Optional[str],
                 skip_telegram_channels: bool, resource_governor: Any = None) -> None:
        self.conn = conn
        self.sync_mode = sync_mode
        self.source_filter = source_filter
        self.skip_telegram_channels = skip_telegram_channels
        self.resource_governor = resource_governor
        self.recorder = _StageRecorder()
        self.before_ids: dict = {}
        # Dictionary: composite_id -> {"video": dict, "genres": set(), "tags": set()}
        self.collected: Dict[str, Dict[str, Any]] = {}
        # ETAP B: providers (and telegram channels) that synced cleanly in THIS
        # run. Destructive upkeep (retention, orphaned purge,
        # dead/unplayable sweeps) only touches sources present in this set that
        # are also registered and enabled. A provider with any failed page/fetch
        # stays out: its historical rows and artwork files are preserved.
        self.providers_succeeded: Set[str] = set()
        self.source_warnings: Dict[str, list] = {}
        self.source_errors: Dict[str, str] = {}
        self.source_error_details: Dict[str, str] = {}
        self.source_durations: Dict[str, float] = {}
        self.availability_errors: list = []


def _log_sync_start() -> None:
    _core.logger.info("Starting Adult-Hub sync (deduplicated)...")
    _core.logger.info("Media Dir: %s", _core.MEDIA_DIR)
    _core.logger.info("Resolver API: %s", _core.RESOLVER_API_URL)
    _core.logger.info("Resolver Public URL: %s", _core.RESOLVER_PUBLIC_URL)
    _core.logger.info("Retention Days: %s", _core.RETENTION_DAYS)


def _run_performer_catalog_stage(recorder: _StageRecorder, conn) -> None:
    if recorder.open("performer-catalog"):
        catalogue_problems: list = []
        try:
            from sync.performer_catalog_sync import sync_catalog_if_due
            catalogue_result = sync_catalog_if_due(conn)
            if catalogue_result:
                _core.logger.info("Performer catalogue refreshed: %s people, %s aliases", *catalogue_result)
        except Exception as e:
            _core.logger.warning("Performer catalogue refresh failed; using last local copy: %s", e)
            catalogue_problems.append(_core._safe_error_detail(e))
        finally:
            recorder.close("performer-catalog", catalogue_problems)


def _run_fansdb_catalog_stage(recorder: _StageRecorder, conn) -> None:
    if not recorder.enabled("fansdb-performer-catalog"):
        _core.logger.info("Stage fansdb-performer-catalog is disabled; skipping it in this pass.")
        return
    catalogue_problems: list = []
    try:
        from sync.fansdb_catalog_sync import sync_fansdb_catalog_if_due
        catalogue_result = sync_fansdb_catalog_if_due(conn)
        if catalogue_result:
            if recorder.open("fansdb-performer-catalog"):
                recorder.close("fansdb-performer-catalog", catalogue_problems)
            _core.logger.info("FansDB performer catalogue refreshed: %s people, %s aliases", *catalogue_result)
        else:
            _core.logger.debug("FansDB performer catalogue skipped: not due or unconfigured")
    except Exception as e:
        _core.logger.warning("FansDB performer catalogue refresh failed; using last local copy: %s", e)
        catalogue_problems.append(_core._safe_error_detail(e))
        if recorder.open("fansdb-performer-catalog"):
            recorder.close("fansdb-performer-catalog", catalogue_problems)


def _run_startup_maintenance(conn) -> None:
    # 0. Migrate registered artwork paths and catalog metadata.
    # Missing artwork stays registered so the repair job can recreate it.
    _core.migrate_synced_files(conn, _core.MEDIA_DIR)
    _core.migrate_categories(conn, _core.MEDIA_DIR)
    _core.migrate_redundant_performers(conn, _core.MEDIA_DIR)
    # File publication is the one step that can fail after the catalog batch
    # commits, so entries can be durable in the database and still missing from
    # the library - including when the process died mid-publication. Retry them
    # before the crawlers run so this pass's publish step picks them up.
    try:
        _core.republish_pending_videos(conn, _core.MEDIA_DIR)
    except Exception as e:
        _core.logger.warning("Could not retry pending library publications: %s", e)
    _run_duplicate_jobs_checkpoint(conn)


def _telegram_filter_state(source_filter: Optional[str]):
    """Return (channel filter, whether the Telegram sources pass the filter)."""
    telegram_channel_filter = source_filter.split(":", 1)[1] if source_filter and source_filter.startswith("telegram:") else source_filter
    telegram_filter_enabled = (
        not source_filter or source_filter == "telegram"
        or bool(_core.CONFIG and _core.CONFIG.get_telegram_channel(telegram_channel_filter))
    )
    return telegram_channel_filter, telegram_filter_enabled


def _run_telegram_scans(sp: _SyncPass) -> None:
    recorder = sp.recorder
    telegram_channel_filter, telegram_filter_enabled = _telegram_filter_state(sp.source_filter)
    if _core.SYNC_TELEGRAM and telegram_filter_enabled and not sp.skip_telegram_channels:
        tg_auth_fn = getattr(_core, "is_telegram_authorized", None)
        is_authed = False
        if callable(tg_auth_fn):
            try:
                is_authed = bool(tg_auth_fn())
            except Exception:
                is_authed = False
        if not is_authed:
            _core.logger.info(
                "Telegram is not authorized yet. Safely disabling Telegram channel scans until login is completed in the Admin UI."
            )
            sp.skip_telegram_channels = True

    if _core.SYNC_TELEGRAM and telegram_filter_enabled and sp.skip_telegram_channels:
        _core.logger.info("Skipping Telegram channel scans by request; continuing full maintenance pass.")
    # Source scans and the availability sweep they feed are recorded stages: an
    # operator can switch either one off without stopping the rest of the pass.
    scans_wanted = _core.SYNC_TELEGRAM and telegram_filter_enabled and not sp.skip_telegram_channels
    scans_active = scans_wanted and recorder.open("source-scans")
    availability_active = scans_active and recorder.open("availability-reconciliation")
    if scans_wanted and not scans_active:
        _core.logger.info("Configured source scans are disabled; skipping channel crawls in this pass.")
    if scans_active:
        tg_src = _core.CONFIG.get_source("telegram") if _core.CONFIG else None
        if tg_src:
            _scan_configured_telegram_channels(sp, tg_src, telegram_channel_filter, availability_active)
        else:
            _scan_legacy_telegram_channels(sp)
    recorder.close("source-scans", list(sp.source_errors.values()))
    recorder.close("availability-reconciliation", sp.availability_errors)


def _record_channel_failure(sp: _SyncPass, source_key: str, label: str, error: Exception) -> None:
    detail = _core._safe_error_detail(error)
    _core.logger.error("Telegram sync failed for %s: %s", label, detail)
    sp.source_errors[source_key] = f"Sync failed ({type(error).__name__})."
    sp.source_error_details[source_key] = detail


def _channel_access_row(conn, channel_id: str) -> tuple | None:
    # State-read errors must not turn into permission to download.  Callers
    # either skip the source or fail the pass before any provider I/O.
    return read_telegram_channel_access(conn, channel_id)


def _probe_channel_via_resolver(channel_id: str) -> dict | None:
    base_url = getattr(_core, "RESOLVER_API_URL", "") or ""
    if not base_url:
        return None
    try:
        import httpx
        from common.config import get_internal_api_token, get_telegram_metadata_timeout
        budget = max(25.0, float(get_telegram_metadata_timeout()) * 2.5 + 10.0)
        token = get_internal_api_token()
        headers = {"X-Internal-Token": token} if token else {}
        url = f"{base_url.rstrip('/')}/admin/internal/telegram/channels/check"
        with httpx.Client(timeout=budget) as client:
            resp = client.post(url, json={"source_id": channel_id}, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, dict) else None
            _core.logger.warning("Resolver channel access probe for %s returned HTTP %s", channel_id, resp.status_code)
    except Exception:
        _core.logger.warning("Resolver channel access probe failed for %s", channel_id, exc_info=True)
    return None


def _enqueue_unconfirmed_backup_checks(conn, channel_id: str) -> int:
    """Queue bounded metadata-only message checks for videos whose backup channel is not yet confirmed."""
    try:
        from common.job_queue import enqueue_job
        from common.managed_sources import channel_aliases

        aliases = sorted(channel_aliases(channel_id))
        patterns = [f"telegram:{a}:%" for a in aliases]
        rows = conn.execute(
            """
            SELECT DISTINCT v.id
            FROM videos v
            JOIN video_sources vs ON vs.video_id = v.id
            LEFT JOIN telegram_channel_access tca ON tca.channel_id = CASE
                WHEN btrim(vs.channel_id) LIKE '-100%%' THEN substr(btrim(vs.channel_id), 5)
                ELSE ltrim(btrim(vs.channel_id), '-')
            END
            WHERE v.provider = 'telegram'
              AND v.id LIKE ANY(%s)
              AND vs.provider = 'telegram'
              AND vs.is_active = 1
              AND vs.source_id != v.id
              AND COALESCE(tca.status, 'unknown') IN ('unknown', 'accessible')
            ORDER BY v.id
            LIMIT 100
            """,
            (patterns,),
        ).fetchall()
        video_ids = [r[0] for r in rows if r and r[0]]
        if not video_ids:
            return 0
        db_url = getattr(_core, "DB_URL", None) or os.getenv("DATABASE_URL")
        if not db_url:
            return 0
        queued = 0
        for i in range(0, len(video_ids), 20):
            batch = video_ids[i:i + 20]
            enqueue_job(db_url, "availability_check", {"video_ids": batch, "metadata_only": True})
            queued += len(batch)
        return queued
    except Exception:
        _core.logger.debug("Could not enqueue backup source checks for %s", channel_id, exc_info=True)
        return 0


def _pre_gate_channel_access_check(sp: _SyncPass, ch) -> tuple[bool, Any]:
    """Skip excluded or cooling-down channels locally before parking at the playback gate.

    Never opens the channel via the resolver here; an expired ``hidden`` retry
    window still needs a resolver probe, which stays behind ``gate.may_crawl``.
    """
    source_key = f"telegram:{ch.id}"
    if _core.stop_requested():
        sp.source_warnings[source_key] = ["interrupted"]
        return True, None
    try:
        row = _channel_access_row(sp.conn, ch.id)
    except Exception as exc:
        sp.source_warnings[source_key] = ["access_state_unavailable"]
        sp.source_error_details[source_key] = f"Access state unavailable ({type(exc).__name__}); source skipped"
        _core.logger.warning(
            "Skipping Telegram channel %s because its access state could not be read (%s)",
            ch.id, type(exc).__name__,
        )
        return True, None
    if not row:
        return False, None
    status, reason_code, reason_detail, next_retry_at, _withdrawn_at = row
    if status in {"withdrawn", "disabled"}:
        reason = reason_code or ("channel_restricted" if status == "withdrawn" else "channel_disabled")
        sp.source_warnings[source_key] = [f"{status}:{reason}"]
        sp.source_error_details[source_key] = f"{status.capitalize()} ({reason}): {reason_detail or reason}"
        _core.logger.info("Skipping %s Telegram channel %s (%s)", status, ch.id, reason)
        _enqueue_unconfirmed_backup_checks(sp.conn, ch.id)
        return True, row

    now_ts = _core.time.time()
    retry_ts = parse_access_timestamp(next_retry_at)
    if (next_retry_at is not None and retry_ts is None) or (retry_ts is not None and retry_ts > now_ts):
        reason = reason_code or (
            "invalid_retry_window" if retry_ts is None
            else ("channel_private_unknown" if status == "hidden" else "transient_error")
        )
        sp.source_warnings[source_key] = [f"{status}:{reason}"]
        sp.source_error_details[source_key] = f"Deferred ({status}, {reason}) until retry window"
        _core.logger.info("Deferring Telegram channel %s until retry window (%s: %s)", ch.id, status, reason)
        if status == "hidden":
            _enqueue_unconfirmed_backup_checks(sp.conn, ch.id)
        return True, row
    return False, row


def _skip_hidden_channel_via_probe(sp: _SyncPass, ch, row: Any) -> bool:
    """Probe a hidden channel whose retry window elapsed; runs after the playback gate."""
    source_key = f"telegram:{ch.id}"
    if _core.stop_requested():
        sp.source_warnings[source_key] = ["interrupted"]
        return True
    if not row or str(row[0] or "") != "hidden":
        return False
    _status, reason_code, reason_detail, _next_retry_at, _withdrawn_at = row
    probe = _probe_channel_via_resolver(ch.id)
    if probe and probe.get("channel_status") == "accessible":
        return False
    reason = (probe or {}).get("reason_code") or reason_code or "channel_private_unknown"
    sp.source_warnings[source_key] = [f"{(probe or {}).get('channel_status', 'hidden')}:{reason}"]
    sp.source_error_details[source_key] = f"Unavailable ({reason}): {(probe or {}).get('message', reason_detail)}"
    _enqueue_unconfirmed_backup_checks(sp.conn, ch.id)
    return True


def _should_skip_channel_before_sync(sp: _SyncPass, ch) -> bool:
    skip, row = _pre_gate_channel_access_check(sp, ch)
    if skip:
        return True
    return _skip_hidden_channel_via_probe(sp, ch, row)


def _crawl_channel_selected(sp: _SyncPass, telegram_channel_filter: Optional[str], ch) -> bool:
    return not (sp.source_filter and sp.source_filter != "telegram"
                and telegram_channel_filter != ch.id)


def _telegram_crawl_plan(sp: _SyncPass, channels: list) -> tuple[list, Any]:
    """Order this pass by crawl need and build its playback gate.

    Returns the channel order plus the gate, or the untouched list and None when
    playback priority is switched off.
    """
    ordered, gate = scanner_yield.plan_crawl(
        channels,
        conn=sp.conn,
        playback_active=transfer_priority.playback_lease_active,
        logger=_core.logger,
        stop_requested=_core.stop_requested,
        clock=getattr(_core.time, "monotonic", None),
        sleep=getattr(_core.time, "sleep", None),
        now=_core.time.time(),
    )
    if gate is not None and len(ordered) > 1 and ordered[0].id != channels[0].id:
        _core.logger.info("Telegram crawl starts at %s; it has been waiting the longest.", ordered[0].id)
    return ordered, gate


def _defer_crawl_tail(sp: _SyncPass, channels: list, telegram_channel_filter: Optional[str],
                      gate) -> None:
    """Record the channels this pass will not reach.

    A warning and not an error: each channel keeps its cursor, stays out of the
    failure set, and is crawled first next time because it is now the oldest.
    """
    reason = "interrupted" if gate is not None and gate.stopped else scanner_yield.DEFERRAL_WARNING
    deferred = 0
    for ch in channels:
        if not _crawl_channel_selected(sp, telegram_channel_filter, ch):
            continue
        source_key = f"telegram:{ch.id}"
        if source_key in sp.source_warnings or source_key in sp.source_errors:
            continue
        sp.source_warnings[source_key] = [reason]
        deferred += 1
    _core.logger.warning(
        "Telegram crawl yields to an active viewer: %s channel(s) move to the next pass (%s).",
        deferred, reason)


def _scan_configured_telegram_channels(sp: _SyncPass, tg_src, telegram_channel_filter, availability_active: bool) -> None:  # noqa: C901
    enabled_channels = [ch for ch in tg_src.channels if ch.enabled]
    _core.logger.info("Syncing Telegram (%s enabled channel(s))...", len(enabled_channels))
    selected_channels = [
        ch for ch in enabled_channels
        if _crawl_channel_selected(sp, telegram_channel_filter, ch)
    ]
    ordered_channels, gate = _telegram_crawl_plan(sp, selected_channels)
    for index, ch in enumerate(ordered_channels):
        if _core.stop_requested():
            _core.logger.warning(
                "Shutdown requested before Telegram channel %s: skipping the rest of this "
                "pass so the channel already synced stays consistent.", ch.id)
            break
        pre_started = _core.time.monotonic()
        skip, access_row = _pre_gate_channel_access_check(sp, ch)
        if skip:
            sp.source_durations[f"telegram:{ch.id}"] = round(_core.time.monotonic() - pre_started, 3)
            continue
        if gate is not None and not gate.may_crawl(ch.id):
            _defer_crawl_tail(sp, ordered_channels[index:], telegram_channel_filter, gate)
            break
        source_started = _core.time.monotonic()
        try:
            if _skip_hidden_channel_via_probe(sp, ch, access_row):
                continue
            _sync_configured_channel(sp, ch, availability_active)
            if gate is not None:
                gate.note_crawled()
        except Exception as e:
            source_key = f"telegram:{ch.id}"
            _record_channel_failure(sp, source_key, ch.id, e)
            if _core.stop_requested():
                _core.logger.info("Shutdown requested; skipping access probe for %s", ch.id)
            else:
                try:
                    row = _channel_access_row(sp.conn, ch.id)
                except Exception as access_exc:
                    # The original failure remains a failure.  Most importantly,
                    # do not turn a DB error into permission for another probe.
                    previous = sp.source_error_details.get(source_key, "")
                    sp.source_error_details[source_key] = (
                        (previous + "; ") if previous else ""
                    ) + f"access state unavailable ({type(access_exc).__name__}); probe skipped"
                else:
                    retry_ts = parse_access_timestamp(row[3]) if row else None
                    if row and str(row[0] or "unknown") in {"withdrawn", "hidden", "disabled"}:
                        _core.logger.info("Access state %s for %s; skipping failure probe", row[0], ch.id)
                    elif (row and row[3] is not None and retry_ts is None) or (retry_ts is not None and retry_ts > _core.time.time()):
                        _core.logger.info("Retry window active for %s; skipping failure probe", ch.id)
                    elif retry_ts is None or retry_ts <= _core.time.time():
                        probe = _probe_channel_via_resolver(ch.id)
                        if probe:
                            reason = probe.get("reason_code") or ""
                            if reason:
                                sp.source_error_details[source_key] = f"{probe.get('channel_status', probe.get('status'))} ({reason}): {probe.get('message', '')}"
                            if probe.get("channel_status") in ("hidden", "withdrawn"):
                                _enqueue_unconfirmed_backup_checks(sp.conn, ch.id)
        finally:
            sp.source_durations[f"telegram:{ch.id}"] = round(_core.time.monotonic() - source_started, 3)
        _run_duplicate_jobs_checkpoint(sp.conn, sp.collected)
    if gate is not None:
        _core.logger.info("Telegram crawl playback yield: %s", gate.summary())
    try:
        from sync.telegram_unavailable import reconcile_channel_availability_files
        reconcile_channel_availability_files(
            sp.conn,
            _core.MEDIA_DIR,
            _core.DATA_DIR / "telegram-unavailable-quarantine",
            _core.logger,
            now=int(_core.time.time()),
            resolver_api_url=getattr(_core, "RESOLVER_API_URL", None),
        )
    except Exception as exc:
        _core.logger.warning("Channel media availability reconciliation failed: %s", exc)


def _pipeline_options(sp: _SyncPass) -> dict:
    options = {"sync_mode": sp.sync_mode}
    governor = getattr(sp, "resource_governor", None)
    if governor is not None:
        options["resource_governor"] = governor
    return options


def _recheck_success_access(sp: _SyncPass, channel_id: str, key: str) -> tuple[bool, Any]:
    """Return whether a completed channel may enter the success/retention gate."""
    try:
        row = _channel_access_row(sp.conn, channel_id)
    except Exception as exc:
        sp.source_warnings[key] = ["access_state_unavailable"]
        sp.source_error_details[key] = f"Access state unavailable ({type(exc).__name__}); source not confirmed"
        _core.logger.warning("Telegram %s completed but its access state could not be rechecked", channel_id)
        return False, None
    if row:
        status = str(row[0] or "unknown")
        retry_at = row[3]
        retry_ts = parse_access_timestamp(retry_at)
        if status in {"withdrawn", "hidden", "disabled"} or (
            retry_at is not None and retry_ts is None
        ) or (
            retry_ts is not None and retry_ts > _core.time.time()
        ):
            reason = str(row[1] or "access_deferred")
            sp.source_warnings[key] = [f"{status}:{reason}"]
            sp.source_error_details[key] = f"Access state {status} ({reason}); source not confirmed"
            return False, None
    return True, row


def _sync_configured_channel(sp: _SyncPass, ch, availability_active: bool) -> None:
    synced_ids = _core.sync_telegram_channel_pipeline(
        ch.id, ch, sp.conn, _core.MEDIA_DIR, sp.collected, **_pipeline_options(sp),
    )
    warnings = getattr(synced_ids, "warnings", [])
    if warnings:
        sp.source_warnings[f"telegram:{ch.id}"] = warnings
    else:
        head = getattr(synced_ids, "head_has_videos", None)
        key = f"telegram:{ch.id}"
        allowed, row = _recheck_success_access(sp, ch.id, key)
        if not allowed:
            return
        if (not synced_ids and head is not True) or (row and row[1] == "empty_media_confirmed"):
            if _core.stop_requested():
                sp.source_warnings[key] = ["interrupted"]
                return
            report = _probe_channel_via_resolver(ch.id)
            if not report or report.get("status") != "accessible":
                reason = (report or {}).get("reason_code") or "empty_media_probe_inconclusive"
                sp.source_warnings[key] = [reason]
                sp.source_error_details[key] = (report or {}).get("message") or reason
                if (report or {}).get("channel_status") in ("hidden", "withdrawn"):
                    _enqueue_unconfirmed_backup_checks(sp.conn, ch.id)
                return
        if _core.stop_requested():
            sp.source_warnings[key] = ["interrupted"]
            return
        sp.providers_succeeded.add(key)
        try:
            from resolver.providers.telegram_account_store import mark_channel_read_confirmed
            mark_channel_read_confirmed(ch.id, conn=sp.conn)
        except Exception:
            _core.logger.debug("Could not record confirmed read for channel %s", ch.id, exc_info=True)
    if (availability_active and sp.sync_mode == "scheduled" and not warnings
            and not _core.stop_requested()):
        _reconcile_channel_availability(sp, ch, synced_ids)


def _reconcile_channel_availability(sp: _SyncPass, ch, synced_ids) -> None:
    try:
        outcome = _core.reconcile_telegram_channel(
            sp.conn, ch.id, _core.MEDIA_DIR,
            _core.DATA_DIR / "telegram-unavailable-quarantine",
            _core.RESOLVER_API_URL, _core.fetch_json_with_retry,
            _core.logger, current_video_ids=synced_ids,
            limit=int(os.getenv("TELEGRAM_AVAILABILITY_CHECKS_PER_RUN", "20")),
            now=int(_core.time.time()),
        )
        _core.logger.info("Telegram %s availability: %s", ch.id, outcome)
    except Exception as e:
        _core.logger.warning("Telegram availability reconciliation failed for %s: %s", ch.id, e)
        sp.availability_errors.append(f"{ch.id}: {_core._safe_error_detail(e)}")


def _legacy_telegram_channel(channel_name: str) -> SimpleNamespace:
    """Build a minimal channel descriptor for the legacy (string-name) Telegram path."""
    return SimpleNamespace(
        studio=channel_name,
        min_duration_seconds=420,
        max_pages=_core.TELEGRAM_MAX_PAGES,
        history_batch_size=100,
    )


def _defer_legacy_crawl_tail(sp: _SyncPass, names: list, gate) -> None:
    reason = "interrupted" if gate is not None and gate.stopped else scanner_yield.DEFERRAL_WARNING
    deferred = 0
    for channel_name in names:
        source_key = f"telegram:{channel_name}"
        if source_key in sp.source_warnings or source_key in sp.source_errors:
            continue
        sp.source_warnings[source_key] = [reason]
        deferred += 1
    _core.logger.warning(
        "Legacy Telegram crawl yields to an active viewer: %s channel(s) move to the next pass (%s).",
        deferred, reason)


def _scan_legacy_telegram_channels(sp: _SyncPass) -> None:
    _core.logger.info(
        "Syncing Telegram (%s channel(s), %s page(s))...",
        len(_core.TELEGRAM_CHANNELS), _core.TELEGRAM_MAX_PAGES)
    names = [channel.strip() for channel in _core.TELEGRAM_CHANNELS if channel.strip()]
    # No durable per-channel freshness exists for legacy names, so only the yield
    # applies here; the configured path additionally reorders by need.
    crawl, gate = scanner_yield.plan_crawl(
        names, playback_active=transfer_priority.playback_lease_active,
        logger=_core.logger, stop_requested=_core.stop_requested, key=str,
        clock=getattr(_core.time, "monotonic", None),
        sleep=getattr(_core.time, "sleep", None),
    )
    for index, channel_name in enumerate(crawl):
        if _core.stop_requested():
            _core.logger.warning(
                "Shutdown requested before Telegram channel %s: skipping the rest of this "
                "pass so the channel already synced stays consistent.", channel_name)
            break
        if gate is not None and not gate.may_crawl(channel_name):
            _defer_legacy_crawl_tail(sp, crawl[index:], gate)
            break
        source_started = _core.time.monotonic()
        try:
            _sync_legacy_channel(sp, channel_name)
            if gate is not None:
                gate.note_crawled()
        except Exception as e:
            _record_channel_failure(sp, f"telegram:{channel_name}", channel_name, e)
        finally:
            sp.source_durations[f"telegram:{channel_name}"] = round(_core.time.monotonic() - source_started, 3)
        _run_duplicate_jobs_checkpoint(sp.conn, sp.collected)
    if gate is not None:
        _core.logger.info("Legacy Telegram crawl playback yield: %s", gate.summary())


def _sync_legacy_channel(sp: _SyncPass, channel_name: str) -> None:
    synced_ids = _core.sync_telegram_channel_pipeline(
        channel_name, _legacy_telegram_channel(channel_name), sp.conn, _core.MEDIA_DIR, sp.collected,
        **_pipeline_options(sp),
    )
    warnings = getattr(synced_ids, "warnings", [])
    if warnings:
        sp.source_warnings[f"telegram:{channel_name}"] = warnings
    else:
        key = f"telegram:{channel_name}"
        allowed, _row = _recheck_success_access(sp, channel_name, key)
        if not allowed:
            return
        if _core.stop_requested():
            sp.source_warnings[key] = ["interrupted"]
            return
        # Legacy has no empty-catalog probe; stop is otherwise honored at the
        # next channel boundary, just as in the configured path.
        sp.providers_succeeded.add(key)


def _run_dead_stream_filter(sp: _SyncPass) -> None:
    # 2. Drop catalog entries the availability worker has denylisted.
    if _core.HIDE_DEAD_STREAMS:
        try:
            _core.hide_dead_streams(sp.collected, sp.conn)
        except Exception as e:
            _core.logger.warning("Dead-stream filtering failed (keeping all): %s", e)


def _run_dead_stream_expiry(sp: _SyncPass) -> None:
    """Expire old denylist entries for sources confirmed healthy in this pass."""
    if not _core.HIDE_DEAD_STREAMS:
        return
    try:
        _core.expire_dead_streams(sp.conn, sp.providers_succeeded)
    except Exception as e:
        _core.logger.warning("Dead-stream denylist expiry failed (keeping entries): %s", e)


def _run_final_flush(sp: _SyncPass) -> None:
    # 8. Flush any remaining videos (if any)
    # Leftovers belong to channels whose own pipeline flush already failed, so a
    # failure here must be reported but must not cost the pass its maintenance
    # stages: rows that were committed stay unpublished and the retry pass above
    # publishes them on the next run.
    try:
        _core.flush_collected(sp.collected, sp.conn, _core.MEDIA_DIR, "remaining", raise_on_error=True)
    except Exception as e:
        _core.logger.error("Final catalog flush failed: %s", _core._safe_error_detail(e))
    _run_duplicate_jobs_checkpoint(sp.conn, sp.collected)


def _run_scene_identification(sp: _SyncPass, problems: list) -> None:
    try:
        from sync.scene_scrapers import backfill_scenes  # type: ignore
    except ImportError:
        backfill_scenes = None
    if backfill_scenes is not None:
        try:
            _run_timed_stage(
                "metadata_scenes",
                lambda: backfill_scenes(sp.conn, _core.MEDIA_DIR, limit=_core.SCENE_BACKFILL_PER_RUN),
            )
        except Exception as e:
            _core.logger.warning("Scene fingerprint backfill pass failed: %s", e)
            problems.append(_core._safe_error_detail(e))
    _run_duplicate_jobs_checkpoint(sp.conn, sp.collected)


def _run_metadata_backfills(sp: _SyncPass, problems: list) -> None:
    """One stage of enrichment steps that each stay individually tolerant."""
    # 8c. Backfill missing performers from studio title naming conventions.
    try:
        _run_timed_stage(
            "performer_title_backfill",
            lambda: _core.backfill_performers_from_titles(sp.conn, _core.MEDIA_DIR),
        )
    except Exception as e:
        _core.logger.warning("Title performer backfill pass failed: %s", e)
        problems.append(_core._safe_error_detail(e))
    _run_duplicate_jobs_checkpoint(sp.conn, sp.collected)
    # 8d. Performer enrichment: PBC aliases+bios (rate-limited).
    _run_pbc_backfill(sp, problems)
    _run_tpdb_backfill(sp, problems)
    _run_stashdb_backfill(sp, problems)
    _run_fansdb_backfill(sp, problems)


def _run_pbc_backfill(sp: _SyncPass, problems: list) -> None:
    try:
        from sync.pbc import backfill_pbc  # type: ignore
        _run_timed_stage("metadata_pbc", lambda: backfill_pbc(sp.conn, limit=_core.PBC_BACKFILL_PER_RUN))
    except ImportError:
        pass
    except Exception as e:
        _core.logger.warning("PBC backfill pass failed: %s", e)
        problems.append(_core._safe_error_detail(e))


def _run_tpdb_backfill(sp: _SyncPass, problems: list) -> None:
    try:
        from sync.theporndb import backfill_tpdb  # type: ignore
        _run_timed_stage("metadata_tpdb", lambda: backfill_tpdb(sp.conn, limit=_core.TPDB_BACKFILL_PER_RUN))
    except ImportError:
        pass
    except Exception as e:
        _core.logger.warning("ThePornDB backfill pass failed: %s", e)
        problems.append(_core._safe_error_detail(e))


def _run_stashdb_backfill(sp: _SyncPass, problems: list) -> None:
    try:
        from sync.stashdb import backfill_stashdb  # type: ignore
        _run_timed_stage("metadata_stashdb", lambda: backfill_stashdb(sp.conn, limit=_core.TPDB_BACKFILL_PER_RUN))
    except ImportError:
        pass
    except Exception as e:
        _core.logger.warning("StashDB backfill pass failed: %s", e)
        problems.append(_core._safe_error_detail(e))


def _run_fansdb_backfill(sp: _SyncPass, problems: list) -> None:
    try:
        from sync.fansdb import backfill_fansdb  # type: ignore
        _run_timed_stage("metadata_fansdb", lambda: backfill_fansdb(sp.conn, limit=_core.TPDB_BACKFILL_PER_RUN))
    except ImportError:
        pass
    except Exception as e:
        _core.logger.warning("FansDB backfill pass failed: %s", e)
        problems.append(_core._safe_error_detail(e))


def _run_telegram_title_cleanup(sp: _SyncPass) -> None:
    # Repair stored Telegram titles and move caption hashtags into the existing
    # genre/tag fields. The bounded worker resumes its cursor on the next pass.
    try:
        from sync.telegram_title_cleanup import cleanup_telegram_titles
        cleanup_result = sp.recorder.run(
            "telegram-title-cleanup", "telegram_title_cleanup",
            lambda: cleanup_telegram_titles(
                sp.conn, _core.MEDIA_DIR, stop_requested=_core.stop_requested,
                logger=_core.logger,
            ),
        )
        if isinstance(cleanup_result, dict):
            _core._ACTIVE_SYNC_METRICS["telegram_title_cleanup"] = {
                key: cleanup_result.get(key) for key in (
                    "status", "processed", "total", "titles_changed", "tags_added",
                    "categories_added", "last_result",
                )
            }
    except Exception as e:
        _core.logger.warning("Telegram title cleanup failed: %s", _core._safe_error_detail(e))


def _library_maintenance_pass(sp: _SyncPass) -> None:
    # 9. Missing posters stay registered for artwork repair; retention handles expiry.
    if _core.stop_requested():
        _core.logger.info(
            "Sync interrupted before library maintenance; retention is deferred to the next complete pass.")
        return
    try:
        _core.cleanup_retention(sp.conn, _core.MEDIA_DIR, _core.RETENTION_DAYS, sp.providers_succeeded)
    except Exception as e:
        _core.logger.warning("Retention cleanup failed: %s", e)
    try:
        from sync.channel_backfill import reconcile_channel_names

        labelled, cleared = reconcile_channel_names(sp.conn, _core.CONFIG)
        if labelled or cleared:
            _core.logger.info(
                "Channel labels: %s video(s) labelled, %s channel name(s) moved out of studio",
                labelled, cleared,
            )
    except Exception as e:
        _core.logger.warning("Channel label reconciliation failed: %s", e)


def _run_duplicate_upkeep(sp: _SyncPass) -> None:
    """Duplicate upkeep is DB-only, so every pass runs it without a media server."""
    _run_duplicate_jobs_checkpoint(sp.conn, sp.collected)


def _catalog_automation_mode(conn):
    """Return the shared resolution of which path owns catalog automation.

    The configuration flag alone used to win here, so a schedule an operator
    disabled in Admin still stopped the library-sync stage and nothing ran.
    """
    return automation_schedule.resolve_mode(
        conn,
        global_enabled=bool(getattr(_core, "CATALOG_AUTOMATION_ENABLED", True)),
        independent_flag=bool(getattr(_core, "CATALOG_AUTOMATION_INDEPENDENT_ENABLED", False)),
    )


def _run_catalog_automation(sp: _SyncPass, problems: list | None = None) -> None:
    """Sort the waiting proposal queue and close the claims it may close."""
    if not getattr(_core, "CATALOG_AUTOMATION_ENABLED", True):
        return
    mode = _catalog_automation_mode(getattr(sp, "conn", None))
    if not mode.library_sync:
        _core.logger.info(
            "Catalog automation skipped in library-sync: %s (%s)", mode.describe(), mode.mode,
        )
        return
    try:
        limit = int(getattr(_core, "CATALOG_AUTOMATION_PER_RUN", 200))
        report = _core.run_catalog_automation(sp.conn, limit=limit) or {}
    except Exception as e:
        detail = _core._safe_error_detail(e)
        _core.logger.warning("Catalog automation pass failed: %s", detail)
        if problems is not None:
            problems.append(f"batch failed: {detail}")
        return
    if report.get("busy"):
        _core.logger.info("Catalog automation skipped: lock held by another automation pass.")
        return
    if report.get("failed"):
        if problems is not None:
            problems.append(f"{report['failed']} item(s) failed")
    if any(report.get(key) for key in ("auto_applied", "closed", "archived", "rejected",
                                       "deferred", "failed")):
        _core.logger.info(
            "Catalog automation: %s applied, %s closed, %s archived, %s deferred, "
            "%s rejected, %s waiting for a person, %s unchanged, %s failed",
            report.get("auto_applied"), report.get("closed"), report.get("archived"),
            report.get("deferred"), report.get("rejected"), report.get("review"),
            report.get("unchanged"), report.get("failed"),
        )
    elif report.get("considered", 0) == 0:
        _core.logger.debug("Catalog automation: no eligible claims.")


def _expected_sources(sp: _SyncPass) -> set:
    expected_sources = set()
    if _core.CONFIG:
        for source in _core.CONFIG.get_enabled_sources():
            if source.provider == "telegram":
                expected_sources.update(
                    f"telegram:{channel.id}" for channel in source.channels if channel.enabled
                )
            else:
                expected_sources.add(source.provider)
    if sp.skip_telegram_channels:
        expected_sources = {name for name in expected_sources
                            if name != "telegram" and not name.startswith("telegram:")}
    if sp.source_filter:
        expected_sources = _apply_source_filter(expected_sources, sp.source_filter)
    return expected_sources


def _apply_source_filter(expected_sources: set, source_filter: str) -> set:
    if source_filter == "telegram":
        return {name for name in expected_sources if name == "telegram" or name.startswith("telegram:")}
    if source_filter.startswith("telegram:"):
        return {source_filter}
    if _core.CONFIG and _core.CONFIG.get_telegram_channel(source_filter):
        return {f"telegram:{source_filter}"}
    return {source_filter}


def _source_video_sets(source: str, before_ids: dict, after_ids: dict):
    provider = "telegram" if source.startswith("telegram:") else source
    before = before_ids.get(provider, set())
    after = after_ids.get(provider, set())
    if source.startswith("telegram:"):
        channel = source.split(":", 1)[1]
        prefix = f"telegram:{channel}:"
        before = {item for item in before if item.startswith(prefix)}
        after = {item for item in after if item.startswith(prefix)}
    return before, after


def _source_label(source: str) -> str:
    source_label = source
    if source.startswith("telegram:") and _core.CONFIG:
        channel_cfg = _core.CONFIG.get_telegram_channel(source.split(":", 1)[1])
        if channel_cfg:
            channel_name = (channel_cfg.studio or channel_cfg.id).strip()
            source_label = f"tg:[{channel_name[:24].rstrip() + '…' if len(channel_name) > 25 else channel_name}]"
    return source_label


def _build_source_rows(sp: _SyncPass, expected_sources: set, after_ids: dict) -> list:
    source_rows = []
    for source in sorted(expected_sources | sp.providers_succeeded):
        before, after = _source_video_sets(source, sp.before_ids, after_ids)
        source_rows.append({
            "source": source, "label": _source_label(source), "success": source in sp.providers_succeeded,
            "error": sp.source_errors.get(source), **({"warnings": sp.source_warnings[source]} if source in sp.source_warnings else {}), "added": len(after - before),
            "detail": sp.source_error_details.get(source),
            "removed": len(before - after), "videos": len(after),
            "duration_seconds": sp.source_durations.get(source),
        })
    return source_rows


def _write_pass_history(sp: _SyncPass, started_at: int, source_rows: list, failed_sources: list,
                        pass_error: str | None = None) -> None:
    ended_at = int(_core.time.time())
    http_hosts = _core._ACTIVE_SYNC_METRICS["http_hosts"]
    http_summary = dict(_core._ACTIVE_SYNC_METRICS["http"])
    stage_summary = {
        name: {**values, "total_seconds": round(values["total_seconds"], 3)}
        for name, values in _core._ACTIVE_SYNC_METRICS["stages"].items()
    }
    rate_limit_summary = snapshot_host_rate_limit_stats(reset=True)
    history_payload = {
        "started_at": started_at, "ended_at": ended_at,
        "duration_seconds": max(0, ended_at - started_at),
        "managed_config_revision": int(getattr(_core.CONFIG, "managed_revision", 0)),
        "sync_mode": sp.sync_mode, "success": not failed_sources and not pass_error, "source_filter": sp.source_filter,
        "interrupted": _core.stop_requested(),
        "skip_telegram_channels": sp.skip_telegram_channels,
        "sources": source_rows, "stages": stage_summary,
        "http": {**http_summary, "hosts": http_hosts, "rate_limit": rate_limit_summary},
    }
    if pass_error:
        history_payload["error"] = pass_error
    fansdb_attempts = _core._ACTIVE_SYNC_METRICS.get("fansdb_scene_attempts")
    if fansdb_attempts is not None:
        history_payload["fansdb_scene_attempts"] = dict(fansdb_attempts)
    fansdb_retries = _core._ACTIVE_SYNC_METRICS.get("fansdb_scene_retries")
    if fansdb_retries:
        history_payload["fansdb_scene_retries"] = int(fansdb_retries)
    _core._write_sync_history(history_payload)


def _finish_sync_pass(sp: _SyncPass, started_at: int) -> bool:
    expected_sources = _expected_sources(sp)
    failed_sources = sorted(expected_sources - sp.providers_succeeded - sp.source_warnings.keys())
    after_ids = _core._video_id_snapshot(sp.conn)
    source_rows = _build_source_rows(sp, expected_sources, after_ids)
    _write_pass_history(sp, started_at, source_rows, failed_sources)
    if failed_sources:
        _core.logger.error("Sync completed with source failures: %s", ", ".join(failed_sources))
        return False
    _core.logger.info("Sync completed successfully.")
    return True


def _abort_sync_pass(sp: _SyncPass, started_at: int, exc: BaseException) -> None:
    """Persist a run history entry when a stage raises unexpectedly.

    Without this the panel would keep showing the previous successful run even
    though this pass failed halfway, and an operator could not tell an
    interrupted pass from a completed one.
    """
    try:
        expected_sources = _expected_sources(sp)
        failed_sources = sorted(
            expected_sources - sp.providers_succeeded - sp.source_warnings.keys())
        after_ids = _core._video_id_snapshot(sp.conn)
        source_rows = _build_source_rows(sp, expected_sources, after_ids)
        _write_pass_history(
            sp, started_at, source_rows, failed_sources,
            pass_error=_core._safe_error_detail(exc),
        )
    except Exception as hist_exc:
        _core.logger.warning("Could not persist the failed sync history entry: %s", hist_exc)


def _refresh_catalog_caches(conn) -> None:
    """Rebuild the materialised performer list the client catalog reads.

    The list must follow every visible-video change from this pass (new items,
    dead streams, merges), so it is refreshed after the duplicate upkeep rather
    than during the request that happens to arrive first.
    """
    try:
        from resolver.client_catalog import refresh_performer_stats

        rows = refresh_performer_stats(conn)
        _core.logger.info("[sync] Refreshed performer list (%s performers)", rows)
    except Exception as exc:
        _core.logger.warning("[sync] Could not refresh the performer list: %s", exc)


def _run_sync_locked(source_filter: Optional[str] = None, sync_mode: str = "scheduled",
                     skip_telegram_channels: bool = False, resource_governor: Any = None):
    global _ACTIVE_RESOURCE_GOVERNOR
    previous_governor = _ACTIVE_RESOURCE_GOVERNOR
    _ACTIVE_RESOURCE_GOVERNOR = resource_governor
    snapshot_host_rate_limit_stats(reset=True)
    _core._ACTIVE_SYNC_METRICS = {
        "stages": {},
        "http": {"failed_attempts": 0, "retries": 0, "rate_limited": 0},
        "http_hosts": {},
        "fansdb_scene_attempts": {"matched": 0, "no_match": 0, "error": 0},
        "fansdb_scene_retries": 0,
    }
    bind_active_metrics(_core._ACTIVE_SYNC_METRICS)
    started_at = int(_core.time.time())
    _log_sync_start()

    conn = _core.init_db()
    try:
        sp = _SyncPass(conn=conn, sync_mode=sync_mode, source_filter=source_filter,
                       skip_telegram_channels=skip_telegram_channels,
                       resource_governor=resource_governor)
        sp.recorder.target = getattr(conn, "_url", None)
        try:
            schedule_stages.mark_interrupted_stages(conn, _SYNC_SCHEDULE)
            sp.recorder.stages.update(schedule_stages.stage_states(conn, _SYNC_SCHEDULE))
            _run_performer_catalog_stage(sp.recorder, conn)
            _run_fansdb_catalog_stage(sp.recorder, conn)
            sp.before_ids = _core._video_id_snapshot(conn)
            _run_startup_maintenance(conn)
            _run_telegram_scans(sp)
            _run_dead_stream_filter(sp)
            _run_final_flush(sp)
            _run_dead_stream_expiry(sp)
            sp.recorder.run_group("scene-identification", lambda problems: _run_scene_identification(sp, problems))
            sp.recorder.run_group("metadata-backfill", lambda problems: _run_metadata_backfills(sp, problems))
            _run_telegram_title_cleanup(sp)
            sp.recorder.run("library-maintenance", None, lambda: _library_maintenance_pass(sp))
            _run_duplicate_upkeep(sp)
            sp.recorder.run_group("catalog-automation", lambda problems: _run_catalog_automation(sp, problems))
            _refresh_catalog_caches(conn)
        except Exception as exc:
            _abort_sync_pass(sp, started_at, exc)
            raise
        return _finish_sync_pass(sp, started_at)
    finally:
        _ACTIVE_RESOURCE_GOVERNOR = previous_governor
        bind_active_metrics(None)
        conn.close()
