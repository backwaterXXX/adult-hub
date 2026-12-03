"""Missing poster files must not remove playable catalog entries."""

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from pg_helper import PgTestCase
from test_support import load_sync_module, optional_import_failed

try:
    sync_module = load_sync_module()
    from common.config_loader import AppConfig, SourceConfig, SyncConfig
    SYNC_AVAILABLE = True
except ImportError as exc:
    optional_import_failed(exc)
    SYNC_AVAILABLE = False

OLD = int(time.time()) - 40 * 86400  # older than the 30-day retention
NOW = int(time.time())


class CleanupScaleGuardTest(PgTestCase):
    def setUp(self):
        super().setUp()
        if not SYNC_AVAILABLE:
            self.skipTest("sync module not available")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name) / "media"
        self.media.mkdir()
        self._orig_config = sync_module.CONFIG
        self.addCleanup(setattr, sync_module, "CONFIG", self._orig_config)
        self._orig_info = dict(sync_module._PROVIDER_INFO)
        self.addCleanup(_restore_provider_info, self._orig_info)
        self._orig_url = sync_module.RESOLVER_PUBLIC_URL
        sync_module.RESOLVER_PUBLIC_URL = "http://scale-test:8090"
        self.addCleanup(setattr, sync_module, "RESOLVER_PUBLIC_URL", self._orig_url)

    # -- fixtures -----------------------------------------------------------

    def _enable(self, *providers: str):
        """Register + enable the neutral sources, and credit them this run."""
        sync_module.CONFIG = AppConfig(
            sync=SyncConfig(retention_days=30),
            sources={p: SourceConfig(provider=p, enabled=True,
                                     address=f"https://{p}.example.com")
                     for p in providers})
        for p in providers:
            sync_module._PROVIDER_INFO[p] = {
                "name": p.capitalize(), "domain": f"{p}.example.com",
                "base_url": f"https://{p}.example.com"}
        return set(providers)

    def _seed(self, provider: str, count: int, present: int, *, expired: int = 0) -> list:
        """Create ``count`` catalog entries, ``present`` of them on disk."""
        ids = []
        with self.conn:
            for index in range(count):
                vid = f"{provider}:item{index:03d}"
                ids.append(vid)
                last_seen = OLD if index < expired else NOW
                name = f"{sync_module.stable_media_basename(vid)}.jpg"
                self.conn.execute(
                    "INSERT INTO videos (id, provider, title, last_seen, first_seen)"
                    " VALUES (%s, %s, %s, %s, %s)", (vid, provider, vid, last_seen, last_seen))
                self.conn.execute(
                    "INSERT INTO synced_files (file_path, video_id, category, created_at)"
                    " VALUES (%s, %s, 'g', %s)", (name, vid, last_seen))
                if index < present:
                    (self.media / name).write_bytes(b"poster")
        return ids

    def _stored_ids(self):
        return {row[0] for row in self.conn.execute("SELECT id FROM videos").fetchall()}

    def _warnings(self):
        """Context manager capturing the guard's refusal messages."""
        return self.assertLogs("sync", level="WARNING")

    # -- missing / emptied volume -------------------------------------------

    def test_a_missing_media_volume_stops_the_orphan_sweep(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 20, 20)
        shutil.rmtree(self.media)

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM synced_files").fetchone()[0], 20)

    def test_an_emptied_media_volume_keeps_poster_registrations(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 20, 20)
        for path in self.media.glob("*.jpg"):
            path.unlink()

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM synced_files").fetchone()[0], 20)

    def test_a_stray_file_does_not_make_an_emptied_volume_look_like_the_library(self):
        """A stray non-artwork file cannot make poster registrations disposable."""
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 20, 20)
        for path in self.media.glob("*.jpg"):
            path.unlink()
        (self.media / "leftover.txt").write_text("not a stream\n")

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))

    # -- partial availability ------------------------------------------------

    def test_mass_poster_loss_keeps_catalog_and_registration_rows(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 40, 12)

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM synced_files").fetchone()[0], 40)

    def test_a_loss_below_the_guard_limit_keeps_catalog_rows(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 40, 30)

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM synced_files").fetchone()[0], 40)

    def test_a_single_lost_poster_keeps_its_catalog_row(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 20, 19)

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM synced_files").fetchone()[0], 20)

    def test_missing_posters_do_not_depend_on_source_sync_success(self):
        succeeded = self._enable("exampleweb", "exampleweb2")
        wiped = self._seed("exampleweb", 40, 0)
        healthy = self._seed("exampleweb2", 5, 3)

        sync_module.cleanup_orphaned_records(self.media, self.conn, succeeded)

        self.assertEqual(self._stored_ids(), set(wiped) | set(healthy))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM synced_files").fetchone()[0], 45)

    # -- retention -----------------------------------------------------------

    def test_retention_refuses_a_mass_expiry(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 40, 40, expired=40)

        with self._warnings() as captured:
            sync_module.cleanup_retention(self.conn, self.media, 30, succeeded)

        self.assertEqual(self._stored_ids(), set(ids))
        self.assertTrue(any("would remove 40 of 40" in line
                            for line in captured.output), captured.output)

    def test_retention_still_purges_an_ordinary_number_of_expired_videos(self):
        succeeded = self._enable("exampleweb")
        ids = self._seed("exampleweb", 40, 40, expired=3)

        sync_module.cleanup_retention(self.conn, self.media, 30, succeeded)

        self.assertEqual(self._stored_ids(), set(ids[3:]))


if __name__ == "__main__":
    unittest.main()


def _restore_provider_info(orig_info):
    """Restore the provider registry snapshot (LIFO-safe)."""
    sync_module._PROVIDER_INFO.clear()
    sync_module._PROVIDER_INFO.update(orig_info)
