"""view71: a durable, self-expiring cohort gate for the MP4 byte-order view.

``MP4_VIEW_ENABLED`` is a single, process-global switch (``resolver.playback_view``).  That is too
blunt to run the view as a bounded trial: switched on, every session that names itself qualifies at
once, and switched off, whether the change reaches a running process depends on whoever flipped it.
This module adds the scope the P0 review (``view70/HOLD``) found missing -- a *narrowing* layer that
sits on top of the switch and is inert when it is not configured:

* selection by a trusted, paired-device identifier only -- the ``device_id`` a client session was
  authenticated with (``common.client_auth``), never a user agent, a client-chosen ``X-Playback-
  Session-Id`` or a socket address;
* a fixed UTC deadline and a hard cap on distinct new sessions, evaluated against wall-clock time,
  so expiry holds across a process restart and never depends on a worker or timer that started the
  trial -- the gate lives in the resolver request path itself, not in whoever configured it;
* an immediate stop for NEW sessions: an already-bound session keeps the byte order it was served
  (that invariant lives in ``resolver.playback_view``), and this gate only refuses to *start* one.

Fail closed by construction: an absent, unreadable, corrupt or incomplete configuration authorises
nothing, and a device or session the operator has not named is served the stored file.  Nothing here
turns the mechanism on -- ``MP4_VIEW_ENABLED`` remains the master gate; the cohort only decides which
devices may *begin* a view while that gate happens to be open, so an unconfigured install behaves
exactly as it did before this module existed.

The configuration is a small JSON document on the persistent data volume, delivered through the
maintained compose stack (see ``CONFIGURATION.md``); the resolved ``granted`` map is written back to
the same file so the hard cap survives a restart.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

FLAG_COHORT_PATH = "MP4_VIEW_COHORT_PATH"
DEFAULT_COHORT_PATH = "/data/cache/mp4-view-cohort.json"

#: Version tag of the cohort document; anything else is refused (fail closed).
_VERSION = 1
#: How long a parsed cohort is trusted from the in-process cache before the file is read again.  A stop
#: or allow-list edit is observed within this window; the master ``MP4_VIEW_ENABLED`` recreate is instant.
_CACHE_SECONDS = 5.0
#: A granted session is remembered for at most this long past ``now`` so the durable cap cannot grow
#: without bound; an ongoing session extends its own representation via the binding ledger, not here.
_GRANT_TTL_SECONDS = 6 * 3600.0
#: Cap on stored grant keys, purely to bound the file; the hard cap on concurrent grants is ``max_new_sessions``.
_MAX_GRANT_KEYS = 8192
_LOCK_WAIT_SECONDS = 0.25
#: Every reason the gate answers with, so a caller can tally a fixed vocabulary and a broken name
#: cannot widen a log line.
COHORT_REASONS = frozenset({
    "allow",           # a device the operator named, inside the window and below the cap
    "off",             # no cohort configured, or the cohort is disabled: the gate is inert
    "no-device",       # the request carried no trusted paired-device identifier
    "not-allowed",     # the device is not in the cohort allow-list
    "deadline",        # the fixed UTC deadline has passed
    "stopped",         # the operator set stop_new_sessions
    "limit",           # max_new_sessions new sessions are already granted
    "bad-data",        # the document was unreadable, corrupt or incomplete: refuse everything
})

_DEVICE_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_HEX32_RE = re.compile(r"[0-9a-f]{32}")
_LOCAL_LOCK = threading.Lock()


class CohortError(RuntimeError):
    """The cohort document could not be read or written; the caller must fail closed."""


def _now() -> float:
    return time.time()


def cohort_path() -> Path:
    raw = (os.getenv(FLAG_COHORT_PATH) or "").strip()
    return Path(raw) if raw else Path(DEFAULT_COHORT_PATH)


def _hash(*parts: object) -> str:
    h = hashlib.sha256()
    h.update(b"adult-hub-mp4-view-cohort-v1\x00")
    for part in parts:
        encoded = str(part).encode("utf-8", "surrogatepass")
        h.update(len(encoded).to_bytes(4, "big"))
        h.update(encoded)
    return h.hexdigest()[:32]


def _session_grant_key(device_id: str, session_id: str) -> str:
    """A grant is scoped to one device's one playback session; no raw id is ever stored."""
    return _hash("grant", device_id, session_id)


