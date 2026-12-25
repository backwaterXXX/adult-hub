"""Tests for Adult Hub Stage 5 safe maintenance and update workflow (scripts/update.sh / make update).

Verifies:
1. Refusal on missing .env (requires setup first).
2. Refusal on production .env (protects production deployment; directs to make deploy).
3. Refusal when active production compose project is running.
4. Prerequisite checks (Docker CLI, Compose v2, daemon availability).
5. Respect for VERSION and export of APP_VERSION.
6. Graceful shutdown of sync service with 240s stop grace period before replacement.
7. Database schema migration execution via migration service container.
8. Migration failure aborts update without replacing or disrupting running application services.
9. Telegram authorization inspection (withholding sync/backup when unauthorized).
10. Preservation of .env, config.yaml, media, backups, data, and named volumes (no alteration, no orphans, no anon-volume renewal).
11. No git pull execution.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
from common.deploy_upgrade import LATEST_SCHEMA as HEAD
UPDATE_SCRIPT = ROOT / "scripts" / "update.sh"
SETUP_SCRIPT = ROOT / "scripts" / "setup.sh"
# The release the repository is on: setup.sh copies this file, so the update
# output names it and a version bump must not stale the assertion below.
RELEASE_VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def make_mock_docker(
    directory: Path,
    *,
    filename="mock_docker.sh",
    daemon_ok=True,
    compose_v2_ok=True,
    volume_exists=False,
    active_prod_project=False,
    sync_running=False,
    resolver_running=False,
    migration_ok=True,
    build_ok=True,
    auth_check_ok=True,
    resolver_healthy=True,
    schema_status="current",
    sync_state=None,
    sync_health="healthy",
    sync_after_state=None,
    sync_after_health=None,
    resolver_state=None,
    resolver_health=None,
    resolver_after_state=None,
    resolver_after_health=None,
    ps_error_services=(),
    status_rc=0,
    status_stdout=None,
    status_sequence=None,
    db_schema_version="53",
    database_health="healthy",
    up_fail_service=None,
    stop_fail_service=None,
    migration_exit_code=1,
):
    """Create a mock docker executable for the standalone update workflow.

    Container state and health live in small files so the script's own
    stop/up commands change what the next `ps`/`inspect` answers: a stopped
    service really looks stopped, a crashed one really looks crashed.
    """
    mock_bin = directory / filename
    prod_resp = "echo 'prod_container_id'" if active_prod_project else "exit 0"
    vol_resp = "exit 0" if volume_exists else "exit 1"
    version_resp = "echo 'Docker Compose version v2.29.2'" if compose_v2_ok else "exit 1"
    build_resp = "exit 0" if build_ok else "echo 'Build failed' >&2; exit 1"
    migration_resp = ("exit 0" if migration_ok
                      else f"echo 'Migration failed' >&2; exit {migration_exit_code}")
    auth_resp = "exit 0" if auth_check_ok else "exit 1"
    daemon_resp = "exit 0" if daemon_ok else "echo 'Cannot connect to daemon' >&2; exit 1"
    status_payloads = {
        "current": f"Current Version: {HEAD}\nStatus:          UP TO DATE",
        "behind": "Current Version: 54\nStatus:          2 PENDING",
        "fresh": f"Current Version: 0\nStatus:          {HEAD} PENDING",
        "newer": (f"Current Version: {HEAD + 1}\n"
                  "Status:          NEWER SCHEMA - this release cannot upgrade it\n"
                  f"Unknown history: {HEAD + 1} (this release's chain ends at {HEAD})"),
        "unknown_history": ("Current Version: 54\n"
                            "Status:          UP TO DATE\n"
                            f"Unknown history: 99 (this release's chain ends at {HEAD})"),
        "missing_status": "Current Version: 54\n",
        "inconsistent": f"Current Version: {HEAD}\nStatus:          3 PENDING",
        "unreadable": "Traceback: could not connect to server",
    }
    schema_status_resp = status_stdout if status_stdout is not None else status_payloads[schema_status]
    if status_sequence is None:
        status_entries = [(status_rc, schema_status_resp)]
    else:
        status_entries = [
            entry if isinstance(entry, tuple) else (0, str(entry))
            for entry in status_sequence
        ]
    for index, (entry_rc, entry_text) in enumerate(status_entries, start=1):
        (directory / f".status_{index}.out").write_text(entry_text)
        (directory / f".status_{index}.rc").write_text(str(entry_rc))
    (directory / ".status_counter").write_text("0")
    status_count = len(status_entries)

    sync_initial = sync_state or ("running" if sync_running else "exited")
    resolver_initial = resolver_state or ("running" if resolver_running else "exited")
    resolver_health_final = resolver_health or ("healthy" if resolver_healthy else "starting")

    for name, state in (("sync", sync_initial), ("resolver", resolver_initial),
                        ("database", "running")):
        (directory / f".state_{name}").write_text(state)
    (directory / ".health_database").write_text(database_health)
    (directory / ".health_sync").write_text(sync_health)
    (directory / ".health_resolver").write_text(resolver_health_final)
    (directory / ".ps_error_services").write_text(" ".join(ps_error_services))
    (directory / ".db_schema_version").write_text(str(db_schema_version))
    # A service can look fine when the update starts it and be dead a moment
    # later; only `up` applies these, so the state before the update is separate.
    for name, state, health in (
        ("sync", sync_after_state, sync_after_health),
        ("resolver", resolver_after_state, resolver_after_health),
    ):
        (directory / f".after_state_{name}").write_text(state or "")
        (directory / f".after_health_{name}").write_text(health or "")

    content = f"""#!/usr/bin/env bash
