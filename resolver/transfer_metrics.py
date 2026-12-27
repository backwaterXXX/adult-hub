"""Process-local Telegram transfer counters for diagnostics (0.8.8).

Bounded, fixed-size aggregates only: no film/user/channel identifiers, no
per-block rows, no database writes. Counters reset when the process exits
and are not shared across resolver processes — see snapshot() docs.

Units are bytes (payload actually observed), never ordered block size.
Categories must not be summed when they overlap:
  provider_dropped ⊆ provider_payload (dropped subset of received)
  cache_hit_bytes ⊆ client_bytes (a hit serve is also a client serve)
  read_ahead_served_bytes ⊆ client_bytes (disjoint from cache_hit_bytes)
  resident gauge is instantaneous and not part of any period sum

What the two cache fields mean, because a ratio of either to client_bytes is
NOT "cache warmth" (0.8.24 stall report drew that conclusion from 0.8% and was
wrong both ways):
  cache_hit_bytes         bytes delivered from blocks that were already resident
                          when this stream opened — a repeat read of the same
                          ranges; these cost the provider nothing.
  read_ahead_served_bytes bytes fetched *during* this stream's lifetime (its own
                          read-ahead, or another reader's in-flight fetch it
                          joined) that were resident by the time the reader
                          reached them; latency hidden, no provider bytes this
                          stream saved. A single forward pass over a
                          never-watched file is mostly this and none of the
                          above, so its hit ratio says nothing about warmth:
                          it trends to 0% when the reader outruns its own
                          prefetch (provider-bound) and to ~100% when the
                          prefetch is instant, in both cases with zero saved.
  Bytes two concurrent readers share (one provider trip, two serves) appear as
  provider_payload_bytes < client_bytes, not in either cache field.

Periodic log semantics
----------------------
Cumulative counters are **since process start** (never reset in production).
Each periodic line carries:
  seq            — monotonic log sequence for this process (starts at 1)
  uptime_s       — seconds since process metrics init
  window_s       — seconds since the previous periodic line; on the first line
                   it is the whole span from process start, so it equals
                   uptime_s (rounds to 0 only if the first tick lands within
                   0.5 ms of init, i.e. inside a unit test)
  cumulative     — totals since process start
  delta          — change since previous periodic line; on the first line delta
                   equals cumulative (SEEK75 R3: no pre-first-tick loss), so
                   summing delta per run_id yields that run's total
  resident       — instantaneous cache gauge (not a period sum)

Restart zeros counters and seq. Multiple resolver processes each emit their
own independent lines; there is no cross-process aggregation.

Consumer-idle measurement (SEEK76 + SEEK79)
--------------------------------------------
The ``idle`` object in each periodic record reports:
  consumer_idle_s_max      — max seconds without a yield from any active
                             playback generator while parked on yield
                             (demand_in_flight=False), per window
  provider_bytes_while_idle — playback payload bytes fetched while consumers
                             were idle (parked on yield past threshold)
  idle_measurement         — "active" (parallel streams), "sequential"
                             (sequential fallback), "mixed" (both),
                             "no_active_playback_stream" (none)

SEEK79 B3: idle is only counted when the generator is parked on ``yield``
(demand_in_flight=False). Bytes fetched while the generator is actively
acquiring the next block (demand_in_flight=True) are demand-driven (resume,
seek) or source-bound (slow Telegram) — NOT consumer idle. This separation
requires the generator to call note_playback_fetch_start() before each block
acquisition and note_playback_yield() when the chunk is ready.

Limitations (SEEK77 L1/L2): a global yield timer masks one viewer's pause when
another is active; full client buffer and slow source produce similar signals.
Do not use idle fields for prefetch decisions without correlation.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import threading
import time
import uuid
from contextlib import suppress
from typing import Dict, Optional

logger = logging.getLogger(__name__)

_ROLES = ("playback", "background")
# Prompt window: 5–15 minutes. Default 5 min; clamp into that band.
_DEFAULT_LOG_INTERVAL_S = 300.0
_MIN_LOG_INTERVAL_S = 300.0
_MAX_LOG_INTERVAL_S = 900.0

# Anonymous per-process instance identifier (SEEK72 D7). Random UUID — contains
# no user/content/session data. Allows log aggregators to distinguish interleaved
# series from multiple resolver processes and to segment cumulative counters
# across restarts without external container-name correlation.
_RUN_ID = uuid.uuid4().hex[:12]

# Logger task singleton (SEEK72 D6). Prevents duplicate periodic logger tasks
# when start_transfer_metrics_log() is called more than once in a process.
_LOGGER_TASK: Optional[asyncio.Task] = None
_LOGGER_LOCK = threading.Lock()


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


def current_provider_attempt() -> Optional[_AttemptPayload]:
    """The live attempt accumulator, so a caller can read it after it detaches.

    Needed when a fetch attempt is abandoned instead of awaited: the task keeps
    adding to this object, so its payload can only be booked once it finishes.
    """
    return _ATTEMPT.get()


class RoleTransferCounters:
    """One role's fixed counter set. Not thread-safe alone; use TransferMetrics."""

    __slots__ = (
        "provider_payload_bytes",
        "provider_dropped_bytes",
        "client_bytes",
        "cache_hit_bytes",
        "read_ahead_served_bytes",
        "blocks_completed",
        "block_completed_bytes",
        "evicted_unused_bytes",
    )

    def __init__(self) -> None:
        self.provider_payload_bytes = 0
        self.provider_dropped_bytes = 0
        self.client_bytes = 0
        self.cache_hit_bytes = 0
        self.read_ahead_served_bytes = 0
        self.blocks_completed = 0
        self.block_completed_bytes = 0
        self.evicted_unused_bytes = 0

    def snapshot(self) -> Dict[str, int]:
        return {
            "provider_payload_bytes": self.provider_payload_bytes,
            "provider_dropped_bytes": self.provider_dropped_bytes,
            "client_bytes": self.client_bytes,
            "cache_hit_bytes": self.cache_hit_bytes,
            "read_ahead_served_bytes": self.read_ahead_served_bytes,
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
        self._started_monotonic = time.monotonic()
        self._log_seq = 0
        self._last_logged_at: Optional[float] = None
        self._last_logged_totals: Optional[Dict[str, int]] = None
        # SEEK76 + SEEK79: consumer-idle measurement for open playback Ranges.
        # Signal: no yield from any active playback stream generator for
        # > _IDLE_THRESHOLD_S while the generator is suspended on yield
        # (demand_in_flight=False). This measures "consumer not receiving" —
        # it does NOT distinguish user pause from full client buffer.
        # Background traffic and closed Ranges are excluded.
        # SEEK79 B3: demand_in_flight distinguishes "generator actively fetching"
        # (consumer demanded data / slow source) from "generator parked on yield"
        # (consumer idle). Only the latter counts as idle.
        _IDLE_THRESHOLD_S = 15.0
        self._idle_threshold_s = _IDLE_THRESHOLD_S
        self._playback_streams_active = 0  # parallel mode streams
        self._playback_streams_sequential = 0  # SEEK79 B2: sequential mode streams
        self._last_playback_yield_at: Optional[float] = None
        self._demand_in_flight = False  # SEEK79 B3: generator actively fetching
        self._consumer_idle_s_max = 0.0  # per-window max, reset each record
        self._provider_bytes_while_idle = 0  # per-window, reset each record

    @staticmethod
    def _bucket(role: str) -> str:
        """Map transfer roles to metrics buckets (SEEK75 R2).

        ``probe`` (small ≤128 KiB reads) is background work — it is not
        viewer-initiated playback. Unknown roles default to ``playback``
        (conservative: viewer traffic must not be hidden in background).
        Role assignment is independent of PLAYBACK_PRIORITY_ENABLED — that
        flag controls scheduling priority only, not metrics attribution.
        """
        if role == "probe":
            return "background"
        return role if role in _ROLES else "playback"

    def add_provider_payload(self, n: int, role: str = "playback") -> None:
        if n <= 0:
            return
        att = _ATTEMPT.get()
        if att is not None:
            att.bytes += n
        with self._lock:
            bucket = self._bucket(role)
            self._roles[bucket].provider_payload_bytes += n
            # SEEK76 + SEEK79 B3: track provider bytes fetched while playback
            # consumers are idle (> threshold since last yield AND generator
            # parked on yield, not actively fetching). Background excluded.
            # demand_in_flight=True means the fetch is demand-driven (resume,
            # seek) or source-bound (slow Telegram) — NOT consumer idle.
            total_active = (
                self._playback_streams_active + self._playback_streams_sequential
            )
            if bucket == "playback" and total_active > 0:
                now = time.monotonic()
                self._update_idle_locked(now)
                if (
                    not self._demand_in_flight
                    and self._last_playback_yield_at is not None
                    and now - self._last_playback_yield_at > self._idle_threshold_s
                ):
                    self._provider_bytes_while_idle += n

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

    def add_read_ahead_served_bytes(self, n: int, role: str = "playback") -> None:
        if n <= 0:
            return
        with self._lock:
            self._roles[self._bucket(role)].read_ahead_served_bytes += n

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

    # --- SEEK76 + SEEK79: consumer-idle measurement ---

    def note_playback_stream_open(self, mode: str = "parallel") -> None:
        """Register an active playback stream generator (open Range).

        SEEK79 B2: ``mode`` distinguishes ``"parallel"`` (prefetching stream
        manager) from ``"sequential"`` (standalone fallback). Both count as
        active playback for idle measurement; the mode is reported in logs.
        """
        with self._lock:
            if mode == "sequential":
                self._playback_streams_sequential += 1
            else:
                self._playback_streams_active += 1
            if self._last_playback_yield_at is None:
                self._last_playback_yield_at = time.monotonic()
                self._demand_in_flight = False

    def note_playback_stream_close(self, mode: str = "parallel") -> None:
        """Unregister a playback stream generator (Range closed).

        SEEK79 B1: flush the pending idle maximum BEFORE clearing the timer,
        so a pause that ends with close (not yield) is not lost.
        """
        with self._lock:
            now = time.monotonic()
            # B1: save idle max before state change.
            self._update_idle_locked(now)
            if mode == "sequential":
                self._playback_streams_sequential = max(
                    0, self._playback_streams_sequential - 1
                )
            else:
                self._playback_streams_active = max(
                    0, self._playback_streams_active - 1
                )
            if (
                self._playback_streams_active == 0
                and self._playback_streams_sequential == 0
            ):
                self._last_playback_yield_at = None
                self._demand_in_flight = False

    def note_playback_yield(self) -> None:
        """Record that a playback consumer received a chunk (yield happened).

        SEEK79 B1: flush the pending idle maximum BEFORE overwriting the
        timestamp, so a pause that ends with resume-from-cache (yield without
        intervening fetch) is not lost.
        SEEK79 B3: yield marks the generator as parked (demand_in_flight=False).
        """
        with self._lock:
            now = time.monotonic()
            # B1: save idle max before overwriting the timer.
            self._update_idle_locked(now)
            self._last_playback_yield_at = now
            self._demand_in_flight = False

    def note_playback_fetch_start(self) -> None:
        """SEEK79 B3: mark that the generator resumed and is actively fetching.

        Called when the generator wakes from a yield and begins acquiring the
        next block. While demand_in_flight is True, provider bytes are NOT
        counted as idle — they are demand-driven (resume, seek) or source-bound
        (slow Telegram), not consumer-idle prefetch.
        """
        with self._lock:
            now = time.monotonic()
            # Flush idle accumulated while parked on the previous yield.
            self._update_idle_locked(now)
            self._demand_in_flight = True

    def _update_idle_locked(self, now: float) -> None:
        """Update per-window idle max. Called under lock before snapshotting.

        Only counts when playback streams are active AND the generator is
        parked on yield (demand_in_flight=False, SEEK79 B3). The idle signal is
        'no yield from any active playback consumer for > threshold while not
        actively fetching'. This does NOT distinguish user pause from full
        client buffer.
        """
        total_active = (
            self._playback_streams_active + self._playback_streams_sequential
        )
        if total_active <= 0 or self._last_playback_yield_at is None:
            return
        if self._demand_in_flight:
            return  # B3: actively fetching — not consumer idle.
        idle_s = now - self._last_playback_yield_at
        if idle_s > self._idle_threshold_s:
            self._consumer_idle_s_max = max(self._consumer_idle_s_max, idle_s)

    def snapshot(self) -> Dict[str, object]:
        """JSON-safe snapshot. resident is a gauge; roles are period sums."""
        with self._lock:
            return {
                "cache_resident_bytes": self._cache_resident_bytes,
                "playback": self._roles["playback"].snapshot(),
                "background": self._roles["background"].snapshot(),
                "totals": self._totals_locked(),
            }

    def _totals_locked(self) -> Dict[str, int]:
        keys = RoleTransferCounters.__slots__
        totals = dict.fromkeys(keys, 0)
        for role in _ROLES:
            snap = self._roles[role].snapshot()
            for key in keys:
                totals[key] += snap[key]
        return totals

    @staticmethod
    def _delta(
        current: Dict[str, int], previous: Optional[Dict[str, int]]
    ) -> Dict[str, int]:
        if previous is None:
            return dict.fromkeys(current, 0)
        return {key: current[key] - previous.get(key, 0) for key in current}

    def period_log_record(self) -> Dict[str, object]:
        """One bounded periodic record: cumulative since start + delta vs previous log.

        Advances seq. Safe to call from a single logger task only (not concurrent).
        Includes anonymous ``run_id`` (SEEK72 D7) so aggregators can distinguish
        interleaved process series and segment cumulative counters across restarts.

        SEEK75 R3: the first record's ``delta`` equals its ``cumulative`` (not
        zero) and ``window_s`` equals ``uptime_s`` — the first window spans
        from process start to the first tick. This way summing ``delta`` per
        ``run_id`` yields the correct total without losing pre-first-tick
        traffic. ``logged_at`` provides a UTC wall-clock timestamp for
        external windowing (e.g. 24h boundaries).
        """
        with self._lock:
            now = time.monotonic()
            # SEEK76: update idle max before snapshotting.
            self._update_idle_locked(now)
            totals = self._totals_locked()
            uptime_s = round(now - self._started_monotonic, 3)
            if self._last_logged_at is None:
                # R3: first window spans process start → first tick.
                # delta = cumulative (no previous baseline to subtract).
                window_s = uptime_s
                delta = dict(totals)
            else:
                window_s = round(now - self._last_logged_at, 3)
                delta = self._delta(totals, self._last_logged_totals)
            self._log_seq += 1
            # SEEK76 + SEEK79: idle metrics are per-window (reset after each record).
            # consumer_idle_s_max: max idle seconds observed this window (0 if
            # no active playback streams or none exceeded threshold).
            # provider_bytes_while_idle: playback payload fetched while consumers
            # were idle this window (generator parked on yield, SEEK79 B3).
            # Denominator for idle ratio: delta provider_payload_bytes for
            # playback in the same window.
            # SEEK79 B2: idle_measurement distinguishes parallel, sequential,
            # mixed, and no-active-stream states.
            total_parallel = self._playback_streams_active
            total_sequential = self._playback_streams_sequential
            if total_parallel > 0 and total_sequential > 0:
                idle_mode = "mixed"
            elif total_parallel > 0:
                idle_mode = "active"
            elif total_sequential > 0:
                idle_mode = "sequential"
            else:
                idle_mode = "no_active_playback_stream"
            idle_record: Dict[str, object] = {
                "consumer_idle_s_max": round(self._consumer_idle_s_max, 3),
                "provider_bytes_while_idle": self._provider_bytes_while_idle,
                "idle_measurement": idle_mode,
            }
            record: Dict[str, object] = {
                "run_id": _RUN_ID,
                "seq": self._log_seq,
                "logged_at": time.time(),
                "uptime_s": uptime_s,
                "window_s": window_s,
                "resident": self._cache_resident_bytes,
                "cumulative": totals,
                "delta": delta,
                "playback": self._roles["playback"].snapshot(),
                "background": self._roles["background"].snapshot(),
                "idle": idle_record,
            }
            # Reset per-window idle metrics.
            self._consumer_idle_s_max = 0.0
            self._provider_bytes_while_idle = 0
            # SEEK79 B1: checkpoint the idle timer at the window boundary.
            # Without this, an idle period spanning two windows would be
            # double-counted (the next window would measure from the original
            # yield, not from this record). After checkpoint, the next window
            # measures idle from this record's timestamp.
            if self._last_playback_yield_at is not None:
                self._last_playback_yield_at = now
            self._last_logged_at = now
            self._last_logged_totals = totals
            return record

    def reset(self) -> None:
        with self._lock:
            for role in _ROLES:
                self._roles[role] = RoleTransferCounters()
            self._cache_resident_bytes = 0
            # Tests only: production counters stay cumulative until process exit.
            self._log_seq = 0
            self._last_logged_at = None
            self._last_logged_totals = None
            # SEEK76 + SEEK79: reset idle tracking state.
            self._playback_streams_active = 0
            self._playback_streams_sequential = 0
            self._last_playback_yield_at = None
            self._demand_in_flight = False
            self._consumer_idle_s_max = 0.0
            self._provider_bytes_while_idle = 0


_METRICS = TransferMetrics()


def get_transfer_metrics() -> TransferMetrics:
    return _METRICS


def transfer_log_interval_seconds() -> float:
    """Periodic log interval in seconds, clamped to 5–15 minutes."""
    raw = os.getenv("TRANSFER_METRICS_LOG_INTERVAL_SECONDS", "").strip()
    try:
        value = float(raw) if raw else _DEFAULT_LOG_INTERVAL_S
    except (TypeError, ValueError):
        return _DEFAULT_LOG_INTERVAL_S
    return max(_MIN_LOG_INTERVAL_S, min(value, _MAX_LOG_INTERVAL_S))


def transfer_log_enabled() -> bool:
    """Opt-out flag: set TRANSFER_METRICS_LOG_ENABLED=false to silence periodic lines."""
    raw = os.getenv("TRANSFER_METRICS_LOG_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def format_period_log_line(record: Dict[str, object]) -> str:
    """Single-line, ID-free JSON payload for the periodic log entry."""
    # separators keep the line small; no indent.
    return json.dumps(record, separators=(",", ":"), sort_keys=True)


async def _periodic_log_loop(interval_s: float) -> None:
    """One background task: sleep, snapshot, log; never raises into lifespan.

    SEEK72 D9 + SEEK79 B4: the log line is formatted BEFORE period_log_record()
    commits the new baseline. If formatting or logger.info() raises, the
    baseline is rolled back so the next tick's delta covers the full interval
    (no silent data loss). SEEK79 B4: the rollback also restores per-window
    idle fields (_consumer_idle_s_max, _provider_bytes_while_idle) — otherwise
    an idle window would be silently discarded on a transient logger error.
    """
    metrics = get_transfer_metrics()
    while True:
        try:
            await asyncio.sleep(interval_s)
            # Snapshot current baseline so we can roll back on emission failure.
            with metrics._lock:
                saved_seq = metrics._log_seq
                saved_at = metrics._last_logged_at
                saved_totals = metrics._last_logged_totals
                # SEEK79 B4: also save per-window idle fields.
                saved_idle_max = metrics._consumer_idle_s_max
                saved_idle_bytes = metrics._provider_bytes_while_idle
            try:
                record = metrics.period_log_record()
                line = format_period_log_line(record)
                logger.info("transfer_metrics %s", line)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Roll back baseline — next tick's delta covers the full interval.
                with metrics._lock:
                    metrics._log_seq = saved_seq
                    metrics._last_logged_at = saved_at
                    metrics._last_logged_totals = saved_totals
                    # SEEK79 B4: restore idle fields too.
                    metrics._consumer_idle_s_max = saved_idle_max
                    metrics._provider_bytes_while_idle = saved_idle_bytes
                raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Telemetry must not affect playback; skip this tick.
            logger.warning(
                "transfer_metrics periodic log failed (%s)", type(exc).__name__
            )


def start_transfer_metrics_log():
    """Start the single periodic logger task, or None when disabled/no loop.

    SEEK72 D6: singleton — returns the existing task if already running,
    preventing duplicate periodic log lines from double starts.
    """
    global _LOGGER_TASK
    if not transfer_log_enabled():
        return None
    with _LOGGER_LOCK:
        if _LOGGER_TASK is not None and not _LOGGER_TASK.done():
            return _LOGGER_TASK
        try:
            _LOGGER_TASK = asyncio.get_running_loop().create_task(
                _periodic_log_loop(transfer_log_interval_seconds())
            )
            return _LOGGER_TASK
        except RuntimeError:
            return None
        except Exception:
            logger.debug("transfer_metrics logger could not start", exc_info=True)
            return None


async def stop_transfer_metrics_log(task) -> None:
    """Cancel the periodic logger so shutdown does not wait on its sleep."""
    global _LOGGER_TASK
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task
    with _LOGGER_LOCK:
        if _LOGGER_TASK is task:
            _LOGGER_TASK = None
