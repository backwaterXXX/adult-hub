"""The sync activity log must not be able to break the settings import.

``sync.sync_settings`` is imported by the daemon, by workers and by several test
harnesses. One of those harnesses hands out a logger double without ``handlers``,
and the module used to crash on it, which surfaced as "Could not initialize system
cron settings" and stopped a daemon start. Attaching the file handler is therefore
a separate, tolerant step.
"""

from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from sync import sync_settings


class _LoggerDouble:
    """What a minimal test logger looks like: the levels, nothing else."""

    def __init__(self):
        self.entries = []

    def _record(self, level, message, *args):
        self.entries.append((level, message % args if args else str(message)))

    def debug(self, message, *args):
        self._record("debug", message, *args)

    def info(self, message, *args):
        self._record("info", message, *args)

    def warning(self, message, *args):
        self._record("warning", message, *args)

    def error(self, message, *args):
        self._record("error", message, *args)


class ActivityLogAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ah_sync_settings_")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "sync_activity.log"

    def test_a_logger_without_handlers_is_left_alone_instead_of_raising(self):
        logger = _LoggerDouble()

        attached = sync_settings._attach_activity_log(logger, self.path)

        self.assertFalse(attached)
        self.assertFalse(self.path.exists())
        self.assertEqual(logger.entries, [])

    def test_a_real_logger_gets_one_bounded_handler(self):
        logger = logging.getLogger("tests.sync_settings_activity_log")
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.handlers.clear)

        self.assertTrue(sync_settings._attach_activity_log(logger, self.path))
        self.assertEqual(len(logger.handlers), 1)
        handler = logger.handlers[0]
        self.assertEqual(Path(handler.baseFilename), self.path.resolve())
        self.assertEqual(handler.maxBytes, 2 * 1024 * 1024)
        self.assertEqual(handler.backupCount, 2)

    def test_attaching_twice_does_not_duplicate_the_handler(self):
        logger = logging.getLogger("tests.sync_settings_activity_log_idempotent")
        self.addCleanup(logger.handlers.clear)

        self.assertTrue(sync_settings._attach_activity_log(logger, self.path))
        self.assertTrue(sync_settings._attach_activity_log(logger, self.path))

        self.assertEqual(len(logger.handlers), 1)

    def test_an_unusable_path_raises_oserror_for_the_caller_to_report(self):
        blocker = Path(self.temp.name) / "a_file"
        blocker.write_text("not a directory", encoding="utf-8")
        logger = logging.getLogger("tests.sync_settings_activity_log_failure")
        self.addCleanup(logger.handlers.clear)

        with self.assertRaises(OSError):
            sync_settings._attach_activity_log(logger, blocker / "sync_activity.log")
        self.assertEqual(logger.handlers, [])

    def test_the_attached_handler_writes_the_sync_lines(self):
        logger = logging.getLogger("tests.sync_settings_activity_log_writes")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        self.addCleanup(logger.handlers.clear)
        sync_settings._attach_activity_log(logger, self.path)

        logger.info("Catalog automation: library sync owns it")
        for handler in logger.handlers:
            handler.flush()

        self.assertIn("library sync owns it", self.path.read_text(encoding="utf-8"))


class SettingsImportUnderALoggerDoubleTests(unittest.TestCase):
    def test_the_settings_module_imports_when_the_logger_has_no_handlers(self):
        """The real import path, in a fresh interpreter, with a logger double."""
        import subprocess
        import sys

        code = (
            "import types\n"
            "import common.logging_setup as setup\n"
            "stub = types.SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None,\n"
            "    warning=lambda *a, **k: None, error=lambda *a, **k: None,\n"
            "    critical=lambda *a, **k: None)\n"
            "setup.configure_logging = lambda name: stub\n"
            "import sync.sync_settings as settings\n"
            "assert settings.CATALOG_AUTOMATION_INDEPENDENT_ENABLED is False\n"
            "assert settings.CATALOG_AUTOMATION_INTERVAL_MINUTES == 30\n"
        )
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=str(root), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
