"""Shared operator-facing job health thresholds."""

import os
import time
from datetime import datetime, timezone

# The worker refreshes ``updated_at`` every 10 seconds while processing. Allow
# several missed heartbeats before surfacing a possible stall to operators.
PROCESSING_STALE_WARNING_SECONDS = 90


def _stage_stale_warning_seconds() -> int:
    """Heartbeat-fresh runs whose progress journal froze this long get reviewed.

    Generous by design: single-stage jobs (a full pg_dump, a restore test) run
    for hours without touching their stage journal, so a short threshold would
    flag healthy long operations. Tunable via
    ``ADMIN_V2_JOB_STAGE_STALE_WARNING_SECONDS``; 0 disables the signal.
    """
    try:
        return int(os.environ.get("ADMIN_V2_JOB_STAGE_STALE_WARNING_SECONDS", str(6 * 3600)))
    except (TypeError, ValueError):
        return 6 * 3600


def stage_stale_warning_seconds() -> int:
    return _stage_stale_warning_seconds()


def timestamp_seconds(value):
    """Normalize persisted epoch, datetime, and ISO timestamp values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        instant = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return int(instant.timestamp())
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        if isinstance(value, str):
            try:
                instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
                instant = instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)
                return int(instant.timestamp())
            except ValueError:
                pass
    return None


def is_processing_stale(state, updated_at, *, now=None):
    """Report stale only for processing jobs with a known old heartbeat."""
    if str(state or "").lower() != "processing":
        return False
    stamp = timestamp_seconds(updated_at)
    current = time.time() if now is None else float(now)
    return stamp is not None and 0 <= current - stamp and current - stamp > PROCESSING_STALE_WARNING_SECONDS


def is_stage_stale(state, progress_updated_at, *, now=None):
    """Heartbeat-fresh processing run whose progress journal has frozen.

    The companion of ``is_processing_stale``: a hung worker whose heartbeat
    thread still runs never trips the heartbeat alarm, so the only honest
    signal left is a stage that has not advanced for hours while the job
    keeps reporting activity. This is a review hint, not proof of a hang —
    single-stage long operations (dumps, restores) are expected to trip it
    only near their own timeouts.
    """
    if str(state or "").lower() != "processing":
        return False
    threshold = _stage_stale_warning_seconds()
    if threshold <= 0:
        return False
    stamp = timestamp_seconds(progress_updated_at)
    if stamp is None:
        return False
    current = time.time() if now is None else float(now)
    return 0 <= current - stamp and current - stamp > threshold
