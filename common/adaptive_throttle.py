"""Adaptive background-work limits with hysteresis and anti-starvation.

Playback leases are only a proxy for viewer activity, not the client's buffer.
Cgroup CPU/memory describes the whole container.  The governor therefore limits
new background units and batch sizes; it never cancels a started unit or changes
viewer-demand streaming and never pretends to measure per-film resource use.

Disk headroom is a third input.  CPU and memory pressure relieve themselves;
a full data filesystem does not, and the byte cap on the range cache cannot see
space the same filesystem loses to anything else, so the governor also reads the
free bytes and free inodes of the filesystems background work writes into and
stops *new* background units once a configured floor is crossed.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import math
import os
import threading
import time
from typing import Any, Callable, NamedTuple, Optional

from common import transfer_priority
from common.resource_metrics import (
    FilesystemUsage,
    ResourceSampler,
    ResourceSnapshot,
    cpu_utilization,
    filesystem_usage,
    memory_utilization,
)

LOGGER = logging.getLogger(__name__)

DISK_FLOOR_BYTES_ENV = "BACKGROUND_DISK_MIN_FREE_BYTES"
DISK_FLOOR_INODES_ENV = "BACKGROUND_DISK_MIN_FREE_INODES"
DISK_RESUME_MARGIN_ENV = "BACKGROUND_DISK_RESUME_MARGIN_BYTES"
DISK_PATHS_ENV = "BACKGROUND_DISK_PATHS"
DISK_SAMPLE_SECONDS_ENV = "BACKGROUND_DISK_SAMPLE_SECONDS"
DEFAULT_DISK_SAMPLE_SECONDS = 60.0
# Resume-side hysteresis only: the stop happens at the configured floor, the release
# needs that much headroom above it, the way the range cache purges to 90% of its cap.
DEFAULT_DISK_RESUME_MARGIN_BYTES = 2 * 1024 ** 3
MIN_DISK_SAMPLE_SECONDS = 1.0
PHASH_RANGE_CACHE_DIR_ENV = "PHASH_RANGE_CACHE_DIR"


class DiskHeadroom(NamedTuple):
    """One disk decision: whether new background work must wait, and why."""

    blocked: bool
    reason: str
    available_bytes: Optional[int]
    floor_bytes: int
    free_inodes: Optional[int]
    floor_inodes: int
    bound_path: str
    readings: tuple[FilesystemUsage, ...] = ()

    def to_dict(self) -> dict:
        return {
            "blocked": self.blocked,
            "reason": self.reason,
            "available_bytes": self.available_bytes,
            "floor_bytes": self.floor_bytes,
            "free_inodes": self.free_inodes,
            "floor_inodes": self.floor_inodes,
            "bound_path": self.bound_path,
            "filesystems": [usage.to_dict() for usage in self.readings],
        }


def _positive_int_env(name: str, fallback: int) -> int:
    """An env byte count, falling back like ``phash_range_cache.configured_byte_cap``."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return fallback
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return fallback


def configured_disk_floor_bytes() -> int:
    """Free bytes the data filesystem must keep; zero or unset means no floor."""
    return _positive_int_env(DISK_FLOOR_BYTES_ENV, 0)


def configured_disk_floor_inodes() -> int:
    """Free inodes the data filesystem must keep; zero or unset means no floor."""
    return _positive_int_env(DISK_FLOOR_INODES_ENV, 0)


def configured_disk_resume_margin_bytes() -> int:
    """Extra free bytes required to lift a floor that is already holding; 0 disables it."""
    return _positive_int_env(DISK_RESUME_MARGIN_ENV, DEFAULT_DISK_RESUME_MARGIN_BYTES)


