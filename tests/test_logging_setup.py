"""Behaviour of the shared logging setup: health-probe access filtering and Telethon quieting."""

from __future__ import annotations

import io
import logging
import os
import unittest
from unittest.mock import patch

import common.logging_setup as logging_setup


ACCESS_LOGGER = "uvicorn.access"
ACCESS_TEMPLATE = '%s - "%s %s HTTP/%s" %d'


def _install_handler() -> tuple[logging.Logger, io.StringIO, logging.Handler]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    logger = logging.getLogger(ACCESS_LOGGER)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger, stream, handler


def _log_request(logger: logging.Logger, path: str, status: int = 200) -> None:
    logger.info(ACCESS_TEMPLATE, "172.29.0.1:5000", "GET", path, "1.1", status)


class HealthAccessFilterTests(unittest.TestCase):
    def setUp(self):
        logger, self.stream, self.handler = _install_handler()
        self.logger = logger

    def tearDown(self):
        self.logger.removeHandler(self.handler)
        for existing in list(self.logger.filters):
            self.logger.removeFilter(existing)
        os.environ.pop("LOG_HEALTH_ACCESS", None)
        os.environ.pop("TELEGRAM_LOG_LEVEL", None)
        os.environ.pop("LOG_LEVEL", None)

    def test_successful_health_probes_are_dropped(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO"}, clear=False):
            logging_setup.configure_logging("tests.logging")
            _log_request(self.logger, "/admin/health/ready")
            _log_request(self.logger, "/admin/health/live")
            _log_request(self.logger, "/health")
        self.assertEqual(self.stream.getvalue(), "")

    def test_failed_health_probes_are_kept(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO"}, clear=False):
            logging_setup.configure_logging("tests.logging")
            _log_request(self.logger, "/admin/health/ready", status=503)
        output = self.stream.getvalue()
        self.assertIn("/admin/health/ready", output)
        self.assertIn(" 503", output)

    def test_other_requests_are_kept(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO"}, clear=False):
            logging_setup.configure_logging("tests.logging")
            _log_request(self.logger, "/admin/play/telegram%3A-1%3A2%3A3/stream")
            _log_request(self.logger, "/admin/healthz")
        output = self.stream.getvalue()
        self.assertIn("/admin/play/", output)
        self.assertIn("/admin/healthz", output)

    def test_filter_is_installed_once(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO"}, clear=False):
            logging_setup.configure_logging("tests.logging")
            logging_setup.configure_logging("tests.logging")
            logging_setup.configure_logging("resolver.app")
        installed = [f for f in self.logger.filters if isinstance(f, logging_setup._QuietHealthAccessFilter)]
        self.assertEqual(len(installed), 1)

    def test_flag_keeps_health_access_lines(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO", "LOG_HEALTH_ACCESS": "1"}, clear=False):
            logging_setup.configure_logging("tests.logging")
            _log_request(self.logger, "/admin/health/ready")
        self.assertIn("/admin/health/ready", self.stream.getvalue())


class TelethonQuietingTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("TELEGRAM_LOG_LEVEL", None)
        os.environ.pop("LOG_LEVEL", None)
        logging.getLogger("telethon").setLevel(logging.NOTSET)

    def test_default_hides_telethon_info(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "INFO"}, clear=False):
            logging_setup.configure_logging("tests.logging")
        self.assertEqual(logging.getLogger("telethon").level, logging.WARNING)

    def test_debug_level_keeps_telethon_verbose(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "DEBUG"}, clear=False):
            logging_setup.configure_logging("tests.logging")
        self.assertEqual(logging.getLogger("telethon").level, logging.DEBUG)

    def test_explicit_level_wins(self):
        with patch.dict(os.environ, {"LOG_LEVEL": "DEBUG", "TELEGRAM_LOG_LEVEL": "ERROR"}, clear=False):
            logging_setup.configure_logging("tests.logging")
        self.assertEqual(logging.getLogger("telethon").level, logging.ERROR)


if __name__ == "__main__":
    unittest.main()
