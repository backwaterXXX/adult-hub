"""Database-free backup route, path-safety, verification-state and restore-target contracts."""

import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import JSONResponse
from starlette.requests import Request


import resolver.admin_v2_backups as admin_v2_backups
from common import backup_state


def request(path, payload=None, *, method="GET"):
    body = json.dumps(payload).encode() if payload is not None else b""

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    headers = []
    if body:
        headers.extend([(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())])
    return Request({
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "headers": headers,
        "client": ("127.0.0.1", 1), "server": ("test", 80), "root_path": "",
    }, receive=receive)


class InlineAsyncio:
    @staticmethod
    async def to_thread(function, *args, **kwargs):
        return function(*args, **kwargs)


def make_admin(directory, *, denied=None):
    wakes = []
    admin = SimpleNamespace(
        _admin_blocked=lambda _request: False,
        _write_denied=lambda _request: denied,
        JSONResponse=JSONResponse,
        asyncio=InlineAsyncio,
        BACKUP_DIR=str(directory),
        BACKUP_RESTORE_DATABASE_URL="postgresql://restore.invalid/maintenance",
        HUB_DB_URL="postgresql://primary.invalid/catalog",
        _wake_worker=lambda worker: wakes.append(worker),
        _backup_status=lambda: {"available": True, "inventory_available": True,
                                "count": 0, "total_bytes": 0, "files": []},
    )
    admin.wakes = wakes
    return admin


