"""Backup inventory, non-destructive integrity verification and restore-test queueing."""

from __future__ import annotations

import gzip
import hashlib
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
import logging
from fastapi import APIRouter, Request
from resolver.admin_v2_errors import V2ErrorRoute
from common import backup_state, db

logger = logging.getLogger(__name__)


_SHA256_LINE = re.compile(r"^([0-9a-f]{64})\s+(.+)$")


def _allowed_backup(root: Path, filename: str) -> Path | None:
    if not filename or Path(filename).name != filename or filename.startswith("."):
        return None
    if not (filename.startswith("adulthub-") and filename.endswith(".dump.gz")
            or filename.startswith("adult_hub-") and filename.endswith(".db")):
        return None
    path = root / filename
    try:
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            return None
        return path
    except OSError:
        return None


def _verify(path: Path) -> dict:  # noqa: C901 - checksum/archive checks
    """Verify one archive+sidecar from a single opened archive stream.

    The function never returns a passing result when the archive or sidecar
    changed while it was being read. It does not restore data; restore tests
    are queued separately through ``pg_restore_test``.
    """
    version_before = backup_state.try_archive_version(path)
    if version_before is None:
        raise OSError("Backup file is unavailable.")
    sidecar = path.with_name(path.name + ".sha256")
    checksum_status = "not_recorded"
    failure_code = None
    digest = hashlib.sha256()
    archive_status = "unsupported_format"
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
            actual = digest.hexdigest()
            if sidecar.is_file() and not sidecar.is_symlink():
                try:
                    line = sidecar.read_bytes()[:256].decode("ascii", errors="strict").strip()
                    match = _SHA256_LINE.fullmatch(line)
                except (OSError, UnicodeError):
                    match = None
                if match:
                    recorded_name = match.group(2)
                    name_matches = recorded_name == path.name or Path(recorded_name).name == path.name
                    checksum_status = "valid" if name_matches and match.group(1) == actual else "mismatch"
                else:
                    checksum_status = "mismatch"
            if checksum_status == "not_recorded":
                failure_code = "checksum_missing"
            elif checksum_status != "valid":
                failure_code = "checksum_mismatch"

            if path.name.endswith(".dump.gz"):
                pg_restore = shutil.which("pg_restore")
                if not pg_restore:
                    archive_status = "tool_unavailable"
                    failure_code = failure_code or "tool_unavailable"
                else:
                    stream.seek(0)
                    archive_status = "valid"
                    try:
                        with tempfile.NamedTemporaryFile(suffix=".dump") as raw:
                            total = 0
                            with gzip.GzipFile(fileobj=stream) as compressed:
                                while chunk := compressed.read(1024 * 1024):
                                    total += len(chunk)
                                    if total > 8 * 1024 * 1024 * 1024:
                                        archive_status = "too_large_to_verify"
                                        failure_code = "archive_too_large"
                                        break
                                    raw.write(chunk)
                            if archive_status == "valid":
                                raw.flush()
                                try:
                                    result = subprocess.run(
                                        [pg_restore, "--list", raw.name],
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        timeout=30, check=False,
                                    )
                                except (OSError, subprocess.TimeoutExpired):
                                    result = None
                                if result is None or result.returncode != 0:
                                    archive_status = "invalid"
                                    failure_code = failure_code or "archive_invalid"
                    except (OSError, EOFError):
                        archive_status = "invalid"
                        failure_code = failure_code or "archive_invalid"
            else:
                archive_status = "unsupported_format"
                failure_code = failure_code or "unsupported_format"
    except OSError:
        return {
            "checksum": digest.hexdigest(),
            "checksum_status": checksum_status,
            "archive_status": "invalid",
            "verified_ok": False,
            "failure_code": "file_unreadable",
            "version_token": version_before["version_token"],
            "archive_size_bytes": version_before["size_bytes"],
        }

    version_after = backup_state.try_archive_version(path)
    file_changed = (version_after is None
                    or version_after["version_token"] != version_before["version_token"])
    archive_listable = archive_status == "valid"
    checksum_valid = checksum_status == "valid"
    verified_ok = bool(checksum_valid and archive_listable and not file_changed)
    if file_changed:
        failure_code = "file_changed"
    elif verified_ok:
        failure_code = None
    return {
        "checksum": actual,
        "checksum_status": checksum_status,
        "archive_status": archive_status,
        "verified_ok": verified_ok,
        "failure_code": failure_code,
        "version_token": version_before["version_token"],
        "archive_size_bytes": version_before["size_bytes"],
        "modified_at": version_before["modified_at"],
        "checksum_recorded": checksum_status != "not_recorded",
        "archive_listable": archive_listable,
        "file_changed": file_changed,
    }