cmd="$1"
shift || true

# Log command calls for assertions
echo "docker $cmd $@" >> "{directory / 'docker_calls.log'}"

state_of() {{ cat "{directory}/.state_$1" 2>/dev/null || echo missing; }}
health_of() {{ cat "{directory}/.health_$1" 2>/dev/null || echo none; }}
set_state() {{ echo "$2" > "{directory}/.state_$1"; }}
service_of() {{
    local out=""
    for candidate in sync resolver resolver-standby database migration; do
        if [[ " $* " == *"$candidate"* ]]; then out="$candidate"; fi
    done
    printf '%s' "$out"
}}
apply_after_start() {{
    local svc="$1" f="{directory}/.after_state_$1" hf="{directory}/.after_health_$1"
    if [ -s "$f" ]; then
        set_state "$svc" "$(cat "$f")"
        if [ -s "$hf" ]; then echo "$(cat "$hf")" > "{directory}/.health_$svc"; fi
    fi
}}

case "$cmd" in
    ps)
        if [ "$1" = "--filter" ] && [[ "$2" == *"project=adult-hub"* ]]; then
            {prod_resp}
            exit 0
        fi
        exit 0
        ;;
    volume)
        sub="$1"
        shift || true
        if [ "$sub" = "inspect" ] && [ "$1" = "adult-hub-standalone_postgres_data" ]; then
            {vol_resp}
        fi
        exit 0
        ;;
    inspect)
        # The template asks for state and health; answer in the same shape.
        container="${{@: -1}}"
        name="${{container#cid_}}"
        if [ -z "$name" ] || [ ! -f "{directory}/.state_$name" ]; then
            echo "Error: No such object: $container" >&2
            exit 1
        fi
        echo "$(state_of "$name")|$(health_of "$name")"
        exit 0
        ;;
    compose)
        all_args="$*"
        if [[ "$all_args" =~ (^|[[:space:]])version[[:space:]]*$ ]]; then
            {version_resp}
            exit 0
        fi
        if [[ "$all_args" == *"config --quiet"* ]]; then
            if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
                docker compose "$@"
                exit $?
            fi
            exit 0
        fi
        if [[ "$all_args" =~ (^|[[:space:]])ps([[:space:]]|$) ]]; then
            svc="$(service_of "$all_args")"
            for broken in $(cat "{directory}/.ps_error_services"); do
                if [ "$broken" = "$svc" ]; then
                    echo "Cannot connect to the Docker daemon" >&2
                    exit 1
                fi
            done
            if [ -z "$svc" ]; then
                echo '{{"Health": "healthy", "State": "running"}}'
                exit 0
            fi
            current="$(state_of "$svc")"
            if [ "$current" = "missing" ]; then exit 0; fi
            if [[ "$all_args" =~ "--format" ]]; then
                printf '{{"Health": "%s", "State": "%s"}}\\n' "$(health_of "$svc")" "$current"
                exit 0
            fi
            if [[ "$all_args" =~ "--status" ]] && [ "$current" != "running" ]; then
                exit 0
            fi
            echo "cid_$svc"
            exit 0
        fi
        if [[ "$all_args" =~ (^|[[:space:]])stop([[:space:]]|$) ]]; then
            svc="$(service_of "$all_args")"
            if [ "{stop_fail_service or ''}" = "$svc" ]; then
                echo "Failed to stop $svc" >&2
                exit 1
            fi
            if [ -n "$svc" ]; then set_state "$svc" exited; fi
            exit 0
        fi
        if [[ "$all_args" =~ (^|[[:space:]])build([[:space:]]|$) ]]; then
            {build_resp}
        fi
        if [[ "$all_args" =~ (^|[[:space:]])up([[:space:]]|$) ]]; then
            svc="$(service_of "$all_args")"
            if [ "$svc" = "migration" ]; then
                {migration_resp}
            fi
            if [ "$svc" = "database" ]; then
                set_state database running
                exit 0
            fi
            wants_resolver=0
            wants_sync=0
            if [[ "$all_args" =~ (^|[[:space:]])resolver([[:space:]]|$) ]]; then wants_resolver=1; fi
            if [[ "$all_args" =~ (^|[[:space:]])sync([[:space:]]|$) ]]; then wants_sync=1; fi
            if [ "{up_fail_service or ''}" = "resolver" ] && [ "$wants_resolver" = "1" ]; then
                set_state resolver exited
                set_state sync exited
                echo "Failed to start resolver" >&2
                exit 1
            fi
            if [ "{up_fail_service or ''}" = "sync" ] && [ "$wants_sync" = "1" ]; then
                if [ "$wants_resolver" = "1" ]; then
                    set_state resolver running
                    apply_after_start resolver
                fi
                set_state sync exited
                echo "Failed to start sync" >&2
                exit 1
            fi
            if [ "$wants_resolver" = "1" ]; then
                set_state resolver running
                apply_after_start resolver
            fi
            if [ "$wants_sync" = "1" ]; then
                set_state sync running
                apply_after_start sync
            fi
            exit 0
        fi
        if [[ "$all_args" =~ (^|[[:space:]])run([[:space:]]|$) ]]; then
            if [[ "$all_args" =~ "migrate_db.py status" ]]; then
                status_idx="$(cat "{directory}/.status_counter")"
                status_idx=$((status_idx + 1))
                echo "$status_idx" > "{directory}/.status_counter"
                if [ "$status_idx" -gt {status_count} ]; then status_idx={status_count}; fi
                cat "{directory}/.status_${{status_idx}}.out"
                exit "$(cat "{directory}/.status_${{status_idx}}.rc")"
            fi
            if [[ "$all_args" =~ "migration" ]]; then
                {migration_resp}
            fi
            if [[ "$all_args" =~ "telegram_auth check" ]]; then
                {auth_resp}
            fi
            exit 0
        fi
        if [[ "$all_args" =~ (^|[[:space:]])exec([[:space:]]|$) ]]; then
            if [[ "$all_args" =~ "schema_migrations" ]]; then
                cat "{directory}/.db_schema_version"
            fi
            exit 0
        fi
        exit 0
        ;;
    info)
        {daemon_resp}
        ;;
    *)
        exit 0
        ;;
