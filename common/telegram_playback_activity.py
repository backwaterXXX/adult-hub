"""Cross-process leases for active Telegram playback streams.

The resolver and its pHash subprocesses share ``/data``. A short file lease
lets background work yield while a real Telegram playback request is open,
without relying on optional playback diagnostics.

Only trusted server routes may create a playback lease.  A finished lease is
kept for a short grace period so a seek or the next HTTP Range of the same
player does not open an unprotected gap; after that it expires like any other
stale entry.  A handle that was ended on purpose never comes back: heartbeats
run in worker threads that cancellation cannot stop, so the stop has to win.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_PATH = "/data/cache/active-telegram-playbacks.json"
LEASE_SECONDS = 90
GRACE_SECONDS = 5.0
ERROR_GRACE_SECONDS = 30.0
LOCK_TIMEOUT_SECONDS = 0.5
RETIRED_LIMIT = 2048
_READ_ERROR_SINCE: dict[str, float] = {}
_RETIRED: OrderedDict[str, float] = OrderedDict()
_RETIRED_LOCK = threading.Lock()



def _env_seconds(name: str, default: float, minimum: float, maximum: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value < minimum or value > maximum:
        return default
    return value


def lease_seconds() -> float:
    """Lifetime of an actively refreshed lease (bounded, env-tunable)."""
    return _env_seconds("TELEGRAM_PLAYBACK_LEASE_SECONDS", float(LEASE_SECONDS), 5.0, 900.0)


def grace_seconds() -> float:
    """Short protection kept after a stream ends (for seek/Range gaps)."""
    return _env_seconds("TELEGRAM_PLAYBACK_GRACE_SECONDS", GRACE_SECONDS, 0.0, 60.0)


def error_grace_seconds() -> float:
    """Bounded fail-closed window when the ledger itself cannot be read."""
    return _env_seconds("TELEGRAM_PLAYBACK_ERROR_GRACE_SECONDS", ERROR_GRACE_SECONDS, 1.0, 300.0)


def _now() -> float:
    return time.time()


def _paths() -> tuple[Path, Path]:
    path = Path(os.environ.get("TELEGRAM_PLAYBACK_ACTIVITY_PATH", DEFAULT_PATH))
    return path, path.with_suffix(path.suffix + ".lock")


def _read(path: Path, now: float) -> dict[str, float]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("invalid playback activity file")
        return {str(key): float(expiry) for key, expiry in raw.items()
                if isinstance(expiry, (int, float)) and not isinstance(expiry, bool)
                and expiry > now}
    except FileNotFoundError:
        return {}


def _lock_with_deadline(lock_file) -> None:
    """Never block a worker thread or the event loop forever on a stuck lock."""
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise TimeoutError("playback activity ledger lock is busy")
            time.sleep(0.01)


def _update(mutator):
    path, lock_path = _paths()
    path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        _lock_with_deadline(lock)
        try:
            now = _now()
            try:
                entries = _read(path, now)
            except (OSError, ValueError, json.JSONDecodeError):
                # A writer repairs a corrupt ledger by replacing it with a valid
                # empty/updated map; this also lets a new playback restore protection.
                entries = {}
            result = mutator(entries, now)
            fd, temporary = tempfile.mkstemp(prefix="telegram-playback-", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    json.dump(entries, output, separators=(",", ":"))
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            return result
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _mark_retired(handle: str, now: float) -> None:
    """Remember an explicit stop long enough to outlive its in-flight heartbeat."""
    with _RETIRED_LOCK:
        _RETIRED[handle] = now + lease_seconds()
        _RETIRED.move_to_end(handle)
        while len(_RETIRED) > RETIRED_LIMIT:
            _RETIRED.popitem(last=False)


def _is_retired(handle: str, now: float) -> bool:
    with _RETIRED_LOCK:
        deadline = _RETIRED.get(handle)
        if deadline is None:
            return False
        if deadline <= now:
            _RETIRED.pop(handle, None)
            return False
        return True


def begin_playback() -> str:
    """Register an active playback lease and return its opaque handle."""
    handle = uuid.uuid4().hex
    _update(lambda entries, now: entries.__setitem__(handle, now + lease_seconds()))
    return handle


def refresh_playback(handle: str) -> None:
    """Renew an active playback lease.

    An overdue heartbeat of a stream that never said stop still restores
    protection; a handle that was ended on purpose stays ended.
    """
    if not handle or _is_retired(handle, _now()):
        return
    _update(lambda entries, now: entries.__setitem__(handle, now + lease_seconds()))


def end_playback(handle: str) -> None:
    """Retire a lease, keeping a short grace period for seek/Range gaps.

    Repeated end calls never extend an existing grace period, and ending one
    handle never touches other open sessions.
    """
    if not handle:
        return
    grace = grace_seconds()
    _mark_retired(handle, _now())

    def _retire(entries: dict[str, float], now: float):
        if handle not in entries:
            return
        if grace <= 0:
            entries.pop(handle, None)
        else:
            entries[handle] = min(entries[handle], now + grace)

    _update(_retire)


def has_active_playback() -> bool:
    """Return whether a Telegram stream is active; fail closed on ledger errors."""
    path, lock_path = _paths()
    explicit_path = bool((os.environ.get("TELEGRAM_PLAYBACK_ACTIVITY_PATH") or "").strip())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            # Never block a playback request behind a stuck writer: if the lock
            # cannot be inspected, background work stays conservative.
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                active = bool(_read(path, _now()))
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            _READ_ERROR_SINCE.pop(str(path), None)
            return active
    except Exception:
        logger.debug("Ignored exception in has_active_playback", exc_info=True)
        # A configured ledger that is corrupt, unreadable or locked keeps
        # background work conservative, but only for a bounded window: a
        # permanent failure must not suspend background queues forever.
        if not explicit_path and not path.parent.exists():
            return False
        now = _now()
        key = str(path)
        since = _READ_ERROR_SINCE.setdefault(key, now)
        if now - since < error_grace_seconds():
            return True
        return False
