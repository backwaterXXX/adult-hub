"""Durable per-playback-session representation bindings for the MP4 view.

A viewer that was handed view bytes must never be moved to stored bytes (or the other way round) by a
restart or by RAM pressure, even when its client sends no ``If-Range``.  The binding is a tiny opaque
record: ``identity`` or the view digest, keyed by hashed session/file identity, valid for one playback
session lifetime and stored in an atomically replaced JSON ledger on the persistent data volume --
the same pattern as the playback-activity and transfer-budget ledgers.  No raw session id, channel or
file key is written, and failure to read or write is reported to the caller so serving can fail closed.

Two rules keep "one playback session lifetime" true for a session that is still reading (ttl38).  A
record whose horizon is running down is extended by :func:`renew`, asked for only when
:func:`renewal_due` says the extension is needed, so one long stream amortises its writes instead of
paying one per request.  A record whose horizon has passed but which is still inside
:data:`LAPSE_GRACE_SECONDS` is reported as a binding that lapsed rather than as the absence of one,
because the byte order a viewer was served does not change when a clock passes.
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
from pathlib import Path
from typing import Optional

FLAG_BINDING_PATH = "MP4_VIEW_BINDING_PATH"
FLAG_BINDING_TTL = "MP4_VIEW_BINDING_TTL_SECONDS"
DEFAULT_BINDING_PATH = "/data/cache/mp4-view-bindings.json"
DEFAULT_BINDING_TTL_SECONDS = 6 * 3600.0
MIN_BINDING_TTL_SECONDS = 0.05
MAX_BINDING_TTL_SECONDS = 7 * 24 * 3600.0
#: Fraction of its lifetime a record may still have before an active session is allowed to extend it.
#: One write per (1 - ratio) * TTL of continued playback, so the six-hour default costs one long stream
#: at most one durable write every three hours (ttl38).
RENEW_REMAINING_RATIO = 0.5
#: How long past its horizon a record is still read back as a lapsed binding rather than as nothing at
#: all.  Without it a session that paused longer than the TTL would be answered from a guess.
LAPSE_GRACE_SECONDS = 6 * 3600.0
MAX_ENTRIES = 8192
_LOCK_WAIT_SECONDS = 0.25
_VERSION = 1
_DIGEST_RE = re.compile(r"[0-9a-f]{16}")
_KEY_RE = re.compile(r"[0-9a-f]{32}")
_LOCAL_LOCK = threading.Lock()


class BindingStoreError(RuntimeError):
    """The durable ledger could not be read or written; callers must fail closed."""


def _now() -> float:
    return time.time()


def binding_ttl_seconds() -> float:
    raw = (os.getenv(FLAG_BINDING_TTL) or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if MIN_BINDING_TTL_SECONDS <= value <= MAX_BINDING_TTL_SECONDS:
            return value
    return DEFAULT_BINDING_TTL_SECONDS


def binding_path() -> Path:
    raw = (os.getenv(FLAG_BINDING_PATH) or "").strip()
    return Path(raw) if raw else Path(DEFAULT_BINDING_PATH)


def renewal_due(expires: float, now: float) -> bool:
    """Whether a live record has to be extended so an active session cannot outlive it.

    Pure arithmetic on two clocks, so the write-amortisation rule is testable without a ledger: a record
    is renewable once less than ``RENEW_REMAINING_RATIO`` of its lifetime remains, which is why a
    six-hour binding costs a continuously reading session one durable write every three hours.
    """
    remaining = float(expires) - float(now)
    return remaining < binding_ttl_seconds() * RENEW_REMAINING_RATIO


def _hash(*parts: object) -> str:
    h = hashlib.sha256()
    h.update(b"adult-hub-mp4-view-binding-v1\x00")
    for part in parts:
        encoded = str(part).encode("utf-8", "surrogatepass")
        h.update(len(encoded).to_bytes(4, "big"))
        h.update(encoded)
    return h.hexdigest()[:32]


def scope_key(session_id: str, ref: str, total: int) -> str:
    return _hash("scope", session_id, ref, int(total))


def file_key_hash(ref: str, file_key: str, total: int) -> str:
    return _hash("file", ref, file_key, int(total))


def _valid_repr(value: object) -> bool:
    return value == "identity" or (isinstance(value, str) and bool(_DIGEST_RE.fullmatch(value)))


def _lock(path: Path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BindingStoreError(f"binding directory unavailable: {exc}") from exc
    lock_path = path.with_name(path.name + ".lock")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o660)
    except OSError as exc:
        raise BindingStoreError(f"binding lock unavailable: {exc}") from exc
    return fd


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
                raise BindingStoreError("binding ledger is busy") from None
            time.sleep(0.01)
        except OSError as exc:
            os.close(fd)
            raise BindingStoreError(f"binding lock failed: {exc}") from exc


def _release(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _record_entry(file_hash: object, record: object) -> tuple[str, float]:
    """The ``(representation, expiry)`` one ledger line is allowed to carry.

    Split out of :func:`_read_locked` only so the ledger walk stays inside the complexity budget; every
    check runs in the same order, on the same values, before any entry is trusted.
    """
    if (not isinstance(file_hash, str) or not _KEY_RE.fullmatch(file_hash)
            or not isinstance(record, list)
            or len(record) != 2 or not _valid_repr(record[0])):
        raise BindingStoreError("binding ledger record is invalid")
    expires = record[1]
    if (not isinstance(expires, (int, float)) or isinstance(expires, bool)
            or not math.isfinite(float(expires))):
        raise BindingStoreError("binding ledger expiry is invalid")
    return record[0], float(expires)


def _read_locked(path: Path) -> dict:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise BindingStoreError(f"binding ledger unreadable: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BindingStoreError(f"binding ledger corrupt: {exc}") from exc
    if (not isinstance(payload, dict) or type(payload.get("v")) is not int
            or payload.get("v") != _VERSION or set(payload) != {"v", "scopes"}):
        raise BindingStoreError("binding ledger has an unsupported shape")
    scopes = payload.get("scopes")
    if not isinstance(scopes, dict):
        raise BindingStoreError("binding ledger has no scope map")
    parsed: dict[str, dict[str, list]] = {}
    for scope, files in scopes.items():
        if (not isinstance(scope, str) or not _KEY_RE.fullmatch(scope)
                or not isinstance(files, dict)):
            raise BindingStoreError("binding ledger scope entry is invalid")
        clean: dict[str, list] = {}
        for file_hash, record in files.items():
            representation, expires = _record_entry(file_hash, record)
            clean[file_hash] = [representation, expires]
        parsed[scope] = clean
    return parsed


def _prune(scopes: dict[str, dict[str, list]], now: float) -> None:
    """Drop the records past their grace period; a record that only just lapsed is still evidence."""
    cutoff = now - LAPSE_GRACE_SECONDS
    for scope in list(scopes):
        files = scopes[scope]
        for file_hash in list(files):
            if files[file_hash][1] <= cutoff:
                del files[file_hash]
        if not files:
            del scopes[scope]


def _trim(scopes: dict[str, dict[str, list]], keep: Optional[tuple[str, str]] = None) -> None:
    total = sum(len(files) for files in scopes.values())
    if total <= MAX_ENTRIES:
        return
    rows = [(record[1], scope, file_hash)
            for scope, files in scopes.items()
            for file_hash, record in files.items()
            if (scope, file_hash) != keep]
    rows.sort()
    drop = min(total - MAX_ENTRIES, len(rows))
    for _expires, scope, file_hash in rows[:drop]:
        files = scopes.get(scope)
        if files is not None:
            files.pop(file_hash, None)
            if not files:
                scopes.pop(scope, None)


def _write_locked(path: Path, scopes: dict[str, dict[str, list]]) -> None:
    payload = json.dumps({"v": _VERSION, "scopes": scopes},
                         ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".mp4-view-bindings-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError as exc:
            raise BindingStoreError(f"binding directory unreadable: {exc}") from exc
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BindingStoreError:
        raise
    except OSError as exc:
        raise BindingStoreError(f"binding ledger write failed: {exc}") from exc
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def load_scope_records(scope: str, *, now: Optional[float] = None,
                       include_lapsed: bool = False) -> dict[str, tuple[str, float]]:
    """Bindings for one scope as ``file_hash -> (representation, expires_at)``.

    Only live records by default.  ``include_lapsed`` also returns the ones inside
    :data:`LAPSE_GRACE_SECONDS`, which the serving path has to be able to tell apart from a missing
    record: a viewer whose binding merely lapsed was still handed those bytes (ttl38).
    """
    moment = _now() if now is None else float(now)
    path = binding_path()
    with _LOCAL_LOCK:
        fd = _lock(path)
        try:
            _acquire(fd, exclusive=False)
            try:
                scopes = _read_locked(path)
            finally:
                _release(fd)
        except BindingStoreError:
            raise
        except OSError as exc:
            raise BindingStoreError(f"binding ledger read failed: {exc}") from exc
    floor = moment - (LAPSE_GRACE_SECONDS if include_lapsed else 0.0)
    ents = scopes.get(scope, {})
    return {file_hash: (record[0], float(record[1]))
            for file_hash, record in ents.items() if record[1] > floor}


def load_scope(scope: str, *, now: Optional[float] = None) -> dict[str, str]:
    """Live bindings for one (session, ref, total) scope as ``file_hash -> representation``."""
    records = load_scope_records(scope, now=now)
    return {file_hash: record[0] for file_hash, record in records.items()}


def bind(scope: str, file_hash: str, representation: str, *,
         now: Optional[float] = None) -> float:
    """Record ``representation`` for one file in a session scope, atomically and durably.

    Returns the record's expiry.  A repeated identical *live* binding keeps its original expiry, so the
    ledger is not rewritten by every request of one stream; a binding whose horizon had passed is given
    a fresh one, because the caller is stating the fact again right now (ttl38).
    """
    if not _valid_repr(representation):
        raise BindingStoreError("invalid representation binding")
    moment = _now() if now is None else float(now)
    expires = moment + binding_ttl_seconds()
    path = binding_path()
    with _LOCAL_LOCK:
        fd = _lock(path)
        try:
            _acquire(fd, exclusive=True)
            try:
                scopes = _read_locked(path)
                _prune(scopes, moment)
                files = scopes.setdefault(scope, {})
                current = files.get(file_hash)
                if current is not None and current[0] == representation and current[1] > moment:
                    return float(current[1])
                files[file_hash] = [representation, expires]
                _trim(scopes, (scope, file_hash))
                _write_locked(path, scopes)
                return expires
            finally:
                _release(fd)
        except BindingStoreError:
            raise
        except OSError as exc:
            raise BindingStoreError(f"binding ledger update failed: {exc}") from exc


def renew(scope: str, file_hash: str, representation: str, *,
          now: Optional[float] = None) -> Optional[float]:
    """Extend the horizon of a record a session is still using; ``None`` when nothing was written.

    This is the only way a playback session longer than one TTL keeps the representation it was handed,
    so it is asked for by :func:`renewal_due` and not per request.  The three answers the ledger can
    give are kept apart deliberately: a record that is still comfortably live is left alone and costs no
    write, a missing or lapsed record of the same representation is (re)installed for a fresh lifetime,
    and a record that names a *different* representation is not touched here -- arbitrating that
    contradiction belongs to the caller's binding rules, not to a refresh.
    """
    if not _valid_repr(representation):
        raise BindingStoreError("invalid representation binding")
    moment = _now() if now is None else float(now)
    expires = moment + binding_ttl_seconds()
    path = binding_path()
    with _LOCAL_LOCK:
        fd = _lock(path)
        try:
            _acquire(fd, exclusive=True)
            try:
                scopes = _read_locked(path)
                _prune(scopes, moment)
                current = scopes.get(scope, {}).get(file_hash)
                if current is not None and current[0] != representation:
                    return None
                if current is not None and not renewal_due(float(current[1]), moment):
                    return None
                scopes.setdefault(scope, {})[file_hash] = [representation, expires]
                _trim(scopes, (scope, file_hash))
                _write_locked(path, scopes)
                return expires
            finally:
                _release(fd)
        except BindingStoreError:
            raise
        except OSError as exc:
            raise BindingStoreError(f"binding ledger renewal failed: {exc}") from exc


def forget(scope: str, file_hash: str, *, now: Optional[float] = None) -> None:
    """Remove one binding if present; a missing ledger is already forgotten."""
    moment = _now() if now is None else float(now)
    path = binding_path()
    with _LOCAL_LOCK:
        fd = _lock(path)
        try:
            _acquire(fd, exclusive=True)
            try:
                scopes = _read_locked(path)
                files = scopes.get(scope)
                if files is None or file_hash not in files:
                    _prune(scopes, moment)
                    return
                files.pop(file_hash, None)
                if not files:
                    scopes.pop(scope, None)
                _prune(scopes, moment)
                _write_locked(path, scopes)
            finally:
                _release(fd)
        except BindingStoreError:
            raise
        except OSError as exc:
            raise BindingStoreError(f"binding ledger forget failed: {exc}") from exc


def clear() -> None:
    """Test seam: remove every durable binding under the currently configured path."""
    path = binding_path()
    with _LOCAL_LOCK:
        fd = _lock(path)
        try:
            _acquire(fd, exclusive=True)
            try:
                _write_locked(path, {})
            finally:
                _release(fd)
        except BindingStoreError:
            raise
        except OSError as exc:
            raise BindingStoreError(f"binding ledger clear failed: {exc}") from exc