esac
"""
    mock_bin.write_text(content)
    mock_bin.chmod(0o755)
    return str(mock_bin)


class TestMaintenanceUpdateWorkflow(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="adulthub_update_")
        self.isolated_root = Path(self.temp_dir.name)
        shutil.copy(ROOT / "VERSION", self.isolated_root / "VERSION")
        shutil.copy(ROOT / "compose.standalone.yml", self.isolated_root / "compose.standalone.yml")
        shutil.copytree(ROOT / "common", self.isolated_root / "common")

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_update(self, args=None, *, env=None):
        cmd = [str(UPDATE_SCRIPT)] + (args or [])
        run_env = os.environ.copy()
        # The invoking shell (or CI) may export the very variables these cases are
        # about, which would silently change what each test proves. Every test that
        # cares sets them explicitly through `env`, so start from a clean slate.
        for inherited in ("APP_VERSION", "CONFIRM_SCHEMA_UPGRADE", "UPDATE_MIN_FREE_DISK_MB",
                          "UPDATE_READY_TIMEOUT_SECONDS"):
            run_env.pop(inherited, None)
        if env:
            run_env.update(env)
        return subprocess.run(
            cmd,
            cwd=str(self.isolated_root),
            env=run_env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def init_standalone_env(self, mock_docker):
        """Helper to initialize an isolated standalone environment via setup.sh."""
        res = subprocess.run(
            [
                str(SETUP_SCRIPT),
                "--non-interactive",
                "--skip-docker-start",
                "--docker-bin", mock_docker,
                "--root-dir", str(self.isolated_root),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, f"setup.sh failed during init:\n{res.stderr}")

    def test_update_refuses_when_env_missing(self):
        """Update aborts if .env is missing and directs user to run setup."""
        mock_docker = make_mock_docker(self.isolated_root)
        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("No .env file found", res.stderr)
        self.assertIn("make setup", res.stderr)

    def test_update_refuses_when_production_env_detected(self):
        """Update refuses execution if .env exists without standalone marker (protects production)."""
        prod_env = self.isolated_root / ".env"
        prod_env.write_text("DATABASE_URL=postgresql://prod:secret@db:5432/adult\n")

        mock_docker = make_mock_docker(self.isolated_root)
        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Production deployment detected! 'make update' is standalone-only.", res.stderr)
        self.assertIn("make deploy", res.stderr)
        # Production .env must remain untouched
        self.assertEqual(prod_env.read_text(), "DATABASE_URL=postgresql://prod:secret@db:5432/adult\n")

    def test_update_refuses_when_active_production_compose_running(self):
        """Update refuses execution if production compose project 'adult-hub' is active."""
        init_docker = make_mock_docker(self.isolated_root, filename="init_docker.sh")
        self.init_standalone_env(init_docker)

        prod_docker = make_mock_docker(self.isolated_root, filename="prod_docker.sh", active_prod_project=True)
        res = self.run_update(["--docker-bin", prod_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Active production Compose project 'adult-hub'", res.stderr)

    def test_update_missing_docker_cli(self):
        """Update fails with clear error when docker CLI is not found."""
        mock_docker = make_mock_docker(self.isolated_root)
        self.init_standalone_env(mock_docker)

        res = self.run_update(["--docker-bin", "/nonexistent/docker", "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Docker CLI '/nonexistent/docker' is not installed", res.stderr)

    def test_update_missing_compose_v2(self):
        """Update fails with clear error when Docker Compose v2 is missing."""
        init_docker = make_mock_docker(self.isolated_root, filename="init_docker.sh")
        self.init_standalone_env(init_docker)

        no_compose_docker = make_mock_docker(self.isolated_root, filename="no_compose_docker.sh", compose_v2_ok=False)
        res = self.run_update(["--docker-bin", no_compose_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Docker Compose v2 is required", res.stderr)

    def test_update_daemon_unavailable(self):
        """Update fails cleanly when Docker daemon is not accessible."""
        init_docker = make_mock_docker(self.isolated_root, filename="init_docker.sh", daemon_ok=True)
        self.init_standalone_env(init_docker)

        no_daemon_docker = make_mock_docker(self.isolated_root, filename="no_daemon_docker.sh", daemon_ok=False)
        res = self.run_update(["--docker-bin", no_daemon_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Cannot connect to the Docker daemon", res.stderr)

    def test_update_respects_version_file_and_rebuilds_services(self):
        """Update reads APP_VERSION from VERSION and builds resolver and sync."""
        (self.isolated_root / "VERSION").write_text("0.5.0\n")
        mock_docker = make_mock_docker(self.isolated_root)
        self.init_standalone_env(mock_docker)

        # Clear calls log before update
        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Updating Adult Hub Standalone to version 0.5.0", res.stdout)
        self.assertIn("Version:            0.5.0", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("build resolver sync", calls)

    def test_update_graceful_sync_shutdown_when_sync_running(self):
        """When sync worker is running, update stops it with -t 240 allowing current channel to drain."""
        mock_docker = make_mock_docker(self.isolated_root, sync_running=True)
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Gracefully stopping sync worker (waiting up to 4m for current channel to finish)...", res.stdout)
        self.assertIn("Sync worker stopped cleanly", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("stop -t 240 sync", calls)

    def test_update_runs_database_migrations_and_readiness(self):
        """Update runs schema migration and verifies resolver readiness."""
        mock_docker = make_mock_docker(
            self.isolated_root, auth_check_ok=True, resolver_healthy=True,
            schema_status="behind",
            status_sequence=[(0, "Current Version: 54\nStatus:          2 PENDING"),
                             (0, f"Current Version: {HEAD}\nStatus:          UP TO DATE")])
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"CONFIRM_SCHEMA_UPGRADE": "1"},
        )
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Running database schema migrations...", res.stdout)
        self.assertIn("Database migration completed successfully", res.stdout)
        self.assertIn("Verifying service readiness...", res.stdout)
        self.assertIn("resolver is healthy", res.stdout)
        self.assertIn("sync is healthy", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("run --rm --no-deps migration", calls)
        self.assertIn("up -d --no-build resolver sync", calls)

    def test_update_migration_failure_aborts_without_replacing_services(self):
        """If database migration fails, update aborts and does NOT replace running services."""
        mock_docker = make_mock_docker(
            self.isolated_root, migration_ok=False, schema_status="behind",
            status_sequence=[(0, "Current Version: 54\nStatus:          2 PENDING")])
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"CONFIRM_SCHEMA_UPGRADE": "1"},
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("Database schema migration failed during update", res.stderr)
        self.assertIn("Application services have NOT been replaced", res.stderr)
        self.assertIn("independent status read", res.stderr)
        self.assertIn("schema 54", res.stderr)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("run --rm --no-deps migration", calls)
        # Resolver, sync must NOT have been started after migration failed
        self.assertNotIn("up -d --no-build resolver sync", calls)
        self.assertNotIn("up -d --no-build sync", calls)
        self.assertNotIn("up -d --no-build resolver", calls)
        self.assertEqual((self.isolated_root / ".state_resolver").read_text().strip(), "exited")
        self.assertEqual((self.isolated_root / ".state_sync").read_text().strip(), "exited")

    def test_update_reports_failure_when_resolver_stays_unhealthy(self):
        mock_docker = make_mock_docker(self.isolated_root, resolver_healthy=False)
        self.init_standalone_env(mock_docker)
        sleep = self.isolated_root / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)
        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"PATH": f"{self.isolated_root}:{os.environ['PATH']}",
                 "UPDATE_READY_TIMEOUT_SECONDS": "3"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("resolver did not become healthy within", res.stderr)
        self.assertNotIn("Update Succeeded", res.stdout)

    def test_update_build_failure_restores_sync_if_was_running(self):
        """When build fails before migrations, restore sync only if it was running before update."""
        mock_docker = make_mock_docker(self.isolated_root, build_ok=False, sync_running=True)
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Container image build failed", res.stderr)
        self.assertIn("Restoring sync worker since build failed before migrations", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("stop -t 240 sync", calls)
        self.assertIn("up -d --no-build sync", calls)

    def test_update_build_failure_does_not_restore_sync_if_was_not_running(self):
        """When build fails and sync was not running before update, sync is not started."""
        mock_docker = make_mock_docker(self.isolated_root, build_ok=False, sync_running=False)
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        self.assertIn("Container image build failed", res.stderr)
        self.assertNotIn("Restoring sync worker", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("up -d --no-build sync", calls)

    def test_update_stops_running_resolver_before_the_schema_is_read(self):
        """An old resolver has no schema gate, so it stops before the schema is read or changed."""
        mock_docker = make_mock_docker(
            self.isolated_root, resolver_running=True, schema_status="behind",
            status_sequence=[(0, "Current Version: 54\nStatus:          2 PENDING"),
                             (0, f"Current Version: {HEAD}\nStatus:          UP TO DATE")])
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"CONFIRM_SCHEMA_UPGRADE": "1"},
        )
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Gracefully stopping the resolver before the schema changes...", res.stdout)
        self.assertIn("No old writer is running.", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        stop_idx = calls.find("stop -t 30 resolver")
        status_idx = calls.find("migrate_db.py status")
        migrate_idx = calls.find("run --rm --no-deps migration")
        start_idx = calls.find("up -d --no-build resolver sync")
        auth_idx = calls.find("telegram_auth check")
        for name, index in (("stop", stop_idx), ("schema read", status_idx),
                            ("migration", migrate_idx), ("services", start_idx),
                            ("telegram auth", auth_idx)):
            self.assertNotEqual(index, -1, f"{name} must happen")
        self.assertLess(stop_idx, status_idx, "the resolver must stop before anything reads the schema")
        self.assertLess(status_idx, migrate_idx, "the schema is read before it is changed")
        self.assertLess(migrate_idx, start_idx, "services start only after the migration")
        self.assertLess(stop_idx, auth_idx, "the resolver must be down before the session check")

    def test_update_refuses_a_newer_schema_and_starts_nothing(self):
        """A database written by a later release is refused with instructions, not migrated."""
        mock_docker = make_mock_docker(self.isolated_root, schema_status="newer")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 2, f"expected a refusal, got:\n{res.stdout}\n{res.stderr}")
        self.assertIn("written by a newer release", res.stderr)
        self.assertNotIn("Running database schema migrations", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("run --rm --no-deps migration", calls)
        self.assertNotIn("up -d --no-build resolver sync", calls)
        self.assertNotIn("up -d --no-build resolver", calls)

    def test_update_refuses_an_unreadable_schema(self):
        """No readable status means no migration: the update stops instead of guessing."""
        mock_docker = make_mock_docker(self.isolated_root, schema_status="unreadable")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 2)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("run --rm --no-deps migration", calls)
        self.assertNotIn("up -d --no-build resolver sync", calls)

    def test_update_withholds_sync_when_telegram_not_authorized(self):
        """When Telegram is not authorized, update starts resolver but withholds sync."""
        mock_docker = make_mock_docker(self.isolated_root, auth_check_ok=False)
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Telegram session not authorized. Starting resolver (sync remains withheld)", res.stdout)

        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("up -d --no-build resolver", calls)
        self.assertNotIn("up -d --no-build resolver sync", calls)

    def test_update_refuses_to_report_success_when_sync_died_after_start(self):
        """A resolver that is healthy is not enough: the sync has to be alive too."""
        mock_docker = make_mock_docker(self.isolated_root, sync_after_state="exited")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0, "a dead sync must not be reported as success")
        self.assertNotIn("Update Succeeded", res.stdout)
        self.assertIn("sync", res.stderr.lower())

    def test_update_refuses_to_report_success_when_sync_is_unhealthy(self):
        mock_docker = make_mock_docker(self.isolated_root, sync_health="unhealthy")
        self.init_standalone_env(mock_docker)

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("Update Succeeded", res.stdout)
        self.assertIn("unhealthy", res.stderr.lower())

    def test_update_reports_a_crashing_sync_distinctly(self):
        mock_docker = make_mock_docker(self.isolated_root, sync_after_state="restarting")
        self.init_standalone_env(mock_docker)

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("restart", res.stderr.lower())

    def test_update_reports_a_missing_sync_container_distinctly(self):
        mock_docker = make_mock_docker(self.isolated_root, sync_after_state="missing")
        self.init_standalone_env(mock_docker)

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("missing", res.stderr.lower())

    def test_update_does_not_accept_unhealthy_as_healthy(self):
        """The old check grepped for "healthy", which "unhealthy" also contains."""
        mock_docker = make_mock_docker(self.isolated_root, resolver_health="unhealthy")
        self.init_standalone_env(mock_docker)

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("Update Succeeded", res.stdout)
        self.assertIn("unhealthy", res.stderr.lower())

    def test_update_succeeds_when_both_services_report_healthy(self):
        mock_docker = make_mock_docker(
            self.isolated_root, resolver_health="healthy", sync_health="healthy")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Update Succeeded", res.stdout)
        self.assertIn("Services:           resolver healthy, sync healthy, database running",
                      res.stdout)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("ps -q resolver", calls)
        self.assertIn("ps -q sync", calls)

    def test_update_stops_what_it_started_when_a_service_stays_unhealthy(self):
        mock_docker = make_mock_docker(self.isolated_root, sync_health="unhealthy")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        # The services it started are stopped again instead of being left half-up.
        self.assertIn("stop -t 30 resolver", calls)
        self.assertIn("stop -t 30 sync", calls)

    def test_update_withholds_sync_and_does_not_require_its_health_when_unauthorized(self):
        mock_docker = make_mock_docker(
            self.isolated_root, auth_check_ok=False, sync_state="missing", sync_health="unhealthy")
        self.init_standalone_env(mock_docker)

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("sync withheld", res.stdout)

    def test_update_does_not_migrate_when_container_state_cannot_be_read(self):
        """An unreadable `ps` means the old writers cannot be ruled out."""
        mock_docker = make_mock_docker(self.isolated_root, ps_error_services=("sync",))
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("run --rm --no-deps migration", calls)
        self.assertNotIn("up -d --no-build resolver sync", calls)

    def test_update_does_not_migrate_when_the_status_read_failed_but_printed_a_version(self):
        """Partial stdout from a failed status read is not evidence of schema 51."""
        mock_docker = make_mock_docker(
            self.isolated_root, status_rc=1,
            status_stdout="Current Version: 54\nStatus:          2 PENDING")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 2, f"expected a refusal:\n{res.stdout}\n{res.stderr}")
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("run --rm --no-deps migration", calls)

    def test_update_does_not_restart_the_old_sync_when_the_schema_moved_on(self):
        """After a failed build on a head database, an old sync must not come back."""
        mock_docker = make_mock_docker(
            self.isolated_root, build_ok=False, sync_running=True, db_schema_version=str(HEAD))
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("up -d --no-build sync", calls)
        self.assertIn("not restart", (res.stdout + res.stderr).lower())

    def test_update_restores_the_old_sync_after_a_failed_build_on_the_old_schema(self):
        """Schema 54 is what the previous release ran on, so its sync may come back."""
        mock_docker = make_mock_docker(
            self.isolated_root, build_ok=False, sync_running=True, db_schema_version="54")
        self.init_standalone_env(mock_docker)

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 1)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("up -d --no-build sync", calls)

    def test_update_deploy_paths_stay_separate(self):
        """The standalone script polls explicitly; the production deploy uses compose --wait."""
        standalone = UPDATE_SCRIPT.read_text()
        self.assertNotIn("--wait", standalone,
                         "the standalone script must not depend on compose --wait")
        production = (ROOT / "common" / "deploy_upgrade.py").read_text()
        self.assertIn("--wait", production,
                      "the production deploy owns readiness through compose --wait")

    def test_update_preserves_env_config_media_backups_and_volumes(self):
        """Update must never alter configuration, secrets, media, backups, or named volumes."""
        mock_docker = make_mock_docker(self.isolated_root)
        self.init_standalone_env(mock_docker)

        # Pre-populate custom settings and files
        env_file = self.isolated_root / ".env"
        env_orig = env_file.read_text()

        config_file = self.isolated_root / "standalone" / "config.yaml"
        custom_config = config_file.read_text().replace("channels: []", "channels:\n      - id: '@mychannel'")
        config_file.write_text(custom_config)

        media_file = self.isolated_root / "standalone" / "media" / "important_video.mp4"
        media_file.write_bytes(b"sample media")

        backup_file = self.isolated_root / "standalone" / "data" / "backups" / "backup_20261106.sql.gz"
        backup_file.write_bytes(b"existing_db_backup_bytes")

        (self.isolated_root / "docker_calls.log").write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")

        # Assert no configuration or secrets altered
        self.assertEqual(env_file.read_text(), env_orig)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        self.assertEqual(config_file.read_text(), custom_config)

        # Assert media and backup files are unchanged
        self.assertEqual(media_file.read_bytes(), b"sample media")
        self.assertEqual(backup_file.read_bytes(), b"existing_db_backup_bytes")

        # Assert safe compose invocation (no destructive flags)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertNotIn("--renew-anon-volumes", calls)
        self.assertNotIn("--remove-orphans", calls)
        self.assertNotIn(" down", calls)
        self.assertNotIn(" compose rm", calls)
        self.assertNotIn("volume rm", calls)
        self.assertNotIn("git", calls)

    # --- AUT20: standalone B1-B6 regressions -------------------------------
    def test_update_refuses_invalid_target_version_before_any_docker_call(self):
        """Version validation happens before Docker/state changes and rejects ambiguous tags."""
        mock_docker = make_mock_docker(self.isolated_root)
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        for value in ("", "dev\n", "latest\n", "main\n", "0.8\n", "0.8. 5\n", "v0.8.5\n"):
            with self.subTest(version=value):
                if value:
                    (self.isolated_root / "VERSION").write_text(value)
                else:
                    (self.isolated_root / "VERSION").unlink()
                calls_log.write_text("")
                res = self.run_update(
                    ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
                    env={"APP_VERSION": ""},
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("Refusing to update", res.stderr)
                self.assertEqual(calls_log.read_text(), "", "no docker command may run for an invalid version")

        (self.isolated_root / "VERSION").write_text("0.8.5\n")
        calls_log.write_text("")
        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"APP_VERSION": "0.8.4"},
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("disagrees with the VERSION file", res.stderr)
        self.assertEqual(calls_log.read_text(), "")

    def test_update_requires_fresh_backup_confirmation_for_schema_upgrade(self):
        f"""54 -> {HEAD} requires CONFIRM_SCHEMA_UPGRADE=1, without pretending to verify
        the backup."""
        mock_docker = make_mock_docker(
            self.isolated_root, sync_running=True, resolver_running=True,
            schema_status="behind",
            status_sequence=[(0, "Current Version: 54\nStatus:          2 PENDING")])
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 2)
        self.assertIn("CONFIRM_SCHEMA_UPGRADE=1", res.stderr)
        self.assertIn("fresh", res.stderr.lower())
        self.assertIn("does not inspect or verify the backup itself", res.stderr)
        calls = calls_log.read_text()
        self.assertNotIn("run --rm --no-deps migration", calls)
        self.assertNotIn("up -d --no-build resolver", calls)
        self.assertNotIn("up -d --no-build resolver sync", calls)
        self.assertEqual((self.isolated_root / ".state_resolver").read_text().strip(), "exited")
        self.assertEqual((self.isolated_root / ".state_sync").read_text().strip(), "exited")

    def test_update_noninteractive_upgrade_with_confirmation_succeeds(self):
        """CONFIRM_SCHEMA_UPGRADE=1 works without an interactive terminal."""
        mock_docker = make_mock_docker(
            self.isolated_root, schema_status="behind",
            status_sequence=[(0, "Current Version: 54\nStatus:          2 PENDING"),
                             (0, f"Current Version: {HEAD}\nStatus:          UP TO DATE")])
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"CONFIRM_SCHEMA_UPGRADE": "1"},
        )
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Update Succeeded", res.stdout)
        calls = calls_log.read_text()
        self.assertIn("run --rm --no-deps migration", calls)
        self.assertIn("up -d --no-build resolver sync", calls)

    def test_update_restarts_current_schema_without_backup_confirmation_or_migration(self):
        """An already-current schema is an ordinary restart: no flag, no migration service."""
        mock_docker = make_mock_docker(self.isolated_root, schema_status="current")
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        self.assertIn("Update Succeeded", res.stdout)
        self.assertIn("skipping migration", res.stdout)
        self.assertNotIn("CONFIRM_SCHEMA_UPGRADE", res.stdout + res.stderr)
        calls = calls_log.read_text()
        self.assertNotIn("run --rm --no-deps migration", calls)
        self.assertIn("up -d --no-build resolver sync", calls)

    def test_update_fresh_schema_migrates_without_backup_confirmation(self):
        f"""A fresh schema is not the 54 -> {HEAD} upgrade gate."""
        mock_docker = make_mock_docker(
            self.isolated_root, schema_status="fresh",
            status_sequence=[(0, f"Current Version: 0\nStatus:          {HEAD} PENDING"),
                             (0, f"Current Version: {HEAD}\nStatus:          UP TO DATE")])
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertEqual(res.returncode, 0, f"Update failed:\n{res.stderr}")
        calls = calls_log.read_text()
        self.assertIn("run --rm --no-deps migration", calls)
        self.assertIn("up -d --no-build resolver sync", calls)

    def test_update_preflights_free_disk_space_before_state_changes(self):
        """Low or invalid disk-space budget stops before stop/build/up/migration."""
        mock_docker = make_mock_docker(self.isolated_root, schema_status="current")
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        for env_value, expected in (("999999999", "Not enough free disk space"), ("abc", "whole number")):
            with self.subTest(value=env_value):
                calls_log.write_text("")
                res = self.run_update(
                    ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
                    env={"UPDATE_MIN_FREE_DISK_MB": env_value},
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected, res.stderr)
                calls = calls_log.read_text()
                for forbidden in ("stop ", "build ", "up ", "migration"):
                    self.assertNotIn(forbidden, calls)

    def test_update_refuses_unhealthy_database_before_schema_read_or_migration(self):
        mock_docker = make_mock_docker(
            self.isolated_root, database_health="unhealthy", schema_status="behind")
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(
            ["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)],
            env={"CONFIRM_SCHEMA_UPGRADE": "1"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not healthy", res.stderr)
        calls = calls_log.read_text()
        self.assertNotIn("migrate_db.py status", calls)
        self.assertNotIn("run --rm --no-deps migration", calls)
        self.assertNotIn("up -d --no-build resolver", calls)

    def test_update_refuses_missing_inconsistent_or_unknown_status_before_migration(self):
        mock_docker = make_mock_docker(self.isolated_root, schema_status="current")
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        bad_statuses = {
            "missing Status line": "Current Version: 54\n",
            f"inconsistent {HEAD} with pending": f"Current Version: {HEAD}\nStatus:          3 PENDING",
            "unknown history": ("Current Version: 54\nStatus:          UP TO DATE\n"
                                f"Unknown history: 99 (this release's chain ends at {HEAD})"),
        }
        for label, status_text in bad_statuses.items():
            with self.subTest(case=label):
                docker = make_mock_docker(self.isolated_root, schema_status="current",
                                          status_sequence=[(0, status_text)])
                calls_log.write_text("")
                res = self.run_update(
                    ["--docker-bin", docker, "--root-dir", str(self.isolated_root)],
                    env={"CONFIRM_SCHEMA_UPGRADE": "1"},
                )
                self.assertEqual(res.returncode, 2, f"expected refusal:\n{res.stdout}\n{res.stderr}")
                calls = calls_log.read_text()
                self.assertNotIn("run --rm --no-deps migration", calls)
                self.assertNotIn("up -d --no-build resolver", calls)

    def test_update_after_failed_or_timed_out_migration_probes_new_image_schema(self):
        behind = "Current Version: 54\nStatus:          2 PENDING"
        current = f"Current Version: {HEAD}\nStatus:          UP TO DATE"
        for label, exit_code, probe, expected in (
            ("failed after commit", 1, current, f"schema {HEAD}"),
            ("timeout after commit", 124, current, f"schema {HEAD}"),
            ("probe unreadable", 1, "Traceback: connection refused", "schema is unknown"),
        ):
            with self.subTest(case=label):
                docker = make_mock_docker(
                    self.isolated_root, schema_status="behind", migration_ok=False,
                    migration_exit_code=exit_code,
                    status_sequence=[(0, behind), (0, probe)])
                self.init_standalone_env(docker)
                calls_log = self.isolated_root / "docker_calls.log"
                calls_log.write_text("")
                res = self.run_update(
                    ["--docker-bin", docker, "--root-dir", str(self.isolated_root)],
                    env={"CONFIRM_SCHEMA_UPGRADE": "1"},
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn("independent status read", res.stderr)
                self.assertIn(expected, res.stderr)
                self.assertIn("not restarted automatically", res.stderr)
                calls = calls_log.read_text()
                self.assertGreaterEqual(calls.count("migrate_db.py status"), 2)
                self.assertNotIn("up -d --no-build resolver", calls)
                self.assertNotIn("up -d --no-build sync", calls)
                self.assertNotIn("Restoring sync worker", res.stdout)
                self.assertEqual((self.isolated_root / ".state_resolver").read_text().strip(), "exited")
                self.assertEqual((self.isolated_root / ".state_sync").read_text().strip(), "exited")

    def test_update_cleans_up_only_services_it_started_on_partial_start(self):
        """A partial resolver+sync start stops only the resolver this attempt started."""
        mock_docker = make_mock_docker(
            self.isolated_root, schema_status="current", up_fail_service="sync")
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Failed to start updated application services", res.stderr)
        calls = calls_log.read_text()
        self.assertIn("stop -t 30 resolver", calls)
        self.assertNotIn("stop -t 30 sync", calls)
        self.assertNotIn("stop -t 30 database", calls)
        self.assertEqual((self.isolated_root / ".state_resolver").read_text().strip(), "exited")
        self.assertEqual((self.isolated_root / ".state_sync").read_text().strip(), "exited")
        self.assertEqual((self.isolated_root / ".state_database").read_text().strip(), "running")

    def test_update_keeps_sync_withheld_and_cleans_only_resolver_when_unauthorized(self):
        mock_docker = make_mock_docker(
            self.isolated_root, schema_status="current", auth_check_ok=False,
            resolver_health="unhealthy")
        self.init_standalone_env(mock_docker)
        calls_log = self.isolated_root / "docker_calls.log"
        calls_log.write_text("")

        res = self.run_update(["--docker-bin", mock_docker, "--root-dir", str(self.isolated_root)])
        self.assertNotEqual(res.returncode, 0)
        calls = calls_log.read_text()
        self.assertIn("stop -t 30 resolver", calls)
        self.assertNotIn("stop -t 30 sync", calls)
        self.assertNotIn("up -d --no-build resolver sync", calls)
        self.assertEqual((self.isolated_root / ".state_resolver").read_text().strip(), "exited")
        self.assertEqual((self.isolated_root / ".state_sync").read_text().strip(), "exited")
        self.assertEqual((self.isolated_root / ".state_database").read_text().strip(), "running")

    def test_make_update_forwards_version_and_backup_confirmation_noninteractively(self):
        """The existing make update call site still works with APP_VERSION and the new flag."""
        mock_docker = make_mock_docker(
            self.isolated_root, schema_status="behind",
            status_sequence=[(0, "Current Version: 54\nStatus:          2 PENDING"),
                             (0, f"Current Version: {HEAD}\nStatus:          UP TO DATE")])
        self.init_standalone_env(mock_docker)
        env = os.environ.copy()
        env.update({
            "UPDATE_ROOT_DIR": str(self.isolated_root),
            "DOCKER_BIN": mock_docker,
            "CONFIRM_SCHEMA_UPGRADE": "1",
        })
        res = subprocess.run(
            ["make", "-C", str(ROOT), "--no-print-directory", "update"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, f"make update failed:\n{res.stdout}\n{res.stderr}")
        self.assertIn("Update Succeeded", res.stdout)
        self.assertIn(f"Updating Adult Hub Standalone to version {RELEASE_VERSION}", res.stdout)
        calls = (self.isolated_root / "docker_calls.log").read_text()
        self.assertIn("run --rm --no-deps migration", calls)


if __name__ == "__main__":
    unittest.main()
