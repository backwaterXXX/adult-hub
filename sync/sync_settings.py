"""Process-wide sync settings: logger, environment knobs and config.yaml values.

Loaded once at import time. A missing or invalid config is fatal, see the
``SystemExit`` raised below. Other sync modules import the names from here.
"""

import logging
import os
from pathlib import Path

from common.config import (
    ConfigurationError,
    get_cache_dir,
    get_data_dir,
    get_media_dir,
    get_resolver_api_url,
    get_resolver_public_url,
    parse_bool,
)
from common.logging_setup import configure_logging

logger = configure_logging("sync")

def _attach_activity_log(target_logger, path) -> bool:
    """Attach the bounded activity log to ``target_logger``; True when it is in place.

    The daemon writes a copy of its output to the shared data volume. A caller can
    hold a logger without handlers (a test harness, an embedded runner), and this
    module is imported by several of them: such a logger cannot take a file handler,
    so the settings still import and report False instead of failing at import time.
    """
    from logging.handlers import RotatingFileHandler

    if not hasattr(target_logger, "handlers") or not hasattr(target_logger, "addHandler"):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if any(getattr(handler, "baseFilename", None) == str(path.resolve())
           for handler in target_logger.handlers):
        return True
    handler = RotatingFileHandler(
        path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    target_logger.addHandler(handler)
    return True


# Keep a bounded copy of sync output on the shared data volume so the admin
# panel can show progress without requiring access to container logs.
try:
    _activity_log = Path(os.getenv("SYNC_ACTIVITY_LOG_PATH") or (get_cache_dir() / "sync_activity.log"))
    _attach_activity_log(logger, _activity_log)
except OSError as e:
    logger.warning("Could not open sync activity log: %s", e)

# Configuration from Environment Variables
try:
    RESOLVER_PUBLIC_URL = get_resolver_public_url()  # URL exposed to playback clients
    RESOLVER_API_URL = get_resolver_api_url()        # URL for sync to fetch API
    MEDIA_DIR = get_media_dir()
    DB_URL = (os.getenv("DATABASE_URL") or os.getenv("STANDALONE_DATABASE_URL") or "").strip() or None
    DATA_DIR = get_data_dir()
    raw_hide = os.getenv("HIDE_DEAD_STREAMS")
    HIDE_DEAD_STREAMS = False if (raw_hide is not None and not raw_hide.strip()) else parse_bool(raw_hide, True, name="HIDE_DEAD_STREAMS")
except ConfigurationError as ce:
    logger.critical("FATAL CONFIG ERROR: %s", ce)
    raise SystemExit(f"FATAL CONFIG ERROR: {ce}")

# Configuration from config.yaml (PLAN_KONFIGURACJI.md)
CONFIG = None
try:
    from common.config_loader import load_config, ConfigError
    CONFIG = load_config()
except ConfigError as ce:
    logger.critical("FATAL CONFIG ERROR: %s", ce)
    raise SystemExit(f"FATAL CONFIG ERROR: {ce}")
except Exception as e:
    logger.critical("FATAL: could not load config: %s", e)
    raise SystemExit(f"FATAL: could not load config: {e}") from e

RETENTION_DAYS = CONFIG.sync.retention_days

# Telegram plus generic upkeep knobs only.
_tg = CONFIG.get_source("telegram")
SYNC_TELEGRAM = _tg.enabled if _tg else False
TELEGRAM_CHANNELS = [ch.id for ch in _tg.channels if ch.enabled] if _tg else []
TELEGRAM_MAX_PAGES = _tg.defaults.get("max_pages", 1) if _tg else 1


DEAD_STREAM_RESOLVER_TIMEOUT = 120.0
# Denylist entries older than this (and no longer listed) expire.
DEAD_STREAM_DENYLIST_DAYS = 90

# Hide videos whose embeds need a real browser (mirrors the resolver list;
# fetched live from /admin/api/unsupported-embeds when reachable).

PBC_BACKFILL_PER_RUN = CONFIG.sync.pbc_backfill_per_run
TPDB_BACKFILL_PER_RUN = getattr(CONFIG.sync, "tpdb_backfill_per_run", 50)
SCENE_BACKFILL_PER_RUN = getattr(CONFIG.sync, "scene_backfill_per_run", 500)
# Automatic review of the waiting proposal queue. The pass is bounded and runs
# after enrichment, so a large backlog is sorted in slices instead of one burst.
CATALOG_AUTOMATION_ENABLED = getattr(CONFIG.sync, "catalog_automation_enabled", True)
CATALOG_AUTOMATION_PER_RUN = getattr(CONFIG.sync, "catalog_automation_per_run", 200)
CATALOG_AUTOMATION_INDEPENDENT_ENABLED = getattr(CONFIG.sync, "catalog_automation_independent_enabled", False)
CATALOG_AUTOMATION_INTERVAL_MINUTES = getattr(CONFIG.sync, "catalog_automation_interval_minutes", 30)
CATALOG_AUTOMATION_ADAPTIVE = getattr(CONFIG.sync, "catalog_automation_adaptive", True)
CATALOG_AUTOMATION_MIN_INTERVAL_MINUTES = getattr(CONFIG.sync, "catalog_automation_min_interval_minutes", 15)
CATALOG_AUTOMATION_MAX_INTERVAL_MINUTES = getattr(CONFIG.sync, "catalog_automation_max_interval_minutes", 120)
