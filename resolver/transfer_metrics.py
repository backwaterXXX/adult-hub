"""Process-local Telegram transfer counters for diagnostics (0.8.8).

Bounded, fixed-size aggregates only: no film/user/channel identifiers, no
per-block rows, no database writes. Counters reset when the process exits
and are not shared across resolver processes — see snapshot() docs.

Units are bytes (payload actually observed), never ordered block size.
Categories must not be summed when they overlap:
  provider_dropped ⊆ provider_payload (dropped subset of received)
  cache_hit_bytes ⊆ client_bytes (a hit serve is also a client serve)
  read_ahead_served_bytes ⊆ client_bytes (disjoint from cache_hit_bytes)
  shared_fetch_cross_task_bytes ⊆ shared_fetch_saved_bytes
  shared_fetch_saved_bytes is an avoided-request counter, not traffic: it never
  enters provider_payload_bytes / client_bytes and must not be summed with them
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
  Bytes two concurrent readers share (one provider trip, two serves) showed up
  only as provider_payload_bytes < client_bytes, not in either cache field. That
  inequality bounds but does not attribute: a block re-read by the same task, a
  task's own read-ahead and a join across tasks all widen it identically, so the
  saving is counted directly instead -- at the serve, in telegram_stream
  ``_book_shared_serve``, never at the join:
  shared_fetch_joins          readers delivered a block whose provider trip another
                              reader's serve had already paid for. One trip pays one
                              block, so a trip serving N readers books N-1 joins.
  shared_fetch_saved_bytes    the block length each of those readers never requested
                              (so saved == sum of booked block lengths). A lower
                              bound on wire bytes: the request-size ladder can round
                              a real avoided request up above it. A trip that failed,
                              was abandoned, or was never reached books nothing --
                              an undelivered block saved nothing.
  shared_fetch_cross_task_bytes
                              the subset where the manager can prove the served
                              reader was a different task than the reader whose serve
                              the trip paid for (another transfer role, another
                              job_key, or two distinct playback sessions). The
                              remainder, saved - cross_task, is sharing that happened
                              with no task identity to prove it against: it is NOT a
                              zero measurement, and a report must say "not measured"
                              for it. Savings as a share of would-be provider traffic
                              is saved / (provider_payload + saved); never against
                              client_bytes, which also counts cache hits.

The background gateway's own ledger
-----------------------------------
``sync`` and the pHash workers pull the same aligned blocks through a gateway that gates
one block so its concurrent consumers pay for it once. Both processes book that into the
counters below, so one emitter answers for both:

  sync_ranges.blocks_fetched   block trips that delivered a block over HTTP
  sync_ranges.transfer_bytes   payload bytes the gateway actually received
  sync_ranges.shared_joins     consumers served a block whose trip another consumer paid
  sync_ranges.saved_bytes      the block length each of those consumers never requested

``saved_bytes`` follows the ``shared_fetch_saved_bytes`` rule exactly: booked at the
serve, once per consumer per block, only for a block this process paid for. It is an
avoided-request counter, never traffic, and it never enters ``transfer_bytes``, a role
bucket or ``totals`` — nothing a playback figure is computed from moves when the
gateway books. A block that was already cached by an earlier job has no payer here, so
it books nothing and the between-task figure is reported as unmeasured, never as zero.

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

Source-quality measurement (TGMON2812)
--------------------------------------
The ``source`` object in each periodic record reports provider-side *time* and
*event* signals for Telegram reads that were actually in flight, per class:
  playback   — a viewer request
  probe      — HEAD / availability-style small reads (automation)
  background — indexer, artwork, prewarm traffic (automation)
The classes are never summed with each other: an automation stall is not a
viewer stall. Fields are window-scoped, like ``idle`` (reset after a record):
  reads, first_data_ms_avg/max, active_s (seconds spent inside a provider
  await), silence_episodes/silence_s_max/silence_aborted (awaits past
  _SILENCE_THRESHOLD_S; aborted = past the download deadline), provider_bps
  (this window's payload bytes / active_s), disconnects, cancelled, retries,
  resumes, retry_exhausted, floodwait_s.
Gaps are timed strictly around the provider await, so a slow client parked on
``yield`` cannot show up as provider silence (that stays in ``idle``), and a
read abandoned by cancellation lands in ``cancelled`` rather than counting as
a failure. Absence of activity is not a fault: ``state`` names why a class has
no samples (``no_provider_read`` = nothing was requested, ``active`` = reads
were open), and ``provider_bps`` is null instead of 0 when nothing arrived.
Payload bytes stay in the role counters above — only ``provider_bps`` is
derived from them, so no byte counter is duplicated here.

Consuming the samples (TGBRIDGE2812)
------------------------------------
``source_state()`` is the read path for a live consumer (the admin Usage panel):
the open ``window`` plus ``since_start``, the same classes merged at every closed
boundary. It closes nothing — reading the panel must not move a log boundary — and
carries ``window_age_s``/``windows_closed`` so a consumer can tell "quiet since the
last record" from "the logger never ran". Merging keeps sums, extrema and the
time-to-first-data average exact (numerator and denominator accumulate together);
it never averages a window average, and never sums the classes with each other.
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
    """Mutable per-fetch-attempt payload accumulator (shared across task context copy).

    ``stalled`` is set by whoever abandons the attempt on a no-progress deadline, so
    the read still inside the provider await can tell "the viewer left" from "the
    provider stopped answering" when the cancellation reaches it.
    """

    __slots__ = ("bytes", "stalled")

    def __init__(self) -> None:
        self.bytes = 0
        self.stalled = False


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


def note_provider_attempt_stalled() -> None:
    """Mark the live attempt as abandoned by a no-progress deadline.

    The flag travels through the same holder the fetch task inherited, so the
    booking happens where the await actually dies — no extra timing, no lock, and
    the cancellation itself is not delayed.
    """
    att = _ATTEMPT.get()
    if att is not None:
        att.stalled = True


def provider_attempt_was_stalled() -> bool:
    """Whether the enclosing attempt was given up on by its owner."""
    att = _ATTEMPT.get()
    return att is not None and att.stalled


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
        "shared_fetch_joins",
        "shared_fetch_saved_bytes",
        "shared_fetch_cross_task_bytes",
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
        self.shared_fetch_joins = 0
        self.shared_fetch_saved_bytes = 0
        self.shared_fetch_cross_task_bytes = 0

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
            "shared_fetch_joins": self.shared_fetch_joins,
            "shared_fetch_saved_bytes": self.shared_fetch_saved_bytes,
            "shared_fetch_cross_task_bytes": self.shared_fetch_cross_task_bytes,
        }


class SyncRangeCounters:
    """The background gateway's two figures: what it paid for, what its gating saved.

    Reached only through ``TransferMetrics`` under its lock, like every counter here.
    Kept in its own group on purpose: ``totals`` folds the two roles, so a gateway
    figure can never widen a playback or background sum, and an avoided download is not
    traffic — ``saved_bytes`` is what a consumer never requested, the same rule
    ``shared_fetch_saved_bytes`` follows.
    """

    __slots__ = ("blocks_fetched", "transfer_bytes", "shared_joins", "saved_bytes")

    def __init__(self) -> None:
        self.blocks_fetched = 0
        self.transfer_bytes = 0
        self.shared_joins = 0
        self.saved_bytes = 0

    def snapshot(self) -> Dict[str, int]:
        return {
            "blocks_fetched": self.blocks_fetched,
            "transfer_bytes": self.transfer_bytes,
            "shared_joins": self.shared_joins,
            "saved_bytes": self.saved_bytes,
        }


# --- Telegram source quality (TGMON2812) -----------------------------------
# Provider traffic classes. ``probe`` and every automation role (phash,
# thumbnail, ossh, background) stay split from viewer traffic so a scan stall
# can never be read as a playback stall. Bounded: no identifiers, no per-read
# rows, and the record size does not grow with traffic.
_PROVIDER_CLASSES = ("playback", "probe", "background")

# Roles that are automation work rather than a viewer waiting. Same set the
# priority layer already marks; anything unrecognised defaults to playback.
_AUTOMATION_ROLES = frozenset({"background", "phash", "thumbnail", "oshash"})

# An await on the provider longer than this is a silence sample even when it
# stays under the abort deadline (the download timeout only ever aborts).
_SILENCE_THRESHOLD_S = 5.0

# Bounded event names; anything else is ignored so a caller typo cannot add a
# key to every periodic log line.
_PROVIDER_EVENTS = ("disconnect", "retry", "resume", "retry_exhausted")

# MP4 view tallies: how many reads qualified for a byte-order view, under which
# named reason a qualified read stayed on the stored file, and under which one it
# left the path with no bytes at all.  Aggregate counters of allowlisted names
# only — no ids, no URLs, no per-request rows.  A name outside these sets is
# dropped, so no caller can widen the log line or push a free-text message (which
# quotes byte counts) into it.  The producing module keeps its own copy of the
# same names in ``playback_view``.
_MP4_VIEW_QUALIFY_OUTCOMES = frozenset({
    "role", "no-session", "no-total", "no-file-id", "probe", "qualifies",
})
_MP4_VIEW_RAW_REASONS = frozenset({
    "pinned-identity", "no-blocks", "probe", "registry-full", "pending-abandoned",
    "veto", "pending-other", "pin-refused", "select-exception", "declined",
    "no-layout-module", "no-block-size", "build-busy", "head-over-request",
    "head-unavailable", "head-beyond-eof", "head-over-budget", "head-shape",
    "layout-error", "layout-none", "head-length-drift", "layout-invalid",
    "tail-busy", "tail-error", "tail-refused", "tail-read", "tail-budget",
    "tail-timeout", "tail-aborted", "tail-loop-closed", "tail-unverified",
    "tail-head-drift", "other",
    # A qualified read that got no bytes of either kind: the fail-closed binding
    # ledger refused, or the reader was cancelled mid-decision. Not a stored answer.
    "binding-error", "cancelled",
    # A source or layout fault inside the lazy window: no byte of either representation went out.
    "window-exception",
    # As above for a fault the decision machinery has no clause for; ``select-exception`` and
    # ``layout-invalid`` both claim the stored file answered, and here nothing did.
    "decision-exception",
})
# view71: the answers of the cohort gate, a SEPARATE measurement from the canary's qualify/raw so a
# bounded trial can be read on its own axis.  ``off`` (no cohort configured) is deliberately absent: the
# gate is inert then and books nothing, so an untouched install measures nothing here either.
_MP4_VIEW_COHORT_REASONS = frozenset({
    "allow", "no-device", "not-allowed", "deadline", "stopped", "limit", "bad-data",
})


def _mp4_view_gauges() -> Optional[Dict[str, object]]:
    """The view registry's gauges, or ``None`` when they would be a false zero.

    With ``MP4_VIEW_ENABLED`` off the registry is empty by construction, so publishing its
    ``retained_bytes`` and pin counts would read as a measured budget nobody used. Reading them
    costs a lock and an environment lookup and happens once per emitted record, never per read.
    """
    try:
        from resolver import playback_view

        if not playback_view.view_enabled():
            return None
        return playback_view.view_stats()
    except Exception:
        return None


# Folded as extrema when a window closes into the since-start rollup; every other
# field is a plain sum. Averages stay exact because the numerator and the
# denominator both accumulate — the rollup never averages an average.
_SOURCE_MAX_FIELDS = frozenset({"first_data_ms_max", "silence_s_max"})


class SourceQuality:
    """Window-scoped provider timing/event samples for one traffic class.

    Every field is a scalar; ``reads`` is the denominator that tells a consumer
    whether the window had anything to judge at all. Not thread-safe alone —
    always reached through ``TransferMetrics`` under its lock.
    """

    __slots__ = (
        "reads",
        "first_data_n",
        "first_data_ms_sum",
        "first_data_ms_max",
        "silence_episodes",
        "silence_s_max",
        "silence_aborted",
        "active_s",
        "payload_bytes",
        "rate_bps_min",
        "disconnects",
        "cancelled",
        "retries",
        "resumes",
        "retry_exhausted",
        "floodwait_s",
    )

    def __init__(self) -> None:
        for name in self.__slots__:
            setattr(self, name, 0)

    def note_first_data(self, elapsed_s: float) -> None:
        if elapsed_s < 0:
            return
        self.first_data_n += 1
        ms = elapsed_s * 1000.0
        self.first_data_ms_sum += ms
        if ms > self.first_data_ms_max:
            self.first_data_ms_max = ms

    def note_arrival(self, waited_s: float, n_bytes: int, first: bool) -> None:
        """One provider chunk: ``waited_s`` was spent inside the provider await.

        Silence is a gap *between* chunks of a read that was already flowing;
        the cold-start gap is reported as time-to-first-data instead, so the
        same seconds are never counted twice. The same rule has to hold for the
        slowest-chunk figure: a connection handshake is not a throughput sample,
        and because the rollup folds this field as a minimum, counting it once
        would pin the panel's slowest rate to a single cold start forever.
        """
        if waited_s > 0:
            self.active_s += waited_s
            if not first:
                rate = n_bytes / waited_s
                if self.rate_bps_min == 0 or rate < self.rate_bps_min:
                    self.rate_bps_min = rate
                if waited_s >= _SILENCE_THRESHOLD_S:
                    self.silence_episodes += 1
                    if waited_s > self.silence_s_max:
                        self.silence_s_max = waited_s
        self.payload_bytes += n_bytes

    def note_silence(self, gap_s: float, aborted: bool) -> None:
        if gap_s > 0:
            self.active_s += gap_s
        self.silence_episodes += 1
        if gap_s > self.silence_s_max:
            self.silence_s_max = gap_s
        if aborted:
            self.silence_aborted += 1

    def note_cancelled(self, waited_s: float) -> None:
        if waited_s > 0:
            self.active_s += waited_s
        self.cancelled += 1

    def note_event(self, name: str, flood_wait_s: Optional[float] = None) -> None:
        if name == "disconnect":
            self.disconnects += 1
        elif name == "retry":
            self.retries += 1
        elif name == "resume":
            self.resumes += 1
        elif name == "retry_exhausted":
            self.retry_exhausted += 1
        if flood_wait_s and flood_wait_s > 0:
            self.floodwait_s += flood_wait_s

    def record(self) -> Dict[str, object]:
        """JSON-safe view of this window. Nulls mark "not measured", never 0."""
        # Any sample counts: a retry decided in this window can belong to a read
        # that opened in the previous one, so ``reads`` alone would understate.
        observed = (
            self.reads
            or self.active_s
            or self.payload_bytes
            or self.disconnects
            or self.retries
            or self.resumes
            or self.retry_exhausted
            or self.cancelled
        )
        return {
            "reads": self.reads,
            "state": "active" if observed else "no_provider_read",
            "active_s": round(self.active_s, 3),
            "first_data_reads": self.first_data_n,
            "first_data_ms_avg": (
                round(self.first_data_ms_sum / self.first_data_n)
                if self.first_data_n
                else None
            ),
            "first_data_ms_max": (
                round(self.first_data_ms_max) if self.first_data_n else None
            ),
            "silence_episodes": self.silence_episodes,
            "silence_s_max": round(self.silence_s_max, 3),
            "silence_aborted": self.silence_aborted,
            "provider_bps": (
                round(self.payload_bytes / self.active_s)
                if self.active_s > 0 and self.payload_bytes
                else None
            ),
            "provider_chunk_bps_min": round(self.rate_bps_min) if self.rate_bps_min else None,
            "disconnects": self.disconnects,
            "cancelled": self.cancelled,
            "retries": self.retries,
            "resumes": self.resumes,
            "retry_exhausted": self.retry_exhausted,
            "floodwait_s": round(self.floodwait_s, 3),
        }

    def copy(self) -> "SourceQuality":
        clone = SourceQuality()
        for name in self.__slots__:
            setattr(clone, name, getattr(self, name))
        return clone

    def merge(self, other: "SourceQuality") -> "SourceQuality":
        """Fold one closed window into this accumulator and return self.

        Used by the since-start rollup the Usage panel reads (TGBRIDGE2812). The
        rules are not uniform on purpose: counts and seconds add, extrema keep the
        extremum, and an unsampled ``rate_bps_min`` (0) must not out-rank a real
        rate — otherwise one idle window would report the slowest speed as 0 B/s.
        """
        for name in self.__slots__:
            value = getattr(other, name)
            if value == 0:
                continue
            current = getattr(self, name)
            if name in _SOURCE_MAX_FIELDS:
                if value > current:
                    setattr(self, name, value)
            elif name == "rate_bps_min":
                if not current or value < current:
                    setattr(self, name, value)
            else:
                setattr(self, name, current + value)
        return self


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
        # TGMON2812: provider-side timing/event samples per traffic class,
        # window-scoped (reset with each periodic record, like the idle block).
        self._source: Dict[str, SourceQuality] = {
            cls: SourceQuality() for cls in _PROVIDER_CLASSES
        }
        # TGBRIDGE2812: a consumer that is not the log (the admin Usage panel)
        # needs the same samples since process start, plus how old the still-open
        # window is — a window nobody closed yet is not an idle provider.
        self._source_total: Dict[str, SourceQuality] = {
            cls: SourceQuality() for cls in _PROVIDER_CLASSES
        }
        self._source_window_started = self._started_monotonic
        self._source_windows_closed = 0
        # The background gateway's ledger, and the sequence of the lines it emits where
        # a transfer ends (that process has no event loop to run the periodic logger).
        self._sync_ranges = SyncRangeCounters()
        self._sync_seq = 0
        self._last_sync_line: Optional[Dict[str, int]] = None
        # MP4 view tallies since process start.  Empty means nothing has been measured —
        # ``mp4_view_record`` publishes that as an absent measurement, never as a zero.
        self._mp4_view: Dict[str, int] = {}
        self._mp4_view_raw: Dict[str, int] = {}
        # view71: the cohort gate's own tally, a separate axis from the canary above.
        self._mp4_view_cohort: Dict[str, int] = {}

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

    def add_shared_fetch(
        self, n: int, cross_task: bool = False, role: str = "playback"
    ) -> None:
        """Book a reader that was served a block whose fetch it never requested.

        ``n`` is the block length that reader took from a trip another reader's serve
        had already paid for. An avoided request never happened, so this must not feed
        provider_payload_bytes or client_bytes: the savings share of would-be traffic
        is saved / (provider_payload + saved). ``cross_task`` is True only where the
        caller proved the served reader was a different task than the reader the trip
        paid for; False means "not proven", never "same task", so a reader of that
        remainder has to report the between-task figure as unmeasured.
        """
        if n <= 0:
            return
        with self._lock:
            bucket = self._roles[self._bucket(role)]
            bucket.shared_fetch_joins += 1
            bucket.shared_fetch_saved_bytes += n
            if cross_task:
                bucket.shared_fetch_cross_task_bytes += n

    def note_sync_range_response(self, n: int, delivered: bool = False) -> None:
        """One range response the background gateway received.

        ``n`` is what the wire actually carried, so a response cut short still books its
        bytes: this is the transfer the provider really made, not the demand for it.
        ``delivered`` marks the response that completed its block, which is the only one
        counted as a fetched block.
        """
        if n <= 0 and not delivered:
            return
        with self._lock:
            if n > 0:
                self._sync_ranges.transfer_bytes += n
            if delivered:
                self._sync_ranges.blocks_fetched += 1

    def add_sync_shared_serve(self, n: int) -> None:
        """Book a gateway consumer that was served a block whose trip it did not pay for.

        The gateway's mirror of ``add_shared_fetch``, with the same discipline: one trip
        pays one block, so the consumer that paid absorbs it and every further consumer
        of that block is one download that never happened. An avoided download must not
        move ``transfer_bytes`` — the share of would-be traffic is
        ``saved / (transfer + saved)``.
        """
        if n <= 0:
            return
        with self._lock:
            self._sync_ranges.shared_joins += 1
            self._sync_ranges.saved_bytes += n

    def sync_ranges_snapshot(self) -> Dict[str, int]:
        """The gateway's figures since process start, for a live consumer."""
        with self._lock:
            return self._sync_ranges.snapshot()

    def set_cache_resident_bytes(self, n: int) -> None:
        with self._lock:
            self._cache_resident_bytes = max(0, int(n))

    # --- MP4 view: qualification and stored-fallback tallies -----------------

    def note_mp4_view(self, outcome: str) -> None:
        """Book one read the view gate classified (``qualifies``, ``no-session``, ...)."""
        if not isinstance(outcome, str) or outcome not in _MP4_VIEW_QUALIFY_OUTCOMES:
            return
        with self._lock:
            self._mp4_view[outcome] = self._mp4_view.get(outcome, 0) + 1

    def note_mp4_view_raw(self, reason: str) -> None:
        """Book one qualified read that stayed on the stored file, under the reason it got there."""
        if not isinstance(reason, str) or reason not in _MP4_VIEW_RAW_REASONS:
            return
        with self._lock:
            self._mp4_view_raw[reason] = self._mp4_view_raw.get(reason, 0) + 1

    def note_mp4_view_cohort(self, reason: str) -> None:
        """Book one view71 cohort decision (``allow``, ``deadline``, ``no-device``, ...).

        A separate measurement from the canary's qualify/raw: it counts which devices the bounded trial
        admitted and why the rest were refused, on the trusted paired-device axis.  ``off`` is never
        booked (an unconfigured gate is inert), so this stays an absent measurement on a stock install.
        """
        if not isinstance(reason, str) or reason not in _MP4_VIEW_COHORT_REASONS:
            return
        with self._lock:
            self._mp4_view_cohort[reason] = self._mp4_view_cohort.get(reason, 0) + 1

    def _mp4_view_locked(
        self, gauges: Optional[Dict[str, object]]
    ) -> Optional[Dict[str, object]]:
        """The view block of a record, built with the lock held.  Caller reads the gauges outside.

        ``None`` is the difference between an unmeasured mechanism and one nobody qualified for: with
        ``MP4_VIEW_ENABLED`` off no read is booked at all, and an empty block there would be read as
        "zero qualifying viewers" instead of "nothing was looked at".  Inside the block a name that
        never occurred is simply absent, so no zero has to be carried either.
        """
        if not self._mp4_view and not self._mp4_view_raw and not self._mp4_view_cohort:
            return None
        record: Dict[str, object] = {
            "qualify": dict(self._mp4_view),
            "raw": dict(self._mp4_view_raw),
        }
        if self._mp4_view_cohort:
            record["cohort"] = dict(self._mp4_view_cohort)
        if gauges is not None:
            record["registry"] = dict(gauges)
        return record

    def mp4_view_record(self) -> Optional[Dict[str, object]]:
        """The view tallies since process start, or ``None`` while nothing has been measured."""
        gauges = _mp4_view_gauges()
        with self._lock:
            return self._mp4_view_locked(gauges)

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

    # --- TGMON2812: Telegram source-quality signals -------------------------

    @staticmethod
    def _provider_class(role: str) -> str:
        """Map a transfer role to a provider traffic class.

        Viewer traffic stays alone; HEAD-style probes keep their own class
        because an availability sweep is not a viewer experience, and every
        other automation role (phash, thumbnail, ossh, background) aggregates
        into ``background``. Unknown roles default to ``playback``, matching
        ``_bucket`` — a viewer must never be hidden in automation totals.
        """
        if role == "probe":
            return "probe"
        if role in _AUTOMATION_ROLES:
            return "background"
        return "playback"

    def note_provider_read_start(self, role: str) -> None:
        """A provider read is open: the window had traffic to judge."""
        with self._lock:
            self._source[self._provider_class(role)].reads += 1

    def note_provider_first_data(self, role: str, elapsed_s: float) -> None:
        """Time from opening the read to the first payload byte."""
        with self._lock:
            self._source[self._provider_class(role)].note_first_data(elapsed_s)

    def note_provider_chunk(
        self, role: str, waited_s: float, n_bytes: int, first: bool = False
    ) -> None:
        """One chunk arrival; ``waited_s`` was spent inside the provider await."""
        if n_bytes <= 0:
            return
        with self._lock:
            self._source[self._provider_class(role)].note_arrival(
                waited_s, n_bytes, first
            )

    def note_provider_silence(
        self, role: str, gap_s: float, aborted: bool = False
    ) -> None:
        """Provider said nothing for ``gap_s`` while a read was open."""
        if gap_s <= 0:
            return
        with self._lock:
            self._source[self._provider_class(role)].note_silence(gap_s, aborted)

    def note_provider_cancelled(self, role: str, waited_s: float) -> None:
        """Read abandoned by cancellation — not a disconnect, not a failure."""
        with self._lock:
            self._source[self._provider_class(role)].note_cancelled(waited_s)

    def note_provider_event(
        self, role: str, name: str, flood_wait_s: Optional[float] = None
    ) -> None:
        """Bounded source event: disconnect / retry / resume / retry_exhausted."""
        if name not in _PROVIDER_EVENTS:
            return
        with self._lock:
            self._source[self._provider_class(role)].note_event(name, flood_wait_s)

    def _source_records_locked(self) -> Dict[str, object]:
        """Window view of every traffic class (caller holds the lock)."""
        return {cls: self._source[cls].record() for cls in _PROVIDER_CLASSES}

    def _source_checkpoint_locked(self) -> Dict[str, SourceQuality]:
        """Copy the open windows so a failed emission can restore them."""
        return {cls: self._source[cls].copy() for cls in _PROVIDER_CLASSES}

    def _source_restore_locked(
        self, saved: Dict[str, SourceQuality]
    ) -> None:
        for cls in _PROVIDER_CLASSES:
            state = saved.get(cls)
            if state is not None:
                self._source[cls] = state

    def _source_roll_forward_locked(self, now: float) -> None:
        """Close the open source windows into the since-start rollup.

        Called once per emitted record, so a window contributes exactly once.
        """
        for cls in _PROVIDER_CLASSES:
            self._source_total[cls].merge(self._source[cls])
        self._source_window_started = now
        self._source_windows_closed += 1

    def _source_rollup_checkpoint_locked(self) -> Dict[str, object]:
        """Saved rollup for the failed-emission rollback (same rule as windows)."""
        return {
            "totals": {
                cls: self._source_total[cls].copy() for cls in _PROVIDER_CLASSES
            },
            "started": self._source_window_started,
            "closed": self._source_windows_closed,
        }

    def _source_rollup_restore_locked(self, saved: Dict[str, object]) -> None:
        totals = saved.get("totals") or {}
        for cls in _PROVIDER_CLASSES:
            state = totals.get(cls)
            if state is not None:
                self._source_total[cls] = state
        started = saved.get("started")
        if started is not None:
            self._source_window_started = started
        closed = saved.get("closed")
        if closed is not None:
            self._source_windows_closed = closed

    def source_state(self) -> Dict[str, object]:
        """Read-only view of the provider samples for a live consumer (Usage panel).

        ``window`` is what the next periodic line will report; ``since_start`` is the
        same classes rolled up since process start, *including* the still-open window.
        Neither closes a window, so this never moves a log boundary. Process-local and
        anonymous: no identifiers, and nothing here spans more than one process.
        """
        with self._lock:
            now = time.monotonic()
            return {
                "run_id": _RUN_ID,
                "uptime_s": round(now - self._started_monotonic, 3),
                "window_age_s": round(now - self._source_window_started, 3),
                "windows_closed": self._source_windows_closed,
                "window": self._source_records_locked(),
                "since_start": {
                    cls: self._source_total[cls].copy().merge(self._source[cls]).record()
                    for cls in _PROVIDER_CLASSES
                },
            }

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
        """JSON-safe snapshot. resident is a gauge; roles are period sums.

        ``source`` is window-scoped (TGMON2812): the samples accumulated since
        the last periodic record, not since process start.

        ``mp4_view`` is the view tally, or null while the mechanism has measured nothing — an
        absent measurement, never a zero. Its registry gauges are read before this lock, because
        the registry takes a lock of its own.
        """
        gauges = _mp4_view_gauges()
        with self._lock:
            return {
                "cache_resident_bytes": self._cache_resident_bytes,
                "playback": self._roles["playback"].snapshot(),
                "background": self._roles["background"].snapshot(),
                "totals": self._totals_locked(),
                "sync_ranges": self._sync_ranges.snapshot(),
                "source": self._source_records_locked(),
                "mp4_view": self._mp4_view_locked(gauges),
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

        ``mp4_view`` counts since process start, so an aggregator subtracts it per ``run_id`` like
        any other cumulative counter — and it is null rather than empty until the view mechanism has
        booked a read: with the switch off nothing is booked at all, which is an absent measurement
        and not a zero.
        """
        gauges = _mp4_view_gauges()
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
                "source": self._source_records_locked(),
                "mp4_view": self._mp4_view_locked(gauges),
            }
            # TGMON2812: source samples are window-scoped, so a window is
            # reported once. The periodic loop restores these on a failed
            # emission, keeping the interval intact (same rule as idle).
            self._source_roll_forward_locked(now)
            self._source = {cls: SourceQuality() for cls in _PROVIDER_CLASSES}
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

    def sync_ranges_record(self) -> Dict[str, object]:
        """One bounded gateway record: cumulative since start plus the delta since the last one.

        The sync worker has no event loop, so it cannot run the periodic logger the
        resolver starts; it books a line where a transfer ends instead. The rules are the
        periodic line's: ``run_id`` separates interleaved processes, and the first record's
        ``delta`` equals its ``cumulative`` (SEEK75 R3), so summing ``delta`` per ``run_id``
        is that process's total and nothing before the first line is lost. Concurrent
        transfers only interleave at a line boundary — the whole record moves under one
        lock — so a delta may cover more than one transfer, which changes the grouping and
        never the sum.
        """
        with self._lock:
            now = time.monotonic()
            cumulative = self._sync_ranges.snapshot()
            if self._last_sync_line is None:
                delta = dict(cumulative)
            else:
                delta = self._delta(cumulative, self._last_sync_line)
            self._sync_seq += 1
            self._last_sync_line = cumulative
            return {
                "run_id": _RUN_ID,
                "seq": self._sync_seq,
                "logged_at": time.time(),
                "uptime_s": round(now - self._started_monotonic, 3),
                "cumulative": cumulative,
                "delta": delta,
            }

    def sync_baseline(self) -> tuple[int, Optional[Dict[str, int]]]:
        """The window the next ``sync_ranges_record`` closes, for an emitter that may undo it."""
        with self._lock:
            return self._sync_seq, self._last_sync_line

    def restore_sync_baseline(self, baseline: tuple[int, Optional[Dict[str, int]]]) -> None:
        """Undo a record that was never written, so the next delta covers its movement too.

        Only the counters are untouched: they are the process's truth and a line that could
        not be logged cannot un-download a block. Replaying the window is what keeps ``seq``
        continuous, which is how the report tells a complete series from a truncated one.
        """
        with self._lock:
            self._sync_seq, self._last_sync_line = baseline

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
            self._source = {cls: SourceQuality() for cls in _PROVIDER_CLASSES}
            self._source_total = {
                cls: SourceQuality() for cls in _PROVIDER_CLASSES
            }
            self._source_window_started = self._started_monotonic
            self._source_windows_closed = 0
            self._sync_ranges = SyncRangeCounters()
            self._sync_seq = 0
            self._last_sync_line = None
            self._mp4_view = {}
            self._mp4_view_raw = {}
            self._mp4_view_cohort = {}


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


#: Prefix of the record the background gateway writes where a transfer ends. It is not
#: the periodic ``transfer_metrics`` line: a per-transfer record would show that reader a
#: hole in ``seq`` for every finished job, and its role totals are zero by definition.
SYNC_LINE_PREFIX = "sync_ranges"


#: One record at a time: the sync worker runs transfers in threads, and a record whose
#: baseline was taken must not be overtaken by a later one while it is being written.
_SYNC_EMIT_LOCK = threading.Lock()


def emit_sync_transfer_record() -> Optional[Dict[str, object]]:
    """Write one background-gateway record, or say nothing when telemetry is switched off.

    This is the sync process's emitter — the same counters, the same
    ``TRANSFER_METRICS_LOG_ENABLED`` opt-out, no flag of its own — because that process
    runs transfers in worker threads and has no event loop for the periodic task.
    Telemetry must never fail the transfer it describes, so a record that cannot be
    written is reported at debug level, its window is handed back to the next record
    (``_periodic_log_loop`` rolls back the same way) and emissions are serialised, which
    keeps ``seq`` continuous and the lines in order. The counters themselves never move
    back: an unwritten line delays a figure, it does not cancel a download.
    """
    if not transfer_log_enabled():
        return None
    metrics = get_transfer_metrics()
    with _SYNC_EMIT_LOCK:
        baseline = metrics.sync_baseline()
        try:
            record = metrics.sync_ranges_record()
            logger.info("%s %s", SYNC_LINE_PREFIX, format_period_log_line(record))
        except Exception:
            metrics.restore_sync_baseline(baseline)
            logger.debug("sync_ranges record could not be written", exc_info=True)
            return None
        return record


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
                # TGMON2812: source windows follow the same rollback rule.
                saved_source = metrics._source_checkpoint_locked()
                # TGBRIDGE2812: so does the since-start rollup they feed.
                saved_rollup = metrics._source_rollup_checkpoint_locked()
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
                    metrics._source_restore_locked(saved_source)
                    metrics._source_rollup_restore_locked(saved_rollup)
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
