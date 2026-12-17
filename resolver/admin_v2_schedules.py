"""Authorized API for durable maintenance schedules."""

from __future__ import annotations

import json
import os
from pathlib import Path
import logging

from fastapi import APIRouter, Request, Query
from resolver.admin_v2_errors import V2ErrorRoute
from common import admin_schedules
from common import schedule_stages
from common import system_schedules

logger = logging.getLogger(__name__)


def title_cleanup_status():
    path = Path(os.getenv(
        "TELEGRAM_TITLE_CLEANUP_STATUS_PATH",
        "/data/cache/telegram-title-cleanup.json",
    ))
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


async def _queue_run(admin, request: Request, schedule_id: str, *, system: bool):
    denied = admin._write_denied(request)
    if denied is not None:
        return denied
    try:
        run = system_schedules.request_system_run if system else admin_schedules.run_schedule_now
        result = await admin.asyncio.to_thread(run, admin.HUB_DB_URL, schedule_id)
        if result["outcome"] == "not_found":
            return admin.JSONResponse({"ok": False, "error": "Schedule not found."}, status_code=404)
        if result["outcome"] == "conflict":
            return admin.JSONResponse({"ok": False, "error": "A run is already queued or processing."}, status_code=409)
        if not system or schedule_id in {
                "database-backup", "scene-fingerprints", "phash-generation", "backup-restore-test"}:
            admin._wake_worker("jobs")
        return admin.JSONResponse({"ok": True, **result}, status_code=202)
    except Exception:
        logger.warning("Request failed in _queue_run", exc_info=True)
        return admin.JSONResponse({"ok": False, "error": "Could not run schedule."}, status_code=503)


_CLEANUP_DESCRIPTION = "Up to 500 stored Telegram videos per library sync."
_ARTWORK_DESCRIPTION = (
    "Queues artwork generation for up to 100 recent items per run when artwork is "
    "missing, black or matches a known studio logo. Each job rechecks before generation."
)
_FINGERPRINTS_DESCRIPTION = (
    "Probes Telegram videos for OSHASH and visual fingerprints and matches scenes "
    "against external metadata catalogues."
)
_PHASH_DESCRIPTION = (
    "Generates perceptual hashes (pHash) for Telegram videos in bounded batches "
    "(10–100 videos) for scene matching and duplicate detection."
)
_AUDIT_DESCRIPTION = (
    "Checks the catalog for a performer split across two source identities, names "
    "that still carry a studio label, credits no profile claims, and a stale "
    "performer stats snapshot; the report is kept as JSON under /data/cache."
)


async def _library_sync_fields(admin, base_problem: bool):
    """Return (status, details, problem, running) for the library sync system row."""
    try:
        from resolver.admin_v2_status import _sanitized_sync_status, _sync_stale_after_seconds
        raw_status = await admin.asyncio.to_thread(admin._sync_status)
        safe = _sanitized_sync_status(
            raw_status, await admin.asyncio.to_thread(
                _sync_stale_after_seconds, admin.CONFIG_PATH, admin.HUB_DB_URL
            )
        )
        running = bool(safe.get("running"))
        status = "running" if safe.get("running") else safe.get("freshness", "unknown")
        details = safe.get("status_text", "Sync status unavailable")
        problem = base_problem or safe.get("last_success") is False or safe.get("freshness") == "stale"
        return status, details, problem, running
    except Exception:
        return "unknown", "Sync status unavailable.", base_problem, False


_AUTOMATION_DESCRIPTION = (
    "Reviews the waiting proposal queue: closes the claims a film already satisfies, defers the "
    "ones with no answer yet, and applies published metadata of proven identical material. It "
    "never assigns a cast and is bounded per pass. Either this schedule runs it, or the library "
    "sync runs it as a stage \u2014 the mode row shows which path owns it now."
)
_RESTORE_TEST_DESCRIPTION = (
    "Weekly safe restore test of the newest completed database backup into a disposable database "
    "on a separate restore-test cluster. Disabled by default; no restore is attempted without a "
    "safe target and a verified checksum."
)

_SYSTEM_TASK_DESCRIPTIONS = {
    "artwork-generation": _ARTWORK_DESCRIPTION,
    "scene-fingerprints": _FINGERPRINTS_DESCRIPTION,
    "phash-generation": _PHASH_DESCRIPTION,
    "catalog-audit": _AUDIT_DESCRIPTION,
    "catalog-automation": _AUTOMATION_DESCRIPTION,
    "backup-restore-test": _RESTORE_TEST_DESCRIPTION,
}