def _restore_test_target_ready(admin) -> bool:
    return db.restore_test_target_available(
        getattr(admin, "BACKUP_RESTORE_DATABASE_URL", ""),
        getattr(admin, "HUB_DB_URL", ""),
    )


def _safe_history_rows(rows, limit=20):
    safe = []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        item = {
            "id": row.get("id"),
            "filename": row.get("filename"),
            "version_token": row.get("version_token"),
            "checksum_status": row.get("checksum_status"),
            "archive_status": row.get("archive_status"),
            "verified_ok": bool(row.get("verified_ok")),
            "failure_code": row.get("failure_code"),
            "trigger_source": row.get("trigger_source"),
            "verified_at": row.get("verified_at"),
            "job_id": row.get("job_id"),
            "outcome": row.get("outcome"),
            "cleanup_failed": bool(row.get("cleanup_failed")),
            "duration_ms": row.get("duration_ms"),
            "catalog_rows": row.get("catalog_rows"),
            "schema_version": row.get("schema_version"),
            "validation": row.get("validation") if isinstance(row.get("validation"), dict) else {},
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
        }
        safe.append({key: value for key, value in item.items() if value is not None})
    return safe


def _issue_history(history: dict, now: int) -> list[dict]:
    """Group repeated verification/restore failures and mark later resolution."""
    events = []
    for row in reversed(history.get("verifications", [])):
        if row.get("verified_ok"):
            events.append((row.get("verified_at") or "", True, "verification",
                           row.get("filename"), None, row))
        else:
            cause = row.get("failure_code") or row.get("checksum_status") or "verification_failed"
            events.append((row.get("verified_at") or "", False, "verification",
                           row.get("filename"), cause, row))
    for row in reversed(history.get("restore_tests", [])):
        if row.get("outcome") == "passed" and not row.get("cleanup_failed"):
            events.append((row.get("finished_at") or "", True, "restore_test",
                           row.get("filename"), None, row))
        else:
            cause = row.get("failure_code") or "restore_failed"
            if row.get("cleanup_failed") and cause == "cleanup_failed":
                cause = "cleanup_failed"
            events.append((row.get("finished_at") or "", False, "restore_test",
                           row.get("filename"), cause, row))
    events.sort(key=lambda item: item[0])
    grouped = {}
    for stamp, ok, kind, filename, cause, row in events:
        if ok:
            for key, group in grouped.items():
                if (group["status"] == "open" and group["kind"] == kind
                        and group["filename"] == filename):
                    group["status"] = "resolved"
                    group["resolved_at"] = stamp
            continue
        key = (kind, filename, cause)
        group = grouped.setdefault(key, {
            "kind": kind,
            "filename": filename,
            "failure_code": cause,
            "status": "open",
            "occurrences": 0,
            "first_seen": stamp,
            "last_seen": stamp,
            "resolved_at": None,
        })
        group["status"] = "open"
        group["resolved_at"] = None
        group["occurrences"] += 1
        group["last_seen"] = stamp
    result = list(grouped.values())
    result.sort(key=lambda item: item.get("last_seen") or "", reverse=True)
    return result[:20]


