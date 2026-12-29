"""Asymmetric stickiness for the adaptive playback reserve (seconds and blocks).

``ParallelTelegramStreamManager.compute_stream_buffer_plan`` is a pure function of the
*instantaneous* signals, so on a jittery link it flips the read-ahead window at the block
cadence.  This module turns such a sample into a committed reserve using the asymmetry already
established by ``common.adaptive_throttle``: a reserve deepens at once and retreats gradually.

That direction is not arbitrary.  Under-provisioning costs the viewer a stall, over-provisioning
costs the operator bytes, and the two errors are not equal, so:

* the up direction is only filtered by a dead band, never by a dwell;
* the down direction needs the same target seen twice, held for ``retire_dwell_seconds``;
* memory pressure and the resource ceiling override the dwell in both directions.

Nothing here schedules or cancels I/O: it only decides the reserve, so the viewer's current
position keeps priority over byte economy.
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Dict, Optional

# Retires forced by resource limits or memory pressure must not wait for dwell.
FORCED_RETIRE_REASONS = frozenset({"memory_pressure", "ceiling"})

DEFAULT_RETIRE_DWELL_SECONDS = 15.0
DEFAULT_DEAD_BAND_SECONDS = 2.0
DEFAULT_DEAD_BAND_RATIO = 0.10
ENV_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"


def hysteresis_enabled(default: bool = False) -> bool:
    """Operator kill switch, same idiom as ``AdaptiveResourceGovernor._enabled``.

    Ships off: its only measured gain so far comes from a simulation, and a committed
    reserve changes what the resolver fetches for every viewer, so it starts only when
    the operator asks for it (ROADMAP Teraz 3 stop condition).
    """
    raw = (os.getenv(ENV_FLAG) or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    return default


@dataclass(frozen=True)
class HeldReserve:
    """Reserve to use, plus whether the latest sample was applied or is still waiting."""

    buffer_seconds: float
    read_ahead_blocks: int
    stream_workers: int = 1
    reason: str = "held"
    held: bool = False
    transitions: int = 0


@dataclass
class _KeyState:
    seconds: float
    blocks: int
    workers: int
    reason: str
    changed_at: float
    pending_blocks: Optional[int] = None
    pending_since: Optional[float] = None
    transitions: int = 0
    holds: int = 0


@dataclass(frozen=True)
class _Sample:
    seconds: float
    blocks: int
    workers: int


class ReserveHysteresis:
    """Per-file committed reserve with dead band, confirmation, retire dwell and a ceiling."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        enabled: Optional[bool] = None,
        retire_dwell_seconds: Optional[float] = None,
        dead_band_seconds: Optional[float] = None,
        dead_band_ratio: Optional[float] = None,
        max_keys: int = 128,
    ) -> None:
        self._clock = clock
        self._enabled = hysteresis_enabled() if enabled is None else bool(enabled)
        self._by_key: "OrderedDict[str, _KeyState]" = OrderedDict()
        self._max_keys = max(1, int(max_keys))
        self.retire_dwell_seconds = _non_negative(retire_dwell_seconds, DEFAULT_RETIRE_DWELL_SECONDS)
        self.dead_band_seconds = _non_negative(dead_band_seconds, DEFAULT_DEAD_BAND_SECONDS)
        self.dead_band_ratio = min(0.9, _non_negative(dead_band_ratio, DEFAULT_DEAD_BAND_RATIO))

    @property
    def enabled(self) -> bool:
        return self._enabled

    @classmethod
    def from_governor(
        cls,
        governor: object,
        *,
        clock: Callable[[], float] = time.monotonic,
        enabled: Optional[bool] = None,
    ) -> "ReserveHysteresis":
        """Reuse the dwell the operator already tunes on the resource governor, if reachable."""
        settings = getattr(governor, "settings", None)
        return cls(
            clock=clock,
            enabled=enabled,
            retire_dwell_seconds=getattr(settings, "resume_stable_seconds", None),
        )

    def commit(
        self,
        key: str,
        *,
        buffer_seconds: float,
        read_ahead_blocks: int,
        reason: str,
        stream_workers: int = 1,
        ceiling_blocks: Optional[int] = None,
        now: Optional[float] = None,
    ) -> HeldReserve:
        """Return the reserve to use for ``key`` given this desired sample."""
        stamp = self._clock() if now is None else float(now)
        if read_ahead_blocks <= 0:
            self.forget(key)
            return HeldReserve(0.0, 0, max(1, int(stream_workers)), "disabled")
        # One block is always affordable: starving the viewer to save bytes would put
        # byte economy above the position being watched.
        ceiling = (
            read_ahead_blocks if ceiling_blocks is None else max(1, int(ceiling_blocks))
        )
        wanted, clamped = _clamp_to_ceiling(buffer_seconds, read_ahead_blocks, ceiling, stream_workers)

        state = self._by_key.get(key)
        if state is None:
            return self._prime(key, wanted, reason, stamp)
        # Recency, not insertion order: the bounded registry below gives up the hold the
        # transfer path stopped asking about, so a film can lose its dwell protection to the
        # finished clips that followed it. Every other per-key registry here is LRU for the
        # same reason.
        self._by_key.move_to_end(key)
        if not self._enabled or (clamped and wanted.blocks < state.blocks):
            # Switched off replays the sample; a ceiling that bit shrinks at once in both
            # directions, because waiting for the dwell would keep blocks the budget wants back.
            return self._move(state, wanted, reason, stamp)
        if wanted.blocks == state.blocks or self._in_dead_band(wanted, state):
            _clear_pending(state)
            if wanted.blocks == state.blocks:
                # No byte reserve is actually being held here, so the dwell has nothing to
                # protect: releasing a worker is not the under-provisioning that costs a stall.
                state.workers = wanted.workers
            return self._hold(state, reason)
        if wanted.blocks > state.blocks:
            # Already past the dead band: deeper right away, because the cheap-looking shrink
            # above is what turns the next slow minute into a stall.
            return self._move(state, wanted, reason, stamp)
        return self._retire(state, wanted, reason, stamp)

    def _retire(self, state: _KeyState, wanted: _Sample, reason: str, stamp: float) -> HeldReserve:
        """Shrink at once under memory pressure, otherwise only after the dwell."""
        if reason in FORCED_RETIRE_REASONS:
            return self._move(state, wanted, reason, stamp)
        if self._agrees(state, wanted.blocks, stamp):
            # The dwell is how long the shallower target has to have been *held*, so it counts
            # from its first sighting. Measuring it from the last change lets a single pair of
            # samples confirm a retreat whenever the state happens to be old -- and the advice
            # endpoint commits a second sample on top of the stream's own refresh, which turns
            # one client poll into a retreat and the reserve into an oscillator.
            seen = state.pending_since if state.pending_since is not None else state.changed_at
            if stamp - seen >= self.retire_dwell_seconds:
                return self._move(state, wanted, reason, stamp)
        return self._hold(state, reason)

    def _in_dead_band(self, wanted: _Sample, state: _KeyState) -> bool:
        band = max(self.dead_band_seconds, self.dead_band_ratio * abs(state.seconds))
        return abs(wanted.seconds - state.seconds) <= band

    def _agrees(self, state: _KeyState, blocks: int, stamp: float) -> bool:
        """The shallower target has to be seen twice before it is believed."""
        if blocks >= state.blocks:
            _clear_pending(state)
            return False
        if state.pending_blocks != blocks:
            state.pending_blocks = blocks
            state.pending_since = stamp
            return False
        return True

    def _prime(self, key: str, wanted: _Sample, reason: str, now: float) -> HeldReserve:
        if len(self._by_key) >= self._max_keys and key not in self._by_key:
            self._by_key.pop(next(iter(self._by_key)), None)
        self._by_key[key] = _KeyState(
            seconds=wanted.seconds, blocks=wanted.blocks, workers=wanted.workers,
            reason=reason, changed_at=now,
        )
        return HeldReserve(wanted.seconds, wanted.blocks, wanted.workers, reason)

    def _move(self, state: _KeyState, wanted: _Sample, reason: str, now: float) -> HeldReserve:
        state.seconds = wanted.seconds
        state.blocks = wanted.blocks
        state.workers = wanted.workers
        state.reason = reason
        state.changed_at = now
        _clear_pending(state)
        state.transitions += 1
        return HeldReserve(
            wanted.seconds, wanted.blocks, wanted.workers, reason,
            transitions=state.transitions,
        )

    def _hold(self, state: _KeyState, reason: str) -> HeldReserve:
        state.holds += 1
        return HeldReserve(
            state.seconds, state.blocks, state.workers, f"{reason}+held", held=True,
            transitions=state.transitions,
        )

    def forget(self, key: str) -> None:
        self._by_key.pop(key, None)

    def clear(self) -> None:
        self._by_key.clear()

    def peek(self, key: str) -> Optional[HeldReserve]:
        state = self._by_key.get(key)
        if state is None:
            return None
        return HeldReserve(
            state.seconds, state.blocks, state.workers, state.reason,
            transitions=state.transitions,
        )

    def diagnostics(self, key: str) -> Dict[str, object]:
        """State of one file; only the switch when nothing is committed for it.

        The empty case stays the two-key shape the released advice was frozen on, and process
        settings are reported by :meth:`aggregate` instead: a fresh key has no state to describe,
        and repeating the settings per file would put the same numbers in two places.
        """
        state = self._by_key.get(key)
        if state is None:
            return {"enabled": self._enabled, "committed": None}
        return {
            "enabled": self._enabled,
            "committed_seconds": state.seconds,
            "committed_blocks": state.blocks,
            "pending_blocks": state.pending_blocks,
            "pending_age_seconds": (
                None if state.pending_since is None
                else round(self._clock() - state.pending_since, 3)
            ),
            "transitions": state.transitions,
            "holds": state.holds,
            "seconds_since_change": round(self._clock() - state.changed_at, 3),
            "retire_dwell_seconds": self.retire_dwell_seconds,
        }

    def aggregate(self) -> Dict[str, object]:
        """What every committed window costs together, plus the rules that produced it.

        The per-file ceiling keeps one film inside the reservation budget, but the hold is
        per file, so several flapping films can each keep a window the link no longer asks
        for.  Only the sum says whether the reserve is what is squeezing the ring buffer.
        """
        states = list(self._by_key.values())
        return {
            "enabled": self._enabled,
            "retire_dwell_seconds": self.retire_dwell_seconds,
            "dead_band_seconds": self.dead_band_seconds,
            "max_keys": self._max_keys,
            "tracked_keys": len(states),
            "committed_blocks": sum(state.blocks for state in states),
            "deepest_file_blocks": max((state.blocks for state in states), default=0),
            "transitions": sum(state.transitions for state in states),
            "holds": sum(state.holds for state in states),
        }

    @property
    def transitions(self) -> int:
        return sum(state.transitions for state in self._by_key.values())


def _clear_pending(state: _KeyState) -> None:
    state.pending_blocks = None
    state.pending_since = None


def _clamp_to_ceiling(
    buffer_seconds: float, read_ahead_blocks: int, ceiling: int, stream_workers: int
) -> tuple[_Sample, bool]:
    """Never promise more blocks than the resource limit, nor the seconds those blocks cover."""
    workers = max(1, int(stream_workers))
    if read_ahead_blocks <= ceiling:
        return _Sample(round(float(buffer_seconds), 1), int(read_ahead_blocks), workers), False
    scale = float(ceiling) / float(max(1, read_ahead_blocks))
    return _Sample(round(float(buffer_seconds) * scale, 1), int(ceiling), workers), True


def _non_negative(value: Optional[float], fallback: float) -> float:
    if value is None:
        return float(fallback)
    return max(0.0, float(value))
