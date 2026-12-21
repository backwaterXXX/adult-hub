"""Passive Linux/process resource measurements with explicit scope limits.

Cgroup values describe the whole container, not one job.  Process values describe
this interpreter and its reaped children; they must not be attributed to several
jobs independently.  Missing values stay ``None``/empty instead of becoming zero.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import resource
import sys
import time
from typing import Callable, Optional


@dataclass(frozen=True)
class ResourceSnapshot:
    captured_monotonic: float
    captured_wall: float
    process_cpu_seconds: float
    children_cpu_seconds: float
    process_max_rss_bytes: int
    children_max_rss_bytes: int
    process_rss_bytes: Optional[int]
    disk: dict[str, int]
    cgroup_cpu_seconds: Optional[float]
    cgroup_cpu_limit: Optional[float]
    cgroup_memory_current_bytes: Optional[int]
    cgroup_memory_limit_bytes: Optional[int]
    cgroup_source: str

    def to_dict(self) -> dict:
        return {
            "captured_monotonic": self.captured_monotonic,
            "captured_wall": self.captured_wall,
            "process_cpu_seconds": self.process_cpu_seconds,
            "children_cpu_seconds": self.children_cpu_seconds,
            "process_max_rss_bytes": self.process_max_rss_bytes,
            "children_max_rss_bytes": self.children_max_rss_bytes,
            "process_rss_bytes": self.process_rss_bytes,
            "disk": dict(self.disk),
            "cgroup": {
                "source": self.cgroup_source,
                "cpu_seconds": self.cgroup_cpu_seconds,
                "cpu_limit": self.cgroup_cpu_limit,
                "memory_current_bytes": self.cgroup_memory_current_bytes,
                "memory_limit_bytes": self.cgroup_memory_limit_bytes,
            },
        }


def _values(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="ascii").splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2:
            result[parts[0]] = parts[1]
    return result


def _number(raw: Optional[str], scale: float = 1.0) -> Optional[float]:
    if raw is None or raw == "max":
        return None
    try:
        return float(raw) * scale
    except (TypeError, ValueError):
        return None


def _reasonable_memory_limit(value: Optional[float]) -> Optional[int]:
    if value is None or value <= 0 or value >= float(1 << 60):
        return None
    return int(value)


class ResourceSampler:
    """Read process, child and cgroup counters without changing workload policy."""

    def __init__(
        self,
        *,
        proc_root: str | Path = "/proc",
        cgroup_root: str | Path = "/sys/fs/cgroup",
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        cpu_count: Optional[int] = None,
    ) -> None:
        self.proc_root = Path(proc_root)
        self.cgroup_root = Path(cgroup_root)
        self.clock = clock
        self.wall_clock = wall_clock
        self.cpu_count = max(1, cpu_count or os.cpu_count() or 1)

    def _cgroup(self) -> tuple[Optional[float], Optional[float], Optional[int], Optional[int], str]:
        root = self.cgroup_root
        try:
            cpu = _values(root / "cpu.stat")
            usage = _number(cpu.get("usage_usec"), 0.000001)
            maximum = (root / "cpu.max").read_text(encoding="ascii").split()
            quota = _number(maximum[0] if maximum else None)
            period = _number(maximum[1] if len(maximum) > 1 else None)
            limit = quota / period if quota is not None and period else None
            current = _number(_values(root / "memory.current").get("current"))
            if current is None:
                try:
                    current = float((root / "memory.current").read_text(encoding="ascii").strip())
                except (OSError, ValueError):
                    current = None
            try:
                memory_max: Optional[float] = float((root / "memory.max").read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                memory_max = None
            return (usage, limit, int(current) if current is not None else None,
                    _reasonable_memory_limit(memory_max), "cgroup-v2")
        except (OSError, ValueError, IndexError):
            pass

        try:
            usage_raw = float((root / "cpu/cpuacct.usage").read_text(encoding="ascii").strip())
            quota = _number((root / "cpu/cpu.cfs_quota_us").read_text(encoding="ascii").strip())
            period = _number((root / "cpu/cpu.cfs_period_us").read_text(encoding="ascii").strip())
            limit = quota / period if quota is not None and quota > 0 and period else None
            current = _number((root / "memory/memory.usage_in_bytes").read_text(encoding="ascii").strip())
            memory_max = _number((root / "memory/memory.limit_in_bytes").read_text(encoding="ascii").strip())
            return (usage_raw / 1_000_000_000.0, limit,
                    int(current) if current is not None else None,
                    _reasonable_memory_limit(memory_max), "cgroup-v1")
        except (OSError, ValueError):
            return None, None, None, None, "unavailable"

    def _process_rss(self) -> Optional[int]:
        try:
            resident_pages = int((self.proc_root / "self/statm").read_text(encoding="ascii").split()[1])
            return resident_pages * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            return None

    def _disk(self) -> dict[str, int]:
        try:
            values = _values(self.proc_root / "self/io")
        except OSError:
            return {}
        result: dict[str, int] = {}
        for key in ("rchar", "wchar", "read_bytes", "write_bytes"):
            try:
                result[key] = int(values[key])
            except (KeyError, TypeError, ValueError):
                continue
        return result

    def sample(self) -> ResourceSnapshot:
        own = resource.getrusage(resource.RUSAGE_SELF)
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        rss_scale = 1 if sys.platform == "darwin" else 1024
        cpu_seconds, cpu_limit, memory_current, memory_limit, source = self._cgroup()
        return ResourceSnapshot(
            captured_monotonic=self.clock(),
            captured_wall=self.wall_clock(),
            process_cpu_seconds=own.ru_utime + own.ru_stime,
            children_cpu_seconds=children.ru_utime + children.ru_stime,
            process_max_rss_bytes=int(own.ru_maxrss * rss_scale),
            children_max_rss_bytes=int(children.ru_maxrss * rss_scale),
            process_rss_bytes=self._process_rss(),
            disk=self._disk(),
            cgroup_cpu_seconds=cpu_seconds,
            cgroup_cpu_limit=cpu_limit,
            cgroup_memory_current_bytes=memory_current,
            cgroup_memory_limit_bytes=memory_limit,
            cgroup_source=source,
        )


def cpu_utilization(before: ResourceSnapshot, after: ResourceSnapshot, *, cpu_count: int = 1) -> tuple[Optional[float], str]:
    """Return (utilization, scope); the first cgroup sample has no CPU delta."""
    elapsed = after.captured_monotonic - before.captured_monotonic
    if elapsed <= 0:
        return None, "unavailable"
    cgroup_limit_unavailable = False
    if (before.cgroup_cpu_seconds is not None and after.cgroup_cpu_seconds is not None
            and before.cgroup_source == after.cgroup_source != "unavailable"):
        limit = after.cgroup_cpu_limit or before.cgroup_cpu_limit
        if limit and limit > 0:
            used = max(0.0, after.cgroup_cpu_seconds - before.cgroup_cpu_seconds)
            return used / elapsed / limit, "container-shared"
        # A host cgroup without a quota must not be presented as a container
        # limit.  Fall back to the explicitly shared process counters instead.
        cgroup_limit_unavailable = True
    used = max(0.0, after.process_cpu_seconds - before.process_cpu_seconds)
    used += max(0.0, after.children_cpu_seconds - before.children_cpu_seconds)
    scope = "process-and-reaped-children-shared-approximate"
    if cgroup_limit_unavailable:
        scope += "-cgroup-limit-unavailable"
    return used / elapsed / max(1, cpu_count), scope


def memory_utilization(snapshot: ResourceSnapshot) -> Optional[float]:
    current = snapshot.cgroup_memory_current_bytes
    limit = snapshot.cgroup_memory_limit_bytes
    if current is None or not limit or limit <= 0:
        return None
    return max(0.0, current / limit)


def resource_delta(before: ResourceSnapshot, after: ResourceSnapshot, *, cpu_count: int = 1) -> dict:
    """Return counters plus warnings; lifetime max RSS is not a stage peak."""
    cpu, cpu_scope = cpu_utilization(before, after, cpu_count=cpu_count)
    disk = {
        key: max(0, after.disk.get(key, 0) - before.disk.get(key, 0))
        for key in ("rchar", "wchar", "read_bytes", "write_bytes")
        if key in before.disk and key in after.disk
    }
    return {
        "wall_seconds": max(0.0, after.captured_monotonic - before.captured_monotonic),
        "cpu_utilization": cpu,
        "cpu_scope": cpu_scope,
        "process_cpu_seconds": max(0.0, after.process_cpu_seconds - before.process_cpu_seconds),
        "children_cpu_seconds": max(0.0, after.children_cpu_seconds - before.children_cpu_seconds),
        "process_max_rss_bytes_lifetime": after.process_max_rss_bytes,
        "children_max_rss_bytes_lifetime": after.children_max_rss_bytes,
        "process_rss_bytes_last": after.process_rss_bytes,
        "disk": disk,
        "disk_scope": "process-only; physical read_bytes/write_bytes may be unavailable",
        "memory_scope": "ru_maxrss is a lifetime high-water mark, not a per-stage peak",
        "memory_utilization": memory_utilization(after),
        "cgroup_source": after.cgroup_source,
    }
