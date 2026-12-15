"""Run the biometric maintenance slice on a timer, inside the resolver process.

The gallery queue and the lookalike audit only move when somebody runs the tools,
and the resolver is the process that already has the face models mounted and the
outbound HTTP client the builder needs. This task therefore lives here: every
``BIOMETRIC_MAINTENANCE_INTERVAL_SECONDS`` it takes one bounded slice in a worker
thread - build a few galleries, refresh the audit when it went stale - and then
sleeps again.

Two guards keep it harmless: it is off unless
``BIOMETRIC_MAINTENANCE_ENABLED=true``, and it needs ``ADULT_HUB_BIOMETRIC_ENABLED``
like every other biometric path. A failed slice is logged and retried at the next
interval; it never raises into the application lifespan.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import os
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 900
DEFAULT_BATCH = 5


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() == "true"


def maintenance_enabled() -> bool:
    """The slice is opt-in and inert while biometrics are switched off."""
    return _flag("BIOMETRIC_MAINTENANCE_ENABLED") and _flag(
        "ADULT_HUB_BIOMETRIC_ENABLED")


def maintenance_interval_seconds() -> float:
    raw = os.getenv("BIOMETRIC_MAINTENANCE_INTERVAL_SECONDS")
    try:
        value = float(raw) if raw is not None else DEFAULT_INTERVAL_SECONDS
    except (TypeError, ValueError):
        return float(DEFAULT_INTERVAL_SECONDS)
    return max(60.0, min(value, 86_400.0))


def maintenance_batch() -> int:
    raw = os.getenv("BIOMETRIC_MAINTENANCE_BATCH")
    try:
        value = int(raw) if raw is not None else DEFAULT_BATCH
    except (TypeError, ValueError):
        return DEFAULT_BATCH
    return max(1, min(value, 50))


def _run_slice(db_url: str, *, batch: int, minimum_videos: int) -> dict[str, Any]:
    """One slice in this thread: it owns its connection, models and HTTP client."""
    import httpx

    from common import db
    from resolver.biometric_faces import FaceExtractor
    from sync.performer_galleries_schedule import run_maintenance

    extractor = FaceExtractor()
    extractor._cv2.setNumThreads(2)
    conn = db.connect(db_url)
    try:
        with httpx.Client(
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0),
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": "AdultHub-Biometric-Maintenance/1.0"},
        ) as client:
            return run_maintenance(conn, extractor=extractor, client=client,
                                   limit=batch,
                                   minimum_library_videos=minimum_videos)
    finally:
        conn.close()


async def _loop(db_url: str) -> None:
    interval = maintenance_interval_seconds()
    batch = maintenance_batch()
    minimum_videos = max(1, int(os.getenv("BIOMETRIC_MAINTENANCE_MINIMUM_VIDEOS", "1")))
    while True:
        try:
            report = await asyncio.to_thread(_run_slice, db_url, batch=batch,
                                            minimum_videos=minimum_videos)
            batch_report = report.get("batch") or {}
            LOGGER.info(
                "Biometric maintenance built %s of %s pending galleries; audit refresh: %s",
                batch_report.get("written"), batch_report.get("pending"),
                "yes" if report.get("audit_refresh") else "not needed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Biometric maintenance slice failed (%s)", type(exc).__name__)
        await asyncio.sleep(interval)


def start_maintenance(db_url: str | None = None):
    """Start the loop, or None when the feature is off or misconfigured."""
    if not maintenance_enabled():
        return None
    target = (db_url or os.getenv("DATABASE_URL") or os.getenv("HUB_DB_URL") or "").strip()
    if not target:
        LOGGER.debug("Biometric maintenance has no database URL; not starting")
        return None
    try:
        return asyncio.get_running_loop().create_task(_loop(target))
    except RuntimeError:
        return None


async def stop_maintenance(task) -> None:
    """Cancel the loop so shutdown does not wait for a sleep to end."""
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task