def disk_sample_seconds() -> float:
    """How often the disk is re-read; a broken value falls back to the default."""
    raw = os.environ.get(DISK_SAMPLE_SECONDS_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_DISK_SAMPLE_SECONDS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_DISK_SAMPLE_SECONDS
    if value <= 0:
        return DEFAULT_DISK_SAMPLE_SECONDS
    return max(MIN_DISK_SAMPLE_SECONDS, value)


def disk_watch_paths(env: Optional[dict] = None) -> tuple[str, ...]:
    """The directories whose filesystems background work consumes, most specific first.

    ``os.statvfs`` answers for the mount a path sits on, so this picks the
    filesystems that actually receive writes (cache, media, data) rather than
    assuming the root of the container is the volume at risk.
    """
    source = os.environ if env is None else env
    configured = (source.get(DISK_PATHS_ENV) or "").strip()
    if configured:
        return tuple(part.strip() for part in configured.split(os.pathsep) if part.strip())
    paths = []
    if source.get(PHASH_RANGE_CACHE_DIR_ENV):
        paths.append(source[PHASH_RANGE_CACHE_DIR_ENV])
    try:
        from common import config as project_config
        paths.append(str(project_config.get_cache_dir(source)))
        paths.append(str(project_config.get_media_dir(source)))
        paths.append(str(project_config.get_data_dir(source)))
    except Exception as exc:  # a broken config file must not invent a threshold
        LOGGER.warning("Disk floor paths unavailable (%s); using the default data root",
                       type(exc).__name__)
        paths.append("/data")
    return tuple(dict.fromkeys(path for path in paths if path))


def disk_headroom(
    paths: tuple[str, ...],
    *,
    floor_bytes: int,
    floor_inodes: int,
    resume_margin_bytes: int = 0,
    was_blocked: bool = False,
    probe: Callable[[str], FilesystemUsage] = filesystem_usage,
) -> DiskHeadroom:
    """Decide once from the aggregated reading of every watched filesystem.

    The *most constrained* filesystem wins, so a second mount that fills first
    cannot be masked by a roomy root.  A filesystem that cannot be read is
    reported and never treated as full: guessing at a missing measurement would
    stop background work forever, with nothing left for an operator to fix.
    """
    readings = tuple(probe(path) for path in paths)
    usable = tuple(usage for usage in readings if usage.usable)
    if not usable:
        return DiskHeadroom(False, "unmeasured", None, floor_bytes, None, floor_inodes,
                            readings[0].path if readings else "", readings)
    # A floor at or above a volume's whole size can never be satisfied.  Dropping
    # that filesystem keeps the gate on the volume where the floor does mean
    # something; if nothing survives, the answer is a reported misconfiguration
    # rather than background work stopped forever with nothing left to free.
    eligible = tuple(usage for usage in usable
                     if not (floor_bytes > 0 and usage.total_bytes
                             and floor_bytes >= usage.total_bytes))
    if not eligible:
        overreaching = min(usable, key=lambda usage: usage.available_bytes)
        return DiskHeadroom(False, "floor_implausible", overreaching.available_bytes,
                            floor_bytes, overreaching.free_inodes, floor_inodes,
                            overreaching.path, readings)
    tightest = min(eligible, key=lambda usage: usage.available_bytes)
    available = tightest.available_bytes
    inode_source = next((usage for usage in eligible
                         if usage.free_inodes is not None
                         and usage.free_inodes <= (tightest.free_inodes or 0)), tightest)
    free_inodes = inode_source.free_inodes
    space_floor = floor_bytes + (resume_margin_bytes if was_blocked else 0)
    low_space = floor_bytes > 0 and available < space_floor
    low_inodes = floor_inodes > 0 and free_inodes is not None and free_inodes < floor_inodes
    if low_space and low_inodes:
        reason = "low_space_and_inodes"
    elif low_space:
        reason = "low_space"
    elif low_inodes:
        reason = "low_inodes"
    elif floor_bytes <= 0 and floor_inodes <= 0:
        reason = "unconfigured"
    else:
        reason = "ok"
    return DiskHeadroom(low_space or low_inodes, reason, available, floor_bytes, free_inodes,
                        floor_inodes, tightest.path if low_space else inode_source.path, readings)


UNMEASURED_REASONS = frozenset({"unmeasured", "path_missing", "statvfs_implausible",
                                "statvfs_failed", "floor_implausible", "probe_failed"})
UNMEASURED_PREFIXES = ("statvfs_failed:", "probe_failed:")


def disk_reading_is_measured(headroom: Optional[DiskHeadroom]) -> bool:
    """Whether the floor decision rests on an actual reading of a real filesystem."""
    if headroom is None:
        return False
    reason = headroom.reason or ""
    base = reason.split(":", 1)[0]
    return not (base in UNMEASURED_REASONS or reason.startswith(UNMEASURED_PREFIXES))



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
        disk_probe: Optional[Callable[[str], FilesystemUsage]] = None,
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
        self._disk_probe = disk_probe or filesystem_usage
        self._disk: Optional[DiskHeadroom] = None
        self._last_disk_sample_at = float("-inf")
        self._disk_sample_running = False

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

    def _sample_disk(self, now: float) -> None:
        """Re-read the data filesystems on their own cadence, with no lock held.

        ``statvfs`` is a microsecond on a healthy mount and unbounded on a dead
        NFS or FUSE one, so it runs before the governor lock: a hung ``MEDIA_DIR``
        must not stall the claim decisions, the ladder, or the playback diagnostics
        that read the same snapshot.  While a probe is in flight every caller keeps
        the last published decision, and the cadence is not restarted by the wait.
        """
        if self._disk_sample_running:
            return
        previous = self._disk
        if previous is not None and now - self._last_disk_sample_at < disk_sample_seconds():
            return
        self._disk_sample_running = True
        paths = ()
        try:
            paths = disk_watch_paths()
            floor_bytes = configured_disk_floor_bytes()
            try:
                headroom = disk_headroom(
                    paths,
                    floor_bytes=floor_bytes,
                    floor_inodes=configured_disk_floor_inodes(),
                    resume_margin_bytes=configured_disk_resume_margin_bytes(),
                    was_blocked=bool(previous and previous.blocked),
                    probe=self._disk_probe,
                )
            except Exception as exc:  # a failing probe must never stop work on its own
                headroom = DiskHeadroom(False, f"probe_failed:{type(exc).__name__}",
                                        None, floor_bytes, None, 0, "")
        finally:
            self._disk_sample_running = False
        with self._lock:
            self._disk = headroom
            self._last_disk_sample_at = now
            self._report_disk_change_locked(previous, headroom, floor_bytes)

    def _report_disk_change_locked(
        self,
        previous: Optional[DiskHeadroom],
        headroom: DiskHeadroom,
        floor_bytes: int,
    ) -> None:
        """Log each transition once, so a floor that cannot be measured is never silent."""
        blocked = headroom.blocked
        unmeasured = not disk_reading_is_measured(headroom)
        if blocked and not (previous is not None and previous.blocked):
            self._logger.warning(
                "Disk floor %d bytes reached on %s (%s: %s free, %s inodes); "
                "stopping new background work until it lifts",
                max(headroom.floor_bytes, headroom.floor_inodes), headroom.bound_path,
                headroom.reason, headroom.available_bytes, headroom.free_inodes,
            )
        elif previous is not None and previous.blocked and not blocked:
            self._logger.info(
                "Disk floor lifted on %s (%s free, %s inodes); background work may start again",
                headroom.bound_path, headroom.available_bytes, headroom.free_inodes,
            )
        if not floor_bytes and not headroom.floor_inodes:
            return  # no floor was asked for, so an unreadable volume is not an event
        if unmeasured and not (previous is not None and not disk_reading_is_measured(previous)):
            tried = os.pathsep.join(f"{reading.path}:{reading.reason}" for reading in headroom.readings)
            self._logger.warning(
                "Disk floor %s bytes configured but no watched filesystem could be used "
                "(reason=%s, tried=%s); background work continues ungated",
                headroom.floor_bytes, headroom.reason, tried or "none",
            )
        elif not unmeasured and previous is not None and not disk_reading_is_measured(previous):
            self._logger.info(
                "Disk floor measurable again (reason=%s, %s free on %s); the gate applies",
                headroom.reason, headroom.available_bytes, headroom.bound_path,
            )

    def _disk_blocked_locked(self) -> bool:
        return bool(self._disk is not None and self._disk.blocked)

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
                ("disk_low", self._disk_blocked_locked()),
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
        if self._disk_blocked_locked():
            # No dwell: unlike CPU, a full filesystem does not relieve itself, and
            # every byte a claim writes from here on is a byte nobody reclaims.
            return 3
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
            if self._disk_blocked_locked():
                self._reasons.add("disk_low")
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
        self._sample_disk(now)
        with self._lock:
            self._refresh_locked(now)
            return now

    def background_limit(self, base_limit: int) -> int:
        """Limit only background jobs; viewer-demand callers must not use this.

        Zero is returned while the disk floor holds: started units keep running,
        the viewer's slots are untouched, and no *new* background unit is admitted.
        """
        base = max(1, int(base_limit))
        self._refresh()
        with self._lock:
            if self._disk_blocked_locked():
                return 0
            if not self._enabled() or self._level == 0:
                return base
            if self._level == 1:
                return max(1, math.ceil(base / 2))
            if self._level == 2:
                return max(1, math.ceil(base / 4))
            return 1

    def batch_size(self, requested: int) -> int:
        """Scale a batch of new work down; zero means the disk floor says "not now".

        A caller that cannot act on zero must say so at its own call site rather than
        clamp the answer back up: ``max(1, ...)`` here would turn a stopped pass into a
        full-speed one and read as an unlimited batch to a downstream default.
        """
        requested = max(1, int(requested))
        self._refresh()
        with self._lock:
            if self._disk_blocked_locked():
                return 0
            if not self._enabled() or self._level == 0:
                return requested
            divisor = {1: 2, 2: 4, 3: requested}.get(self._level, 1)
            return max(1, requested // divisor)

    def should_defer(self, group: str) -> bool:
        """Defer costly new work first, with one claim attempt after max defer."""
        now = self._refresh()
        with self._lock:
            if self._disk_blocked_locked():
                # Hard stop, above the kill switch and above the anti-starvation
                # allowance: one permitted claim per max_defer_seconds is gigabytes
                # a day through the floor.  The wait clock keeps running, so the
                # group resumes on its own as soon as the space is back.
                self._deferred_since.setdefault(group, now)
                return True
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

    def new_background_blocked(self) -> bool:
        """Whether the data filesystem is under its floor: admit no new background unit.

        For a claim loop that does not go through ``should_defer``.  It never
        cancels a started unit, deletes a byte, or gates the viewer's own demand.
        """
        self._refresh()
        with self._lock:
            return self._disk_blocked_locked()

    def disk_headroom(self) -> dict:
        """The aggregated disk/inode reading behind the current decision."""
        self._refresh()
        with self._lock:
            disk = self._disk
            return (disk.to_dict() if disk is not None
                    else DiskHeadroom(False, "unconfigured", None, 0, None, 0, "").to_dict())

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
                "disk": (self._disk.to_dict() if self._disk is not None
                         else DiskHeadroom(False, "unconfigured", None, 0, None, 0, "").to_dict()),
                "transitions": self._transitions,
                "deferred_groups": sorted(self._deferred_since),
                "scope": "container-shared; playback lease is not a client buffer measurement",
            }


def background_blocked_by_disk() -> bool:
    """The process-wide disk floor, for a worker that holds no governor of its own."""
    return get_default_governor().new_background_blocked()


def disk_floor_reason() -> Optional[str]:
    """Why the floor holds, or ``None`` when it does not.

    A held pass has to name its gate: a caller that only says "skipped" leaves an
    operator reading a silent schedule as a broken one, and ``should_defer``'s group
    wait is a different decision with a different fix.
    """
    governor = get_default_governor()
    if not governor.new_background_blocked():
        return None
    return str(governor.disk_headroom().get("reason") or "disk_floor")


_DEFAULT_GOVERNOR: Optional[AdaptiveResourceGovernor] = None
_DEFAULT_LOCK = threading.Lock()


def get_default_governor() -> AdaptiveResourceGovernor:
    global _DEFAULT_GOVERNOR
    with _DEFAULT_LOCK:
        if _DEFAULT_GOVERNOR is None:
            _DEFAULT_GOVERNOR = AdaptiveResourceGovernor()
        return _DEFAULT_GOVERNOR
