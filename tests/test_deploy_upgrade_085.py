"""Ordering, refusal and failure contracts for the 0.8.5 deploy sequence.

The sequence is what stops an old writer from surviving the step to schema 52,
so every scenario here is about order and refusal, not about Docker itself: the
runner is a stub that records calls and returns canned `migrate_db.py status`
text.
"""

from __future__ import annotations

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

FRESH = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 0
Status:          51 PENDING
"""

BEHIND = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 51
Status:          1 PENDING
"""

CURRENT = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 52
Status:          UP TO DATE
"""

NEWER = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 53
Status:          NEWER SCHEMA - this release cannot upgrade it
Unknown history: 53 (this release's chain ends at 53)
"""

UNKNOWN_HISTORY = """Adult Hub Database Migrations Status
============================================================
Target Database: 127.0.0.1:5432/adulthub
Current Version: 51
Status:          UP TO DATE
Unknown history: 99 (this release's chain ends at 51)
"""


class FakeDocker:
    """A recording stand-in for the real command runner."""

    def __init__(self, statuses, *, running_after_stop=(), images=None,
                 container_images=None, migration_error=None):
        self.statuses = list(statuses)
        self.running_after_stop = set(running_after_stop)
        self.images = images or {"resolver": ROCKET, "sync": SYNC_ID}
        self.container_images = container_images or {
            "resolver": ROCKET, "sync": SYNC_ID, "resolver-standby": ROCKET}
        self.migration_error = migration_error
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

    def running(self, service, *, profile=None):
        self.calls.append(("running", service))
        return service in self.running_after_stop

    def up(self, service, *, profile=None):
        self.calls.append(("up", service, profile))

    def container_image(self, service, *, profile=None):
        self.calls.append(("container_image", service))
        return self.container_images.get(service, "")

    def schema_status(self):
        self.calls.append(("schema_status",))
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
        self.assertEqual(evidence["schema_before"], "behind (version 51, latest 52)")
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
        docker = FakeDocker([BEHIND], migration_error=Failed("migrator exited 1"))
        with self.assertRaises(Failed) as caught:
            sequence(docker, confirm_upgrade=True).run()
        message = str(caught.exception)
        self.assertIn("unchanged at 51", message)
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


if __name__ == "__main__":
    unittest.main()
