"""Strict Telegram source-state checks shared by sync and resolver background work.

No exception is converted into "allowed".  A missing row means no recorded
restriction; configuration whitelist checks remain the caller's responsibility.
"""
from __future__ import annotations

from datetime import datetime
import math
import time
from typing import Any, Optional

from common.managed_sources import canonical_channel_id, channel_aliases


class TelegramAccessDeferred(RuntimeError):
    """A source must not be read now; this is not a successful synchronization."""

    def __init__(self, status: str, reason_code: str = "", retry_after: Optional[float] = None) -> None:
        self.status = status
        self.reason_code = reason_code
        self.retry_after = retry_after
        super().__init__(f"Telegram source deferred: {status}/{reason_code or 'unknown'}")


def _username_aliases(channel_id: str) -> Optional[list[str]]:
    clean = str(channel_id).strip()
    bare = clean[1:] if clean.startswith("@") else clean
    if not bare or bare.lstrip("-").isdigit():
        return None
    return sorted({clean, bare, "@" + bare})


def _access_rank(row: Any, now: float) -> int:
    """Lower ranks are more restrictive when alias rows disagree."""
    status = str(row[0] or "unknown")
    retry_at = _timestamp(row[3])
    if status in {"withdrawn", "disabled"}:
        return 0
    if status == "hidden":
        return 1
    if row[3] is not None and retry_at is None:
        return 2
    if retry_at is not None and retry_at > now:
        return 2
    if status == "unknown":
        return 3
    return 4


def read_telegram_channel_access(conn: Any, channel_id: str, *, now: Optional[float] = None):
    """Read durable state directly; database errors deliberately propagate."""
    aliases = _username_aliases(channel_id)
    if aliases is None:
        aliases = sorted(
            set(channel_aliases(str(channel_id)))
            | {canonical_channel_id(str(channel_id))}
        )
    aliases = sorted({alias for alias in aliases if alias})
    if not aliases:
        return None
    cursor = conn.execute(
        "SELECT status, reason_code, reason_detail, next_retry_at, withdrawn_at "
        "FROM telegram_channel_access WHERE channel_id = ANY(%s)",
        (aliases,),
    )
    fetchall = getattr(cursor, "fetchall", None)
    if callable(fetchall):
        rows = list(fetchall() or [])
    else:
        rows = []
    if not rows and callable(getattr(cursor, "fetchone", None)):
        # Compatibility for small connection doubles; production cursors
        # normally return all alias rows from fetchall().
        row = cursor.fetchone()
        rows = [row] if row else []
    if not rows:
        return None
    current = time.time() if now is None else float(now)
    return min(rows, key=lambda row: _access_rank(row, current))


def parse_access_timestamp(value: Any) -> Optional[float]:
    if value is None:
        return None
    if hasattr(value, "timestamp"):
        return float(value.timestamp())
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_timestamp = parse_access_timestamp


def assert_telegram_channel_read_allowed(
    conn: Any,
    channel_id: str,
    *,
    config: Any = None,
    now: Optional[float] = None,
) -> None:
    """Raise before I/O for disabled, withdrawn, hidden or cooling-down sources."""
    if config is not None and not config.is_telegram_channel_enabled(channel_id):
        raise TelegramAccessDeferred("disabled", "config_disabled")
    current = time.time() if now is None else float(now)
    row = read_telegram_channel_access(conn, channel_id, now=current)
    if not row:
        return
    status, reason_code, _reason_detail, next_retry_at, _withdrawn_at = row
    status = str(status or "unknown")
    reason = str(reason_code or "")
    retry_at = _timestamp(next_retry_at)
    retry_after = max(0.0, retry_at - current) if retry_at is not None else None

    if status in {"withdrawn", "disabled"}:
        raise TelegramAccessDeferred(
            status, reason or ("channel_restricted" if status == "withdrawn" else "channel_disabled"),
        )
    if next_retry_at is not None and retry_at is None:
        raise TelegramAccessDeferred(status, reason or "invalid_retry_window", 30.0)
    if retry_at is not None and retry_after is not None and retry_after > 0:
        raise TelegramAccessDeferred(status, reason or "retry_window", math.ceil(retry_after))
    if status == "hidden":
        raise TelegramAccessDeferred(status, reason or "channel_private_unknown", 30.0)
