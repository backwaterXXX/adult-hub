"""Process-local Telegram transfer counters for diagnostics (0.8.8).

Bounded, fixed-size aggregates only: no film/user/channel identifiers, no
per-block rows, no database writes. Counters reset when the process exits
and are not shared across resolver processes — see snapshot() docs.

Units are bytes (payload actually observed), never ordered block size.
Categories must not be summed when they overlap:
  provider_dropped ⊆ provider_payload (dropped subset of received)
  cache_hit_bytes ⊆ client_bytes (a hit serve is also a client serve)
  resident gauge is instantaneous and not part of any period sum
"""

from __future__ import annotations

import contextvars
import threading
from typing import Dict, Optional

_ROLES = ("playback", "background")


class _AttemptPayload:
    """Mutable per-fetch-attempt payload accumulator (shared across task context copy)."""

    __slots__ = ("bytes",)

    def __init__(self) -> None:
        self.bytes = 0


_ATTEMPT: contextvars.ContextVar[Optional[_AttemptPayload]] = contextvars.ContextVar(
    "tg_transfer_attempt", default=None
)


def begin_provider_attempt() -> contextvars.Token:
    return _ATTEMPT.set(_AttemptPayload())


def end_provider_attempt(token: contextvars.Token) -> int:
    att = _ATTEMPT.get()
    _ATTEMPT.reset(token)
    return att.bytes if att is not None else 0


class RoleTransferCounters:
    """One role's fixed counter set. Not thread-safe alone; use TransferMetrics."""

    __slots__ = (
        "provider_payload_bytes",
        "provider_dropped_bytes",
        "client_bytes",
        "cache_hit_bytes",
        "blocks_completed",
        "block_completed_bytes",
        "evicted_unused_bytes",
    )

    def __init__(self) -> None:
        self.provider_payload_bytes = 0
        self.provider_dropped_bytes = 0
        self.client_bytes = 0
        self.cache_hit_bytes = 0
        self.blocks_completed = 0
        self.block_completed_bytes = 0
        self.evicted_unused_bytes = 0

    def snapshot(self) -> Dict[str, int]:
        return {
            "provider_payload_bytes": self.provider_payload_bytes,
            "provider_dropped_bytes": self.provider_dropped_bytes,
            "client_bytes": self.client_bytes,
            "cache_hit_bytes": self.cache_hit_bytes,
            "blocks_completed": self.blocks_completed,
            "block_completed_bytes": self.block_completed_bytes,
            "evicted_unused_bytes": self.evicted_unused_bytes,
        }


class TransferMetrics:
    """Lock-guarded process-wide transfer aggregates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._roles: Dict[str, RoleTransferCounters] = {
            role: RoleTransferCounters() for role in _ROLES
        }
        # Instantaneous gauge fed by the stream manager cache size.
        self._cache_resident_bytes = 0

    @staticmethod
    def _bucket(role: str) -> str:
        return role if role in _ROLES else "playback"

    def add_provider_payload(self, n: int, role: str = "playback") -> None:
        if n <= 0:
            return
        att = _ATTEMPT.get()
        if att is not None:
            att.bytes += n
        with self._lock:
            self._roles[self._bucket(role)].provider_payload_bytes += n

    def add_provider_dropped(self, n: int, role: str = "playback") -> None:
        if n <= 0:
            return
        with self._lock:
            self._roles[self._bucket(role)].provider_dropped_bytes += n

    def add_client_bytes(self, n: int, role: str = "playback") -> None:
        if n <= 0:
            return
        with self._lock:
            self._roles[self._bucket(role)].client_bytes += n

    def add_cache_hit_bytes(self, n: int, role: str = "playback") -> None:
        if n <= 0:
            return
        with self._lock:
            self._roles[self._bucket(role)].cache_hit_bytes += n

    def add_block_completed(self, size: int, role: str = "playback") -> None:
        if size <= 0:
            return
        with self._lock:
            c = self._roles[self._bucket(role)]
            c.blocks_completed += 1
            c.block_completed_bytes += size

    def add_evicted_unused(self, size: int, role: str = "playback") -> None:
        if size <= 0:
            return
        with self._lock:
            self._roles[self._bucket(role)].evicted_unused_bytes += size

    def set_cache_resident_bytes(self, n: int) -> None:
        with self._lock:
            self._cache_resident_bytes = max(0, int(n))

    def snapshot(self) -> Dict[str, object]:
        """JSON-safe snapshot. resident is a gauge; roles are period sums."""
        with self._lock:
            return {
                "cache_resident_bytes": self._cache_resident_bytes,
                "playback": self._roles["playback"].snapshot(),
                "background": self._roles["background"].snapshot(),
                "totals": {
                    key: sum(self._roles[r].snapshot()[key] for r in _ROLES)
                    for key in RoleTransferCounters().__slots__  # type: ignore[attr-defined]
                },
            }

    def reset(self) -> None:
        with self._lock:
            for role in _ROLES:
                self._roles[role] = RoleTransferCounters()
            self._cache_resident_bytes = 0


_METRICS = TransferMetrics()


def get_transfer_metrics() -> TransferMetrics:
    return _METRICS
