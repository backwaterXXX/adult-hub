"""Cross-process single-flight coordination for identical server-side pHash work.

The scheduled backfill and the resolver pHash worker can discover the same
Telegram video at the same time.  A per-identity ``flock`` lock ensures only
one of them downloads/decodes the media; the other either reuses the freshly
published fingerprint or defers without losing its durable task.

The mechanism is default-off (``PHASH_DEDUP_ENABLED``).  It intentionally
shares only coordination metadata (identity hash, state, fingerprint/result
summary) and never shares media caches, range ledgers, frame directories or
access permissions between different sources/contexts.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger("common.phash_dedup")

FLAG_ENV = "PHASH_DEDUP_ENABLED"
DIR_ENV = "PHASH_DEDUP_DIR"
WAIT_SECONDS_ENV = "PHASH_DEDUP_WAIT_SECONDS"
POLL_SECONDS_ENV = "PHASH_DEDUP_POLL_SECONDS"
RESULT_TTL_SECONDS_ENV = "PHASH_DEDUP_RESULT_TTL_SECONDS"
ACCESS_CONTEXT_ENV = "PHASH_DEDUP_ACCESS_CONTEXT"

DEFAULT_ROOT = "/data/cache/phash-dedup"
DEFAULT_WAIT_SECONDS = 60.0
DEFAULT_POLL_SECONDS = 0.1
DEFAULT_RESULT_TTL_SECONDS = 600.0

STATE_OWNED = "owned"
STATE_REUSED = "reused"
STATE_DISABLED = "disabled"
STATE_TIMEOUT = "timeout"
STATE_DEFERRED_PLAYBACK = "deferred_playback"
STATE_ABORTED = "aborted"

COUNTER_DEFAULTS = {
    "schema_version": 1,
    "claims_acquired": 0,
    "claims_reused": 0,
    "waits_started": 0,
    "waits_timed_out": 0,
    "waits_aborted": 0,
    "waits_deferred_playback": 0,
    "releases_failed": 0,
    "releases_cancelled": 0,
    "releases_deferred": 0,
    "releases_skipped": 0,
    "results_published": 0,
    "stale_running_recovered": 0,
    "stale_results_ignored": 0,
    "claim_errors": 0,
}

_counter_thread_lock = threading.Lock()


def _env_flag(name: str) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return False
    return raw.strip().lower() == "true"


def enabled() -> bool:
    return _env_flag(FLAG_ENV)


def dedup_root() -> str:
    raw = (os.getenv(DIR_ENV) or DEFAULT_ROOT).strip() or DEFAULT_ROOT
    return os.path.abspath(os.path.expanduser(raw))


def wait_seconds() -> float:
    raw = os.getenv(WAIT_SECONDS_ENV)
    try:
        value = float(raw) if raw is not None else DEFAULT_WAIT_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_WAIT_SECONDS
    return max(0.0, value)


def poll_seconds() -> float:
    raw = os.getenv(POLL_SECONDS_ENV)
    try:
        value = float(raw) if raw is not None else DEFAULT_POLL_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_POLL_SECONDS
    return max(0.005, min(value, 5.0))


def result_ttl_seconds() -> float:
    raw = os.getenv(RESULT_TTL_SECONDS_ENV)
    try:
        value = float(raw) if raw is not None else DEFAULT_RESULT_TTL_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_RESULT_TTL_SECONDS
    return max(0.0, value)


def default_wait_seconds() -> float:
    return wait_seconds()


def default_poll_seconds() -> float:
    return poll_seconds()


def playback_wait_blocked() -> bool:
    try:
        from common import transfer_priority
        return bool(transfer_priority.priority_enabled() and transfer_priority.playback_active())
    except Exception:
        return False


def _normalize_variant(value: Any) -> str:
    text = str(value or "").strip()
    if not text or text.lower() == "original":
        return "original"
    return text


def default_access_context(provider: str) -> str:
    configured = (os.getenv(ACCESS_CONTEXT_ENV) or "").strip()
    if configured:
        return configured
    # Telegram authorization is shared per provider/channel; if a deployment
    # ever adds per-account grants, set the env or pass an explicit context.
    return f"{provider}:channel-authorized"


def provider_from_video_id(video_id: Any) -> str:
    text = str(video_id or "")
    if ":" in text:
        return text.split(":", 1)[0].strip().lower() or "unknown"
    return "unknown"


def build_identity(
    *,
    video_id: Any,
    duration_us: int,
    algorithm_version: str,
    decoder_profile: str,
    variant: Any = "auto",
    provider: Optional[str] = None,
    access_context: Optional[str] = None,
    job_kind: str = "phash",
) -> dict[str, Any]:
    """Build the exact-work key.  Different fields never share an identity."""
    provider_name = (provider or provider_from_video_id(video_id)).strip().lower()
    context = str(access_context).strip() if access_context else default_access_context(provider_name)
    identity = {
        "schema_version": 1,
        "provider": provider_name,
        "video_id": str(video_id),
        "duration_us": int(duration_us),
        "algorithm_version": str(algorithm_version),
        "decoder_profile": str(decoder_profile),
        "job_kind": str(job_kind),
        "variant": _normalize_variant(variant),
        "access_context": context,
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return {"fields": identity, "hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def resolve_variant(
    video_id: str,
    variant: Any = "auto",
    *,
    resolver_url: Optional[str] = None,
) -> tuple[Optional[str], Optional[int]]:
    """Resolve the exact stream variant before taking the claim.

    Pinning the result prevents the owner and any waiter from selecting
    different variants (or querying the variant endpoint twice during a
    download).  ``None`` means the original stream.
    """
    if variant == "auto":
        base = (resolver_url or os.environ.get("RESOLVER_API_URL") or "http://resolver:8090").rstrip("/")
        api_base = base if base.endswith("/admin") else base + "/admin"
        try:
            from common.video_variants import fetch_and_select_best_variant_with_meta
            chosen, original_size = fetch_and_select_best_variant_with_meta(
                api_base, str(video_id), purpose="phash",
            )
            return (str(chosen).strip() if chosen and str(chosen).strip().lower() != "original" else None,
                    int(original_size) if original_size and int(original_size) > 0 else None)
        except Exception:
            logger.debug("Variant resolution failed for %s; pinning original", video_id, exc_info=True)
            return None, None
    if variant is not None and str(variant).strip() and str(variant).strip().lower() != "original":
        return str(variant).strip(), None
    return None, None


def _counter_path(root: str) -> str:
    return os.path.join(root, "counters.json")


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _bump_counter(name: str, delta: int = 1, root: Optional[str] = None) -> None:
    if not name:
        return
    resolved_root = root or dedup_root()
    try:
        os.makedirs(resolved_root, mode=0o700, exist_ok=True)
        lock_path = os.path.join(resolved_root, ".counters.lock")
        with _counter_thread_lock:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                path = _counter_path(resolved_root)
                data = dict(COUNTER_DEFAULTS)
                try:
                    with open(path, "r", encoding="utf-8") as handle:
                        loaded = json.load(handle)
                    if isinstance(loaded, dict):
                        data.update(loaded)
                except (OSError, ValueError):
                    pass
                data[name] = int(data.get(name) or 0) + int(delta)
                _atomic_write_json(path, data)
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
    except Exception:
        logger.debug("Could not update pHash dedup counter %s", name, exc_info=True)


def note(name: str, delta: int = 1, *, root: Optional[str] = None) -> None:
    """Record an observable dedup event without ever failing the pipeline."""
    _bump_counter(name, delta, root=root)


def snapshot_counters(root: Optional[str] = None) -> dict[str, int]:
    resolved_root = root or dedup_root()
    data = dict(COUNTER_DEFAULTS)
    try:
        with open(_counter_path(resolved_root), "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            data.update(loaded)
    except (OSError, ValueError):
        pass
    return data


def _identity_lock_path(root: str, identity_hash: str) -> str:
    return os.path.join(root, f"{identity_hash}.lock")


def _identity_state_path(root: str, identity_hash: str) -> str:
    return os.path.join(root, f"{identity_hash}.json")


def _read_state(path: str) -> Optional[dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        return loaded if isinstance(loaded, dict) else None
    except (OSError, ValueError):
        return None


def _usable_result(state: Optional[dict[str, Any]], identity_hash: str) -> Optional[dict[str, Any]]:
    if not isinstance(state, dict):
        return None
    if state.get("identity_hash") != identity_hash or state.get("state") != "done":
        return None
    finished_at = state.get("finished_at")
    try:
        age = time.time() - float(finished_at)
    except (TypeError, ValueError):
        return None
    if age < -5.0 or age > result_ttl_seconds():
        return None
    result = state.get("result")
    if not isinstance(result, dict):
        return None
    fingerprint = result.get("fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        return None
    return result


@dataclass
class ClaimHandle:
    """Result of one acquire attempt and, when owned, the held lock."""

    state: str
    identity: dict[str, Any]
    role: str
    result: Optional[dict[str, Any]] = None
    degraded: bool = False
    _fd: Optional[int] = field(default=None, repr=False)
    _lock_path: Optional[str] = field(default=None, repr=False)
    _state_path: Optional[str] = field(default=None, repr=False)
    _root: Optional[str] = field(default=None, repr=False)
    _identity_hash: str = ""
    _started_at: float = 0.0
    _owner: dict[str, Any] = field(default_factory=dict)
    _completed: bool = False
    _released: bool = False

    @property
    def owned(self) -> bool:
        return self.state in (STATE_OWNED, STATE_DISABLED)

    @property
    def reused(self) -> bool:
        return self.state == STATE_REUSED

    @property
    def deferred_playback(self) -> bool:
        return self.state == STATE_DEFERRED_PLAYBACK

    @property
    def timed_out(self) -> bool:
        return self.state == STATE_TIMEOUT

    @property
    def aborted(self) -> bool:
        return self.state == STATE_ABORTED

    def __enter__(self) -> "ClaimHandle":
        return self

    def __exit__(self, exc_type, exc, _tb) -> bool:
        if not self.owned:
            return False
        if self._released:
            return False
        if self._completed:
            self._released = True
            self._unlock()
            return False
        if exc is None:
            self.release_failed("exited_without_result")
            return False
        names = {cls.__name__ for cls in getattr(exc_type, "__mro__", ()) if cls is not None}
        if "PlaybackDeferred" in names or "SourceUnavailableDeferred" in names:
            self.release_deferred(exc_type.__name__)
        elif "CancelledError" in names or "KeyboardInterrupt" in names or "SystemExit" in names:
            self.release_cancelled(exc_type.__name__)
        else:
            self.release_failed(exc_type.__name__ if exc_type is not None else "error")
        return False

    def _write_state(self, phase: str, extra: Optional[dict[str, Any]] = None) -> None:
        if not self._state_path or self.degraded:
            return
        payload: dict[str, Any] = {
            "schema_version": 1,
            "identity_hash": self._identity_hash,
            "identity": self.identity.get("fields", {}),
            "state": phase,
            "owner": self._owner,
            "started_at": self._started_at,
            "updated_at": time.time(),
        }
        if phase == "done":
            payload["finished_at"] = time.time()
        if extra:
            payload.update(extra)
        try:
            _atomic_write_json(self._state_path, payload)
        except Exception:
            logger.debug("Could not write pHash dedup state %s", self._state_path, exc_info=True)
            _bump_counter("claim_errors", root=self._root)

    def complete(self, result: dict[str, Any]) -> None:
        """Publish the committed result while still holding the identity lock."""
        if not self.owned or self._completed or self._released:
            return
        payload = dict(result) if isinstance(result, dict) else {}
        fingerprint = payload.get("fingerprint")
        if isinstance(fingerprint, str):
            payload["fingerprint"] = fingerprint.strip().lower()
        payload.setdefault("source", self.role)
        self._completed = True
        self.result = payload
        if not self.degraded:
            self._write_state("done", {"result": payload})
            _bump_counter("results_published", root=self._root)

    def release_failed(self, reason: Any = "") -> None:
        if not self.owned or self._released:
            return
        self._released = True
        if not self.degraded and not self._completed:
            self._write_state("failed", {"reason": str(reason or "error")[:500]})
            _bump_counter("releases_failed", root=self._root)
        self._unlock()

    def release_cancelled(self, reason: Any = "") -> None:
        if not self.owned or self._released:
            return
        self._released = True
        if not self.degraded and not self._completed:
            self._write_state("cancelled", {"reason": str(reason or "cancelled")[:500]})
            _bump_counter("releases_cancelled", root=self._root)
        self._unlock()

    def release_deferred(self, reason: Any = "") -> None:
        if not self.owned or self._released:
            return
        self._released = True
        if not self.degraded and not self._completed:
            self._write_state("deferred", {"reason": str(reason or "deferred")[:500]})
            _bump_counter("releases_deferred", root=self._root)
        self._unlock()

    def release_skipped(self, reason: Any = "") -> None:
        if not self.owned or self._released:
            return
        self._released = True
        if not self.degraded and not self._completed:
            self._write_state("skipped", {"reason": str(reason or "skipped")[:500]})
            _bump_counter("releases_skipped", root=self._root)
        self._unlock()

    def _unlock(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _new_owner(role: str, job_id: Any = None) -> dict[str, Any]:
    return {
        "role": str(role or "unknown"),
        "pid": os.getpid(),
        "job_id": str(job_id) if job_id is not None else None,
    }


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as exc:
        if getattr(exc, "errno", None) in (11, 35):
            return False
        raise


def _owner_handle(identity: dict[str, Any], role: str, job_id: Any, root: str,
                  fd: Optional[int], lock_path: Optional[str], state_path: Optional[str],
                  degraded: bool = False) -> ClaimHandle:
    handle = ClaimHandle(
        state=STATE_OWNED, identity=identity, role=role, degraded=degraded,
        _fd=fd, _lock_path=lock_path, _state_path=state_path, _root=root,
        _identity_hash=identity["hash"], _started_at=time.time(),
        _owner=_new_owner(role, job_id),
    )
    if not degraded:
        handle._write_state("running")
    return handle


def _release_fd(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _acquire_once(identity: dict[str, Any], role: str, job_id: Any, root: str,
                  allow_reuse: Callable[[dict[str, Any]], bool]) -> ClaimHandle:
    identity_hash = identity["hash"]
    lock_path = _identity_lock_path(root, identity_hash)
    state_path = _identity_state_path(root, identity_hash)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            os.close(fd)
            fd = None
            return ClaimHandle(
                state="busy", identity=identity, role=role,
                _identity_hash=identity_hash, _root=root,
            )
        state = _read_state(state_path)
        result = _usable_result(state, identity_hash)
        if result is not None and allow_reuse(result):
            _release_fd(fd)
            fd = None
            _bump_counter("claims_reused", root=root)
            return ClaimHandle(
                state=STATE_REUSED, identity=identity, role=role, result=result,
                _root=root, _identity_hash=identity_hash,
            )
        if result is not None or (isinstance(state, dict) and state.get("state") == "done"):
            _bump_counter("stale_results_ignored", root=root)
        if isinstance(state, dict) and state.get("state") == "running":
            _bump_counter("stale_running_recovered", root=root)
        handle = _owner_handle(identity, role, job_id, root, fd, lock_path, state_path)
        fd = None
        _bump_counter("claims_acquired", root=root)
        return handle
    except Exception:
        _release_fd(fd)
        raise


def _coordination_failure(identity: dict[str, Any], role: str, job_id: Any, root: str,
                          stage: str, exc: Exception) -> ClaimHandle:
    logger.warning("pHash dedup %s failed (%s); continuing without lock", stage,
                   type(exc).__name__)
    _bump_counter("claim_errors", root=root)
    return _owner_handle(identity, role, job_id, root, None, None, None, degraded=True)


def _reuse_or_error(identity: dict[str, Any], role: str, job_id: Any, root: str,
                    state_path: str, identity_hash: str,
                    accept: Callable[[dict[str, Any]], bool]) -> Optional[ClaimHandle]:
    """Return a REUSED handle for a published usable result, a degraded owner
    handle when the acceptance check fails, or None to keep waiting."""
    result = _usable_result(_read_state(state_path), identity_hash)
    if result is None:
        return None
    try:
        accepted = bool(accept(result))
    except Exception as exc:
        return _coordination_failure(identity, role, job_id, root,
                                     "result check while waiting", exc)
    if not accepted:
        return None
    _bump_counter("claims_reused", root=root)
    return ClaimHandle(state=STATE_REUSED, identity=identity, role=role, result=result,
                       _root=root, _identity_hash=identity_hash)


def _wait_for_claim(identity: dict[str, Any], role: str, job_id: Any, root: str,
                    accept: Callable[[dict[str, Any]], bool],
                    abort_check: Optional[Callable[[], bool]],
                    play_check: Callable[[], bool], deadline: float, poll: float,
                    sleep: Callable[[float], None], clock: Callable[[], float]) -> ClaimHandle:
    """Poll until owned/reused/aborted/deferred, degrade, or the deadline passes."""
    identity_hash = identity["hash"]
    state_path = _identity_state_path(root, identity_hash)
    _bump_counter("waits_started", root=root)
    while True:
        if abort_check is not None and abort_check():
            _bump_counter("waits_aborted", root=root)
            return ClaimHandle(state=STATE_ABORTED, identity=identity, role=role,
                               _root=root, _identity_hash=identity_hash)
        if play_check():
            _bump_counter("waits_deferred_playback", root=root)
            return ClaimHandle(state=STATE_DEFERRED_PLAYBACK, identity=identity, role=role,
                               _root=root, _identity_hash=identity_hash)
        reuse = _reuse_or_error(identity, role, job_id, root, state_path, identity_hash, accept)
        if reuse is not None:
            return reuse
        try:
            attempt = _acquire_once(identity, role, job_id, root, accept)
            if attempt.owned or attempt.reused:
                return attempt
        except Exception as exc:
            return _coordination_failure(identity, role, job_id, root,
                                         "coordination while waiting", exc)
        remaining = deadline - clock()
        if remaining <= 0:
            _bump_counter("waits_timed_out", root=root)
            return ClaimHandle(state=STATE_TIMEOUT, identity=identity, role=role,
                               _root=root, _identity_hash=identity_hash)
        sleep(min(poll, remaining))


def claim_work(
    identity: dict[str, Any],
    *,
    role: str,
    job_id: Any = None,
    wait_seconds: Optional[float] = None,
    poll_seconds: Optional[float] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    playback_check: Optional[Callable[[], bool]] = None,
    result_usable: Optional[Callable[[dict[str, Any]], bool]] = None,
    root: Optional[str] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> ClaimHandle:
    """Try to become the single owner for ``identity``, waiting briefly if busy.

    The returned handle is already resolved: owned (or disabled/degraded),
    reused with a fresh published result, timed out, deferred for playback or
    aborted.  Use it as a context manager to release an owned lock on any exit.
    """
    if not enabled():
        return ClaimHandle(state=STATE_DISABLED, identity=identity, role=role,
                           degraded=True, _identity_hash=identity["hash"])
    resolved_root = root or dedup_root()
    accept = result_usable or (lambda _result: True)
    wait_limit = default_wait_seconds() if wait_seconds is None else max(0.0, float(wait_seconds))
    poll = default_poll_seconds() if poll_seconds is None else max(0.005, float(poll_seconds))
    abort_check = should_abort
    play_check = playback_check or playback_wait_blocked
    try:
        os.makedirs(resolved_root, mode=0o700, exist_ok=True)
        attempt = _acquire_once(identity, role, job_id, resolved_root, accept)
        if attempt.owned or attempt.reused:
            return attempt
    except Exception as exc:
        logger.warning("pHash dedup coordination unavailable (%s); continuing without lock",
                       type(exc).__name__)
        _bump_counter("claim_errors", root=resolved_root)
        return _owner_handle(identity, role, job_id, resolved_root, None, None, None,
                             degraded=True)
    return _wait_for_claim(identity, role, job_id, resolved_root, accept, abort_check,
                           play_check, clock() + wait_limit, poll, sleep, clock)


__all__ = [
    "FLAG_ENV", "DIR_ENV", "WAIT_SECONDS_ENV", "POLL_SECONDS_ENV",
    "RESULT_TTL_SECONDS_ENV", "ACCESS_CONTEXT_ENV", "DEFAULT_ROOT",
    "STATE_OWNED", "STATE_REUSED", "STATE_DISABLED", "STATE_TIMEOUT",
    "STATE_DEFERRED_PLAYBACK", "STATE_ABORTED", "ClaimHandle",
    "enabled", "dedup_root", "wait_seconds", "poll_seconds",
    "result_ttl_seconds", "playback_wait_blocked", "default_access_context",
    "provider_from_video_id", "build_identity", "resolve_variant",
    "snapshot_counters", "note", "claim_work",
]
