"""CLI stop/resume/status verification (AUT08)."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from common import catalog_automation_control as control, db
from pg_helper import PgTestCase


class StopCliTest(PgTestCase):
    def test_stop_cli_is_reversible_and_reports_read_failure(self):
        from tools import catalog_automation as cli

        conn = db.connect(self.db_url)
        self.addCleanup(conn.close)
        out = io.StringIO()
        with mock.patch.object(cli, "_connect", return_value=conn), \
             contextlib.redirect_stdout(out):
            code = cli.main(["--stop", "--actor", "alice", "--reason", "test"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["stopped"])
        self.assertTrue(control.is_stopped(conn))

        out = io.StringIO()
        with mock.patch.object(cli, "_connect", return_value=conn), \
             contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["--status"]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"]["stop_state"], "stopped")

        out = io.StringIO()
        with mock.patch.object(cli, "_connect", return_value=conn), \
             contextlib.redirect_stdout(out):
            code = cli.main(["--resume", "--actor", "alice", "--reason", "done"])
        self.assertEqual(code, 0)
        self.assertFalse(control.is_stopped(conn))

        class BrokenConn:
            def execute(self, *args, **kwargs):
                raise RuntimeError("database unavailable")

            def close(self):
                pass

            def rollback(self):
                pass

        broken = BrokenConn()
        self.assertEqual(control.stop_blocks(broken), (True, "read_failed:RuntimeError"))
        self.assertFalse(control.verify_stopped(broken)[0])
        with mock.patch.object(cli, "_connect", return_value=broken), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--status"]), 3)


if __name__ == "__main__":
    unittest.main()
