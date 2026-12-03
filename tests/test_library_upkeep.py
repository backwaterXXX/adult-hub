import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


from common import db
from pg_helper import PgTestCase, require_url, reset_db

try:
    from test_support import load_sync_module
    sync_module = load_sync_module()
    SYNC_AVAILABLE = True
except ImportError as exc:
    from test_support import optional_import_failed
    optional_import_failed(exc)
    SYNC_AVAILABLE = False

try:
    PROVIDERS_AVAILABLE = True
except ImportError as exc:
    from test_support import optional_import_failed
    optional_import_failed(exc)
    PROVIDERS_AVAILABLE = False


_OPEN_CONNECTIONS = []


def _make_videos_db(path: Path | None = None):
    url = require_url()
    reset_db(url)
    conn = db.connect(url)
    _OPEN_CONNECTIONS.append(conn)
    return conn


def _close_all_test_dbs():
    while _OPEN_CONNECTIONS:
        c = _OPEN_CONNECTIONS.pop()
        try:
            c.close()
        except Exception:
            pass


class BaseUpkeepTest(PgTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(_close_all_test_dbs)
        if not SYNC_AVAILABLE:
            self.skipTest("sync module not available")


class TestDeadStreamDenylist(BaseUpkeepTest):
    def _db(self, path=None):
        return _make_videos_db(path)

    def test_denylist_prefilter_and_prune(self):
        with tempfile.TemporaryDirectory() as d:
            conn = self._db(Path(d) / "t.db")
            conn.execute("INSERT INTO dead_streams VALUES (%s, %s, %s)",
                         ("exampleweb:9", "x", 1))
            conn.execute("INSERT INTO dead_streams VALUES (%s, %s, %s)",
                         ("exampleweb:gone", "x", 1))
            conn.commit()
            collected = {"exampleweb:9": {"video": {}}, "exampleweb:10": {"video": {}}}
            sync_module.hide_dead_streams(collected, conn)
            self.assertNotIn("exampleweb:9", collected)
            self.assertIn("exampleweb:10", collected)
            left = {r[0] for r in conn.execute("SELECT video_id FROM dead_streams").fetchall()}
            self.assertEqual(left, {"exampleweb:9", "exampleweb:gone"})
            # Expiry is a separate policy step: only an old entry whose source
            # succeeded in this pass is released, and never because one page
            # happened not to contain it.
            sync_module.expire_dead_streams(conn, {"exampleweb"})
            left = {r[0] for r in conn.execute("SELECT video_id FROM dead_streams").fetchall()}
            self.assertEqual(left, set())
            conn.close()


def _restore_provider_info(orig_info):
    """Restore the provider registry snapshot (LIFO-safe)."""
    sync_module._PROVIDER_INFO.clear()
    sync_module._PROVIDER_INFO.update(orig_info)


if __name__ == "__main__":
    unittest.main()
