"""Ordering, refusal and failure contracts for the 0.8.5 deploy sequence.

The sequence is what stops an old writer from surviving the step to a newer schema,
so every scenario here is about order and refusal, not about Docker itself: the
runner is a stub that records calls and returns canned `migrate_db.py status`
text.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

from common import deploy_upgrade as deploy
from common.deploy_upgrade import (
    DeploySequence,
    Failed,
    Refused,
    parse_status,
    read_version,
)

ROCKET = "sha256:" + "a" * 64
SYNC_ID = "sha256:" + "b" * 64
# Canned `migrate_db.py status` text, written against the head this release carries:
# a bump to the chain must not quietly turn CURRENT into BEHIND in these fixtures.
HEAD = deploy.LATEST_SCHEMA
NEWER_HEAD = HEAD + 1

FRESH = f"""Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 0
Status:          {HEAD} PENDING
"""

BEHIND = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 54
Status:          2 PENDING
"""

CURRENT = f"""Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: {HEAD}
Status:          UP TO DATE
"""

NEWER = f"""Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: {NEWER_HEAD}
Status:          NEWER SCHEMA - this release cannot upgrade it
Unknown history: {NEWER_HEAD} (this release's chain ends at {HEAD})
"""

UNKNOWN_HISTORY = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 52
Status:          UP TO DATE
Unknown history: 99 (this release's chain ends at 52)
"""

#: The numbers the failure messages are expected to quote, read back out of the
#: canned status text above. Derived rather than hardcoded so that bumping
#: LATEST_SCHEMA and shifting these fixtures cannot leave an assertion pointing at
#: a version no fixture reports.
BEHIND_VERSION = parse_status(BEHIND).current
CURRENT_VERSION = parse_status(CURRENT).current


class FakeDocker:
    """A recording stand-in for the real command runner."""

    def __init__(self, statuses, *, running_after_stop=(), images=None,
                 container_images=None, migration_error=None, running_error=None,
                 up_errors=None, stop_errors=None, status_errors=None):
        self.statuses = list(statuses)
        self.running_after_stop = set(running_after_stop)
        self.images = images or {"resolver": ROCKET, "sync": SYNC_ID}
        self.container_images = container_images or {
            "resolver": ROCKET, "sync": SYNC_ID, "resolver-standby": ROCKET}
        self.migration_error = migration_error
        self.running_error = running_error
        self.up_errors = dict(up_errors or {})
        self.stop_errors = dict(stop_errors or {})
        self.status_errors = list(status_errors or [])
        self.calls: list[tuple] = []
        self.migrated = False

    # --- commands the sequence uses -------------------------------------
    def build(self):
        self.calls.append(("build",))

    def image_id(self, tag):
        self.calls.append(("image_id", tag))
        return SYNC_ID if "sync" in tag else ROCKET

    def stop(self, service, *, timeout, profile=None):
        self.calls.append(("stop", service, timeout, profile))
        if self.stop_errors.get(service):
            raise self.stop_errors[service]

    def running(self, service, *, profile=None):
        self.calls.append(("running", service))
        if self.running_error:
            raise self.running_error
        return service in self.running_after_stop

    def up(self, service, *, profile=None):
        self.calls.append(("up", service, profile))
        if self.up_errors.get(service):
            raise self.up_errors[service]

    def container_image(self, service, *, profile=None):
        self.calls.append(("container_image", service))
        return self.container_images.get(service, "")

    def schema_status(self):
        self.calls.append(("schema_status",))
        if self.status_errors:
            error = self.status_errors.pop(0)
            if error:
                raise error
        if not self.statuses:
            return CURRENT
        return self.statuses.pop(0)

    def apply_migrations(self):
        self.calls.append(("apply",))
        if self.migration_error:
            raise self.migration_error
        self.migrated = True

    # --- helpers ---------------------------------------------------------
    def names(self):
        return [call[0] for call in self.calls]

    def services_started(self):
        return [call[1] for call in self.calls if call[0] == "up"]


def sequence(docker, **kwargs):
    kwargs.setdefault("pause", lambda _seconds: None)
    kwargs.setdefault("log", lambda _line: None)
    return DeploySequence(docker, version="0.8.5", **kwargs)


class TestVersionGate(unittest.TestCase):
    def setUp(self):
        self.root = Path(self._tmp_root())

    def _tmp_root(self):
        import tempfile
        path = tempfile.mkdtemp()
        Path(path, "VERSION").write_text("0.8.5\n")
        return path

    def test_accepts_the_release_version(self):
        self.assertEqual(read_version(self.root), "0.8.5")
        self.assertEqual(read_version(self.root, "0.8.5"), "0.8.5")

    def test_refuses_dev_latest_and_partial_tags(self):
        for value in ("dev", "latest", "main", "0.8", "v0.8.5"):
            with self.subTest(value=value), self.assertRaises(Refused):
                read_version(self.root, value)

    def test_an_unset_override_falls_back_to_the_version_file(self):
        self.assertEqual(read_version(self.root, ""), "0.8.5")
        self.assertEqual(read_version(self.root, None), "0.8.5")

    def test_refuses_a_tag_that_disagrees_with_the_version_file(self):
        with self.assertRaises(Refused) as caught:
            read_version(self.root, "0.8.4")
        self.assertIn("VERSION file", str(caught.exception))


class TestStatusParsing(unittest.TestCase):
    def test_classifies_the_four_states(self):
        self.assertEqual(parse_status(FRESH).state, "fresh")
        self.assertEqual(parse_status(BEHIND).state, "behind")
        self.assertEqual(parse_status(CURRENT).state, "current")
        self.assertEqual(parse_status(NEWER).state, "newer")
        self.assertEqual(parse_status(UNKNOWN_HISTORY).state, "unknown")

    def test_only_fresh_and_behind_need_a_migration(self):
        self.assertTrue(parse_status(FRESH).needs_migration)
        self.assertTrue(parse_status(BEHIND).needs_migration)
        self.assertFalse(parse_status(CURRENT).needs_migration)
        self.assertFalse(parse_status(NEWER).needs_migration)

    def test_newer_and_unknown_refuse(self):
        self.assertTrue(parse_status(NEWER).refuses)
        self.assertTrue(parse_status(UNKNOWN_HISTORY).refuses)

    def test_unreadable_output_is_unknown_not_current(self):
        self.assertEqual(parse_status("Traceback: connection refused").state, "unknown")
        self.assertEqual(parse_status("").state, "unknown")

    def test_claims_current_but_lists_pending_is_unknown(self):
        text = CURRENT.replace("UP TO DATE", "3 PENDING")
        self.assertEqual(parse_status(text).state, "unknown")

    def test_the_constant_matches_the_real_migration_chain(self):
        from common.migrations.runner import MIGRATIONS

        self.assertEqual(MIGRATIONS[-1].version, deploy.LATEST_SCHEMA)

    def test_update_script_agrees_with_the_deploy_constant(self):
        """Two copies of the head, one decision: `make update` and `make deploy` must
        not disagree about which schema counts as current (raport-face-moments-2512)."""
        script = Path(__file__).resolve().parents[1] / "scripts" / "update.sh"
        match = re.search(r"^LATEST_SCHEMA=(\d+)$", script.read_text(encoding="utf-8"), re.MULTILINE)
        self.assertIsNotNone(match, "scripts/update.sh must declare LATEST_SCHEMA")
        self.assertEqual(int(match.group(1)), deploy.LATEST_SCHEMA)


class TestDeployOrder(unittest.TestCase):
    def test_writers_stop_before_the_schema_is_read_and_migrated(self):
        docker = FakeDocker([BEHIND, CURRENT])
        evidence = sequence(docker, confirm_upgrade=True).run()

        names = docker.names()
        self.assertEqual(names[:3], ["build", "image_id", "image_id"])
        stops = names.index("stop")
        self.assertLess(stops, names.index("schema_status"))
        self.assertLess(names.index("schema_status"), names.index("apply"))
        self.assertLess(names.index("apply"), names.index("up"))
        # every writer is stopped, standby included
        stopped = [call[1] for call in docker.calls if call[0] == "stop"]
        self.assertEqual(stopped[:3], ["sync", "resolver", "resolver-standby"])
        self.assertEqual(docker.services_started(), ["resolver-standby", "resolver", "sync"])
        self.assertEqual(evidence["schema_before"], f"behind (version 54, latest {HEAD})")
        self.assertIn("resolver=", evidence["images"])

    def test_a_fresh_install_migrates_without_demanding_a_backup(self):
        docker = FakeDocker([FRESH, CURRENT])
        sequence(docker).run()
        self.assertIn("apply", docker.names())
        self.assertEqual(docker.services_started(), ["resolver-standby", "resolver", "sync"])

    def test_an_already_current_schema_skips_the_migration(self):
        docker = FakeDocker([CURRENT, CURRENT])
        sequence(docker).run()
        self.assertNotIn("apply", docker.names())

    def test_standby_can_be_switched_off(self):
        docker = FakeDocker([CURRENT, CURRENT])
        sequence(docker, use_standby=False).run()
        self.assertEqual(docker.services_started(), ["resolver", "sync"])
        self.assertNotIn("resolver-standby", [call[1] for call in docker.calls if call[0] == "stop"])


class TestRefusals(unittest.TestCase):
    def test_behind_without_a_confirmed_backup_writes_nothing_and_starts_nothing(self):
        docker = FakeDocker([BEHIND])
        with self.assertRaises(Refused) as caught:
            sequence(docker).run()
        self.assertIn("CONFIRM_SCHEMA_UPGRADE=1", str(caught.exception))
        self.assertNotIn("apply", docker.names())
        self.assertEqual(docker.services_started(), [])

    def test_a_newer_schema_is_refused_before_anything_runs(self):
        docker = FakeDocker([NEWER])
        with self.assertRaises(Refused) as caught:
            sequence(docker).run()
        message = str(caught.exception)
        self.assertIn("newer", message)
        self.assertIn("Nothing was started", message)
        self.assertNotIn("apply", docker.names())
        self.assertEqual(docker.services_started(), [])

    def test_unknown_history_is_refused(self):
        docker = FakeDocker([UNKNOWN_HISTORY])
        with self.assertRaises(Refused):
            sequence(docker, confirm_upgrade=True).run()
        self.assertNotIn("apply", docker.names())
        self.assertEqual(docker.services_started(), [])

    def test_a_writer_that_survives_stop_blocks_the_whole_deploy(self):
        docker = FakeDocker([CURRENT], running_after_stop=("sync",))
        with self.assertRaises(Refused) as caught:
            sequence(docker).run()
        self.assertIn("sync", str(caught.exception))
        self.assertNotIn("schema_status", docker.names())
        self.assertEqual(docker.services_started(), [])


class TestMigrationFailures(unittest.TestCase):
    def test_a_failed_migration_leaves_the_schema_untouched_and_services_stopped(self):
        # The independent re-read still reports BEHIND's version, so the rollback
        # is proven. The number is read from the fixture, not hardcoded, so the
        # assertion cannot go stale on the next schema bump.
        docker = FakeDocker([BEHIND, BEHIND], migration_error=Failed("migrator exited 1"))
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        message = str(caught.exception)
        self.assertIn(f"unchanged at {BEHIND_VERSION}", message)
        self.assertIn("nothing was started", message.lower())
        self.assertEqual(docker.services_started(), [])

    def test_a_migration_that_did_not_reach_the_target_schema_stops_the_deploy(self):
        # The migrator exited 0 but the database still reports the old version.
        docker = FakeDocker([BEHIND, BEHIND])
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        self.assertIn("did not finish", str(caught.exception))
        self.assertEqual(docker.services_started(), [])

    def test_a_container_running_the_wrong_image_stops_the_deploy(self):
        docker = FakeDocker(
            [CURRENT, CURRENT],
            container_images={"resolver": "sha256:" + "c" * 64, "sync": SYNC_ID,
                              "resolver-standby": ROCKET},
        )
        with self.assertRaises(Failed) as caught:
            sequence(docker).run()
        self.assertIn("resolver", str(caught.exception))
        # sync must never be started behind a resolver that is the wrong image
        self.assertNotIn("sync", docker.services_started())


class TestWriterChecksMustBeAnswerable(unittest.TestCase):
    """A1/A6: a `ps` that fails proves nothing, so nothing may follow it."""

    def _docker(self, *, returncode, stdout):
        docker = deploy.Docker(Path("."), docker_bin="docker", log=lambda _line: None)
        docker.compose = lambda *args, capture=False: subprocess.CompletedProcess(
            args=list(args), returncode=returncode, stdout=stdout, stderr="")
        return docker

    def test_a_silent_ps_failure_is_not_read_as_nothing_running(self):
        docker = self._docker(returncode=1, stdout="")
        with self.assertRaises(Refused) as caught:
            docker.running("resolver")
        self.assertIn("resolver", str(caught.exception))

    def test_a_noisy_ps_failure_is_not_read_as_a_running_container(self):
        # The old code treated the error text itself as proof that it was running.
        docker = self._docker(returncode=1, stdout="Cannot connect to the Docker daemon\n")
        with self.assertRaises(Refused) as caught:
            docker.running("resolver")
        self.assertIn("Cannot ask Docker", str(caught.exception))

    def test_an_unanswerable_writer_check_stops_before_the_schema_is_read(self):
        docker = FakeDocker([BEHIND], running_error=Refused("Cannot ask Docker about sync."))
        with self.assertRaises(Refused):
            sequence(docker, confirm_upgrade=True).run()
        self.assertNotIn("schema_status", docker.names())
        self.assertNotIn("apply", docker.names())
        self.assertEqual(docker.services_started(), [])


class TestMigrationFailureIsReadBack(unittest.TestCase):
    """A2: a failed migrator says nothing about the schema; the schema does."""

    def test_a_failure_that_landed_the_commit_is_reported_as_the_head(self):
        docker = FakeDocker([BEHIND, CURRENT], migration_error=Failed("migrator exited 1"))
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        message = str(caught.exception)
        self.assertIn(str(HEAD), message)
        self.assertNotIn("unchanged at 54", message)
        self.assertEqual(docker.names().count("schema_status"), 2)
        self.assertEqual(docker.services_started(), [])

    def test_an_unknown_result_is_not_reported_as_unchanged(self):
        docker = FakeDocker([BEHIND, "Traceback: connection reset"],
                            migration_error=Failed("migrator exited 137"))
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        message = str(caught.exception)
        self.assertIn("unknown", message.lower())
        self.assertNotIn(f"unchanged at {BEHIND_VERSION}", message)
        self.assertEqual(docker.services_started(), [])

    def test_a_failure_before_the_commit_still_says_the_schema_is_unchanged(self):
        docker = FakeDocker([BEHIND, BEHIND], migration_error=Failed("migrator exited 1"))
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        message = str(caught.exception)
        self.assertIn(f"unchanged at {BEHIND_VERSION}", message)
        self.assertIn("nothing was started", message.lower())

    def test_the_migrator_output_is_kept_in_the_message(self):
        docker = FakeDocker([BEHIND, CURRENT],
                            migration_error=Failed("column xyz does not exist"))
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        self.assertIn("column xyz does not exist", str(caught.exception))


class TestPartialStartIsCleanedUp(unittest.TestCase):
    """A3: a start that fails must not leave a half-running stack behind."""

    def test_a_failed_sync_start_stops_the_resolver_and_standby_of_this_run(self):
        docker = FakeDocker([CURRENT, CURRENT],
                            up_errors={"sync": Failed("Starting sync failed.")})
        with self.assertRaises(Failed) as caught:
            sequence(docker).run()
        message = str(caught.exception)
        self.assertIn("Starting sync failed", message)
        stopped = [call[1] for call in docker.calls if call[0] == "stop"]
        self.assertIn("resolver", stopped)
        self.assertIn("resolver-standby", stopped)
        self.assertIn("resolver", message)

    def test_a_failed_resolver_start_stops_the_standby_of_this_run(self):
        docker = FakeDocker([CURRENT, CURRENT],
                            up_errors={"resolver": Failed("Starting resolver failed.")})
        with self.assertRaises(Failed) as caught:
            sequence(docker).run()
        stopped = [call[1] for call in docker.calls if call[0] == "stop"]
        self.assertIn("resolver-standby", stopped)
        self.assertIn("Starting resolver failed", str(caught.exception))

    def test_nothing_is_stopped_when_the_first_start_fails(self):
        # The standby never started, so the run must not stop it either.
        docker = FakeDocker([CURRENT, CURRENT],
                            up_errors={"resolver-standby": Failed("Starting standby failed.")})
        with self.assertRaises(Failed):
            sequence(docker).run()
        cleanup_stops = [call for call in docker.calls if call[0] == "stop"][3:]
        self.assertEqual(cleanup_stops, [])


class TestStopFailureIsHonest(unittest.TestCase):
    """A4: a `stop` that failed means the old writers may still be running."""

    def test_a_failed_stop_refuses_and_names_what_may_still_be_running(self):
        docker = FakeDocker([CURRENT], stop_errors={"sync": Failed("compose stop exited 1")},
                            running_after_stop=("sync", "resolver", "resolver-standby"))
        with self.assertRaises(Refused) as caught:
            sequence(docker).run()
        message = str(caught.exception)
        self.assertIn("may still be running", message)
        self.assertIn("sync", message)
        # The old text claimed the services were stopped, which they were not.
        self.assertNotIn("services are stopped", message)
        self.assertNotIn("schema_status", docker.names())
        self.assertNotIn("apply", docker.names())
        self.assertEqual(docker.services_started(), [])


class TestSchemaReadFailure(unittest.TestCase):
    """A5: a failed schema read happens before anything is written."""

    def test_a_failed_schema_read_says_nothing_was_migrated(self):
        docker = FakeDocker([CURRENT],
                            status_errors=[Failed("The command failed inside the new image")])
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        message = str(caught.exception).lower()
        self.assertIn("nothing was migrated", message)
        self.assertNotIn("after the migration", message)
        self.assertNotIn("apply", docker.names())
        self.assertEqual(docker.services_started(), [])


if __name__ == "__main__":
    unittest.main()