def _decorate_item(item: dict, backup_root: Path, history: dict, now: int) -> dict:  # noqa: C901 - state projection
    name = item["name"]
    path = backup_root / name
    version = backup_state.try_archive_version(path)
    token = version["version_token"] if version else None
    verifications = history.get("latest_verifications", {}) if history.get("available") else {}
    restores = history.get("latest_restore_tests", {}) if history.get("available") else {}
    latest_verification = verifications.get(name)
    latest_restore = restores.get(name)
    current_verification = None
    current_verification_valid = False
    stale_verification = None
    if isinstance(latest_verification, dict):
        if token and latest_verification.get("version_token") == token:
            current_verification = dict(latest_verification)
            current_verification["current"] = True
            current_verification_valid = backup_state.verification_is_valid(
                latest_verification, token, now=now,
                max_age_seconds=backup_state.max_verification_age_seconds(),
            )
        else:
            stale_verification = {
                key: latest_verification.get(key)
                for key in ("verified_at", "checksum_status", "archive_status",
                            "verified_ok", "failure_code", "version_token")
                if latest_verification.get(key) is not None
            }
    current_restore = None
    stale_restore = None
    if isinstance(latest_restore, dict):
        if token and latest_restore.get("version_token") == token:
            current_restore = _safe_history_rows([latest_restore], 1)[0]
            current_restore["current"] = True
        else:
            stale_restore = _safe_history_rows([latest_restore], 1)[0]
    checksum_recorded = item.get("checksum_status") == "recorded"
    checksum_valid = bool(current_verification and current_verification.get("checksum_status") == "valid")
    archive_listable = bool(current_verification and current_verification.get("archive_status") == "valid")
    restore_passed = bool(current_restore and current_restore.get("outcome") == "passed"
                          and not current_restore.get("cleanup_failed"))
    if not checksum_recorded:
        state = "checksum_missing"
    elif current_verification and not current_verification.get("verified_ok"):
        state = "verification_failed"
    elif current_verification and not current_verification_valid:
        state = "verification_expired"
    elif not current_verification:
        state = "checksum_recorded" if not stale_verification else "verification_stale"
    elif restore_passed:
        state = "restore_passed"
    elif current_restore and current_restore.get("outcome") == "failed":
        state = "restore_failed"
    else:
        state = "verified"
    entry = _backup_entry(item)
    entry.update({
        "version_token": token,
        "checksum_recorded": checksum_recorded,
        "checksum_valid": checksum_valid,
        "archive_listable": archive_listable,
        "restore_passed": restore_passed,
        "state": state,
        "verification": current_verification,
        "verification_current": current_verification is not None,
        "verification_valid": current_verification_valid,
        "previous_verification": stale_verification,
        "last_restore_test": current_restore,
        "restore_test_current": current_restore is not None,
        "previous_restore_test": stale_restore,
    })
    return entry


def _backup_entry(item: dict) -> dict:
    return {"name": item["name"], "backup_type": item.get("backup_type", "unknown"),
            "size_bytes": int(item["size_bytes"]), "modified_at": item["modified_at"],
            "checksum_status": item.get("checksum_status", "not_recorded"),
            "scope": "PostgreSQL database only" if item.get("backup_type") == "postgres_custom_dump"
            else "Legacy database snapshot; media and settings are not included"}


def _record_verification(admin, path: Path, result: dict, trigger_source: str) -> bool:
    try:
        backup_state.record_verification(
            getattr(admin, "HUB_DB_URL", None),
            filename=path.name,
            version_token=result.get("version_token") or "",
            archive_size_bytes=int(result.get("archive_size_bytes") or path.stat().st_size),
            archive_sha256=str(result.get("checksum") or ""),
            checksum_status=str(result.get("checksum_status") or "not_recorded"),
            archive_status=str(result.get("archive_status") or "invalid"),
            verified_ok=bool(result.get("verified_ok")),
            failure_code=result.get("failure_code"),
            trigger_source=trigger_source,
        )
        return True
    except Exception:
        logger.warning("Could not persist backup verification history", exc_info=True)
        return False