def _automation_flags(config_path) -> tuple[bool, bool]:
    """Return (global switch, independent flag) from the configuration file."""
    try:
        from common.config_loader import read_base_config
        base = read_base_config(config_path) or {}
        sync_section = base.get("sync") or {}
        return (
            bool(sync_section.get("catalog_automation_enabled", True)),
            bool(sync_section.get("catalog_automation_independent_enabled", False)),
        )
    except Exception:
        return True, False


async def _automation_fields(admin, item) -> dict:
    """Explaining fields for the catalog-automation row: which path runs it, and why."""
    from common import automation_schedule
    try:
        global_enabled, independent_flag = await admin.asyncio.to_thread(
            _automation_flags, admin.CONFIG_PATH
        )
        mode = await admin.asyncio.to_thread(
            automation_schedule.resolve_mode_for_url, admin.HUB_DB_URL,
            global_enabled=global_enabled, independent_flag=independent_flag,
        )
    except Exception:
        logger.warning("Could not resolve catalog automation mode", exc_info=True)
        return {"automation_mode": None, "automation_mode_reason": None,
                "automation_mode_text": None, "automation_mode_problem": False}
    return {
        "automation_mode": mode.mode,
        "automation_mode_reason": mode.reason,
        "automation_mode_text": mode.describe(),
        "automation_mode_problem": mode.describes_absence,
    }


def _result_fields(item) -> tuple[str, str, bool]:
    """Return (status, details, failed) for a schedule that records its last result."""
    last_result = item.get("last_result")
    if not last_result:
        return "unknown", "Independent system task.", False
    return last_result, f"Last result: {last_result}.", last_result == "failed"


async def _system_row(admin, item):
    """Return (row, running) for one configured system schedule. running is set for library sync only."""
    task_description = _SYSTEM_TASK_DESCRIPTIONS.get(item["id"])
    problem = bool(item["needs_conversion"])
    running = False
    if item["id"] == "library-sync":
        status, details, problem, running = await _library_sync_fields(admin, problem)
    else:
        status, details, failed = _result_fields(item)
        problem = problem or failed
    extra = {}
    if item["id"] == "catalog-automation":
        extra = await _automation_fields(admin, item)
        if extra.get("automation_mode_text"):
            details = f"{extra['automation_mode_text']} Last result: {item.get('last_result') or 'none'}."
        problem = problem or bool(extra.get("automation_mode_problem"))
    if item["needs_conversion"]:
        details = "Legacy interval cannot be represented exactly; enter a cron expression to convert it."
    row = {**item, **extra, "group": "system", "source": "System worker",
           "task_description": task_description,
           "details": details, "status": status, "problem": problem}
    return row, running


def _cleanup_summary(cleanup: dict, library_sync_running: bool) -> dict:
    """Summarise the title-cleanup status file for the dependent stage row."""
    status = str(cleanup.get("status") or "unknown")
    result = str(cleanup.get("last_result") or "")
    orphaned = status == "running" and not library_sync_running
    if orphaned:
        status = "failed"
        result = "failed"
    display_status = (
        "running" if status == "running" else
        "failed" if status == "failed" else
        "done" if status == "complete" else
        "pending" if status == "pending" else "unknown"
    )
    progress = []
    if cleanup.get("total") is not None:
        progress.append(
            f"{int(cleanup.get('processed') or 0)}/{int(cleanup.get('total') or 0)} scanned; "
            f"{int(cleanup.get('titles_changed') or 0)} titles cleaned; "
            f"{int(cleanup.get('tags_added') or 0)} tags added; "
            f"{int(cleanup.get('categories_added') or 0)} categories added"
        )
    if status == "pending":
        progress.append("It resumes with the next library sync")
    progress_details = ". ".join(progress)
    if progress_details:
        progress_details += "."
    error = str(cleanup.get("last_error") or "")[:120]
    if orphaned and not error:
        error = "Sync stopped before the batch checkpoint."
    return {
        "failed": status == "failed",
        "result": result,
        "display_status": display_status,
        "progress_details": progress_details,
        "error": error,
    }


