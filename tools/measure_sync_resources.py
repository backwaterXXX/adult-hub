#!/usr/bin/env python3
"""Deterministic, synthetic before/after workload; never contacts Telegram or a DB.

The fake player and fake byte cache are not a real client/player benchmark.  The
script measures this host running synthetic work and clearly labels shared process
metrics.  ``legacy`` is the pre-optimization policy; ``adaptive`` imports the real
 governor when that module is available.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.resource_metrics import ResourceSampler, resource_delta  # noqa: E402

GROUPS = ("sync", "thumbnails", "phash", "face")
SESSION_THINK_SECONDS = 0.020


def percentile(values: list[float], fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(len(ordered) * fraction + 0.999999) - 1))
    return ordered[index]


def median(values: list[float]) -> Optional[float]:
    return percentile(values, 0.5)


def material(bitrate_kbps: int) -> bytes:
    # One second of deterministic synthetic payload at the requested bitrate.
    size = bitrate_kbps * 1000 // 8
    seed = hashlib.sha256(f"adult-hub-synthetic-{bitrate_kbps}".encode()).digest()
    return (seed * (size // len(seed) + 1))[:size]


def burn(group: str, payload: bytes) -> None:
    factor = {"sync": 1, "thumbnails": 2, "phash": 3, "face": 5, "playback": 1}[group]
    digest = payload
    for index in range(factor):
        digest = hashlib.sha256(digest + bytes((index,))).digest()
    # Synthetic numerical work only; this is not face detection or biometric analysis.
    if group == "face":
        sum((index * index) % 97 for index in range(2000))
    time.sleep(0.002 * factor)


class FakeTelegram:
    def __init__(self, payload: bytes, warm: bool) -> None:
        self.payload = payload
        self.cache = {(group, 0, len(payload)): payload for group in (*GROUPS, "playback")} if warm else {}
        self.downloads = dict.fromkeys((*GROUPS, "playback"), 0)
        self._lock = threading.Lock()

    def read(self, group: str, offset: int = 0, length: Optional[int] = None) -> bytes:
        end = len(self.payload) if length is None else min(len(self.payload), offset + length)
        key = (group, offset, end - offset)
        with self._lock:
            cached = self.cache.get(key)
            if cached is None:
                cached = self.payload[offset:end]
                self.cache[key] = cached
                self.downloads[group] += len(cached)
        return cached

    def downloads_snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self.downloads)


def make_governor(policy: str, active: threading.Event):
    if policy == "legacy":
        return None
    from common.adaptive_throttle import AdaptiveResourceGovernor
    return AdaptiveResourceGovernor(
        playback_active=active.is_set,
        max_defer_seconds=0.20,
        resume_stable_seconds=0.03,
        sample_seconds=0.01,
    )


def _queue_snapshot(queue: list[tuple[str, float]], queue_lock: threading.Lock) -> dict[str, dict]:
    with queue_lock:
        now = time.time()
        result = {group: {"pending": 0, "oldest_age_seconds": None} for group in GROUPS}
        for group, created in queue:
            age = max(0.0, now - created)
            result[group]["pending"] += 1
            previous = result[group]["oldest_age_seconds"]
            if previous is None or age > previous:
                result[group]["oldest_age_seconds"] = age
        return result


def _run_background_worker(
    queue: list[tuple[str, float]],
    queue_lock: threading.Lock,
    governor: Any,
    defer_events: dict[str, int],
    limit_samples: list[int],
    sampler: ResourceSampler,
    telegram: FakeTelegram,
    active: threading.Event,
    group_metrics: dict[str, dict],
) -> None:
    while True:
        with queue_lock:
            if not queue:
                return
            group, _created = queue[0]
        if governor is not None and governor.should_defer(group):
            defer_events[group] += 1
            time.sleep(0.003)
            continue
        with queue_lock:
            if not queue:
                return
            queue.pop(0)
        if governor is not None:
            limit_samples.append(governor.background_limit(3))
            governor.note_started(group)
        before = sampler.sample()
        started = time.perf_counter()
        payload = telegram.read(group)
        burn(group, payload)
        elapsed = time.perf_counter() - started
        after = sampler.sample()
        metrics = resource_delta(before, after)
        metrics.update({
            "network_bytes": telegram.downloads[group],
            "wall_seconds_measured": elapsed,
            "scope": "shared-with-synthetic-player" if active.is_set() else "process-shared",
        })
        group_metrics[group] = metrics


def run_scenario(policy: str, bitrate: int, warm: bool, background: bool) -> dict:
    telegram = FakeTelegram(material(bitrate), warm)
    active = threading.Event()
    governor = make_governor(policy, active)
    sampler = ResourceSampler()
    queue = [(group, time.time() - age) for group, age in zip(GROUPS, (120, 90, 60, 30))] if background else []
    queue_lock = threading.Lock()
    group_metrics: dict[str, dict] = {}
    limit_samples: list[int] = []
    defer_events = dict.fromkeys(GROUPS, 0)

    initial_queue = _queue_snapshot(queue, queue_lock)
    initial_depth = sum(item["pending"] for item in initial_queue.values())
    oldest_age = max((item["oldest_age_seconds"] or 0.0 for item in initial_queue.values()), default=0.0)

    thread = threading.Thread(
        target=_run_background_worker,
        args=(queue, queue_lock, governor, defer_events, limit_samples, sampler, telegram, active, group_metrics),
        name="synthetic-background",
    ) if background else None
    # Start the viewer lease before the worker so every policy sees the same
    # playback+background initial condition.
    active.set()
    if thread is not None:
        thread.start()

    operations: dict[str, list[float]] = {"start": [], "seek_forward": [], "seek_backward": [], "interrupt": []}
    stalls = 0
    during_playback = telegram.downloads_snapshot()
    during_queue = _queue_snapshot(queue, queue_lock)
    session_started = time.perf_counter()
    for name, offset, length in (
        ("start", 0, 16384),
        ("seek_forward", len(telegram.payload) // 2, 16384),
        ("seek_backward", 0, 16384),
        ("interrupt", len(telegram.payload) // 3, 16384),
    ):
        started = time.perf_counter()
        payload = telegram.read("playback", offset, length)
        burn("playback", payload)
        elapsed = time.perf_counter() - started
        operations[name].append(elapsed)
        stalls += int(elapsed > 0.020)
        # Keep the synthetic viewer lease active between operations.  This is
        # outside the timed operation and is identical for both policies, so a
        # slow background queue cannot hide a transfer that belongs in-session.
        if background and name != "interrupt":
            time.sleep(SESSION_THINK_SECONDS)
        if name == "interrupt":
            during_queue = _queue_snapshot(queue, queue_lock)
            during_playback = telegram.downloads_snapshot()
            active.clear()
    session_elapsed = time.perf_counter() - session_started
    active.clear()
    drain_started = time.perf_counter()
    if thread is not None:
        thread.join(timeout=30)
        if thread.is_alive():
            raise RuntimeError("synthetic queue did not drain")
    drain_elapsed = time.perf_counter() - drain_started
    after_drain = telegram.downloads_snapshot()
    after_queue = _queue_snapshot(queue, queue_lock)

    return {
        "policy": policy,
        "bitrate_kbps": bitrate,
        "cache": "warm" if warm else "cold",
        "load": "playback+background" if background else "playback-idle",
        "synthetic": True,
        "operations_seconds": operations,
        "stalls": stalls,
        "stalls_per_hour": stalls / (session_elapsed / 3600.0) if session_elapsed > 0 else None,
        "session_seconds": session_elapsed,
        "session_think_seconds_per_operation": SESSION_THINK_SECONDS if background else 0.0,
        "queue": {
            "initial_depth": initial_depth,
            "oldest_age_seconds": oldest_age,
            "remaining_depth": len(queue),
            "catch_up_seconds_after_session": drain_elapsed,
        },
        "queue_initial_by_group": initial_queue,
        "queue_during_playback_by_group": during_queue,
        "queue_after_drain_by_group": after_queue,
        "groups": group_metrics,
        "background_limit_samples": limit_samples,
        "defer_events": defer_events,
        "network_bytes": after_drain,
        "network_bytes_during_playback": during_playback,
        "network_bytes_after_drain": after_drain,
        "limitations": [
            "fake Telegram and fake cache; no wire transfer",
            "fake player; start/seek/stall values are not ExoPlayer/HTML5/desktop measurements",
            "controlled think time keeps the fake lease active between operations; it is not viewer behavior",
            "process and cgroup metrics are shared and approximate during concurrent work",
        ],
    }


def child_probe() -> dict:
    sampler = ResourceSampler()
    before = sampler.sample()
    subprocess.run(
        [sys.executable, "-c", "import hashlib; x=b'synthetic'; [None for _ in range(2000) if not (x:=hashlib.sha256(x).digest())]"],
        check=True,
        timeout=30,
    )
    after = sampler.sample()
    result = resource_delta(before, after)
    result["scope"] = "reaped-direct-child shared probe; child disk and stage peak RAM unavailable"
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", choices=("legacy", "adaptive"), default="legacy")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")

    scenarios = []
    for _repeat in range(args.repeats):
        for bitrate in (800, 4000):
            for warm in (False, True):
                for background in (False, True):
                    scenarios.append(run_scenario(args.policy, bitrate, warm, background))

    def values(name: str, background: Optional[bool] = None) -> list[float]:
        return [
            scenario["operations_seconds"][name][0]
            for scenario in scenarios
            if background is None or (scenario["load"] == "playback+background") == background
        ]

    start_values = values("start")
    catch_up_values = [s["queue"]["catch_up_seconds_after_session"] for s in scenarios]
    stalls_per_hour = [s["stalls_per_hour"] for s in scenarios if s["stalls_per_hour"] is not None]

    report = {
        "schema": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "policy": args.policy,
        "synthetic": True,
        "version": (ROOT / "VERSION").read_text().strip(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "device": platform.machine(),
        "repeats_per_cell": args.repeats,
        "cells": len(scenarios) // args.repeats,
        "summary": {
            "start_median_seconds": median(start_values),
            "start_p95_seconds": percentile(start_values, 0.95),
            "start_min_seconds": min(start_values, default=None),
            "start_max_seconds": max(start_values, default=None),
            "seek_forward_median_seconds": median(values("seek_forward")),
            "seek_forward_p95_seconds": percentile(values("seek_forward"), 0.95),
            "seek_backward_median_seconds": median(values("seek_backward")),
            "seek_backward_p95_seconds": percentile(values("seek_backward"), 0.95),
            "interrupt_median_seconds": median(values("interrupt")),
            "interrupt_p95_seconds": percentile(values("interrupt"), 0.95),
            "background_start_p95_seconds": percentile(values("start", True), 0.95),
            "idle_start_p95_seconds": percentile(values("start", False), 0.95),
            "catch_up_median_seconds": median(catch_up_values),
            "catch_up_p95_seconds": percentile(catch_up_values, 0.95),
            "catch_up_min_seconds": min(catch_up_values, default=None),
            "catch_up_max_seconds": max(catch_up_values, default=None),
            "max_catch_up_seconds": max(catch_up_values, default=0.0),
            "total_stalls": sum(s["stalls"] for s in scenarios),
            "max_stalls_per_hour": max(stalls_per_hour, default=None),
        },
        "scenarios": scenarios,
        "child_probe": child_probe(),
        "limitations": [
            "All workload, network, cache and player results are synthetic.",
            "No real movies, bitrates on a wire, biometric model, Telegram account or production database was used.",
            "Real start/resume p95, player stalls and visual smoothness remain unverified.",
            "Cold/warm means this script's fake cache only; OS and Telegram caches were not controlled.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, args.output)
    print(json.dumps(report["summary"], sort_keys=True))
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