def _route_backups(router, admin):
    @router.get("/api/v2/backups")
    async def backups(request: Request):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."}, status_code=403)
        try:
            status = await admin.asyncio.to_thread(admin._backup_status)
            history = await admin.asyncio.to_thread(
                backup_state.load_backup_state, getattr(admin, "HUB_DB_URL", None))
            now = int(time.time())
            backup_root = Path(admin.BACKUP_DIR)
            files = [
                _decorate_item(item, backup_root, history, now)
                for item in status.get("files", [])
            ]
            reported_count = status.get("count")
            count = reported_count if type(reported_count) is int and reported_count >= 0 else len(files)
            total_bytes = status.get("total_bytes")
            total_bytes = total_bytes if type(total_bytes) is int and total_bytes >= 0 else None
            schedule = history.get("restore_schedule")
            return {
                "ok": True,
                "items": files,
                "count": count,
                "total_bytes": total_bytes,
                "latest": files[0] if files else None,
                "available": bool(status.get("available")),
                "inventory_available": status.get("inventory_available") is True,
                "restore_test_available": _restore_test_target_ready(admin),
                "history_available": history.get("available") is True,
                "restore_schedule": schedule,
                "history": {
                    "verifications": _safe_history_rows(history.get("verifications", [])),
                    "restore_tests": _safe_history_rows(history.get("restore_tests", [])),
                    "issues": _issue_history(history, now),
                },
            }
        except Exception:
            logger.warning("Request failed in backups", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Backup inventory is unavailable."}, status_code=503)

    return backups


def _route_verify(router, admin):
    @router.get("/api/v2/backups/verify")
    async def verify(request: Request, filename: str):
        if admin._admin_blocked(request):
            return admin.JSONResponse({"ok": False, "error": "Admin is only available locally."}, status_code=403)
        path = _allowed_backup(Path(admin.BACKUP_DIR), filename)
        if path is None:
            return admin.JSONResponse({"ok": False, "error": "Backup was not found."}, status_code=404)
        try:
            result = await admin.asyncio.to_thread(_verify, path)
            recorded = await admin.asyncio.to_thread(
                _record_verification, admin, path, result, "manual_verify")
            return {"ok": True, "name": path.name, **result, "history_recorded": recorded}
        except Exception:
            logger.warning("Request failed in verify", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Backup verification failed."}, status_code=503)

    return verify


def _route_create_backup(router, admin):
    @router.post("/api/v2/backups/create")
    async def create_backup(request: Request):
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            from common.job_queue import enqueue_job
            job_id = await admin.asyncio.to_thread(
                enqueue_job, admin.HUB_DB_URL, "backup_create", {}
            )
            admin._wake_worker("jobs")
            return admin.JSONResponse({"ok": True, "job_id": job_id, "state": "queued"}, status_code=202)
        except Exception:
            logger.warning("Request failed in create_backup", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not queue the database backup."}, status_code=503)

    return create_backup


def _restore_test_filename(body):
    """Return the requested filename, or None when the body is not exactly {"filename": str}."""
    if not isinstance(body, dict) or set(body) != {"filename"} or not isinstance(body["filename"], str):
        return None
    return body["filename"]


def _route_restore_test(router, admin):  # noqa: C901 - preflight branches
    @router.post("/api/v2/backups/restore-test")
    async def restore_test(request: Request):  # noqa: C901 - preflight branches
        denied = admin._write_denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            filename = _restore_test_filename(body)
            if filename is None:
                return admin.JSONResponse({"ok": False, "error": "Provide one backup filename."}, status_code=400)
            path = _allowed_backup(Path(admin.BACKUP_DIR), filename)
            if path is None or not path.name.endswith(".dump.gz"):
                return admin.JSONResponse({"ok": False, "error": "PostgreSQL backup was not found."}, status_code=404)
            if not _restore_test_target_ready(admin):
                return admin.JSONResponse(
                    {"ok": False, "code": "target_unsafe",
                     "error": "A valid dedicated restore-test database connection is not configured."},
                    status_code=503,
                )
            from common import backup as backup_ops
            try:
                await admin.asyncio.to_thread(
                    backup_ops._restore_test_target,
                    getattr(admin, "BACKUP_RESTORE_DATABASE_URL", ""),
                    getattr(admin, "HUB_DB_URL", ""),
                    "0" * 32,
                )
            except Exception:
                return admin.JSONResponse(
                    {"ok": False, "code": "target_unsafe",
                     "error": "The restore-test target configuration is not safe."},
                    status_code=503,
                )
            version = backup_state.try_archive_version(path)
            if version is None:
                return admin.JSONResponse(
                    {"ok": False, "error": "PostgreSQL backup was not found."}, status_code=404)
            history = await admin.asyncio.to_thread(
                backup_state.load_backup_state, getattr(admin, "HUB_DB_URL", None))
            if not history.get("available"):
                return admin.JSONResponse(
                    {"ok": False, "code": "history_unavailable",
                     "error": "Backup verification history is unavailable."},
                    status_code=503,
                )
            latest = history.get("latest_verifications", {}).get(path.name)
            now = int(time.time())
            # A restore test needs a verification that passed and is still inside the allowed
            # age. Missing, failed, expired and unusable records are all refused, but the code
            # and the message say which one it is: an expired record means "verify again",
            # not "this backup is broken".
            verified = backup_state.verification_state(
                latest, version["version_token"], now=now,
                max_age_seconds=backup_state.max_verification_age_seconds(),
            )
            if verified != "valid":
                if verified == "missing":
                    code = "verification_required"
                    message = "Verify this exact backup successfully before testing restore."
                elif verified == "expired":
                    code = "verification_expired"
                    message = ("The last verification of this backup is older than the allowed "
                               "age. Verify it again before testing restore.")
                elif verified == "failed":
                    code = latest.get("failure_code") or "verification_invalid"
                    message = "Verify this exact backup successfully before testing restore."
                else:
                    code = "verification_invalid"
                    message = ("The recorded verification of this backup cannot be used. "
                               "Verify it again before testing restore.")
                return admin.JSONResponse(
                    {"ok": False, "code": code, "error": message, "verification": verified},
                    status_code=409,
                )
            fresh = await admin.asyncio.to_thread(_verify, path)
            await admin.asyncio.to_thread(
                _record_verification, admin, path, fresh, "restore_test_preflight")
            if (not fresh.get("verified_ok")
                    or fresh.get("version_token") != version["version_token"]):
                code = fresh.get("failure_code") or "verification_invalid"
                return admin.JSONResponse(
                    {"ok": False, "code": code,
                     "error": "Backup changed or failed verification; verify it again before testing restore."},
                    status_code=409,
                )
            from common.job_queue import enqueue_job
            job_id = await admin.asyncio.to_thread(
                enqueue_job, admin.HUB_DB_URL, "backup_restore_test",
                {"filename": path.name, "version_token": version["version_token"]},
            )
            admin._wake_worker("jobs")
            return admin.JSONResponse({"ok": True, "job_id": job_id, "state": "queued"}, status_code=202)
        except Exception:
            logger.warning("Request failed in restore_test", exc_info=True)
            return admin.JSONResponse({"ok": False, "error": "Could not queue the backup restore test."}, status_code=503)

    return restore_test


def build_router(admin):
    router = APIRouter(route_class=V2ErrorRoute)
    _route_backups(router, admin)
    _route_verify(router, admin)
    _route_create_backup(router, admin)
    _route_restore_test(router, admin)
    return router