def _parse_utc(value: object) -> Optional[float]:
    """Seconds-since-epoch for an ISO-8601 instant, or ``None`` meaning "no deadline".

    ``None``/empty is a valid, deliberate "no expiry"; any other unparseable value raises so a typo in a
    deadline is treated as bad data (fail closed) rather than as the safe-looking absence of one.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise CohortError("cohort deadline is not a string")
    text = value.strip()
    if not text:
        return None
    normalised = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        stamp = datetime.fromisoformat(normalised)
    except ValueError as exc:
        raise CohortError(f"cohort deadline is not ISO-8601: {value!r}") from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _validate(policy: Any) -> dict[str, Any]:
    """The one normalised policy the gate trusts, or raise.  Missing/extra fields are bad data."""
    if not isinstance(policy, dict) or type(policy.get("v")) is not int or policy.get("v") != _VERSION:
        raise CohortError("cohort document has an unsupported version")
    if not isinstance(policy.get("enabled"), bool):
        raise CohortError("cohort enabled flag is missing")
    if not isinstance(policy.get("stop_new_sessions"), bool):
        raise CohortError("cohort stop_new_sessions flag is missing")
    max_new = policy.get("max_new_sessions")
    if type(max_new) is not int or max_new < 0:
        raise CohortError("cohort max_new_sessions is not a non-negative integer")
    allow = policy.get("allow_devices")
    if not isinstance(allow, list) or any(not _DEVICE_ID_RE.fullmatch(d) for d in allow):
        raise CohortError("cohort allow_devices is malformed")
    granted = policy.get("granted", {})
    if not isinstance(granted, dict):
        raise CohortError("cohort granted map is malformed")
    return {
        "enabled": policy["enabled"],
        "stop_new_sessions": policy["stop_new_sessions"],
        "max_new_sessions": max_new,
        "allow_devices": set(allow),
        "deadline": _parse_utc(policy.get("deadline_utc")),
        "granted": granted,
    }


def _read_locked(path: Path) -> Optional[dict[str, Any]]:
    """The parsed cohort, or ``None`` when no cohort is configured (missing file).  Corrupt raises."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CohortError(f"cohort document unreadable: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CohortError(f"cohort document corrupt: {exc}") from exc
    return _validate(payload)


def _prune_grants(granted: dict, now: float, deadline: Optional[float]) -> dict:
    """Keep grants still live for the cap; a deadline shortens every horizon to itself."""
    floor = now
    cap = deadline if deadline is not None else math.inf
    live: dict[str, float] = {}
    for key, expires in granted.items():
        if (not isinstance(key, str) or not _HEX32_RE.fullmatch(key)
                or not isinstance(expires, (int, float)) or isinstance(expires, bool)
                or not math.isfinite(float(expires))):
            raise CohortError("cohort grant record is invalid")
        horizon = min(float(expires), cap)
        if horizon > floor:
            live[key] = horizon
    return live


def _decide(policy: dict[str, Any], live: dict[str, float], device_id: Optional[str],
            session_id: Optional[str], now: float) -> tuple[bool, str]:
    """The single reason the gate answers with, given a validated policy and its live grants."""
    if not policy["enabled"]:
        return False, "off"
    if not device_id or not session_id:
        return False, "no-device"
    if device_id not in policy["allow_devices"]:
        return False, "not-allowed"
    if policy["deadline"] is not None and now >= policy["deadline"]:
        return False, "deadline"
    if policy["stop_new_sessions"]:
        return False, "stopped"
    key = _session_grant_key(device_id, session_id)
    if key in live:
        return True, "allow"
    if len(live) >= policy["max_new_sessions"]:
        return False, "limit"
    return True, "allow"


def _load(path: Path, now: float) -> Optional[tuple[dict[str, Any], dict[str, float]]]:
    """A validated policy with its live grants, or ``None`` when no cohort is configured.

    Raises :class:`CohortError` on anything malformed, so a caller that must fail closed can tell a
    deliberate "off" (None) from a broken configuration.
    """
    policy = _read_locked(path)
    if policy is None:
        return None
    return policy, _prune_grants(policy["granted"], now, policy["deadline"])


def _lock_fd(path: Path) -> int:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CohortError(f"cohort directory unavailable: {exc}") from exc
    lock_path = path.with_name(path.name + ".lock")
    try:
        return os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o660)
    except OSError as exc:
        raise CohortError(f"cohort lock unavailable: {exc}") from exc


def _acquire(fd: int, *, exclusive: bool) -> None:
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise CohortError("cohort document is busy") from None
            time.sleep(0.01)
        except OSError as exc:
            os.close(fd)
            raise CohortError(f"cohort lock failed: {exc}") from exc


