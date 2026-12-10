"""Shared process-level logging configuration."""

from __future__ import annotations

import logging
import os


_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARN": logging.WARNING,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}
_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

# Uvicorn logs one access line per request. Health probes arrive several times a
# minute from the container healthcheck, the reverse proxy and the in-process
# workers, so a successful probe line carries no diagnostic value and dominates
# the log volume. Failed probes are still logged because they are the signal.
_QUIET_ACCESS_PREFIXES = ("/admin/health/", "/health/", "/health")
_ACCESS_LOGGER = "uvicorn.access"


class _QuietHealthAccessFilter(logging.Filter):
    """Drop successful health-probe access lines while keeping everything else."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        path, status = args[2], args[4]
        if not isinstance(path, str):
            return True
        if not path.startswith(_QUIET_ACCESS_PREFIXES):
            return True
        try:
            if int(status) >= 400:
                return True
        except (TypeError, ValueError):
            return True
        return False


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _install_access_filter() -> None:
    """Install the health-probe filter once; re-running must not stack filters."""
    logger = logging.getLogger(_ACCESS_LOGGER)
    if any(isinstance(existing, _QuietHealthAccessFilter) for existing in logger.filters):
        return
    logger.addFilter(_QuietHealthAccessFilter())


def _configure_third_party_levels(root_level: int) -> None:
    """Silence per-chunk/per-update Telethon chatter unless debugging."""
    raw = os.getenv("TELEGRAM_LOG_LEVEL", "").strip().upper()
    level = _LEVELS.get(raw)
    if level is None:
        level = logging.DEBUG if root_level <= logging.DEBUG else logging.WARNING
    logging.getLogger("telethon").setLevel(level)


def configure_logging(logger_name: str) -> logging.Logger:
    """Apply LOG_LEVEL consistently and warn if it is not a supported name."""
    raw_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    level = _LEVELS.get(raw_level)
    invalid = level is None
    if invalid:
        level = logging.INFO

    logging.basicConfig(level=level, format=_FORMAT)
    logging.getLogger().setLevel(level)
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    if not _env_flag("LOG_HEALTH_ACCESS"):
        _install_access_filter()
    _configure_third_party_levels(level)
    if invalid:
        logger.warning("Unsupported LOG_LEVEL=%r; using INFO", raw_level)
    return logger