def _dependent_row(stage, cleanup: dict, summary: dict) -> dict:
    """Build the listing row for one stage run of a parent schedule."""
    parent = stage["schedule_id"]
    row = {
        **stage,
        "group": "dependent",
        "parent_id": parent,
        "source": "System database backup" if parent == "database-backup" else "Library sync",
        "status": stage["last_result"] or "unknown",
        "problem": stage["last_result"] == "failed",
    }
    if stage["id"] != "telegram-title-cleanup":
        return row
    row["task_description"] = _CLEANUP_DESCRIPTION
    row["details"] = _CLEANUP_DESCRIPTION
    row["progress_details"] = summary["progress_details"]
    row["progress"] = {
        "processed": cleanup.get("processed", 0),
        "total": cleanup.get("total"),
        "titles_changed": cleanup.get("titles_changed", 0),
        "tags_added": cleanup.get("tags_added", 0),
        "categories_added": cleanup.get("categories_added", 0),
    }
    # Installations upgraded before the first recorded pass still have
    # the batch file but no stage row, so the file fills in for it.
    if stage["last_result"] is None:
        row["status"] = summary["display_status"]
        row["last_result"] = summary["result"] or None
        row["last_run_at"] = cleanup.get("last_run_at")
    row["error"] = stage["last_error"] or summary["error"]
    row["problem"] = bool(row["problem"] or summary["failed"])
    return row


def _route_list_schedules(router, admin):
    @router.get("/api/v2/schedules")
    async def list_schedules(request: Request):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."}, status_code=403)
        try:
            items = await admin.asyncio.to_thread(admin_schedules.list_schedules, admin.HUB_DB_URL)
            configured = await admin.asyncio.to_thread(system_schedules.list_system_schedules, admin.HUB_DB_URL)
            system = []
            library_sync_running = False
            for item in configured:
                row, running = await _system_row(admin, item)
                if item["id"] == "library-sync":
                    library_sync_running = running
                system.append(row)
            stages = await admin.asyncio.to_thread(schedule_stages.list_stage_runs, admin.HUB_DB_URL)
            cleanup = await admin.asyncio.to_thread(title_cleanup_status)
            summary = _cleanup_summary(cleanup, library_sync_running)
            for stage in stages:
                system.append(_dependent_row(stage, cleanup, summary))
            return {"ok": True, "items": items, "system_items": system}
        except Exception:
            logger.warning("Request failed in list_schedules", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Schedule list is unavailable."}, status_code=503)


def _route_preview_cron(router, admin):
    @router.get("/api/v2/schedules/cron-preview")
    async def preview_cron(request: Request, expression: str = Query(..., max_length=100)):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."}, status_code=403)
        try:
            def calculate():
                instant = admin_schedules._utc()
                result = []
                for _ in range(3):
                    instant = admin_schedules.next_cron(expression, after=instant)
                    result.append(instant.isoformat())
                return result
            return {"ok": True, "timezone": admin_schedules.LOCAL_ZONE.key,
                    "next_runs": await admin.asyncio.to_thread(calculate)}
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


def _route_create_schedule(router, admin):
    @router.post("/api/v2/schedules")
    async def create_schedule(request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) - {"name", "action", "schedule_type", "cron_expression", "interval_minutes", "daily_at", "timezone", "video_ids"}:
                raise ValueError("Invalid schedule fields.")
            if body.get("timezone", admin_schedules.LOCAL_ZONE.key) != admin_schedules.LOCAL_ZONE.key:
                raise ValueError(f"Schedules use {admin_schedules.LOCAL_ZONE.key}.")
            if body.get("action") != "availability_check" and "video_ids" in body:
                raise ValueError("Only availability schedules accept video IDs.")
            payload = {"video_ids": body.get("video_ids")} if body.get("action") == "availability_check" else {}
            create_fields = {
                "name": body.get("name"), "action": body.get("action"),
                "schedule_type": body.get("schedule_type"),
                "interval_minutes": body.get("interval_minutes"),
                "daily_at": body.get("daily_at"), "payload": payload,
            }
            if "cron_expression" in body:
                create_fields["cron_expression"] = body["cron_expression"]
            result = await admin.asyncio.to_thread(
                admin_schedules.create_schedule, admin.HUB_DB_URL,
                **create_fields,
            )
            return admin.JSONResponse({"ok": True, **result}, status_code=201)
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in create_schedule", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not create schedule."}, status_code=503)


def _route_set_schedule_enabled(router, admin):
    @router.post("/api/v2/schedules/{schedule_id}/enabled")
    async def set_schedule_enabled(request: Request, schedule_id: str):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"enabled", "revision"}:
                raise ValueError("Provide enabled and revision.")
            result = await admin.asyncio.to_thread(
                admin_schedules.set_enabled, admin.HUB_DB_URL, schedule_id,
                enabled=body["enabled"], revision=body["revision"],
            )
            if result["outcome"] == "not_found":
                return admin.JSONResponse({"ok": False, "error": "Schedule not found."}, status_code=404)
            if result["outcome"] == "conflict":
                return admin.JSONResponse({"ok": False, "error": "Schedule changed. Refresh and try again.", **result}, status_code=409)
            return {"ok": True, **result}
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in set_schedule_enabled", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not update schedule."}, status_code=503)