def _release(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _write_locked(path: Path, policy: dict[str, Any], granted: dict[str, float]) -> None:
    """Persist the policy with its updated grants, atomically and durably, never the raw ids."""
    body = {
        "v": _VERSION,
        "enabled": policy["enabled"],
        "deadline_utc": policy.get("_deadline_raw"),
        "max_new_sessions": policy["max_new_sessions"],
        "stop_new_sessions": policy["stop_new_sessions"],
        "allow_devices": sorted(policy["allow_devices"]),
        "granted": dict(granted),
    }
    payload = json.dumps(body, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".mp4-view-cohort-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError as exc:
            raise CohortError(f"cohort directory unreadable: {exc}") from exc
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except CohortError:
        raise
    except OSError as exc:
        raise CohortError(f"cohort document write failed: {exc}") from exc
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# --- in-process cache: a hot playback Range read must not stat or read a file every time.  The cache
# holds the parsed policy and, for a deny, needs no disk; only a genuine grant writes (see grant).
# ``_FAILED`` distinguishes a cached read/parse failure (fail closed) from ``None`` (no file -> off).
_FAILED = object()
_CACHE: dict[str, Any] = {"path": None, "at": 0.0, "entry": None}


def _cached(path: Path, now: float) -> tuple[bool, Any]:
    """(fresh, loaded).  ``fresh`` is False when the caller must consult the file itself."""
    with _LOCAL_LOCK:
        if _CACHE["path"] == str(path) and 0.0 <= now - _CACHE["at"] < _CACHE_SECONDS:
            return True, _CACHE["entry"]
    return False, None


def _remember(path: Path, entry: Any, now: float) -> None:
    with _LOCAL_LOCK:
        _CACHE["path"] = str(path)
        _CACHE["at"] = now
        _CACHE["entry"] = entry


def _invalidate_locked() -> None:
    _CACHE["path"] = None
    _CACHE["at"] = 0.0
    _CACHE["entry"] = None


def _invalidate() -> None:
    with _LOCAL_LOCK:
        _invalidate_locked()


def evaluate(device_id: Optional[str], session_id: Optional[str], *,
             now: Optional[float] = None, path: Optional[Path] = None) -> tuple[bool, str]:
    """Whether a NEW view binding may start for this device/session right now.  Read-only.

    ``off`` (nothing configured) is the normal answer of an untouched install; the caller treats it
    exactly as it treated a closed ``MP4_VIEW_ENABLED``.  Only ``allow`` authorises a new binding.
    """
    moment = _now() if now is None else float(now)
    resolved = cohort_path() if path is None else Path(path)
    fresh, entry = _cached(resolved, moment)
    if not fresh:
        try:
            entry = _load(resolved, moment)
        except CohortError:
            _remember(resolved, _FAILED, moment)
            return False, "bad-data"
        _remember(resolved, entry, moment)
    if entry is _FAILED:
        return False, "bad-data"
    if entry is None:
        return False, "off"
    policy, live = entry
    try:
        return _decide(policy, live, device_id, session_id, moment)
    except CohortError:
        return False, "bad-data"


def grant_new_session(device_id: Optional[str], session_id: Optional[str], *,
                      now: Optional[float] = None, path: Optional[Path] = None) -> tuple[bool, str]:
    """The gate the request path calls: ``evaluate`` plus, on ``allow``, a durable grant of the slot.

    Writing the grant is what makes ``max_new_sessions`` hold across a restart, so it is done under an
    exclusive lock by re-reading the file (the in-process cache can be behind another resolver).  A slot
    already held for this device/session is renewed by :func:`evaluate`, never double-counted.
    """
    moment = _now() if now is None else float(now)
    resolved = cohort_path() if path is None else Path(path)
    allowed, reason = evaluate(device_id, session_id, now=moment, path=resolved)
    if reason == "allow" and device_id and session_id:
        try:
            allowed, reason = _record_grant(resolved, device_id, session_id, moment)
        except CohortError:
            return False, "bad-data"
    return allowed, reason


def _record_grant(path: Path, device_id: str, session_id: str, now: float) -> tuple[bool, str]:
    key = _session_grant_key(device_id, session_id)
    with _LOCAL_LOCK:
        fd = _lock_fd(path)
        try:
            _acquire(fd, exclusive=True)
            try:
                policy = _read_locked(path)
                if policy is None:
                    return False, "off"
                live = _prune_grants(policy["granted"], now, policy["deadline"])
                allowed, reason = _decide(policy, live, device_id, session_id, now)
                if not allowed or key in live:
                    return allowed, reason
                horizon = min(now + _GRANT_TTL_SECONDS,
                              policy["deadline"] if policy["deadline"] is not None else math.inf)
                if horizon <= now:
                    return False, "deadline"
                live[key] = horizon
                if len(live) > _MAX_GRANT_KEYS:
                    for oldest in sorted(live, key=live.get)[: len(live) - _MAX_GRANT_KEYS]:
                        del live[oldest]
                policy["_deadline_raw"] = _iso_deadline(policy["deadline"])
                _write_locked(path, policy, live)
                _invalidate_locked()
                return allowed, reason
            finally:
                _release(fd)
        except CohortError:
            raise


def _iso_deadline(seconds: Optional[float]) -> Optional[str]:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cohort_configured() -> bool:
    """Whether any cohort is present at all -- so the master gate can report scope without a decision."""
    allowed, reason = evaluate(None, None)
    return reason not in ("off", "bad-data")


def clear_cache() -> None:
    """Test seam: drop the in-process cohort cache so the next read reopens the file."""
    _invalidate()