def stamp(age_seconds=0):
    """A timestamp relative to now, so a 24-hour verification window cannot age the fixture."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_seconds))


def valid_history(name, token, *, verified_ok=True, failure_code=None,
                  checksum_status="valid", archive_status="valid", verified_ago=60):
    return {
        "available": True,
        "latest_verifications": {name: {
            "filename": name, "version_token": token,
            "checksum_status": checksum_status, "archive_status": archive_status,
            "verified_ok": verified_ok, "failure_code": failure_code,
            "verified_at": stamp(verified_ago),
        }},
        "latest_restore_tests": {},
        "verifications": [],
        "restore_tests": [],
        "restore_schedule": None,
    }


class TestAdminV2Backups(unittest.IsolatedAsyncioTestCase):
    async def test_manual_backup_requires_write_access_and_queues_database_only_action(self):
        with tempfile.TemporaryDirectory() as directory:
            denied = JSONResponse({"error": "Read only"}, status_code=403)
            admin = make_admin(directory, denied=denied)
            create = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                          if route.path == "/api/v2/backups/create")
            with patch("common.job_queue.enqueue_job") as enqueue:
                response = await create(request("/admin/api/v2/backups/create", method="POST"))
            self.assertEqual(response.status_code, 403)
            enqueue.assert_not_called()
            self.assertEqual(admin.wakes, [])

            admin._write_denied = lambda _request: None
            with patch("common.job_queue.enqueue_job", return_value="backup-job-1") as enqueue:
                response = await create(request("/admin/api/v2/backups/create", method="POST"))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(json.loads(response.body), {
                "ok": True, "job_id": "backup-job-1", "state": "queued",
            })
            enqueue.assert_called_once_with(admin.HUB_DB_URL, "backup_create", {})
            self.assertEqual(admin.wakes, ["jobs"])

    async def test_manual_backup_queue_failure_is_safe_and_does_not_wake_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            admin = make_admin(directory)
            create = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                          if route.path == "/api/v2/backups/create")
            with patch("common.job_queue.enqueue_job", side_effect=RuntimeError(
                    "database unavailable: postgresql://user:secret@db/catalog")) as enqueue:
                response = await create(request("/admin/api/v2/backups/create", method="POST"))
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("secret", response.body.decode())
            self.assertNotIn("job_id", json.loads(response.body))
            enqueue.assert_called_once_with(admin.HUB_DB_URL, "backup_create", {})
            self.assertEqual(admin.wakes, [])

    async def test_inventory_reports_directory_readability_separately_from_backup_count(self):
        with tempfile.TemporaryDirectory() as directory:
            admin = make_admin(directory)
            inventory = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                             if route.path == "/api/v2/backups")
            empty_history = {"available": False, "latest_verifications": {},
                             "latest_restore_tests": {}, "verifications": [],
                             "restore_tests": [], "restore_schedule": None}
            admin._backup_status = lambda: {
                "available": False, "inventory_available": True, "count": 0,
                "total_bytes": 0, "files": [],
            }
            with patch.object(backup_state, "load_backup_state", return_value=empty_history):
                empty = await inventory(request("/admin/api/v2/backups"))
            admin._backup_status = lambda: {
                "available": False, "inventory_available": False, "count": 0,
                "total_bytes": 0, "files": [],
            }
            with patch.object(backup_state, "load_backup_state", return_value=empty_history):
                unreadable = await inventory(request("/admin/api/v2/backups"))

        self.assertTrue(empty["inventory_available"])
        self.assertFalse(empty["available"])
        self.assertFalse(unreadable["inventory_available"])
        self.assertFalse(unreadable["available"])

    async def test_inventory_separates_recorded_sum_valid_sum_archive_and_restore_states(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive")
            (root / "adulthub-nightly.dump.gz.sha256").write_text("0" * 64 + "  " + backup.name + "\n")
            version = backup_state.archive_version(backup)
            admin = make_admin(root)
            history = valid_history(backup.name, version["version_token"])
            self.assertTrue(backup_state.verification_is_valid(
                history["latest_verifications"][backup.name], version["version_token"],
                now=int(time.time()),
                max_age_seconds=backup_state.max_verification_age_seconds()),
                "the fixture verification must be inside the allowed age")
            history["latest_restore_tests"] = {backup.name: {
                "id": 1, "job_id": "job-1", "filename": backup.name,
                "version_token": version["version_token"], "outcome": "passed",
                "cleanup_failed": False, "duration_ms": 123, "catalog_rows": 3,
                "schema_version": 48, "verified_at": stamp(50),
                "finished_at": stamp(50),
            }}
            admin._backup_status = lambda: {
                "available": True, "inventory_available": True, "count": 1, "total_bytes": 7,
                "latest": {"name": backup.name, "size_bytes": 7, "modified_at": time.time(),
                           "backup_type": "postgres_custom_dump", "checksum_status": "recorded"},
                "files": [{"name": backup.name, "size_bytes": 7, "modified_at": time.time(),
                           "backup_type": "postgres_custom_dump", "checksum_status": "recorded"}],
            }
            inventory = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                             if route.path == "/api/v2/backups")
            with patch.object(backup_state, "load_backup_state", return_value=history), \
                 patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True):
                result = await inventory(request("/admin/api/v2/backups"))
            item = result["items"][0]
            self.assertTrue(item["checksum_recorded"])
            self.assertTrue(item["checksum_valid"])
            self.assertTrue(item["archive_listable"])
            self.assertTrue(item["restore_passed"])
            self.assertEqual(item["state"], "restore_passed")
            self.assertEqual(item["last_restore_test"]["duration_ms"], 123)
            history["latest_restore_tests"] = {}
            history["latest_verifications"] = {}
            with patch.object(backup_state, "load_backup_state", return_value=history), \
                 patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True):
                unverified = await inventory(request("/admin/api/v2/backups"))
            self.assertEqual(unverified["items"][0]["state"], "checksum_recorded")
            self.assertFalse(unverified["items"][0]["checksum_valid"])

    async def test_verification_endpoint_rejects_path_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            backup = root / "adult_hub-good.db"
            backup.write_bytes(b"legacy sqlite snapshot")
            (root / "adult_hub-link.db").symlink_to(Path(outside) / "adult_hub-good.db")
            admin = make_admin(root)
            verify = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                          if route.path == "/api/v2/backups/verify")
            with patch.object(admin_v2_backups, "_record_verification", return_value=True):
                valid = await verify(request("/admin/api/v2/backups/verify"), "adult_hub-good.db")
                traversal = await verify(request("/admin/api/v2/backups/verify"), "../adult_hub-good.db")
                symlink = await verify(request("/admin/api/v2/backups/verify"), "adult_hub-link.db")

        self.assertEqual(valid["archive_status"], "unsupported_format")
        self.assertEqual(valid["checksum_status"], "not_recorded")
        self.assertEqual(traversal.status_code, 404)
        self.assertEqual(symlink.status_code, 404)

    async def test_verification_endpoint_persists_result_for_exact_file_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "adult_hub-fresh.db"
            backup.write_bytes(b"legacy sqlite snapshot")
            digest = hashlib.sha256(backup.read_bytes()).hexdigest()
            Path(f"{backup}.sha256").write_text(f"{digest}  {backup.name}\n", encoding="ascii")
            admin = make_admin(root)
            verify = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                          if route.path == "/api/v2/backups/verify")
            version = backup_state.archive_version(backup)
            with patch.object(admin_v2_backups, "_record_verification", return_value=True) as record:
                response = await verify(request("/admin/api/v2/backups/verify"), backup.name)
            self.assertTrue(response["ok"])
            self.assertEqual(response["version_token"], version["version_token"])
            self.assertTrue(response["history_recorded"])
            record.assert_called_once()
            args = record.call_args.args
            self.assertEqual(args[1], backup)
            self.assertEqual(args[2]["version_token"], version["version_token"])

    async def test_restore_test_requires_a_dedicated_target_and_queues_only_safe_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"verified elsewhere")
            admin = make_admin(directory)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            payload = {"filename": backup.name}

            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=False), \
                 patch("common.job_queue.enqueue_job") as enqueue:
                unavailable = await restore(request("/admin/api/v2/backups/restore-test", payload, method="POST"))
            self.assertEqual(unavailable.status_code, 503)
            enqueue.assert_not_called()
            self.assertNotIn("restore.invalid", unavailable.body.decode())

            token = backup_state.archive_version(backup)["version_token"]
            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                 patch.object(backup_state, "load_backup_state", return_value=valid_history(backup.name, token)), \
                 patch.object(admin_v2_backups, "_verify", return_value={
                     "checksum_status": "valid", "archive_status": "valid", "verified_ok": True,
                     "version_token": token, "failure_code": None, "checksum": "a" * 64,
                 }), \
                 patch.object(admin_v2_backups, "_record_verification", return_value=True), \
                 patch("common.job_queue.enqueue_job", return_value="restore-job-1") as enqueue:
                queued = await restore(request("/admin/api/v2/backups/restore-test", payload, method="POST"))
            self.assertEqual(queued.status_code, 202)
            enqueue.assert_called_once_with(
                admin.HUB_DB_URL, "backup_restore_test",
                {"filename": backup.name, "version_token": token})
            self.assertEqual(admin.wakes, ["jobs"])

    async def test_restore_test_requires_current_valid_verification_for_that_version(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive bytes")
            admin = make_admin(directory)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            token = backup_state.archive_version(backup)["version_token"]
            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                 patch.object(backup_state, "load_backup_state", return_value={
                     "available": True, "latest_verifications": {}, "latest_restore_tests": {},
                     "verifications": [], "restore_tests": [], "restore_schedule": None,
                 }), patch("common.job_queue.enqueue_job") as enqueue:
                missing = await restore(request("/admin/api/v2/backups/restore-test",
                                                {"filename": backup.name}, method="POST"))
            self.assertEqual(missing.status_code, 409)
            self.assertEqual(json.loads(missing.body)["code"], "verification_required")
            enqueue.assert_not_called()

            history = valid_history(backup.name, token, verified_ok=False,
                                    failure_code="checksum_mismatch", checksum_status="mismatch")
            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                 patch.object(backup_state, "load_backup_state", return_value=history), \
                 patch("common.job_queue.enqueue_job") as enqueue:
                mismatch = await restore(request("/admin/api/v2/backups/restore-test",
                                                 {"filename": backup.name}, method="POST"))
            self.assertEqual(mismatch.status_code, 409)
            self.assertEqual(json.loads(mismatch.body)["code"], "checksum_mismatch")
            enqueue.assert_not_called()

    async def test_restore_test_rechecks_file_and_blocks_if_changed_before_queueing(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive bytes")
            admin = make_admin(directory)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            token = backup_state.archive_version(backup)["version_token"]
            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                 patch.object(backup_state, "load_backup_state", return_value=valid_history(backup.name, token)), \
                 patch.object(admin_v2_backups, "_verify", return_value={
                     "checksum_status": "valid", "archive_status": "valid", "verified_ok": False,
                     "version_token": token, "failure_code": "file_changed", "checksum": "a" * 64,
                 }), patch.object(admin_v2_backups, "_record_verification", return_value=True), \
                 patch("common.job_queue.enqueue_job") as enqueue:
                response = await restore(request("/admin/api/v2/backups/restore-test",
                                                 {"filename": backup.name}, method="POST"))
            self.assertEqual(response.status_code, 409)
            self.assertEqual(json.loads(response.body)["code"], "file_changed")
            enqueue.assert_not_called()

    async def test_restore_test_rejects_unsafe_target_and_denied_write_before_queueing(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive bytes")
            admin = make_admin(directory)
            admin.BACKUP_RESTORE_DATABASE_URL = (
                "postgresql://restore:secret@db:5433/maintenance?service=prod")
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            with patch("common.job_queue.enqueue_job") as enqueue:
                unsafe = await restore(request("/admin/api/v2/backups/restore-test",
                                               {"filename": backup.name}, method="POST"))
            self.assertEqual(unsafe.status_code, 503)
            self.assertEqual(json.loads(unsafe.body)["code"], "target_unsafe")
            enqueue.assert_not_called()

            denied = JSONResponse({"error": "Read only"}, status_code=403)
            admin._write_denied = lambda _request: denied
            with patch("common.job_queue.enqueue_job") as enqueue:
                blocked = await restore(request("/admin/api/v2/backups/restore-test",
                                                {"filename": backup.name}, method="POST"))
            self.assertEqual(blocked.status_code, 403)
            enqueue.assert_not_called()

    async def test_restore_test_queue_failure_is_not_reported_as_accepted_or_woken(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"verified elsewhere")
            admin = make_admin(directory)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            token = backup_state.archive_version(backup)["version_token"]
            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                 patch.object(backup_state, "load_backup_state", return_value=valid_history(backup.name, token)), \
                 patch.object(admin_v2_backups, "_verify", return_value={
                     "checksum_status": "valid", "archive_status": "valid", "verified_ok": True,
                     "version_token": token, "failure_code": None, "checksum": "a" * 64,
                 }), patch.object(admin_v2_backups, "_record_verification", return_value=True), \
                 patch("common.job_queue.enqueue_job", side_effect=RuntimeError(
                     "database unavailable: postgresql://restore:secret@db/maintenance")) as enqueue:
                response = await restore(request(
                    "/admin/api/v2/backups/restore-test",
                    {"filename": backup.name}, method="POST",
                ))

            self.assertEqual(response.status_code, 503)
            self.assertNotIn("job_id", json.loads(response.body))
            self.assertNotIn("secret", response.body.decode())
            enqueue.assert_called_once_with(
                admin.HUB_DB_URL, "backup_restore_test",
                {"filename": backup.name, "version_token": token})
            self.assertEqual(admin.wakes, [])

    async def test_restore_test_denies_write_before_parsing_and_rejects_non_postgres_backup(self):
        denied = JSONResponse({"error": "Read only"}, status_code=403)
        with tempfile.TemporaryDirectory() as directory:
            old_snapshot = Path(directory) / "adult_hub-legacy.db"
            old_snapshot.write_bytes(b"legacy")
            admin = make_admin(directory, denied=denied)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            with patch("common.job_queue.enqueue_job") as enqueue:
                response = await restore(request("/admin/api/v2/backups/restore-test", method="POST"))
            self.assertEqual(response.status_code, 403)
            enqueue.assert_not_called()

            admin._write_denied = lambda _request: None
            with patch("resolver.admin_v2_backups.db.restore_test_target_available") as target:
                legacy = await restore(request("/admin/api/v2/backups/restore-test",
                                               {"filename": old_snapshot.name}, method="POST"))
            self.assertEqual(legacy.status_code, 404)
            target.assert_not_called()

    async def test_restore_test_names_an_expired_verification_instead_of_a_broken_backup(self):
        """An old record is not a bad copy: the operator only has to verify again."""
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive bytes")
            admin = make_admin(directory)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            token = backup_state.archive_version(backup)["version_token"]
            age = backup_state.max_verification_age_seconds() + 3600
            expired = valid_history(backup.name, token, verified_ago=age)
            with patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                 patch.object(backup_state, "load_backup_state", return_value=expired), \
                 patch.object(admin_v2_backups, "_verify") as verify, \
                 patch("common.job_queue.enqueue_job") as enqueue:
                response = await restore(request("/admin/api/v2/backups/restore-test",
                                                 {"filename": backup.name}, method="POST"))

            body = json.loads(response.body)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(body["code"], "verification_expired")
            self.assertEqual(body["verification"], "expired")
            self.assertIn("older than the allowed age", body["error"])
            enqueue.assert_not_called()
            verify.assert_not_called()

    async def test_restore_test_separates_missing_failed_and_unusable_records(self):
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory) / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive bytes")
            admin = make_admin(directory)
            restore = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                           if route.path == "/api/v2/backups/restore-test")
            token = backup_state.archive_version(backup)["version_token"]
            cases = [
                (valid_history(backup.name, "v9:other-version"), "verification_required", "missing"),
                (valid_history(backup.name, token, verified_ok=False,
                               checksum_status="mismatch", failure_code="checksum_mismatch"),
                 "checksum_mismatch", "failed"),
                (valid_history(backup.name, token, archive_status="invalid",
                               failure_code="archive_invalid"), "archive_invalid", "failed"),
                (valid_history(backup.name, token, verified_ago=999999), "verification_expired", "expired"),
            ]
            for history, expected_code, expected_state in cases:
                with self.subTest(code=expected_code, state=expected_state), \
                        patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True), \
                        patch.object(backup_state, "load_backup_state", return_value=history), \
                        patch("common.job_queue.enqueue_job") as enqueue:
                    response = await restore(request("/admin/api/v2/backups/restore-test",
                                                     {"filename": backup.name}, method="POST"))
                body = json.loads(response.body)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(body["code"], expected_code)
                self.assertEqual(body["verification"], expected_state)
                enqueue.assert_not_called()

    async def test_inventory_marks_an_aged_verification_expired_not_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "adulthub-nightly.dump.gz"
            backup.write_bytes(b"archive")
            (root / "adulthub-nightly.dump.gz.sha256").write_text("0" * 64 + "  " + backup.name + "\n")
            version = backup_state.archive_version(backup)
            admin = make_admin(root)
            admin._backup_status = lambda: {
                "available": True, "inventory_available": True, "count": 1, "total_bytes": 7,
                "latest": {"name": backup.name, "size_bytes": 7, "modified_at": time.time(),
                           "backup_type": "postgres_custom_dump", "checksum_status": "recorded"},
                "files": [{"name": backup.name, "size_bytes": 7, "modified_at": time.time(),
                           "backup_type": "postgres_custom_dump", "checksum_status": "recorded"}],
            }
            aged = valid_history(backup.name, version["version_token"], verified_ago=999999)
            inventory = next(route.endpoint for route in admin_v2_backups.build_router(admin).routes
                             if route.path == "/api/v2/backups")
            with patch.object(backup_state, "load_backup_state", return_value=aged), \
                 patch("resolver.admin_v2_backups.db.restore_test_target_available", return_value=True):
                result = await inventory(request("/admin/api/v2/backups"))
            item = result["items"][0]
            self.assertEqual(item["state"], "verification_expired")
            self.assertTrue(item["checksum_valid"], "the recorded sum is still valid; only time passed")
            self.assertFalse(item["verification_valid"])
            self.assertFalse(item["restore_passed"])


class TestVerificationClassification(unittest.TestCase):
    def test_states_are_distinct_and_never_promote_a_stale_record(self):
        token = "v1:abc"
        now = 1_800_000_000
        base = {"version_token": token, "verified_ok": True, "checksum_status": "valid",
                "archive_status": "valid",
                "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60))}
        cases = [
            (None, "missing"),
            ({**base, "version_token": "v1:other"}, "missing"),
            ({**base, "verified_ok": False}, "failed"),
            ({**base, "checksum_status": "mismatch"}, "failed"),
            ({**base, "archive_status": "invalid"}, "failed"),
            ({**base, "verified_at": None}, "unusable"),
            ({**base, "verified_at": "not-a-date"}, "unusable"),
            ({**base, "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))},
             "expired"),
            (base, "valid"),
        ]
        for record, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(
                    backup_state.verification_state(record, token, now=now, max_age_seconds=3600),
                    expected)
                self.assertEqual(
                    backup_state.verification_is_valid(record, token, now=now, max_age_seconds=3600),
                    expected == "valid")


if __name__ == "__main__":
    unittest.main()
