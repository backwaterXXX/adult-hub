"""Adaptive background-work limits with hysteresis and anti-starvation.

Playback leases are only a proxy for viewer activity, not the client's buffer.
Cgroup CPU/memory describes the whole container.  The governor therefore limits
new background units and batch sizes; it never cancels a started unit or changes
viewer-demand streaming and never pretends to measure per-film resource use.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import math
import os
import threading
import time
from typing import Any, Callable, Optional

from common import transfer_priority
from common.resource_metrics import (
    ResourceSampler,
    ResourceSnapshot,
    cpu_utilization,
    memory_utilization,
)

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class GovernorSettings:
    enabled: bool = True
    cpu_high: float = 0.85
    cpu_low: float = 0.60
    memory_high: float = 0.85
    memory_low: float = 0.65
    high_dwell_seconds: float = 5.0
    resume_stable_seconds: float = 15.0
    max_defer_seconds: float = 900.0
    sample_seconds: float = 5.0

    @classmethod
    def from_sync(cls, sync: Any) -> "GovernorSettings":
        return cls(
            enabled=getattr(sync, "background_resource_optimization_enabled", True),
            cpu_high=getattr(sync, "background_cpu_high", 0.85),
            cpu_low=getattr(sync, "background_cpu_low", 0.60),
            memory_high=getattr(sync, "background_memory_high", 0.85),
            memory_low=getattr(sync, "background_memory_low", 0.65),
            high_dwell_seconds=getattr(sync, "background_high_dwell_seconds", 5.0),
            resume_stable_seconds=getattr(sync, "background_resume_stable_seconds", 15.0),
            max_defer_seconds=getattr(sync, "background_max_defer_seconds", 900.0),
            sample_seconds=getattr(sync, "background_sample_seconds", 5.0),
        )


class AdaptiveResourceGovernor:
    """One process-local policy engine; safe to share between worker threads."""

    def __init__(
        self,
        *,
        playback_active: Optional[Callable[[], bool]] = None,
        sampler: Any = None,
        settings: Optional[GovernorSettings] = None,
        sync_config: Any = None,
        clock: Callable[[], float] = time.monotonic,
        logger: Any = LOGGER,
        enabled: Optional[bool] = None,
        max_defer_seconds: Optional[float] = None,
        resume_stable_seconds: Optional[float] = None,
        high_dwell_seconds: Optional[float] = None,
        sample_seconds: Optional[float] = None,
    ) -> None:
        if settings is None:
            if sync_config is None:
                from common.config_loader import load_config
                try:
                    sync_config = load_config().sync
                except Exception as exc:
                    logger.warning("Background governor config unavailable (%s); using defaults", type(exc).__name__)
                    sync_config = None
            settings = GovernorSettings.from_sync(sync_config) if sync_config is not None else GovernorSettings()
        overrides = {
            key: value for key, value in {
                "enabled": enabled,
                "max_defer_seconds": max_defer_seconds,
                "resume_stable_seconds": resume_stable_seconds,
                "high_dwell_seconds": high_dwell_seconds,
                "sample_seconds": sample_seconds,
            }.items() if value is not None
        }
        self.settings = replace(settings, **overrides)
        self._playback_active = playback_active or transfer_priority.playback_lease_active
        self._sampler = sampler or ResourceSampler()
        self._clock = clock
        self._logger = logger
        self._lock = threading.RLock()
        self._previous_sample: Optional[ResourceSnapshot] = None
        self._last_sample_at = float("-inf")
        self._cpu: Optional[float] = None
        self._memory: Optional[float] = None
        self._cgroup_source = "unavailable"
        self._playback = False
        self._telemetry = "lease-approximate"
        self._level = 0
        self._high_since: Optional[float] = None
        self._stable_since: Optional[float] = None
        self._deferred_since: dict[str, float] = {}
        self._reasons: set[str] = set()
        self._transitions = 0

    def _enabled(self) -> bool:
        raw = (os.getenv("BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED") or "").strip().lower()
        if raw in {"0", "false", "no", "off"}:
            return False
        return self.settings.enabled

    def _sample_locked(self, now: float) -> None:
        if now - self._last_sample_at < max(0.0, self.settings.sample_seconds):
            return
        current = self._sampler.sample()
        if self._previous_sample is not None:
            self._cpu, _scope = cpu_utilization(
                self._previous_sample, current, cpu_count=getattr(self._sampler, "cpu_count", 1),
            )
        self._memory = memory_utilization(current)
        self._cgroup_source = current.cgroup_source
        self._previous_sample = current
        self._last_sample_at = now
        try:
            self._playback = bool(self._playback_active())
            self._telemetry = "lease-approximate"
        except Exception:
            # Conservative only until the anti-starvation budget lets one job run.
            self._playback = True
            self._telemetry = "error-conservative"

    def _metrics_below_low_locked(self) -> bool:
        low_values = []
        if self._cpu is not None:
            low_values.append(self._cpu <= self.settings.cpu_low)
        if self._memory is not None:
            low_values.append(self._memory <= self.settings.memory_low)
        return all(low_values) if low_values else True

    def _record_reasons_locked(
        self, *, critical: bool, cpu_high: bool, memory_high: bool, high: bool, high_ready: bool,
    ) -> None:
        reasons = {
            name for name, active in (
                ("critical", critical),
                ("cpu_high", cpu_high),
                ("memory_high", memory_high),
                ("high_dwell", high and not high_ready),
                ("playback_active", self._playback),
                ("telemetry_error", self._telemetry != "lease-approximate"),
                ("metrics_partial", self._cpu is None or self._memory is None),
            ) if active
        }
        self._reasons = reasons

    def _compute_desired_locked(self, now: float) -> int:
        cpu_high = self._cpu is not None and self._cpu >= self.settings.cpu_high
        memory_high = self._memory is not None and self._memory >= self.settings.memory_high
        critical = ((self._cpu is not None and self._cpu >= 0.95)
                    or (self._memory is not None and self._memory >= 0.95))
        high = cpu_high or memory_high
        self._high_since = (self._high_since if self._high_since is not None else now) if high else None
        high_ready = high and self._high_since is not None and (
            now - self._high_since >= self.settings.high_dwell_seconds
        )
        self._record_reasons_locked(
            critical=critical, cpu_high=cpu_high, memory_high=memory_high,
            high=high, high_ready=high_ready,
        )
        if critical:
            return 3
        if high_ready:
            return 2
        if self._level >= 2 and not self._metrics_below_low_locked():
            # Between the enter and resume thresholds, hold the current level.
            return self._level
        return 1 if self._playback else 0

    def _refresh_locked(self, now: float) -> None:
        if not self._enabled():
            self._reasons = {"disabled"}
            return
        self._sample_locked(now)
        desired = self._compute_desired_locked(now)
        if desired > self._level:
            self._set_level_locked(desired, now, "increase")
            self._stable_since = None
        elif desired < self._level:
            if self._stable_since is None:
                self._stable_since = now
                self._reasons.add("resume_wait")
            elif now - self._stable_since >= self.settings.resume_stable_seconds:
                self._set_level_locked(self._level - 1, now, "gradual_resume")
                self._stable_since = now
                self._reasons.add("gradual_resume")
            else:
                self._reasons.add("resume_wait")
        else:
            self._stable_since = None

    def _set_level_locked(self, level: int, now: float, reason: str) -> None:
        level = max(0, min(3, level))
        if level == self._level:
            return
        previous = self._level
        self._level = level
        self._transitions += 1
        self._logger.info(
            "Background resource limit %d -> %d (%s); reasons=%s cpu=%s memory=%s playback=%s",
            previous, level, reason, ",".join(sorted(self._reasons)) or "none",
            self._cpu, self._memory, self._playback,
        )

    def _refresh(self) -> float:
        now = self._clock()
        with self._lock:
            self._refresh_locked(now)
            return now

    def background_limit(self, base_limit: int) -> int:
        """Limit only background jobs; viewer-demand callers must not use this."""
        base = max(1, int(base_limit))
        self._refresh()
        with self._lock:
            if not self._enabled() or self._level == 0:
                return base
            if self._level == 1:
                return max(1, math.ceil(base / 2))
            if self._level == 2:
                return max(1, math.ceil(base / 4))
            return 1

    def batch_size(self, requested: int) -> int:
        requested = max(1, int(requested))
        self._refresh()
        with self._lock:
            if not self._enabled() or self._level == 0:
                return requested
            divisor = {1: 2, 2: 4, 3: requested}.get(self._level, 1)
            return max(1, requested // divisor)

    def should_defer(self, group: str) -> bool:
        """Defer costly new work first, with one claim attempt after max defer."""
        now = self._refresh()
        with self._lock:
            if not self._enabled():
                self._deferred_since.pop(group, None)
                return False
            threshold = {
                "face": 1,
                "phash": 2,
                "thumbnails": 2,
                "artwork": 2,
                "sync": 3,
                "metadata": 2,
            }.get(group, 2)
            if self._level < threshold:
                self._deferred_since.pop(group, None)
                return False
            since = self._deferred_since.setdefault(group, now)
            if now - since >= self.settings.max_defer_seconds:
                # Consume one allowance immediately.  If the caller cannot
                # claim a unit, the next call defers for a fresh time budget
                # instead of leaving the group permanently unthrottled.
                self._deferred_since[group] = now
                self._logger.warning(
                    "Background group %s reached max defer; allowing one claim attempt", group,
                )
                return False
            return True

    def note_started(self, group: str) -> None:
        """Reset the anti-starvation budget only when a unit was actually claimed."""
        with self._lock:
            self._deferred_since.pop(group, None)

    def snapshot(self) -> dict:
        self._refresh()
        with self._lock:
            enabled = self._enabled()
            return {
                "enabled": enabled,
                "level": self._level if enabled else 0,
                "reasons": sorted(self._reasons),
                "cpu_utilization": self._cpu,
                "memory_utilization": self._memory,
                "playback_active_proxy": self._playback,
                "playback_telemetry": self._telemetry,
                "cgroup_source": self._cgroup_source,
                "transitions": self._transitions,
                "deferred_groups": sorted(self._deferred_since),
                "scope": "container-shared; playback lease is not a client buffer measurement",
            }


_DEFAULT_GOVERNOR: Optional[AdaptiveResourceGovernor] = None
_DEFAULT_LOCK = threading.Lock()


def get_default_governor() -> AdaptiveResourceGovernor:
    global _DEFAULT_GOVERNOR
    with _DEFAULT_LOCK:
        if _DEFAULT_GOVERNOR is None:
            _DEFAULT_GOVERNOR = AdaptiveResourceGovernor()
        return _DEFAULT_GOVERNOR
