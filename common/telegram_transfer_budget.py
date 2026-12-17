"""Shared daily transfer cap and rate limiter for Telegram fingerprints."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from datetime import datetime, time as datetime_time, timedelta
from pathlib import Path


DEFAULT_DAILY_BYTE_BUDGET = 30_000_000_000
DEFAULT_MAX_BYTES_PER_SECOND = 2 * 1024 * 1024
DEFAULT_LEDGER_PATH = "/data/cache/telegram-fingerprint-daily-usage.json"


class DailyTelegramTransferBudgetExceeded(RuntimeError):
    """The fingerprinting pipeline reached its shared daily Telegram budget."""


class DailyTelegramTransferBudgetUnavailable(RuntimeError):
    """The shared transfer ledger could not be read or safely updated."""


def current_local_day_start_timestamp(now: datetime | None = None) -> float:
    """Return the start of the current local transfer-budget day."""
    now = now or datetime.now().astimezone()
    day_start = datetime.combine(now.date(), datetime_time.min, tzinfo=now.tzinfo)
    return day_start.timestamp()


def next_daily_reset_timestamp(now: datetime | None = None) -> float:
    """Return the next local midnight when the shared daily budget resets."""
    now = now or datetime.now().astimezone()
    next_midnight = datetime.combine(
        now.date() + timedelta(days=1), datetime_time.min, tzinfo=now.tzinfo,
    )
    return next_midnight.timestamp()


def _resolve_ledger_path() -> Path:
    configured = os.environ.get("TELEGRAM_FINGERPRINT_USAGE_PATH")
    if configured:
        return Path(configured)
    default = Path(DEFAULT_LEDGER_PATH)
    try:
        default.parent.mkdir(parents=True, exist_ok=True)
        return default
    except OSError:
        return Path(tempfile.gettempdir()) / "adult-hub" / "cache" / "telegram-fingerprint-daily-usage.json"


def reserve_telegram_fingerprint_bytes(
    byte_count: int,
    *,
    max_bytes_per_second: int | None = None,
    allow_rate_above_configured: bool = False,
) -> float:
    """Reserve fingerprint traffic under a shared cap and global rate limit.

    Reservations are charged before network I/O. If a process exits or an
    upstream request fails, the reservation remains charged for safety.
    Concurrent sync and resolver workers share the same locked ledger file.
    """
    byte_count, daily_limit, configured_rate, override_rate = _budget_settings(byte_count, max_bytes_per_second)
    rate = (override_rate if allow_rate_above_configured
            else min(configured_rate, override_rate))
    ledger_path = _resolve_ledger_path()
    lock_path = ledger_path.with_suffix(ledger_path.suffix + ".lock")

    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o660)
    except OSError as exc:
        raise DailyTelegramTransferBudgetUnavailable("Cannot open shared fingerprint transfer ledger") from exc

    wait_seconds = 0.0
    try:
        with os.fdopen(lock_fd, "r+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            now = datetime.now().astimezone()
            now_seconds = now.timestamp()
            day_key = now.date().isoformat()
            next_midnight = datetime.combine(
                now.date() + timedelta(days=1), datetime_time.min, tzinfo=now.tzinfo,
            )
            day_end = next_midnight.timestamp()

            previous_date, previous_bytes, next_allowed_at = _read_ledger(ledger_path, day_key, now_seconds)

            used_today = previous_bytes if previous_date == day_key else 0
            scheduled_at = max(now_seconds, float(next_allowed_at))
            transfer_seconds = byte_count / rate
            if scheduled_at + transfer_seconds > day_end:
                raise DailyTelegramTransferBudgetExceeded(
                    "Telegram fingerprint daily transfer window is exhausted"
                )
            if used_today + byte_count > daily_limit:
                raise DailyTelegramTransferBudgetExceeded(
                    f"Telegram fingerprint daily transfer budget exhausted ({used_today}/{daily_limit} bytes)"
                )

            state = {
                "date": day_key,
                "bytes_reserved": used_today + byte_count,
                "next_allowed_at": scheduled_at + transfer_seconds,
            }
            _write_ledger_atomically(ledger_path, state)
            wait_seconds = max(0.0, scheduled_at - now_seconds)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise DailyTelegramTransferBudgetUnavailable("Cannot lock shared fingerprint transfer ledger") from exc

    if wait_seconds > 0:
        time.sleep(wait_seconds)
    return wait_seconds


def refund_telegram_fingerprint_bytes(
    byte_count: int,
    *,
    max_bytes_per_second: int | None = None,
    allow_rate_above_configured: bool = False,
) -> None:
    """Release a reservation for a request answered with our explicit 425.

    That response carries no media bytes, so charging it as transfer would
    overstate both the per-job ledger and the shared daily cap.  Other failures
    keep their reservation on purpose (the process may have crashed mid-read).
    """
    byte_count, _daily_limit, _configured_rate, override_rate = _budget_settings(
        byte_count, max_bytes_per_second)
    if allow_rate_above_configured:
        rate = override_rate
    else:
        rate = min(_configured_rate, override_rate)
    ledger_path = _resolve_ledger_path()
    lock_path = ledger_path.with_suffix(ledger_path.suffix + ".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o660)
    try:
        with os.fdopen(lock_fd, "r+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            now = datetime.now().astimezone()
            now_seconds = now.timestamp()
            day_key = now.date().isoformat()
            previous_date, previous_bytes, next_allowed_at = _read_ledger(
                ledger_path, day_key, now_seconds)
            if previous_date != day_key:
                return
            _write_ledger_atomically(ledger_path, {
                "date": day_key,
                "bytes_reserved": max(0, int(previous_bytes) - int(byte_count)),
                "next_allowed_at": max(now_seconds,
                                        float(next_allowed_at) - byte_count / rate),
            })
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise DailyTelegramTransferBudgetUnavailable(
            "Cannot lock shared fingerprint transfer ledger") from exc


def _budget_settings(byte_count, max_bytes_per_second) -> tuple[int, int, int, int]:
    """Validate budget env settings and the request; return (bytes, daily limit, configured rate, override rate)."""
    try:
        byte_count = int(byte_count)
        daily_limit = int(os.environ.get(
            "TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET",
            str(DEFAULT_DAILY_BYTE_BUDGET),
        ))
        configured_rate = int(os.environ.get(
            "TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND",
            str(DEFAULT_MAX_BYTES_PER_SECOND),
        ))
        override_rate = int(max_bytes_per_second) if max_bytes_per_second is not None else configured_rate
    except (TypeError, ValueError) as exc:
        raise DailyTelegramTransferBudgetUnavailable("Invalid fingerprint transfer budget configuration") from exc
    if byte_count <= 0 or daily_limit <= 0 or configured_rate <= 0 or override_rate <= 0:
        raise DailyTelegramTransferBudgetUnavailable("Fingerprint transfer budgets must be positive")
    return byte_count, daily_limit, configured_rate, override_rate


def _read_ledger(ledger_path: Path, day_key: str, now_seconds: float) -> tuple:
    """Return (date, bytes reserved, next allowed time); a missing ledger starts empty."""
    try:
        with ledger_path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
        if not isinstance(state, dict):
            raise ValueError("ledger root is not an object")
        previous_date = state.get("date")
        previous_bytes = state.get("bytes_reserved", 0)
        next_allowed_at = state.get("next_allowed_at", now_seconds)
        if (not isinstance(previous_date, str)
                or type(previous_bytes) is not int or previous_bytes < 0
                or type(next_allowed_at) not in (int, float)):
            raise ValueError("ledger fields are invalid")
    except FileNotFoundError:
        return day_key, 0, now_seconds
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise DailyTelegramTransferBudgetUnavailable("Shared fingerprint transfer ledger is invalid") from exc
    return previous_date, previous_bytes, next_allowed_at


def _write_ledger_atomically(ledger_path: Path, state: dict) -> None:
    try:
        fd, temporary = tempfile.mkstemp(prefix="telegram-transfer-", dir=ledger_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, ledger_path)
            directory_fd = os.open(ledger_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError as exc:
        raise DailyTelegramTransferBudgetUnavailable("Cannot update shared fingerprint transfer ledger") from exc


def budget_usage(*, now: datetime | None = None) -> dict:
    """Read today's shared transfer ledger without reserving or waiting.

    The panel needs the number the pipeline is spending against, and the only
    other way to see it was to read the ledger file by hand. This never charges,
    never locks for long, and reports a damaged ledger as unavailable instead of
    pretending nothing was spent.
    """
    current = now or datetime.now().astimezone()
    day_key = current.date().isoformat()
    try:
        daily_limit = int(os.environ.get("TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET",
                                         str(DEFAULT_DAILY_BYTE_BUDGET)))
        rate = int(os.environ.get("TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND",
                                  str(DEFAULT_MAX_BYTES_PER_SECOND)))
    except (TypeError, ValueError):
        return {"available": False, "reason": "invalid_configuration"}
    ledger_path = _resolve_ledger_path()
    try:
        previous_date, previous_bytes, next_allowed_at = _read_ledger(
            ledger_path, day_key, current.timestamp())
    except DailyTelegramTransferBudgetUnavailable:
        return {"available": False, "reason": "ledger_unreadable", "day": day_key}
    used = previous_bytes if previous_date == day_key else 0
    remaining = max(0, daily_limit - used)
    return {
        "available": True,
        "day": day_key,
        "bytes_reserved": int(used),
        "daily_limit": int(daily_limit),
        "remaining_bytes": int(remaining),
        "percent_used": round(100.0 * used / daily_limit, 2) if daily_limit else None,
        "bytes_per_second": int(rate),
        "next_allowed_at": (datetime.fromtimestamp(float(next_allowed_at), tz=current.tzinfo)
                            .isoformat(timespec="seconds") if next_allowed_at else None),
        "resets_at": datetime.fromtimestamp(next_daily_reset_timestamp(current),
                                            tz=current.tzinfo).isoformat(timespec="seconds"),
    }