def _route_set_schedule_cron(router, admin):
    @router.post("/api/v2/schedules/{schedule_id}/cron")
    async def set_schedule_cron(request: Request, schedule_id: str):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"cron_expression", "revision"}:
                raise ValueError("Provide cron_expression and revision.")
            result = await admin.asyncio.to_thread(
                admin_schedules.set_schedule_cron, admin.HUB_DB_URL, schedule_id,
                expression=body['cron_expression'], revision=body['revision'],
            )
            if result['outcome'] == 'not_found':
                return admin.JSONResponse({"ok": False, "error": "Schedule not found."}, status_code=404)
            if result['outcome'] == 'conflict':
                return admin.JSONResponse({"ok": False, "error": "Schedule changed. Refresh and try again.", **result}, status_code=409)
            return {"ok": True, **result}
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in set_schedule_cron", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not update cron schedule."}, status_code=503)


def _route_update_system_schedule(router, admin):
    @router.post("/api/v2/schedules/system/{schedule_id}")
    async def update_system_schedule(request: Request, schedule_id: str):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"cron_expression", "enabled", "revision"}:
                raise ValueError("Provide cron_expression, enabled and revision.")
            result = await admin.asyncio.to_thread(
                system_schedules.set_system_schedule, admin.HUB_DB_URL, schedule_id,
                expression=body["cron_expression"], enabled=body["enabled"], revision=body["revision"],
            )
            if result["outcome"] == "not_found":
                return admin.JSONResponse({"ok": False, "error": "System schedule not found."}, status_code=404)
            if result["outcome"] == "conflict":
                return admin.JSONResponse({"ok": False, "error": "Schedule changed. Refresh and try again.", **result}, status_code=409)
            return {"ok": True, **result}
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in update_system_schedule", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not update system schedule."}, status_code=503)


def _route_run_admin_schedule(router, admin):
    @router.post("/api/v2/schedules/{schedule_id}/run")
    async def run_admin_schedule(request: Request, schedule_id: str):
        return await _queue_run(admin, request, schedule_id, system=False)


def _route_run_system_schedule(router, admin):
    @router.post("/api/v2/schedules/system/{schedule_id}/run")
    async def run_system_schedule(request: Request, schedule_id: str):
        return await _queue_run(admin, request, schedule_id, system=True)


def _route_set_stage_enabled(router, admin):
    @router.post("/api/v2/schedules/system/{schedule_id}/stages/{stage_id}/enabled")
    async def set_stage_enabled(request: Request, schedule_id: str, stage_id: str):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"enabled", "revision"}:
                raise ValueError("Provide enabled and revision.")
            result = await admin.asyncio.to_thread(
                schedule_stages.set_stage_enabled, admin.HUB_DB_URL, schedule_id, stage_id,
                enabled=body["enabled"], revision=body["revision"],
            )
            if result["outcome"] == "not_found":
                return admin.JSONResponse({"ok": False, "error": "Stage not found."}, status_code=404)
            if result["outcome"] == "conflict":
                return admin.JSONResponse({"ok": False, "error": "Schedule changed. Refresh and try again.",
                                           **result}, status_code=409)
            return {"ok": True, **result}
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in set_stage_enabled", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not update stage."}, status_code=503)


def _route_run_stage(router, admin):
    @router.post("/api/v2/schedules/system/{schedule_id}/stages/{stage_id}/run")
    async def run_stage(request: Request, schedule_id: str, stage_id: str):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            result = await admin.asyncio.to_thread(
                schedule_stages.request_stage_run, admin.HUB_DB_URL, schedule_id, stage_id
            )
        except ValueError as exc:
            return admin.JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:
            logger.warning("Request failed in run_stage", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not run stage."}, status_code=503)
        if result["outcome"] == "not_found":
            return admin.JSONResponse({"ok": False, "error": "Stage not found."}, status_code=404)
        if result["outcome"] == "disabled":
            return admin.JSONResponse({"ok": False, "error": "Stage is disabled."}, status_code=409)
        if result["outcome"] == "conflict":
            return admin.JSONResponse({"ok": False, "error": "A run is already queued or processing."},
                                       status_code=409)
        admin._wake_worker("jobs")
        return admin.JSONResponse({"ok": True, **result}, status_code=202)


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_list_schedules(router, admin)
    _route_preview_cron(router, admin)
    _route_create_schedule(router, admin)
    _route_set_schedule_enabled(router, admin)
    _route_set_schedule_cron(router, admin)
    _route_update_system_schedule(router, admin)
    _route_run_admin_schedule(router, admin)
    _route_run_system_schedule(router, admin)
    _route_set_stage_enabled(router, admin)
    _route_run_stage(router, admin)
    return router
